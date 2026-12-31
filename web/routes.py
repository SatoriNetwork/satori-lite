"""
Satori-Lite Web UI Routes.

Handles all web routes for the minimal UI:
- Login/wallet unlock
- Dashboard
- API proxy endpoints
"""
from functools import wraps
import re
import asyncio
import hmac
import os
import time
import logging
import base64
from bisect import bisect_right
import os
import platform
import socket
import datetime
import requests
import uuid
from threading import Lock
from cryptography.fernet import Fernet
from satorilib.config import get_api_url


def _base_token_info() -> dict:
    """The Satori ERC-20 on Base + network params for MetaMask
    (wallet_addEthereumChain + wallet_watchAsset), from the single-source config
    (satorineuron.base_config → central), so a redeploy needs no neuron change."""
    from satorineuron.base_config import base_config
    cfg = base_config()
    return {
        'address': cfg['token'],
        'symbol': cfg.get('symbol', 'SATORI'),
        'decimals': cfg.get('decimals', 18),
        'chainIdHex': hex(int(cfg['chainId'])),
        'chainName': cfg.get('chainName', 'Base'),
        'rpcUrl': cfg['rpcUrl'],
        'explorerUrl': cfg.get('explorerUrl', ''),
    }


def _base_claimer():
    """A BaseClaimer wired to the current Base addresses (single-source config)."""
    from satorineuron.base_claim import base_claimer
    return base_claimer()


from flask import (
    render_template,
    redirect,
    url_for,
    request,
    session,
    flash,
    jsonify,
    current_app,
    send_file,
    Response
)

logger = logging.getLogger(__name__)
_process_started_at = time.time()

# Global WalletManager (set by the application) - used by background processes
_startup_wallet_manager = None

# Global startup instance reference (will be set by the application)
_startup_instance = None

# Session-specific keys - each browser session gets its own WalletManager
_session_wallets = {}
_wallet_lock = Lock()

# Wrong passphrases at the login page, for the whole neuron (behind Docker
# every visitor has the same address): past the limit the page waits.
WRONG_PASSPHRASE_LIMIT = 10
WRONG_PASSPHRASE_WINDOW = 60
_wrong_passphrases: list = []


def _too_many_wrong_passphrases() -> bool:
    since = time.time() - WRONG_PASSPHRASE_WINDOW
    _wrong_passphrases[:] = [t for t in _wrong_passphrases if t > since]
    return len(_wrong_passphrases) >= WRONG_PASSPHRASE_LIMIT


def _wrong_passphrase() -> None:
    """Count a wrong guess, and keep nothing of it: the wallet manager made
    for the guess would otherwise stay for as long as the neuron runs."""
    _wrong_passphrases.append(time.time())
    if not session.get('wallet_open'):
        cleanup_session_wallet(session.get('session_id'))

# The web UI's login at central, by central's URL and the alias's public key: the
# alias is the neuron's, so every request of every browser uses the one login.
_central_logins = {}
_auth_lock = Lock()


def check_wallet_file_exists():
    """Check if the wallet's file exists (made at wallet setup).

    Returns:
        bool: True if the wallet's file exists, False otherwise
    """
    try:
        from satorineuron import config
        return os.path.exists(config.walletPath())
    except Exception as e:
        logger.warning(f"Failed to check wallet file: {e}")
        return False


def set_wallet_manager(wallet_manager):
    """Set the startup WalletManager (used by background processes)."""
    global _startup_wallet_manager
    _startup_wallet_manager = wallet_manager


def get_wallet_manager():
    """Get the startup WalletManager."""
    return _startup_wallet_manager


def set_startup(startup):
    """Set the startup instance (used by web routes to access AI engine, etc)."""
    global _startup_instance
    _startup_instance = startup


def get_startup():
    """Get the startup instance."""
    return _startup_instance


def _qr_data_uri(text: str, box_size: int = 4) -> str:
    """A QR code of `text` as a PNG data URI: the wallet's address and Ingest's OwnTracks link are made by it."""
    import io
    import qrcode
    qr = qrcode.QRCode(version=1, box_size=box_size, border=2)
    qr.add_data(text)
    qr.make(fit=True)
    buffer = io.BytesIO()
    qr.make_image(fill_color="black", back_color="white").save(buffer, format='PNG')
    return 'data:image/png;base64,' + base64.b64encode(buffer.getvalue()).decode()


def _is_ingest_stream(startup, provider_pubkey: str) -> bool:
    """A stream of Ingest's key: a person's phone, raw points (central ingest/SPEC.md)."""
    from satorineuron import ingest
    key = ingest.ingest_pubkey(startup.networkDB)
    return bool(key) and provider_pubkey == key


def _streams_reply(head: dict, rows):
    """jsonify({**head, 'streams': list(rows)}), written as it is sent: a row
    is made and serialized when its turn comes."""
    dumps = current_app.json.dumps

    def pieces():
        # head's brace is left open for the rows
        piece = dumps(head, separators=(',', ':'))[:-1] + ',"streams":['
        comma = ''
        for row in rows:
            piece += comma + dumps(row, separators=(',', ':'))
            comma = ','
            if len(piece) >= 64 * 1024:
                yield piece
                piece = ''
        yield piece + ']}\n'
    return Response(pieces(), mimetype='application/json')


def _is_central_stream(startup, provider_pubkey: str) -> bool:
    """A stream is the Satori Network's own only if its publisher key signed
    it; a name or a tag anyone can copy."""
    publisher = (getattr(startup, '_networkPlan', None) or {}).get('publisher')
    return bool(publisher) and provider_pubkey == publisher


def _tombstone_turned(startup, names, done=()):
    """What a public stream put on the relays comes down once when it turns private. `names` are the publications
    that were public and are private now (NetworkDB.cascade_privacy's list, or the ones a subscribe turned); each
    that is still active and not in `done` (already tombstoned by the caller) is tombstoned, forced because its row
    is private by now. A deleted one was tombstoned when it was deleted."""
    active = {p['stream_name'] for p in startup.networkDB.get_active_publications()}
    for name in dict.fromkeys(names):
        if name in active and name not in done:
            startup.tombstonePublicationSync(name, force=True)


def _derived_annotation(row):
    """What the publications list says of a derived stream (a NetworkDB.get_derived row): what it derives and the
    zone its days are cut in. `tz_from` and `cursor` are for the drawer's line (days in X, through D)."""
    from satorineuron import derived
    try:
        tz = derived.validate(row['transform'], len(row['inputs']), row['params']).get('tz')
    except ValueError:
        tz = None
    return {'transform': row['transform'], 'inputs': row['inputs'], 'tz': tz,
            'tz_from': row['tz_from'], 'cursor': row['cursor']}


def _satori_network_summary(startup):
    """What the pages tell of the Satori Network's streams, the ones that
    earn rewards: `need`, how many of them central counts a day
    (`streams_a_day`; every listed one when central gives no count);
    `predicting`, how many this neuron predicts now; `spare`, how many more
    central lists that the neuron can still take up at its hourly pass (not
    ones the user unsubscribed from or stopped predicting). None when
    central gave this neuron no stream list: the pages then show nothing."""
    plan = getattr(startup, '_networkPlan', None) or {}
    publisher = plan.get('publisher')
    streams = plan.get('streams')
    if not publisher or not isinstance(streams, list):
        return None
    listed = [s['name'] for s in streams if isinstance(s, dict) and s.get('name')]
    if not listed:
        return None
    db = startup.networkDB
    mine = {s['stream_name']: s for s in db.get_all()
            if s['provider_pubkey'] == publisher}
    predicted = {name for name, sub in mine.items()
                 if sub['active'] and db.is_predicting(name, publisher)}
    takeable = startup._networkChooseStreams(listed, mine, None)
    count = plan.get('streams_a_day')
    if not (isinstance(count, int) and not isinstance(count, bool) and count > 0):
        count = len(listed)
    return {
        'need': min(count, len(listed)),
        'predicting': len(predicted),
        'spare': len([name for name in takeable if name not in predicted]),
    }


def _prediction_tables(startup, storage) -> dict:
    """The stream each prediction table predicts, by the table's uuid: its
    name and its observation stream's uuid, for a table no model holds (one a
    model made before a restart, till the stream's next value makes it
    again). Central's polled streams from the engine's streams table
    (satorilib's getObservationsBatch keeps it, start.py mints their ids);
    the relays' from network.db's subscriptions (start.py _relayPredict
    mints theirs by relay_ids)."""
    from satorilib.concepts.structs import StreamId
    from satorineuron.relay_ids import relay_stream_ids
    tables = {}
    if storage is not None:
        try:
            for row in storage.db.getAllStreams():
                if row.get('name'):
                    tables[StreamId(source='central-lite', author='satori',
                                    stream=f"{row['name']}_pred", target='').uuid] = {
                        'observation_stream_uuid': row.get('uuid'),
                        'stream_name': row['name'],
                        'source': row.get('secondary'),
                        'author': row.get('author'),
                        'target': row.get('target')}
        except Exception:
            pass
    db = getattr(startup, 'networkDB', None)
    if db is not None:
        try:
            for sub in db.get_all():
                sub_id, pred_id = relay_stream_ids(sub['stream_name'], sub['provider_pubkey'])
                tables[pred_id.uuid] = {
                    'observation_stream_uuid': sub_id.uuid,
                    'stream_name': sub['stream_name'],
                    'source': sub_id.source,
                    'author': sub_id.author,
                    'target': None}
        except Exception:
            pass
    return tables


def get_or_create_session_wallet():
    """Get or create WalletManager for current session.

    Each browser session gets its own WalletManager instance.
    This provides true session isolation - one user's logout doesn't
    affect another user's session.

    Returns:
        WalletManager instance for this session
    """
    # Get or generate session ID
    session_id = session.get('session_id')
    if not session_id:
        session_id = str(uuid.uuid4())
        session['session_id'] = session_id
        session.permanent = False  # Don't persist sessions indefinitely
        logger.info(f"Generated new session ID: {session_id}")

    # Get or create the keys for this session
    with _wallet_lock:
        if session_id not in _session_wallets:
            try:
                from satorineuron.init.wallet import WalletManager

                # Create NEW WalletManager instance for this session
                # Don't auto-decrypt the wallet - user must provide password via login
                logger.info(f"Creating new WalletManager for session: {session_id}")
                _session_wallets[session_id] = WalletManager.create()
            except Exception as e:
                logger.error(f"Failed to create session wallet: {e}")
                return None

    return _session_wallets[session_id]


def cleanup_session_wallet(session_id):
    """Lock the wallet when the session ends.

    Args:
        session_id: The session ID to cleanup
    """
    with _wallet_lock:
        if session_id in _session_wallets:
            try:
                logger.info(f"Cleaning up session wallet: {session_id}")
                _session_wallets[session_id].closeWallet()
            except Exception as e:
                logger.warning(f"Error closing wallet for session {session_id}: {e}")

            try:
                del _session_wallets[session_id]
            except Exception as e:
                logger.warning(f"Error deleting session wallet {session_id}: {e}")


# The key to the wallet password a session holds: the server's own, new each
# start, never in the cookie (which is signed, not encrypted: anyone who sees
# it reads it).
_password_key = Fernet(Fernet.generate_key())


def encrypt_wallet_password(password):
    """The wallet password encrypted under the server's key, for the session."""
    return _password_key.encrypt(password.encode()).decode()


def decrypt_wallet_password_from_session():
    """The wallet password this session unlocked with, or None."""
    try:
        encrypted_pw = session.get('encrypted_wallet_password')
        if not encrypted_pw:
            return None
        return _password_key.decrypt(encrypted_pw.encode()).decode()
    except Exception as e:
        logger.error(f"Failed to decrypt wallet password: {e}")
        return None


def given_wallet_password() -> bool:
    """Whether the request's {"password"} is the wallet's: the one this session
    unlocked it with."""
    given = (request.get_json(silent=True) or {}).get('password')
    held = decrypt_wallet_password_from_session()
    return isinstance(given, str) and bool(held) and hmac.compare_digest(
        given.encode(), held.encode())


def _register_headers(nostr_pubkey):
    """What every register of this neuron's says beside its alias, its link and
    its proof."""
    from satorilib.wallet.link import ALIAS_REPORT
    headers = dict(ALIAS_REPORT)
    if nostr_pubkey:
        headers['nostr-pubkey'] = nostr_pubkey
    try:
        from satorineuron import VERSION
        headers['neuron-version'] = VERSION
    except Exception:
        pass
    return headers


def retry_mends(answer):
    """Whether asking again mends what a register came back with, by satorilib's
    registerRetry: `answer` is its 200 answer, or {'status': the refusal's code,
    None for no answer}. Never with a satorilib from before the rule."""
    try:
        from satorilib.server.server import registerRetry
    except ImportError:
        return False
    return registerRetry(answer.get('status', 200), answer.get('wallet_link_error'))


def _register_again_if_due(startup, *answers):
    """Have the neuron ask central again (StartupDag.registerAgain) when a retry
    mends any of these answers (retry_mends)."""
    if startup is not None and any(retry_mends(a) for a in answers if a):
        startup.registerAgain()


def ensure_peer_registered(app, wallet_manager, max_retries=3):
    """Register the alias with the Satori Network (register is idempotent).

    Called after the wallet is unlocked. Sends the current form:
    alias-pubkey, what it is for (alias-scoring, alias-reported-by:
    satorilib.wallet.link.ALIAS_REPORT), nostr-pubkey, neuron-version, the
    wallet's link (wallet-link, wallet-signature) when there is one, and the
    proofs (_post_register). Without a link the alias registers alone.
    Retries with a delay on a server error; what a retry still mends then, the
    neuron goes on asking in the background (_register_again_if_due).

    Args:
        app: Flask app instance for config access
        wallet_manager: the WalletManager (its alias is required; its wallet,
            when unlocked, makes the link if none is stored)
        max_retries: Maximum number of retry attempts

    Returns:
        dict with the register answer if successful, None if failed
    """
    from satorilib.wallet.link import linkHeaders
    api_url = app.config.get('SATORI_API_URL', get_api_url())

    alias = getattr(wallet_manager, 'alias', None)
    alias_pubkey = getattr(alias, 'pubkey', None) if alias else None
    if not alias_pubkey:
        logger.error("Alias not available - cannot register peer")
        return None

    link = None
    try:
        link = wallet_manager.ensureWalletLink() or wallet_manager.walletLink
    except Exception as e:
        logger.warning(f"Could not read the wallet's link: {e}")
    if not isinstance(link, dict):
        link = None

    # another alias for the Satori contract (init/onchain_alias.py): each registers for its own job
    onchain = _separate_onchain_alias(wallet_manager, alias_pubkey)
    startup = get_startup()
    headers = {'alias-pubkey': alias_pubkey,
               **_register_headers(getattr(startup, 'nostrPubkey', None) if startup else None)}
    if onchain is not None:
        headers['alias-scoring'] = 'offchain'
    nostr_secret = getattr(startup, 'nostrSecret', None)
    headers.update(linkHeaders(link))

    for attempt in range(max_retries):
        try:
            resp = _post_register(api_url, alias, headers, nostr_secret)

            if resp.status_code == 200:
                data = resp.json()
                if data.get('success'):
                    logger.info(f"Peer registered: peer_id={data.get('peer_id')}")
                    if data.get('wallet_link_error'):
                        logger.warning(
                            "The Satori Network did not accept the wallet's link: "
                            f"{data.get('wallet_link_error')}")
                    wallet_address = data.get('wallet_address')
                    try:
                        session['wallet_address'] = wallet_address
                    except RuntimeError:
                        pass  # outside a request
                    if startup is not None:
                        startup.linkedWalletAddress = wallet_address
                    if onchain is not None:
                        data['onchain'] = _register_onchain_alias(
                            api_url, wallet_manager, onchain, headers, nostr_secret)
                    _register_again_if_due(startup, data, data.get('onchain'))
                    return data

            # 4xx responses are caused by the request itself — retrying with
            # the same alias and link won't change the outcome, so stop
            # immediately and surface a clear message.
            if 400 <= resp.status_code < 500:
                detail = _extract_error_detail(resp)
                if resp.status_code == 409:
                    logger.error(
                        f"Peer registration rejected by server (409 Conflict): {detail}. "
                        "This alias pubkey is already registered to a different peer."
                    )
                else:
                    logger.error(
                        f"Peer registration rejected by server "
                        f"({resp.status_code}): {detail}"
                    )
                _register_again_if_due(startup, {'status': resp.status_code})
                return None

            logger.warning(
                f"Peer registration attempt {attempt + 1} failed "
                f"({resp.status_code}): {resp.text}"
            )

        except requests.RequestException as e:
            logger.warning(f"Peer registration attempt {attempt + 1} error: {e}")

        # Wait before retry (except on last attempt)
        if attempt < max_retries - 1:
            time.sleep(5)

    logger.error("Failed to register peer after all retries")
    _register_again_if_due(startup, {'status': None})
    return None


def _post_register(api_url, alias, headers, nostr_secret):
    """One register of `alias`, posted with its proofs: the alias's
    (_alias_proof) and, over the same challenge, that of the Nostr key named in
    nostr-pubkey (_nostr_proof), whose secret is nostr_secret: handed in, since
    the start registers before the web app has its neuron (get_startup)."""
    url = f"{api_url}/api/v1/peer/register"
    proof = _alias_proof(api_url, alias)
    added, body = _nostr_proof(
        url, headers.get('nostr-pubkey'), nostr_secret, headers['alias-pubkey'], proof.get('message'))
    return requests.post(url, headers={**headers, **proof, **added}, timeout=15, **body)


def _nostr_proof(url, nostr_pubkey, nostr_secret, alias_pubkey, challenge):
    """(headers, post arguments) that add the Nostr key's proof to a register,
    by the rule satorilib's own register follows (registerProof). Both empty
    when the register names no key or satorilib is from before the proof."""
    if not nostr_pubkey:
        return {}, {}
    try:
        from satorilib.server.server import registerProof
    except ImportError:
        return {}, {}
    return registerProof(
        nostr_pubkey, nostr_secret, url, alias_pubkey, challenge)


def _alias_proof(api_url, alias):
    """The alias's proof on a register: headers message (a fresh challenge)
    and signature (the alias's EIP-191 signature of it). Central needs it to
    move the alias to another wallet or replace its Nostr key. A challenge is
    used up when sent, so each register takes a new one. {} when none is had."""
    try:
        resp = requests.get(f"{api_url}/api/v1/auth/challenge", timeout=10)
        challenge = resp.json().get('challenge') if resp.status_code == 200 else None
        if challenge:
            return {'message': challenge, 'signature': alias.ethSign(challenge)}
        logger.warning(f"No challenge for the register's proof ({resp.status_code})")
    except Exception as e:
        logger.warning(f"No challenge for the register's proof: {e}")
    return {}


def _separate_onchain_alias(wallet_manager, alias_pubkey):
    """The alias for the Satori contract when it is not the alias, else None."""
    try:
        onchain = getattr(wallet_manager, 'onchainAlias', None)
        pubkey = getattr(onchain, 'pubkey', None)
        if isinstance(pubkey, str) and pubkey and pubkey != alias_pubkey:
            return onchain
    except Exception as e:
        logger.warning(f"Could not read the on-chain alias: {e}")
    return None


def register_separate_onchain_alias(api_url, wallet_manager, nostr_pubkey, nostr_secret):
    """A separate on-chain alias's register as the neuron makes it of its own
    accord (StartupDag._registerBoth); None when there is no separate one."""
    onchain = _separate_onchain_alias(wallet_manager, wallet_manager.alias.pubkey)
    if onchain is None:
        return None
    return _register_onchain_alias(
        api_url, wallet_manager, onchain, _register_headers(nostr_pubkey), nostr_secret)


def _register_onchain_alias(api_url, wallet_manager, onchain, offchain_headers, nostr_secret):
    """Register the Satori contract's alias for on-chain scoring, with the
    wallet's link to it and its own proof. Returns the answer, or
    {'error': ..., 'status': the refusal's code, None for no answer}; never
    raises."""
    from satorilib.wallet.link import linkHeaders
    link = None
    try:
        link = wallet_manager.ensureOnchainLink() or wallet_manager.onchainLink
    except Exception as e:
        logger.warning(f"Could not read the wallet's link to the on-chain alias: {e}")
    headers = {k: v for k, v in offchain_headers.items() if k not in ('wallet-link', 'wallet-signature')}
    headers.update({'alias-pubkey': onchain.pubkey, 'alias-scoring': 'onchain'})
    headers.update(linkHeaders(link if isinstance(link, dict) else None))
    try:
        resp = _post_register(api_url, onchain, headers, nostr_secret)
        if resp.status_code == 200:
            data = resp.json()
            if data.get('wallet_link_error'):
                logger.warning("The Satori Network did not accept the wallet's link to the on-chain alias: "
                               f"{data.get('wallet_link_error')}")
            return data
        return {'error': f"{resp.status_code}: {_extract_error_detail(resp)}", 'status': resp.status_code}
    except requests.RequestException as e:
        return {'error': str(e), 'status': None}


def _extract_error_detail(resp):
    """Pull a human-readable message out of a FastAPI error response."""
    try:
        body = resp.json()
    except ValueError:
        return resp.text or f"HTTP {resp.status_code}"
    if isinstance(body, dict):
        detail = body.get('detail') or body.get('message')
        if detail:
            return detail if isinstance(detail, str) else str(detail)
    return str(body)


WALLET_LOCK_CHOICES = (5, 30, 60, 0)  # minutes; 0 is never
WALLET_LOCK_DEFAULT = 30


def wallet_lock_minutes():
    """Minutes of an untouched page after which its wallet locks (0: never).
    Missing or not one of the choices reads as the default."""
    try:
        from satorineuron import config
        minutes = config.get().get('wallet lock minutes', WALLET_LOCK_DEFAULT)
    except Exception:
        return WALLET_LOCK_DEFAULT
    if type(minutes) is int and minutes in WALLET_LOCK_CHOICES:
        return minutes
    return WALLET_LOCK_DEFAULT


def login_required(f):
    """Decorator to require login for a route."""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        # Ensure session ID exists for tracking
        if not session.get('session_id'):
            session['session_id'] = str(uuid.uuid4())
            session.permanent = False  # Don't persist sessions indefinitely

        # Check if user is logged in via session flag
        if not session.get('wallet_open'):
            # Not logged in - check if the wallet file exists
            if not check_wallet_file_exists():
                # No wallet yet - redirect to wallet setup
                return redirect(url_for('wallet_setup'))
            # Wallet exists but not logged in - redirect to login
            return redirect(url_for('login'))

        # Validate that the session's keys exist and the wallet is open (handles container restart)
        # Check _session_wallets directly - don't call get_or_create (which creates a new one)
        session_id = session.get('session_id')
        if session_id and session_id not in _session_wallets:
            # Session keys missing (container restarted) - require re-login
            logger.info(f"Session wallet missing for {session_id} - forcing re-login")
            session.pop('wallet_open', None)
            return redirect(url_for('login'))

        # Also validate the wallet is actually decrypted
        if session_id and session_id in _session_wallets:
            wallet_manager = _session_wallets[session_id]
            if not wallet_manager or not wallet_manager.wallet or not wallet_manager.wallet.isDecrypted:
                logger.info(f"Session wallet not decrypted for {session_id} - forcing re-login")
                session.pop('wallet_open', None)
                return redirect(url_for('login'))

        return f(*args, **kwargs)
    return decorated_function


def register_routes(app):
    def build_local_relay_status_payload():
        startup = get_startup()
        if startup is None or not hasattr(startup, 'localRelay'):
            return {
                'last_error': 'Relay manager is not available in this runtime.',
                'desired_mode': 'off',
                'running_mode': 'off',
                'running': False,
                'direct_links': False,
            }
        status = startup.localRelay.status()
        request_host = request.host.split(':', 1)[0]
        public_host = status.get('public_host') or request_host
        private_host = status.get('private_host') or request_host
        status['public_url_hint'] = f'ws://{public_host}:{status["public_port"]}'
        status['private_url_hint'] = f'ws://{private_host}:{status["private_port"]}'
        status['nostr_pubkey'] = startup.nostrPubkey
        # The pipe is in play: direct links are on and the relay runs (the Direct asks for its address at each REQ).
        status['direct_links'] = bool(status.get('running')) and startup.directOn
        return status

    """Register all routes with the Flask app."""

    @app.route('/')
    def index():
        """Redirect to dashboard if logged in, wallet setup if needed, otherwise to login."""
        # Check if the wallet file exists first
        if not check_wallet_file_exists():
            return redirect(url_for('wallet_setup'))

        if session.get('wallet_open'):
            return redirect(url_for('dashboard'))
        return redirect(url_for('login'))

    def _wallet_unlocked(wallet_manager, password):
        """Keep the unlocked wallet's password in the session and register
        the alias (with the wallet's link) with the Satori Network."""
        session['wallet_open'] = True
        session.pop('logged_out', None)

        # The password, encrypted under the server's key, to check it again
        # before showing a key
        session['encrypted_wallet_password'] = encrypt_wallet_password(password)

        # Register peer with API server (non-blocking)
        try:
            peer_info = ensure_peer_registered(
                current_app, wallet_manager, max_retries=2)
            if peer_info:
                session['peer_id'] = peer_info.get('peer_id')
                logger.info(f"Peer registered: {peer_info}")
        except Exception as e:
            # Don't block login if registration fails
            logger.warning(f"Peer registration warning: {e}")

    @app.route('/login', methods=['GET', 'POST'])
    def login():
        """Handle wallet unlock/login."""
        from satorineuron import VERSION

        def render_login():
            return render_template('login.html', version=VERSION)

        # Check if the wallet file exists, redirect to setup if not
        if not check_wallet_file_exists():
            return redirect(url_for('wallet_setup'))

        # The page is reachable from the local network, so nobody is let in
        # without the passphrase, unless the person chose otherwise: with
        # `auto login: true` in config.yaml, beside the passphrase, a visit
        # unlocks the wallet. Off by default, and not straight after a Logout
        # (the page would log back in at once).
        if request.method == 'GET':
            from satorineuron import config
            if config.autoLogin() and not session.get('logged_out'):
                wallet_manager = get_or_create_session_wallet()
                try:
                    password = config.walletPassword()
                    wallet = wallet_manager.openWallet(password=password, create=True)
                    if wallet and wallet.isDecrypted:
                        _wallet_unlocked(wallet_manager, password)
                        logger.info("Logged in with the passphrase kept in config.yaml (auto login is on)")
                        return redirect(url_for('dashboard'))
                except Exception as e:
                    logger.warning(f"Auto login failed: {e}")
                # The passphrase in config.yaml did not open the wallet:
                # nothing is kept of the try, and the form is shown.
                cleanup_session_wallet(session.get('session_id'))
            return render_login()

        if request.method == 'POST':
            password = request.form.get('password', '')

            if _too_many_wrong_passphrases():
                flash('Too many wrong passphrases. Wait a minute, then try again.', 'error')
                return render_login(), 429

            # Get session-specific wallet manager
            wallet_manager = get_or_create_session_wallet()
            if wallet_manager:
                try:
                    # WalletManager.openWallet(password) unlocks the wallet
                    wallet = wallet_manager.openWallet(password=password, create=True)

                    # Verify the wallet was actually decrypted
                    # If wrong password, decryption fails silently and the wallet remains encrypted
                    if wallet is None:
                        flash('Error: Could not open wallet', 'error')
                        _wrong_passphrase()
                    elif not wallet.isDecrypted:
                        # Wrong password - the wallet is still encrypted
                        flash('Error: Invalid passphrase', 'error')
                        _wrong_passphrase()
                    else:
                        # Successfully decrypted - the wallet stays unlocked for this session
                        _wallet_unlocked(wallet_manager, password)
                        return redirect(url_for('dashboard'))
                except Exception as e:
                    flash(f'Error: Invalid passphrase or wallet error', 'error')
                    _wrong_passphrase()
            else:
                # For testing without a wallet
                if app.config.get('TESTING'):
                    session['wallet_open'] = True
                    return redirect(url_for('dashboard'))
                flash('Error: Wallet not initialized', 'error')

        return render_login()

    @app.route('/wallet-setup', methods=['GET', 'POST'])
    def wallet_setup():
        """Handle initial wallet password creation."""
        from satorineuron import VERSION

        def render_wallet_setup():
            return render_template('wallet_setup.html', version=VERSION)

        # If the wallet file already exists, redirect to login with message
        if check_wallet_file_exists():
            flash('Wallet already exists. Please unlock it with your existing passphrase.', 'info')
            logger.info("Attempted to access wallet setup but the wallet already exists")
            return redirect(url_for('login'))

        if request.method == 'POST':
            password = request.form.get('password', '')
            password_confirm = request.form.get('password_confirm', '')

            # Validate password length
            if len(password) < 4:
                flash('Passphrase must be at least 4 characters long', 'error')
                return render_wallet_setup()

            # Validate passwords match
            if password != password_confirm:
                flash('Passphrases do not match. Please try again.', 'error')
                return render_wallet_setup()

            # Create the wallet with the password (DO NOT save password to config for security)
            try:
                # Get session-specific wallet manager to create the wallet
                wallet_manager = get_or_create_session_wallet()

                if wallet_manager:
                    # Create the wallet with the password (it links the alias as it opens)
                    wallet = wallet_manager.openWallet(password=password, create=True)

                    if wallet and wallet.isDecrypted:
                        flash('Wallet created successfully! Please unlock it with your passphrase.', 'success')
                        logger.info("Wallet created via web UI (password NOT saved to config)")
                        return redirect(url_for('login'))
                    else:
                        flash('Error creating wallet. Please try again.', 'error')
                        return render_wallet_setup()
                else:
                    flash('Error initializing wallet manager', 'error')
                    return render_wallet_setup()
            except Exception as e:
                logger.error(f"Failed to create wallet: {e}")
                flash(f'Error creating wallet: {str(e)}', 'error')
                return render_wallet_setup()

        return render_wallet_setup()

    @app.route('/logout')
    def logout():
        """Handle logout/wallet lock."""
        # Cleanup session-specific keys
        session_id = session.get('session_id')
        if session_id:
            cleanup_session_wallet(session_id)

        session.clear()
        session['logged_out'] = True      # auto login, when on, waits for the passphrase
        return redirect(url_for('login'))

    @app.route('/dashboard')
    @login_required
    def dashboard():
        """Main dashboard page."""
        from satorineuron import VERSION

        # Get nostr pubkey from startup instance
        nostr_pubkey = None
        try:
            startup = get_startup()
            if startup and hasattr(startup, 'nostrPubkey'):
                nostr_pubkey = startup.nostrPubkey
        except Exception as e:
            logger.warning(f"Could not get nostr info: {e}")

        return render_template(
            'dashboard.html',
            version=VERSION,
            nostr_pubkey=nostr_pubkey,
            page_mode='dashboard')

    @app.route('/p2p')
    @login_required
    def p2p_page():
        """P2P page."""
        from satorineuron import VERSION

        nostr_pubkey = None
        try:
            startup = get_startup()
            if startup and hasattr(startup, 'nostrPubkey'):
                nostr_pubkey = startup.nostrPubkey
        except Exception as e:
            logger.warning(f"Could not get nostr info: {e}")

        return render_template(
            'dashboard.html',
            version=VERSION,
            nostr_pubkey=nostr_pubkey,
            page_mode='p2p')

    @app.route('/marketplace')
    @login_required
    def marketplace_page():
        """Marketplace: browse all streams discovered across relays."""
        from satorineuron import VERSION
        nostr_pubkey = None
        try:
            startup = get_startup()
            if startup and hasattr(startup, 'nostrPubkey'):
                nostr_pubkey = startup.nostrPubkey
        except Exception:
            pass
        return render_template(
            'marketplace.html',
            version=VERSION,
            nostr_pubkey=nostr_pubkey)

    @app.route('/settings')
    @login_required
    def relay_settings():
        """Settings page for local relay management."""
        from satorineuron import VERSION
        nostr_pubkey = None
        relay_url = None
        try:
            startup = get_startup()
            if startup and hasattr(startup, 'nostrPubkey'):
                nostr_pubkey = startup.nostrPubkey
            if startup and hasattr(startup, 'server') and startup.server:
                relay_url = getattr(startup.server, 'relayUrl', None)
        except Exception:
            pass
        return render_template(
            'settings.html',
            version=VERSION,
            nostr_pubkey=nostr_pubkey,
            relay_url=relay_url,
            relay_status=build_local_relay_status_payload())

    @app.route('/stake')
    @login_required
    def stake_management():
        """Stake management page for pool staking and pool management."""
        from satorineuron import VERSION
        return render_template('stake.html', version=VERSION)

    @app.route('/local-predictions')
    @login_required
    def local_predictions():
        """Local predictions page."""
        from satorineuron import VERSION
        from satoriengine.veda.adapters import interface        # the engine's counts, read when the page is asked for
        return render_template('local_predictions.html', version=VERSION,
                               shortMinValues=interface.SHORT_MIN_VALUES, timesfmMinValues=interface.TIMESFM_MIN_POINTS,
                               chronosMinValues=interface.CHRONOS_MIN_POINTS,
                               checkMinValues=interface.CHECK_MIN_ROWS)

    @app.route('/remote-access')
    def remote_access():
        """How to open this page from another computer: check the neuron's
        certificate, or come through an SSH tunnel."""
        from urllib.parse import urlsplit
        from satorineuron import VERSION
        port = int(request.environ.get('SERVER_PORT') or 24601)
        host = urlsplit('//' + request.host).hostname or ''
        if host in ('', 'localhost', '127.0.0.1', '::1'):
            host = 'your-machine'
        return render_template(
            'remote_access.html',
            version=VERSION,
            port=port,
            host=host,
            instance=port - 24600 if 24601 <= port <= 24699 else 1)

    @app.route('/health')
    def health():
        """Health check endpoint - checks API server connectivity."""
        api_url = current_app.config.get('SATORI_API_URL', get_api_url())
        try:
            resp = requests.get(f"{api_url}/health", timeout=5)
            if resp.status_code == 200:
                return jsonify({'status': 'ok', 'api': 'connected'})
        except requests.RequestException:
            pass
        return jsonify({'status': 'ok', 'api': 'disconnected'})

    @app.route('/api/engine/status')
    def get_engine_status():
        """Check AI engine initialization status (no auth required for testing)."""
        startup = get_startup()
        if startup is None:
            return jsonify({
                'initialized': False,
                'error': 'Startup instance not set'
            })

        has_aiengine = hasattr(startup, 'aiengine')
        aiengine_not_none = startup.aiengine is not None if has_aiengine else False
        has_streams = False
        stream_count = 0

        if aiengine_not_none and hasattr(startup.aiengine, 'streamModels'):
            has_streams = bool(startup.aiengine.streamModels)
            stream_count = len(startup.aiengine.streamModels)

        return jsonify({
            'initialized': aiengine_not_none,
            'has_aiengine_attr': has_aiengine,
            'aiengine_not_none': aiengine_not_none,
            'has_streams': has_streams,
            'stream_count': stream_count,
        })

    @app.route('/api/system/stats', methods=['GET'])
    @login_required
    def get_system_stats():
        """Return host and process metrics available on current neuron server."""
        try:
            now_utc = datetime.datetime.now(datetime.timezone.utc)
            payload = {
                'timestamp_utc': now_utc.isoformat(),
                'host': {
                    'hostname': socket.gethostname(),
                    'platform': platform.platform(),
                    'system': platform.system(),
                    'release': platform.release(),
                    'machine': platform.machine(),
                    'python_version': platform.python_version(),
                },
                'uptime': {
                    'system_seconds': None,
                    'system_started_at_utc': None,
                    'process_seconds': None,
                },
                'cpu': {
                    'logical_cores': os.cpu_count(),
                    'usage_percent': None,
                    'load_average_1_5_15': None,
                },
                'memory': {
                    'virtual': None,
                    'swap': None,
                },
                'disk': {
                    'root': None,
                },
                'network': {
                    'io': None,
                },
                'process': {
                    'pid': os.getpid(),
                    'thread_count': None,
                    'cpu_percent': None,
                    'memory_rss_bytes': None,
                    'memory_vms_bytes': None,
                    'open_file_count': None,
                    'create_time_utc': None,
                },
            }

            try:
                import psutil
            except Exception:
                psutil = None

            if psutil is not None:
                boot_ts = psutil.boot_time()
                payload['uptime']['system_seconds'] = max(0.0, time.time() - boot_ts)
                payload['uptime']['system_started_at_utc'] = datetime.datetime.fromtimestamp(
                    boot_ts, tz=datetime.timezone.utc
                ).isoformat()

                payload['cpu']['usage_percent'] = psutil.cpu_percent(interval=0.1)
                try:
                    payload['cpu']['load_average_1_5_15'] = list(os.getloadavg())
                except Exception:
                    payload['cpu']['load_average_1_5_15'] = None

                vm = psutil.virtual_memory()
                payload['memory']['virtual'] = {
                    'total_bytes': vm.total,
                    'available_bytes': vm.available,
                    'used_bytes': vm.used,
                    'usage_percent': vm.percent,
                }
                sw = psutil.swap_memory()
                payload['memory']['swap'] = {
                    'total_bytes': sw.total,
                    'used_bytes': sw.used,
                    'free_bytes': sw.free,
                    'usage_percent': sw.percent,
                }

                root_path = os.path.abspath(os.sep)
                du = psutil.disk_usage(root_path)
                payload['disk']['root'] = {
                    'path': root_path,
                    'total_bytes': du.total,
                    'used_bytes': du.used,
                    'free_bytes': du.free,
                    'usage_percent': du.percent,
                }

                nio = psutil.net_io_counters()
                payload['network']['io'] = {
                    'bytes_sent': nio.bytes_sent,
                    'bytes_recv': nio.bytes_recv,
                    'packets_sent': nio.packets_sent,
                    'packets_recv': nio.packets_recv,
                    'errin': nio.errin,
                    'errout': nio.errout,
                    'dropin': nio.dropin,
                    'dropout': nio.dropout,
                }

                proc = psutil.Process(os.getpid())
                with proc.oneshot():
                    proc_create_ts = proc.create_time()
                    payload['uptime']['process_seconds'] = max(0.0, time.time() - proc_create_ts)
                    payload['process']['thread_count'] = proc.num_threads()
                    payload['process']['cpu_percent'] = proc.cpu_percent(interval=0.05)
                    mem_info = proc.memory_info()
                    payload['process']['memory_rss_bytes'] = mem_info.rss
                    payload['process']['memory_vms_bytes'] = mem_info.vms
                    payload['process']['create_time_utc'] = datetime.datetime.fromtimestamp(
                        proc_create_ts, tz=datetime.timezone.utc
                    ).isoformat()
                    try:
                        payload['process']['open_file_count'] = len(proc.open_files())
                    except Exception:
                        payload['process']['open_file_count'] = None
            else:
                payload['warning'] = 'psutil not available; returning limited stats'
                payload['uptime']['process_seconds'] = max(0.0, time.time() - _process_started_at)
                try:
                    payload['cpu']['load_average_1_5_15'] = list(os.getloadavg())
                except Exception:
                    payload['cpu']['load_average_1_5_15'] = None

            return jsonify(payload)
        except Exception as e:
            logger.error(f"Failed to collect system stats: {e}")
            return jsonify({'error': str(e)}), 500

    # API Proxy Routes
    def get_auth_headers(refused=None):
        """Get authentication headers for API requests using JWT.

        This implements JWT authentication:
        1. Check if the alias has a valid access token (_central_logins)
        2. If not or expired, login with an EIP-191 signature by the alias to get JWT tokens
        3. If expiring soon, refresh the access token
        4. Return Authorization header with Bearer token

        refused: headers from here that central answered 401 to; their token
        is not used again.
        """
        from datetime import datetime, timedelta
        import time

        wallet_manager = get_or_create_session_wallet()
        if not wallet_manager or not wallet_manager.alias:
            return None

        alias = wallet_manager.alias
        if not hasattr(alias, 'pubkey') or not hasattr(alias, 'ethSign'):
            logger.warning("Alias missing pubkey or ethSign method")
            return None

        api_url = current_app.config.get('SATORI_API_URL', get_api_url())

        # One request logs in or refreshes, the ones waiting use what it got
        with _auth_lock:
            try:
                login = _central_logins.setdefault((api_url, alias.pubkey), {})
                if refused and refused['Authorization'] == f"Bearer {login.get('access_token')}":
                    login.clear()
                access_token = login.get('access_token')
                refresh_token = login.get('refresh_token')
                token_expiry = login.get('token_expiry')

                now = datetime.now()

                # If no token or expired, perform JWT login with retry
                if not access_token or not token_expiry or now >= token_expiry:
                    logger.info("JWT token missing or expired, performing login")

                    login_success = False
                    max_attempts = 2
                    for attempt in range(max_attempts):
                        try:
                            # Generate challenge (timestamp)
                            challenge = str(time.time())

                            # Call JWT login endpoint, signed EIP-191 (personal_sign)
                            resp = requests.post(
                                f"{api_url}/api/v1/auth/login",
                                headers={
                                    'alias-pubkey': alias.pubkey,
                                    'message': challenge,
                                    'signature': alias.ethSign(challenge)
                                },
                                timeout=15
                            )

                            if resp.status_code == 200:
                                data = resp.json()
                                access_token = data['access_token']
                                refresh_token = data['refresh_token']
                                expires_in = data['expires_in']

                                login.update(
                                    access_token=access_token,
                                    refresh_token=refresh_token,
                                    token_expiry=now + timedelta(seconds=expires_in))

                                logger.info("JWT login successful")
                                login_success = True
                                break
                            else:
                                logger.warning(f"JWT login failed: {resp.text}")
                        except requests.RequestException as e:
                            logger.warning(f"JWT login attempt {attempt + 1}/{max_attempts} failed: {e}")
                            if attempt < max_attempts - 1:
                                time.sleep(3)

                    if not login_success:
                        logger.error("JWT login failed after all retries")
                        return None

                # Token expiring soon (within 5 minutes)? Refresh it
                elif now >= (token_expiry - timedelta(minutes=5)) and refresh_token:
                    logger.info("JWT token expiring soon, refreshing")

                    refresh_success = False
                    max_attempts = 2
                    for attempt in range(max_attempts):
                        try:
                            resp = requests.post(
                                f"{api_url}/api/v1/auth/refresh",
                                headers={'Authorization': f'Bearer {refresh_token}'},
                                timeout=15
                            )

                            if resp.status_code == 200:
                                data = resp.json()
                                access_token = data['access_token']
                                expires_in = data['expires_in']

                                login.update(
                                    access_token=access_token,
                                    token_expiry=now + timedelta(seconds=expires_in))

                                logger.info("JWT token refreshed successfully")
                                refresh_success = True
                                break
                            else:
                                logger.warning(f"JWT refresh failed: {resp.text}")
                        except requests.RequestException as e:
                            logger.warning(f"JWT refresh attempt {attempt + 1}/{max_attempts} failed: {e}")
                            if attempt < max_attempts - 1:
                                time.sleep(3)

                    if not refresh_success:
                        logger.warning("JWT refresh failed after retries, using existing token")

                # Return JWT Bearer token header
                return {
                    'Authorization': f'Bearer {access_token}'
                }

            except Exception as e:
                logger.warning(f"JWT auth header generation failed: {e}")
                return None

    def proxy_api(endpoint, method='GET', data=None, authenticated=True):
        """Proxy requests to the Satori API server."""
        api_url = current_app.config.get('SATORI_API_URL', get_api_url())
        url = f"{api_url}/api/v1{endpoint}"

        def send(headers):
            if method == 'GET':
                # Forward query parameters from the incoming request
                return requests.get(url, params=request.args, headers=headers, timeout=10)
            if method == 'POST':
                return requests.post(url, json=data, headers=headers, timeout=10)
            return requests.delete(url, json=data, headers=headers, timeout=10)

        if method not in ('GET', 'POST', 'DELETE'):
            return jsonify({'error': 'Invalid method'}), 400

        # Get auth headers for authenticated requests
        headers = get_auth_headers() if authenticated else None
        if authenticated and not headers:
            logger.warning(f"No auth headers available for {endpoint}")

        try:
            resp = send(headers or {})
            if resp.status_code == 401 and headers:
                # Central no longer takes the token (it did nothing with the
                # call): log in anew and send it once more
                headers = get_auth_headers(refused=headers)
                if headers:
                    resp = send(headers)

            return jsonify(resp.json()), resp.status_code
        except requests.RequestException as e:
            return jsonify({'error': str(e)}), 500

    @app.route('/api/peer/reward-address', methods=['GET', 'POST'])
    @login_required
    def api_reward_address():
        """
        Get or set the reward address, a Base 0x address. Central is the source.

        GET: What central answers (the Base address rewards are paid at, or
             none), mirrored into local config by setRewardAddress.
        POST: Checksum-validated, posted to central, kept locally once central
              accepts it; a refusal is a plain 400 with the reason.
        """
        startup = get_startup()

        if request.method == 'POST':
            # Get the new reward address from request
            data = request.get_json()
            if not data or 'reward_address' not in data:
                return jsonify({'error': 'Missing reward_address'}), 400

            if startup:
                try:
                    ok, error = startup.setRewardAddress(
                        address=data['reward_address'], globally=True)
                except Exception as e:
                    logger.error(f"Error setting reward address: {e}")
                    return jsonify({'error': str(e)}), 500
                if not ok:
                    return jsonify({'error': error}), 400
                return jsonify({'success': True, 'reward_address': startup.configRewardAddress})
            else:
                # Fallback to proxy if startup not available
                return proxy_api('/peer/reward-address', 'POST', request.json)

        if startup and hasattr(startup, 'configRewardAddress'):
            startup.setRewardAddress()  # mirror central; keeps the last value if unreachable
            return jsonify({'reward_address': startup.configRewardAddress or ''})
        else:
            # Fallback to proxy if startup not available
            return proxy_api('/peer/reward-address')

    @app.route('/api/balance/get')
    @login_required
    def api_balance():
        """Central's balance answer: what it counts for this neuron, whether that
        is under the minimum, and when it last paid (the Rewards row)."""
        return proxy_api('/balance/get')

    @app.route('/api/lender/status')
    @login_required
    def api_lender_status():
        """Proxy lender status request (public endpoint, no auth required)."""
        return proxy_api('/lender/status', authenticated=False)

    @app.route('/api/lender/lend', methods=['POST', 'DELETE'])
    @login_required
    def api_lender_lend():
        """Proxy lend request."""
        data = request.get_json(silent=True) if request.method == 'POST' else None
        return proxy_api('/lender/lend', request.method, data)

    @app.route('/api/pool/worker', methods=['POST'])
    @login_required
    def api_pool_worker_add():
        """Proxy pool worker add request."""
        return proxy_api('/pool/worker', 'POST', request.json)

    @app.route('/api/pool/worker/<worker_address>', methods=['DELETE'])
    @login_required
    def api_pool_worker_delete(worker_address):
        """Proxy pool worker delete request."""
        return proxy_api(f'/pool/worker/{worker_address}', 'DELETE')

    @app.route('/api/pool/membership', methods=['GET', 'DELETE'])
    @login_required
    def api_pool_membership():
        """The pool that lists this neuron as its worker; DELETE leaves it, and central
        clears a reward address that pays that pool, so the local copy is read again."""
        answer = proxy_api('/pool/membership', request.method)
        startup = get_startup()
        if request.method == 'DELETE' and answer[1] == 200 and startup:
            startup.setRewardAddress()  # mirror central
        return answer

    @app.route('/api/pool/toggle-open', methods=['POST'])
    @login_required
    def api_pool_toggle():
        """Proxy pool toggle request."""
        return proxy_api('/pool/toggle-open', 'POST', request.json)

    @app.route('/api/pool/name', methods=['POST'])
    @login_required
    def api_pool_name():
        """The name this neuron's pool shows. Central keeps it and holds the rules."""
        response, status = proxy_api('/pool/name', 'POST', request.get_json(silent=True) or {})
        if status in (404, 405) and (response.get_json(silent=True) or {}).get('detail') in ('Not Found', 'Method Not Allowed'):
            return jsonify({'detail': 'This central does not take pool names yet.'}), status
        return response, status

    @app.route('/api/pool/open', methods=['GET'])
    @login_required
    def api_pool_open():
        """Get list of open pools."""
        return proxy_api('/pool/open', 'GET')

    @app.route('/api/pool/commission', methods=['GET'])
    @login_required
    def api_pool_commission():
        """Get pool commission status."""
        return proxy_api('/pool/commission', 'GET')

    @app.route('/api/pool/workers', methods=['GET'])
    @login_required
    def api_pool_workers():
        """Get list of workers for authenticated user's pool."""
        return proxy_api('/pool/workers', 'GET')

    @app.route('/api/pool/lenders', methods=['GET'])
    @login_required
    def api_pool_lenders():
        """Get list of lenders for authenticated user's pool."""
        return proxy_api('/pool/lenders', 'GET')

    @app.route('/api/wallet/address')
    @login_required
    def api_wallet_address():
        """The alias's and the wallet's Base addresses, and the alias pubkey."""
        wallet_manager = get_or_create_session_wallet()
        if wallet_manager:
            result = {}
            if wallet_manager.alias:
                result['alias_address'] = wallet_manager.alias.ethAddress
                result['alias_pubkey'] = getattr(wallet_manager.alias, 'pubkey', None)
            if wallet_manager.wallet:
                result['wallet_address'] = wallet_manager.wallet.ethAddress
            startup = get_startup()
            if startup and hasattr(startup, 'nostrPubkey'):
                result['nostr_pubkey'] = startup.nostrPubkey
            return jsonify(result)
        return jsonify({'error': 'Wallet not initialized'}), 500

    @app.route('/api/wallet/onchain-alias', methods=['GET'])
    @login_required
    def api_get_onchain_alias():
        """Which alias does which job: {alias, onchain_alias} (the same
        address while the neuron's alias does both)."""
        wm = get_or_create_session_wallet()
        if not (wm and wm.alias):
            return jsonify({'error': 'Wallet not initialized'}), 500
        onchain = wm.onchainAlias
        return jsonify({'alias': wm.alias.ethAddress, 'onchain_alias': onchain.ethAddress if onchain else None})

    @app.route('/api/wallet/onchain-alias', methods=['POST'])
    @login_required
    def api_set_onchain_alias():
        """Another alias for the Satori contract (init/onchain_alias.py), for
        {"private_key": its 0x hex, "password": the wallet's}; an empty
        private_key hands the job back to the neuron's alias. The wallet signs
        the link, and both register at once. Stake with it again after."""
        from satorineuron.init.onchain_alias import setOnchainAlias
        body = request.get_json(silent=True) or {}
        if not given_wallet_password():
            return jsonify({'error': 'Wrong passphrase'}), 403
        wm = get_or_create_session_wallet()
        if not (wm and wm.alias and wm.wallet):
            return jsonify({'error': 'Unlock your wallet first.'}), 400
        try:
            onchain = setOnchainAlias(body.get('private_key'), own_alias=wm.alias.ethAddress,
                                      wallet=wm.wallet.ethAddress)
        except ValueError as e:
            return jsonify({'error': str(e)}), 400
        wm.ensureOnchainLink()
        registered = ensure_peer_registered(app, wm, max_retries=1)
        return jsonify({'alias': wm.alias.ethAddress,
                        'onchain_alias': onchain.ethAddress if onchain else wm.alias.ethAddress,
                        'registered': bool(registered),
                        'onchain_registered': (registered or {}).get('onchain')})

    @app.route('/api/wallet/alias-private-key', methods=['POST'])
    @login_required
    def api_wallet_alias_private_key():
        """The alias's private key, for the rare case funds were sent to it: the
        0x-hex form a Base wallet imports, only for {"password": the wallet's
        password}."""
        if not given_wallet_password():
            return jsonify({'error': 'Wrong passphrase'}), 403
        wallet_manager = get_or_create_session_wallet()
        if wallet_manager and wallet_manager.alias:
            try:
                return jsonify({'private_key': wallet_manager.alias.account.key.to_0x_hex()})
            except Exception as e:
                return jsonify({'error': str(e)}), 500
        return jsonify({'error': 'Alias not initialized'}), 500

    @app.route('/api/wallet/base')
    @login_required
    def api_wallet_base():
        """The wallet's Base address (where rewards land: central keys the
        Merkle reward tree by it) and the SATORI token's parameters. Never the
        key: that is /api/wallet/private-key, with the password."""
        wallet_manager = get_or_create_session_wallet()
        if not (wallet_manager and wallet_manager.wallet):
            return jsonify({'error': 'Wallet not initialized'}), 500
        try:
            return jsonify({
                'base_address': wallet_manager.wallet.ethAddress,
                'token': _base_token_info(),
            })
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @app.route('/api/wallet/private-key', methods=['POST'])
    @login_required
    def api_wallet_private_key():
        """The wallet key as its Base key (the 0x hex a wallet imports; the
        Evrmore and EVM keys are the same secp256k1 keypair), only for
        {"password": the wallet's password}."""
        if not given_wallet_password():
            return jsonify({'error': 'Wrong passphrase'}), 403
        wallet_manager = get_or_create_session_wallet()
        if not (wallet_manager and wallet_manager.wallet):
            return jsonify({'error': 'Wallet not initialized'}), 500
        return jsonify({'private_key': wallet_manager.wallet.account.key.to_0x_hex()})

    @app.route('/api/wallet/base/token-info')
    @login_required
    def api_wallet_base_token_info():
        """Base token + network parameters for MetaMask (add-network / watchAsset)."""
        return jsonify(_base_token_info())

    @app.route('/api/wallet/base/balances')
    @login_required
    def api_wallet_base_balances():
        """SATORI and ETH on Base for the wallet (holds and stakes SATORI) and the
        alias (predicts, pays the daily prediction gas). A read
        that fails comes back as that address's `error`, the rest still load."""
        wallet_manager = get_or_create_session_wallet()
        if not (wallet_manager and wallet_manager.wallet):
            return jsonify({'error': 'Wallet not initialized'}), 500
        try:
            claimer = _base_claimer()
        except Exception as e:
            return jsonify({'error': str(e)}), 500
        WEI = 10 ** 18
        result = {}
        # the alias here is the Satori contract's: it pays the daily prediction's gas (init/onchain_alias.py)
        for whose, w in (('wallet', wallet_manager.wallet), ('alias', wallet_manager.onchainAlias)):
            if not w:
                continue
            entry = {'address': w.ethAddress}
            try:
                satori = claimer.token_balance(w.ethAddress)
                eth = claimer.eth_balance(w.ethAddress)
                entry.update({
                    'satori_wei': str(satori),
                    'eth_wei': str(eth),
                    'satori': satori / WEI,
                    'eth': eth / WEI,
                })
            except Exception as e:
                entry['error'] = str(e)
            result[whose] = entry
        return jsonify(result)

    def _fetch_base_proof(address):
        """Fetch this address's Merkle proof from central. Returns the entry
        dict ({amountWei, amount, proof, root}) on 200, None on 404 (not in the
        current drop), or raises on any other/central-unreachable error."""
        api_url = current_app.config.get('SATORI_API_URL', get_api_url())
        resp = requests.get(f"{api_url}/api/v1/merkle/proof/{address}", timeout=15)
        if resp.status_code == 200:
            return resp.json()
        if resp.status_code == 404:
            return None
        raise RuntimeError(f"The Satori Service returned {resp.status_code} for proof")

    def _merkle_status(claimer, address):
        """(proof entry or None, claim numbers) for one Base address: lifetime
        entitlement in central's drop, what's already minted, and the rest."""
        entry = _fetch_base_proof(address)
        total = int(entry['amountWei']) if entry else 0
        claimed = claimer.already_minted(address)
        claimable = max(0, total - claimed)
        WEI = 10 ** 18
        return entry, {
            'address': address,
            'total_wei': str(total),
            'claimed_wei': str(claimed),
            'claimable_wei': str(claimable),
            'total': total / WEI,
            'claimed': claimed / WEI,
            'claimable': claimable / WEI,
        }

    @app.route('/api/wallet/base/claimable')
    @login_required
    def api_wallet_base_claimable():
        """How much this neuron can claim on Base: total lifetime entitlement
        (from central's published drop) minus what's already been minted
        on-chain. Top level is the wallet's Base address; `alias` is the
        alias's, where central pays a neuron with no wallet, or a reward
        address naming this alias."""
        wallet_manager = get_or_create_session_wallet()
        if not (wallet_manager and wallet_manager.wallet):
            return jsonify({'error': 'Wallet not initialized'}), 500
        try:
            claimer = _base_claimer()
            _, result = _merkle_status(claimer, wallet_manager.wallet.ethAddress)
            _, result['alias'] = _merkle_status(claimer, wallet_manager.alias.ethAddress)
            return jsonify(result)
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @app.route('/api/wallet/base/claim', methods=['POST'])
    @login_required
    def api_wallet_base_claim():
        """Claim the neuron's Base rewards: fetch the proof from central and
        submit claimMerkle signed with the wallet key, or with the alias key
        for {"key": "alias"}. The neuron holds both keys, so it claims for
        itself. The claiming address pays the gas, so it needs a little ETH on
        Base; with none, it says so."""
        wallet_manager = get_or_create_session_wallet()
        if not (wallet_manager and wallet_manager.wallet):
            return jsonify({'error': 'Wallet not initialized'}), 500
        try:
            whose = 'alias' if (request.get_json(silent=True) or {}).get('key') == 'alias' else 'wallet'
            signer = wallet_manager.alias if whose == 'alias' else wallet_manager.wallet
            claimer = _base_claimer()
            entry, status = _merkle_status(claimer, signer.ethAddress)
            if not entry:
                return jsonify({'error': 'Nothing to claim yet. Your address is not in the current drop.'}), 400
            if int(status['claimable_wei']) <= 0:
                return jsonify({'error': 'Nothing to claim. You are already up to date.'}), 400
            if claimer.eth_balance(signer.ethAddress) == 0:
                return jsonify({'error': (
                    f"Your {whose}'s Base address {signer.ethAddress} has no ETH to pay "
                    f"the gas. Send it a little ETH on Base, then claim again.")}), 400
            txhash = claimer.claim(signer.account.key.to_0x_hex(), int(entry['amountWei']), entry['proof'])
            return jsonify({
                'success': True,
                'txhash': txhash,
                'claimed_wei': status['claimable_wei'],
                'claimed': status['claimable'],
            })
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @app.route('/api/wallet/base/airdrop')
    @login_required
    def api_wallet_base_airdrop():
        """Airdrop status for the wallet (and the alias under 'alias'): the
        allocation from the SATORIEVR snapshot, what is already claimed, and what
        can be claimed now. Allocations are claimable in full (no vesting)."""
        wallet_manager = get_or_create_session_wallet()
        if not (wallet_manager and wallet_manager.wallet):
            return jsonify({'error': 'Wallet not initialized'}), 500
        WEI = 10 ** 18

        def status_of(claimer, address):
            s = claimer.airdrop_status(address)
            return {
                'address': address,
                'allocation_wei': str(s['allocation']),
                'claimed_wei': str(s['claimed']),
                'claimable_wei': str(s['claimable']),
                'allocation': s['allocation'] / WEI,
                'claimed': s['claimed'] / WEI,
                'claimable': s['claimable'] / WEI,
            }
        try:
            claimer = _base_claimer()
            result = status_of(claimer, wallet_manager.wallet.ethAddress)
        except Exception as e:
            return jsonify({'error': str(e)}), 500
        if wallet_manager.alias:
            try:
                result['alias'] = status_of(claimer, wallet_manager.alias.ethAddress)
            except Exception as e:
                result['alias'] = {'address': wallet_manager.alias.ethAddress, 'error': str(e)}
        return jsonify(result)

    @app.route('/api/wallet/base/airdrop/claim', methods=['POST'])
    @login_required
    def api_wallet_base_airdrop_claim():
        """Claim an airdrop allocation in full: claimAirdrop() signed with the
        wallet key, or with the alias key for {"key": "alias"}. No proof needed.
        The claiming address pays the gas, so it needs a little ETH on Base;
        with none, it says so."""
        wallet_manager = get_or_create_session_wallet()
        if not (wallet_manager and wallet_manager.wallet):
            return jsonify({'error': 'Wallet not initialized'}), 500
        try:
            whose = 'alias' if (request.get_json(silent=True) or {}).get('key') == 'alias' else 'wallet'
            signer = wallet_manager.alias if whose == 'alias' else wallet_manager.wallet
            if signer is None:
                return jsonify({'error': 'This node has no alias.'}), 400
            claimer = _base_claimer()
            status = claimer.airdrop_status(signer.ethAddress)
            if status['claimable'] <= 0:
                return jsonify({'error': 'Nothing to claim from the airdrop.'}), 400
            if claimer.eth_balance(signer.ethAddress) == 0:
                return jsonify({'error': (
                    f"Your {whose}'s Base address {signer.ethAddress} has no ETH to pay "
                    f"the gas. Send it a little ETH on Base, then claim again.")}), 400
            txhash = claimer.claim_airdrop(signer.account.key.to_0x_hex())
            return jsonify({
                'success': True,
                'txhash': txhash,
                'claimed_wei': str(status['claimable']),
                'claimed': status['claimable'] / 10 ** 18,
            })
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @app.route('/api/wallet/base/prediction-rewards')
    @login_required
    def api_wallet_base_prediction_rewards():
        """On-chain prediction rewards the wallet can claim now: rewards credited
        when this neuron's predictions were scored (via the wallet's delegation)."""
        wallet_manager = get_or_create_session_wallet()
        if not (wallet_manager and wallet_manager.wallet):
            return jsonify({'error': 'Wallet not initialized'}), 500
        try:
            address = wallet_manager.wallet.ethAddress
            r = _base_claimer().prediction_rewards(address)
            return jsonify({
                'address': address,
                'claimable_wei': str(r['claimable']),
                'claimable': r['claimable'] / 10 ** 18,
                'complete': r['complete'],
            })
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @app.route('/api/wallet/base/prediction-rewards/claim', methods=['POST'])
    @login_required
    def api_wallet_base_prediction_rewards_claim():
        """Claim on-chain prediction rewards: the wallet calls SatoriHub.claim(),
        which mints them to the wallet. Needs a little ETH on the wallet for gas;
        with none, it says so."""
        wallet_manager = get_or_create_session_wallet()
        if not (wallet_manager and wallet_manager.wallet):
            return jsonify({'error': 'Wallet not initialized'}), 500
        try:
            wallet = wallet_manager.wallet
            claimer = _base_claimer()
            r = claimer.prediction_rewards(wallet.ethAddress)
            if r['claimable'] <= 0:
                return jsonify({'error': 'No prediction rewards to claim yet.'}), 400
            if claimer.eth_balance(wallet.ethAddress) == 0:
                return jsonify({'error': (
                    f"Your wallet's Base address {wallet.ethAddress} has no ETH to pay "
                    f"the gas. Send it a little ETH on Base, then claim again.")}), 400
            txhash = claimer.claim_prediction_rewards(wallet.account.key.to_0x_hex())
            return jsonify({
                'success': True,
                'txhash': txhash,
                'claimed_wei': str(r['claimable']),
                'claimed': r['claimable'] / 10 ** 18,
            })
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    def _base_predictor():
        from satorineuron.base_predict import BasePredictor
        from satorineuron.base_config import base_config
        cfg = base_config()
        return BasePredictor(
            rpc_url=cfg['rpcUrl'], engine_address=cfg['engine'], games_address=cfg['games'],
            hub_address=cfg.get('hub'), rewards_address=cfg['rewards'])

    def _stake_status_after(predictor, wallet_addr, staked):
        """Stake status right after a (mined) stake/unstake tx. The public RPC is
        load balanced and a node can lag a block or two, so re-read briefly until
        it reflects the tx; if it still lags, trust the receipt."""
        for _ in range(5):
            status = predictor.stake_status(wallet_addr)
            if status['staked'] == staked:
                return status
            time.sleep(1)
        status['staked'] = staked
        return status

    # Notifications from central (posted there by hand with SQL): shown as a
    # banner until read and kept in the navbar bell. Read ids live in the neuron
    # config so they hold across browsers and restarts.
    _notifications_cache = {'at': 0.0, 'items': []}

    def _central_notifications():
        if time.time() - _notifications_cache['at'] < 300:
            return _notifications_cache['items']
        from satorineuron import VERSION
        try:
            resp = requests.get(f"{get_api_url()}/api/v1/notifications",
                                params={'version': VERSION}, timeout=5)
            items = resp.json() if resp.status_code == 200 else []
            if not isinstance(items, list):
                items = []
        except Exception as e:
            logger.debug(f"notifications fetch failed: {e}")
            items = _notifications_cache['items']  # keep the last good list
        _notifications_cache.update(at=time.time(), items=items)
        return items

    # A neuron started by an old launcher (no SATORI_UPDATER) has no updater:
    # tell it once, in the bell, how to get one. The id is far above central's.
    UPDATER_NOTE_ID = 2_000_000_000
    UPDATER_NOTE = {
        'id': UPDATER_NOTE_ID,
        'message': 'Run install.sh again to get automatic updates: '
                   'curl -fsSL https://raw.githubusercontent.com/SatoriNetwork/satori-lite/main/install.sh | bash',
        'level': 'info', 'link_url': None, 'link_label': None,
        'starts_at': None, 'expires_at': None,
    }

    def _needs_updater_note() -> bool:
        return (not os.environ.get('SATORI_UPDATER')
                and os.environ.get('SATORI_ENV') == 'prod'
                and os.path.exists('/.dockerenv'))

    def _read_notification_ids() -> set:
        from satorineuron import config
        return set(config.get().get('notifications read', []) or [])

    @app.route('/api/notifications', methods=['GET'])
    @login_required
    def api_get_notifications():
        read = _read_notification_ids()
        notes = list(_central_notifications())
        if _needs_updater_note():
            notes.append(UPDATER_NOTE)
        items = [dict(n, read=n.get('id') in read) for n in notes]
        return jsonify({'notifications': items})

    @app.route('/api/notifications/read', methods=['POST'])
    @login_required
    def api_read_notifications():
        from satorineuron import config
        ids = [i for i in (request.json or {}).get('ids', []) if isinstance(i, int)]
        if ids:
            read = sorted(_read_notification_ids() | set(ids))[-200:]
            config.add(data={'notifications read': read})
        return jsonify({'success': True})

    @app.route('/api/settings/wallet-lock', methods=['GET'])
    @login_required
    def api_get_wallet_lock():
        """Minutes of an untouched page after which its wallet locks."""
        return jsonify({'minutes': wallet_lock_minutes()})

    @app.route('/api/settings/wallet-lock', methods=['POST'])
    @login_required
    def api_set_wallet_lock():
        """Save the minutes: 5, 30, 60 or 0 (never). Pages rendered after
        this use it; one already open keeps its timer."""
        from satorineuron import config
        data = request.get_json(silent=True) or {}
        minutes = data.get('minutes')
        if type(minutes) is not int or minutes not in WALLET_LOCK_CHOICES:
            return jsonify({'error': 'minutes must be 5, 30, 60 or 0 (never)'}), 400
        config.add(data={'wallet lock minutes': minutes})
        return jsonify({'minutes': minutes})

    @app.route('/api/settings/base-predict', methods=['GET'])
    @login_required
    def api_get_base_predict():
        """Toggle state + on-chain staking status (staked?)."""
        from satorineuron import config
        resp = {
            'enabled': bool(config.get().get('predict base on-chain', False)),
            'hour_utc': int(config.get().get('base predict hour utc', 20)),
        }
        try:
            wm = get_or_create_session_wallet()
            if wm and wm.wallet:
                resp['wallet_address'] = wm.wallet.ethAddress
                onchain = wm.onchainAlias  # the Satori contract's alias (init/onchain_alias.py)
                if onchain:
                    resp['alias_address'] = onchain.ethAddress
                predictor = _base_predictor()
                resp['stake'] = predictor.stake_status(wm.wallet.ethAddress)
                if onchain and resp['stake']['staked']:
                    # staked could mean staked to another address, not this neuron
                    delegate = predictor.current_delegate(wm.wallet.ethAddress)
                    resp['stake']['to_this_neuron'] = (
                        delegate.lower() == onchain.ethAddress.lower())
        except Exception as e:
            resp['stake_error'] = str(e)
        return jsonify(resp)

    @app.route('/api/settings/base-predict', methods=['POST'])
    @login_required
    def api_set_base_predict():
        """Turn on/off submitting predictions to Base on-chain. Off by default;
        it spends gas. Enabling also performs the one-time delegation setup so
        the neuron can predict with the alias key (no wallet unlock needed
        afterward): the alias's predictor fee is set to 0 and it accepts only
        this wallet, then the wallet delegates its prediction power to the
        alias. Needs the wallet unlocked (this session) and a little gas on both
        addresses: a stake either cannot pay for, or the contract would refuse
        this round, is said in a line before anything is sent."""
        from satorineuron import config
        data = request.json or {}
        enabled = bool(data.get('enabled', False))

        # Both on (delegate) and off (undelegate) need the wallet to sign, so it
        # must be unlocked either way.
        wallet_manager = get_or_create_session_wallet()
        if not (wallet_manager and wallet_manager.wallet and wallet_manager.alias):
            return jsonify({'error': 'Unlock your wallet to change staking.'}), 400
        try:
            wallet = wallet_manager.wallet
            alias = wallet_manager.onchainAlias  # the Satori contract's alias (init/onchain_alias.py)
            try:
                wallet_addr = wallet.ethAddress
                alias_addr = alias.ethAddress
            except Exception:
                return jsonify({'error': 'Unlock your wallet to change staking.'}), 400
            predictor = _base_predictor()
            if enabled:
                refusal = predictor.stake_refusal(wallet_addr, alias_addr)
                if refusal:
                    return jsonify({'error': refusal}), 400
                # The alias pays the fee step and each day's batch; the wallet, its delegation.
                claimer = _base_claimer()
                if claimer.eth_balance(alias_addr) == 0:
                    return jsonify({'error': (
                        f"This node's alias {alias_addr} has no ETH on Base to pay the gas "
                        f"of staking and of its daily predictions. Send it a little ETH on "
                        f"Base, then stake again.")}), 400
                if (predictor.current_delegate(wallet_addr).lower() != alias_addr.lower()
                        and claimer.eth_balance(wallet_addr) == 0):
                    return jsonify({'error': (
                        f"Your wallet's Base address {wallet_addr} has no ETH to pay the gas. "
                        f"Send it a little ETH on Base, then stake again.")}), 400
                # Stake: alias fee -> 0, it accepts only the wallet, then the wallet delegates to it.
                setup = predictor.ensure_delegation(
                    wallet_key=wallet.account.key.to_0x_hex(), wallet_address=wallet_addr,
                    alias_key=alias.account.key.to_0x_hex(), alias_address=alias_addr)
                config.add(data={'predict base on-chain': True})
                startup = get_startup()
                if startup:
                    startup.ensureBaseStreamsSync()
                return jsonify({'success': True, 'enabled': True, 'setup': setup,
                                'stake': _stake_status_after(predictor, wallet_addr, True)})
            # Unstake: undelegate the wallet and stop predicting. Predictions stop as soon as
            # the toggle is off.
            result = predictor.ensure_undelegated(
                wallet_key=wallet.account.key.to_0x_hex(), wallet_address=wallet_addr)
            config.add(data={'predict base on-chain': False})
            return jsonify({'success': True, 'enabled': False, 'unstake': result,
                            'stake': _stake_status_after(predictor, wallet_addr, False)})
        except Exception as e:
            return jsonify({'error': f'Failed (need gas on your wallet?): {e}'}), 500

    @app.route('/api/wallet/qr/<address>')
    @login_required
    def api_wallet_qr(address: str):
        """Generate QR code for an address."""
        try:
            return jsonify({'qr_code': _qr_data_uri(address)})
        except ImportError:
            return jsonify({'error': 'QR code library not available'}), 500
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @app.route('/api/engine/training-delay', methods=['GET'])
    @login_required
    def get_training_delay():
        """Get current AI engine training delay setting.

        Returns:
            JSON with delay_seconds (int)
        """
        try:
            from satorineuron import config

            # No delay unless the user set one
            delay = config.get().get('training_delay', 0)

            return jsonify({
                'delay_seconds': delay
            })
        except Exception as e:
            logger.error(f"Error getting training delay: {e}")
            return jsonify({'error': str(e)}), 500

    @app.route('/api/engine/training-delay', methods=['POST'])
    @login_required
    def set_training_delay():
        """Set AI engine training delay.

        Request Body:
            {
                "delay_seconds": int  // 0 to 86400
            }

        Returns:
            JSON with updated delay_seconds
        """
        try:
            from satorineuron import config
            from start import getStart

            data = request.get_json()
            delay_seconds = data.get('delay_seconds')

            # Validate
            if delay_seconds is None:
                return jsonify({'error': 'delay_seconds required'}), 400

            delay_seconds = int(delay_seconds)

            if delay_seconds < 0 or delay_seconds > 86400:
                return jsonify({'error': 'delay_seconds must be between 0 and 86400'}), 400

            # Save to config
            config.add(data={'training_delay': delay_seconds})

            # Update running engine instances
            try:
                startup = getStart()
                if hasattr(startup, 'aiengine') and startup.aiengine is not None:
                    for streamUuid, streamModel in startup.aiengine.streamModels.items():
                        streamModel.trainingDelay = delay_seconds
                        logger.info(f"Updated training delay for stream {streamUuid}: {delay_seconds}s")
            except Exception as e:
                # Log but don't fail if engine isn't running
                logger.warning(f"Could not update running engine instances: {e}")

            return jsonify({
                'delay_seconds': delay_seconds,
                'message': 'Training delay updated successfully'
            })

        except Exception as e:
            logger.error(f"Error setting training delay: {e}")
            return jsonify({'error': str(e)}), 500

    @app.route('/api/engine/streams', methods=['GET'])
    @login_required
    def get_engine_streams():
        """List streams for local predictions (active + stored prediction tables)."""
        try:
            startup = get_startup()
            if startup is None or not hasattr(startup, 'aiengine') or startup.aiengine is None:
                return jsonify({'error': 'AI engine not initialized'}), 503

            from web import my_life
            stream_models = getattr(startup.aiengine, 'streamModels', {}) or {}
            storage = getattr(startup.aiengine, 'storage', None)
            streams = []
            known_prediction_ids = set()
            pred_to_obs_meta = _prediction_tables(startup, storage)

            # Track which storage instance holds predictions for each stream.
            # Active models write to their own model.storage; stored prediction
            # tables live on the global engine storage. Using the wrong one
            # yields empty results and undercounts 24h predictions.
            storage_by_pred_uuid = {}

            for obs_uuid, model in stream_models.items():
                pred_uuid = getattr(model, 'predictionStreamUuid', None)
                if pred_uuid:
                    known_prediction_ids.add(pred_uuid)
                    model_storage = getattr(model, 'storage', None)
                    if model_storage is not None:
                        storage_by_pred_uuid[pred_uuid] = model_storage

                sub_stream = getattr(model, 'subscriptionStream', None)
                stream_id = getattr(sub_stream, 'streamId', None) if sub_stream else None
                stream_name = getattr(stream_id, 'stream', None) if stream_id else None
                source = getattr(stream_id, 'source', None) if stream_id else None
                author = getattr(stream_id, 'author', None) if stream_id else None
                target = getattr(stream_id, 'target', None) if stream_id else None
                if not stream_name:
                    stream_name = f"stream-{obs_uuid[:8]}"

                streams.append({
                    'stream_uuid': pred_uuid or obs_uuid,
                    'prediction_stream_uuid': pred_uuid or obs_uuid,
                    'observation_stream_uuid': obs_uuid,
                    'stream_name': stream_name,
                    'source': source,
                    'author': author,
                    'target': target,
                    'stream_type': 'active_model',
                    # The adapter class actually selected for this stream right
                    # now (the Starter while the stream is too short to train on).
                    'active_adapter': getattr(getattr(model, 'adapter', None), '__name__', None),
                    # The adapter whose model gives the stream's forecasts
                    # (the default one where the chosen one has not beaten the
                    # last value on this stream), '' when it is the last value.
                    'forecasts_with': (model.forecastsWith() or '') if hasattr(model, 'forecastsWith') else None,
                    # What forecasts the stream, in the words My life has for
                    # it (made once, my_life.made_with_words); None where the
                    # model cannot say.
                    'made_with': my_life.made_with_model(model),
                })

            predictions_24h_total = 0
            if storage is not None:
                import pandas as pd
                now_utc = pd.Timestamp.utcnow()
                # Add stored prediction tables from local DB.
                for table_name in storage.listAllStreams():
                    if table_name in known_prediction_ids:
                        continue
                    table_df = storage.getPredictions(table_name)
                    if table_df.empty or 'provider' not in table_df.columns:
                        continue
                    providers = {str(p).lower() for p in table_df['provider'].dropna().tolist()}
                    if 'engine' not in providers:
                        continue

                    meta = pred_to_obs_meta.get(table_name, {})
                    name = meta.get('stream_name') or f"prediction-{table_name[:8]}"

                    streams.append({
                        'stream_uuid': table_name,
                        'prediction_stream_uuid': table_name,
                        'observation_stream_uuid': meta.get('observation_stream_uuid'),
                        'stream_name': name,
                        'source': (meta.get('source') or 'local-db'),
                        'author': meta.get('author'),
                        'target': meta.get('target'),
                        'stream_type': 'stored_prediction',
                    })

                # Compute 24h prediction count. Active-model predictions live
                # on the per-model storage; stored-prediction tables live on
                # the global engine storage. Timestamps may be stored as
                # epoch seconds; auto-detect unit to avoid ns-misparsing.
                def _parse_ts_series_24h(ts_series):
                    parsed = pd.to_datetime(ts_series, errors='coerce', utc=True)
                    numeric = pd.to_numeric(ts_series, errors='coerce')
                    numeric_mask = numeric.notna()
                    if numeric_mask.any():
                        median_abs = float(numeric[numeric_mask].abs().median())
                        if median_abs < 1e11:
                            unit = 's'
                        elif median_abs < 1e14:
                            unit = 'ms'
                        else:
                            unit = 'ns'
                        parsed.loc[numeric_mask] = pd.to_datetime(
                            numeric[numeric_mask], errors='coerce', utc=True, unit=unit
                        )
                    return parsed

                cutoff_24h = now_utc - pd.Timedelta(hours=24)
                for item in streams:
                    pred_uuid = item.get('prediction_stream_uuid') or item.get('stream_uuid')
                    if not pred_uuid:
                        continue
                    pred_storage = storage_by_pred_uuid.get(pred_uuid, storage)
                    try:
                        pdf = pred_storage.getPredictions(pred_uuid)
                    except Exception:
                        pdf = None
                    if pdf is None or pdf.empty:
                        continue
                    try:
                        ts_series = pdf['ts'] if 'ts' in pdf.columns else pdf.index.to_series()
                        parsed = _parse_ts_series_24h(ts_series)
                        predictions_24h_total += int((parsed >= cutoff_24h).sum())
                    except Exception:
                        continue

            # The newest observation across the active models, so the UI can tell
            # "engine idle waiting for data" from "engine receiving observations".
            latest = [e for e in (
                model.storage.getLatestStreamTimestamp(obs_uuid)
                for obs_uuid, model in stream_models.items()
                if getattr(model, 'storage', None) is not None) if e is not None]

            return jsonify({
                'streams': sorted(streams, key=lambda x: (x.get('stream_name') or '').lower()),
                'count': len(streams),
                'active_model_count': len(stream_models),
                'predictions_24h_total': predictions_24h_total,
                'last_observation_ts': datetime.datetime.fromtimestamp(
                    max(latest), datetime.timezone.utc).isoformat() if latest else None,
            })
        except Exception as e:
            logger.error(f"Error getting engine streams: {e}")
            return jsonify({'error': str(e)}), 500

    @app.route('/api/engine/performance', methods=['GET'])
    @login_required
    def get_engine_performance():
        """Get engine performance metrics (predictions vs observations).

        Returns recent observations and predictions with accuracy calculations.

        Returns:
            JSON with:
            - observations: [{ts, value}, ...]
            - predictions: [{ts, value}, ...]
            - accuracy: [{ts, error, abs_error}, ...]
            - stats: {avg_error, avg_abs_error, scored, skill}: skill is web/own.py's, against
              repeating the last value (None on too few scored pairs)
        """
        try:
            # Use the stored startup instance instead of importing
            startup = get_startup()
            if startup is None or not hasattr(startup, 'aiengine') or startup.aiengine is None:
                logger.warning("AI engine not initialized")
                return jsonify({'error': 'AI engine not initialized'}), 503

            stream_models = getattr(startup.aiengine, 'streamModels', {}) or {}
            storage = getattr(startup.aiengine, 'storage', None)
            if not stream_models and storage is None:
                return jsonify({'error': 'No streams configured'}), 404

            try:
                limit = int(request.args.get('limit', 0))
            except (TypeError, ValueError):
                limit = 0
            limit = max(0, min(limit, 50000))

            raw_days = (request.args.get('days', '10') or '10').strip().lower()
            if raw_days == 'all':
                window_days = None
            else:
                try:
                    parsed_days = int(raw_days)
                except (TypeError, ValueError):
                    parsed_days = 10
                window_days = parsed_days if parsed_days > 0 else 10

            requested_stream = request.args.get('stream_uuid')
            selected_model = None
            obs_uuid = None
            pred_uuid = None

            pred_to_obs = {pred: table['observation_stream_uuid']
                           for pred, table in _prediction_tables(startup, storage).items()}

            if requested_stream:
                for model_obs_uuid, model in stream_models.items():
                    model_pred_uuid = getattr(model, 'predictionStreamUuid', None)
                    if requested_stream == model_obs_uuid or requested_stream == model_pred_uuid:
                        selected_model = model
                        obs_uuid = model_obs_uuid
                        pred_uuid = model_pred_uuid
                        break
                if selected_model is None:
                    pred_uuid = requested_stream
                    if storage is None or pred_uuid not in storage.listAllStreams():
                        return jsonify({'error': f'Stream not found: {requested_stream}'}), 404
            else:
                if not stream_models:
                    return jsonify({'error': 'No active streams configured'}), 404
                obs_uuid = list(stream_models.keys())[0]
                selected_model = stream_models[obs_uuid]
                pred_uuid = getattr(selected_model, 'predictionStreamUuid', None)

            if selected_model is not None:
                if not hasattr(selected_model, 'storage') or selected_model.storage is None:
                    return jsonify({'error': 'Storage not initialized'}), 503
                storage = selected_model.storage

            if storage is None:
                return jsonify({'error': 'Storage not initialized'}), 503

            # If we only have a prediction stream from local DB, try to map to active model observation.
            if obs_uuid is None and pred_uuid is not None:
                for model_obs_uuid, model in stream_models.items():
                    if getattr(model, 'predictionStreamUuid', None) == pred_uuid:
                        obs_uuid = model_obs_uuid
                        break
            if obs_uuid is None and pred_uuid in pred_to_obs:
                obs_uuid = pred_to_obs.get(pred_uuid)

            import pandas as pd

            def normalize_ts_column(frame: pd.DataFrame) -> pd.Series:
                ts_values = frame['ts']
                parsed = pd.to_datetime(ts_values, errors='coerce', utc=True)
                numeric = pd.to_numeric(ts_values, errors='coerce')
                numeric_mask = numeric.notna()
                if numeric_mask.any():
                    median_abs = float(numeric[numeric_mask].abs().median())
                    if median_abs < 1e11:
                        unit = 's'
                    elif median_abs < 1e14:
                        unit = 'ms'
                    else:
                        unit = 'ns'
                    parsed.loc[numeric_mask] = pd.to_datetime(
                        numeric[numeric_mask], errors='coerce', utc=True, unit=unit
                    )
                return parsed

            def apply_window(frame: pd.DataFrame) -> pd.DataFrame:
                frame = frame.reset_index()
                if window_days is not None:
                    ts_parsed = normalize_ts_column(frame)
                    cutoff = pd.Timestamp.utcnow() - pd.Timedelta(days=window_days)
                    frame = frame[ts_parsed >= cutoff].copy()
                if limit > 0:
                    frame = frame.tail(limit)
                return frame.reset_index(drop=True)

            obs_df_raw = storage.getStreamData(obs_uuid) if obs_uuid else None
            obs_df = apply_window(obs_df_raw) if obs_df_raw is not None and not obs_df_raw.empty else None
            observations = [
                {'ts': str(row['ts']), 'value': float(row['value'])}
                for _, row in obs_df.iterrows()
            ] if obs_df is not None else []

            pred_df = storage.getPredictions(pred_uuid) if pred_uuid else None
            if pred_df is None or pred_df.empty:
                return jsonify({
                    'stream_uuid': pred_uuid or obs_uuid,
                    'observations': observations,
                    'predictions': [],
                    'accuracy': [],
                    'stats': {}
                })

            pred_df = apply_window(pred_df)
            predictions = [
                {'ts': str(row['ts']), 'value': float(row['value'])}
                for _, row in pred_df.iterrows()
            ]

            # Calculate accuracy: match each prediction to its answer, by the
            # model's horizon (own.answer_index): the next observation without one
            accuracy_data = []
            skill_pairs = []
            if obs_df is None or obs_df.empty:
                return jsonify({
                    'stream_uuid': pred_uuid or obs_uuid,
                    'observations': observations,
                    'predictions': predictions,
                    'accuracy': [],
                    'stats': {}
                })

            from web.own import answer_index, _track_record     # own.py imports this module

            def epochs(frame: pd.DataFrame) -> list:
                since = normalize_ts_column(frame) - pd.Timestamp(0, tz='UTC')
                return (since / pd.Timedelta(seconds=1)).tolist()

            horizon = getattr(selected_model, 'horizonSeconds', None)
            # A horizon's answer and the value followed are looked for in all
            # that is stored, not only in the window shown.
            series = obs_df_raw.reset_index() if horizon else obs_df
            points = sorted(
                (at, float(value)) for at, value in zip(epochs(series), series['value'])
                if at == at)                                    # a time that cannot be read is left out
            times = [at for at, _ in points]

            for made, pred_row in zip(epochs(pred_df), pred_df.to_dict('records')):
                if made != made:
                    continue
                pred_value = float(pred_row['value'])
                after = bisect_right(times, made)
                followed = points[after - 1] if after else None
                if horizon:
                    if followed is None:
                        continue
                    answer = answer_index(times, followed[0], horizon)
                else:
                    answer = after
                if answer < len(points):
                    obs_value = points[answer][1]
                    error = pred_value - obs_value

                    accuracy_data.append({
                        'ts': str(pred_row['ts']),
                        'error': error,
                        'abs_error': abs(error),
                        'predicted': pred_value,
                        'actual': obs_value
                    })
                    if followed:      # what repeating the last value would have said
                        skill_pairs.append((pred_value, obs_value, followed[1]))

            # Calculate statistics
            stats = {}
            if accuracy_data:
                errors = [d['error'] for d in accuracy_data]
                abs_errors = [d['abs_error'] for d in accuracy_data]

                avg_error = sum(errors) / len(errors)
                avg_abs_error = sum(abs_errors) / len(abs_errors)

                record = _track_record(skill_pairs)     # the neuron's one measure
                stats = {
                    'avg_error': round(avg_error, 4),
                    'avg_abs_error': round(avg_abs_error, 4),
                    'scored': record['scored'],
                    'skill': record['skill']
                }

            return jsonify({
                'stream_uuid': pred_uuid or obs_uuid,
                'observations': observations,
                'predictions': predictions,
                'accuracy': accuracy_data,
                'stats': stats,
                'window_days': window_days
            })

        except Exception as e:
            logger.error(f"Error getting engine performance: {e}")
            import traceback
            logger.error(traceback.format_exc())
            return jsonify({'error': str(e)}), 500

    @app.route('/api/wallet/import', methods=['POST'])
    @login_required
    def api_wallet_import():
        """Import the alias's and the wallet's files, with automatic rollback on failure.

        Security: Requires the wallet to be unlocked (login_required decorator)
        Process:
        1. Validate uploaded file names
        2. Create timestamped backup of the existing keys folder
        3. Save uploaded files to a temporary folder and read their layout
           (config.keyFiles of that folder: which file is the alias, which the wallet)
        4. Validate YAML structure
        5. Write them by role under this install's names (config.keyFiles)
        6. Trigger container restart (critical for safety)

        Rollback: If ANY step fails, automatically restores from backup

        Expected upload ('files'): the .zip a download gives, or its files: the
        alias's and the wallet's files as a download names them (either layout),
        and optionally their .bak, their payment channel scripts (.scripts.json),
        nostr.yaml and wallet-link.yaml, each restored when present. The coin
        caches are removed so the new keys don't start with the old ones' coins;
        channel scripts are never removed.
        """
        import contextlib
        import tempfile
        import shutil
        import datetime
        from pathlib import Path
        import yaml
        from satorineuron import config

        MAX_FILE = 1024 * 1024  # key files are about 1 KB; channel scripts grow with channels

        def allowed(name):
            return (name == os.path.basename(name) and not name.startswith('.') and
                    name.endswith(('.yaml', '.yaml.bak', '.scripts.json')))

        def uploaded_files():
            """{name: bytes} from the upload: the .zip a download gives, or the loose
            files. Only plain file names are read from a zip (folders dropped)."""
            import io
            import zipfile
            files = [f for f in request.files.getlist('files') if f.filename]
            if len(files) == 1 and files[0].filename.lower().endswith('.zip'):
                out = {}
                try:
                    with zipfile.ZipFile(io.BytesIO(files[0].read(MAX_FILE * 10))) as z:
                        for info in z.infolist():
                            name = os.path.basename(info.filename)
                            if info.is_dir() or not name:
                                continue
                            if not allowed(name):
                                raise ValueError(f'{info.filename} is not a wallet file')
                            if info.file_size > MAX_FILE or name in out:
                                raise ValueError(f'{info.filename} is not a wallet file')
                            out[name] = z.read(info)
                except zipfile.BadZipFile:
                    raise ValueError('That .zip could not be read')
                return out
            out = {}
            for f in files:
                if not allowed(f.filename):
                    raise ValueError(f'{f.filename} is not a wallet file or a backup (.zip)')
                if f.filename in out:
                    raise ValueError(f'{f.filename} was chosen twice')
                body = f.read(MAX_FILE + 1)
                if len(body) > MAX_FILE:
                    raise ValueError(f'{f.filename} is too big to be a key file')
                out[f.filename] = body
            return out

        def key_fields(body, name):
            """The parsed key file, or a ValueError saying it isn't one."""
            try:
                data = yaml.safe_load(body)
            except Exception as e:
                raise ValueError(f'{name} could not be read: {e}')
            if not (isinstance(data, dict) and data.get('publicKey') and
                    (data.get('entropy') or data.get('privateKey'))):
                raise ValueError(f'{name} is not an alias or wallet key file')
            return data

        try:
            # 1. Read the upload
            if 'files' not in request.files:
                return jsonify({'error': 'No files uploaded'}), 400
            try:
                incoming = uploaded_files()
            except ValueError as e:
                return jsonify({'error': str(e)}), 400
            if not incoming:
                return jsonify({'error': 'No key files in the upload'}), 400
            file_names = list(incoming)

            # 2. Get the keys folder path
            keys_dir = Path(config.keysPath())

            # 3. Save the upload to a temporary folder first, and read its layout
            temp_dir = Path(tempfile.mkdtemp())
            try:
                for name, body in incoming.items():
                    (temp_dir / name).write_bytes(body)
                uploaded = config.keyFiles(str(temp_dir))
                names = config.keyFiles(str(keys_dir))
                # uploaded name -> this install's name
                moves = {'nostr.yaml': 'nostr.yaml', 'wallet-link.yaml': 'wallet-link.yaml'}
                for role in ('alias', 'wallet'):
                    moves[uploaded[role]] = names[role]
                    moves[uploaded[role] + '.bak'] = names[role] + '.bak'
                    # payment channel scripts follow their key
                    moves[uploaded[role][:-len('.yaml')] + '.scripts.json'] = names[role][:-len('.yaml')] + '.scripts.json'
                missing = [uploaded[role] for role in ('alias', 'wallet')
                           if uploaded[role] not in file_names]
                if missing:
                    shutil.rmtree(temp_dir)
                    return jsonify({
                        'error': f'Missing required files: {", ".join(missing)}'
                    }), 400
                unexpected = [name for name in file_names if name not in moves]
                if unexpected:
                    shutil.rmtree(temp_dir)
                    return jsonify({
                        'error': f'Invalid file: {", ".join(unexpected)}. Only the files Backup makes are allowed.'
                    }), 400

                # 4. Validate contents: real key files, two different keys
                try:
                    alias_keys = key_fields(incoming[uploaded['alias']], uploaded['alias'])
                    wallet_keys = key_fields(incoming[uploaded['wallet']], uploaded['wallet'])
                    if alias_keys['publicKey'] == wallet_keys['publicKey']:
                        raise ValueError('The alias and the wallet are the same key; choose both files from the backup')
                    if 'nostr.yaml' in incoming:
                        nostr = yaml.safe_load(incoming['nostr.yaml'])
                        if not (isinstance(nostr, dict) and nostr.get('secret_hex') and nostr.get('pubkey_hex')):
                            raise ValueError('nostr.yaml is not a Nostr key file')
                    for name in file_names:
                        if name.endswith('.scripts.json'):
                            import json
                            try:
                                if not isinstance(json.loads(incoming[name]), dict):
                                    raise ValueError
                            except ValueError:
                                raise ValueError(f'{name} is not a payment channel scripts file')
                except ValueError as e:
                    shutil.rmtree(temp_dir)
                    return jsonify({'error': str(e), 'rolled_back': False}), 400
            except Exception as e:
                if temp_dir.exists():
                    shutil.rmtree(temp_dir)
                return jsonify({'error': str(e)}), 500

            # ?check=1: say what each file is, change nothing (the modal shows it first)
            if request.args.get('check'):
                shutil.rmtree(temp_dir)
                what = {'nostr.yaml': 'Nostr key', 'wallet-link.yaml': 'Wallet link'}
                for role, label in (('alias', 'Alias'), ('wallet', 'Wallet')):
                    what[uploaded[role]] = label
                    what[uploaded[role] + '.bak'] = label + ' (spare copy)'
                    what[uploaded[role][:-len('.yaml')] + '.scripts.json'] = label + ' payment channels'
                order = ['Alias', 'Wallet', 'Alias (spare copy)', 'Wallet (spare copy)',
                         'Alias payment channels', 'Wallet payment channels', 'Nostr key', 'Wallet link']
                return jsonify({'ok': True, 'files': [
                    {'name': name, 'role': what[name]}
                    for name in sorted(file_names, key=lambda n: order.index(what[n]))]})

            # 5. Create timestamped backup of the key files inside the keys folder
            timestamp = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
            backup_dir = keys_dir / f'backup_{timestamp}'
            try:
                if keys_dir.exists():
                    backup_dir.mkdir(parents=True, exist_ok=True)
                    # Copy all key files to backup (excluding other backup folders)
                    for item in keys_dir.iterdir():
                        if item.is_file():
                            shutil.copy2(item, backup_dir / item.name)
                    logger.info(f"Created backup at {backup_dir}")
                else:
                    logger.warning(f"Keys folder doesn't exist yet: {keys_dir}")
                    keys_dir.mkdir(parents=True, exist_ok=True)
            except Exception as e:
                shutil.rmtree(temp_dir)
                logger.error(f"Backup failed: {e}")
                return jsonify({
                    'error': f'Failed to create backup: {str(e)}'
                }), 500

            def write_whole(dst, body):
                with config.replacing(str(dst), 'wb') as f:
                    f.write(body)

            written = []
            try:
                # 6. Files validated - write them by role under this install's names.
                # All are on the disk, beside their places, before the first takes
                # its own: a disk that fills meanwhile changes no key file
                with contextlib.ExitStack() as staged:
                    for file_name in file_names:
                        f = staged.enter_context(config.replacing(str(keys_dir / moves[file_name]), 'wb'))
                        f.write(incoming[file_name])
                        f.flush()
                        os.fsync(f.fileno())
                        logger.info(f"Importing {file_name} as {moves[file_name]}")
                    written = [keys_dir / moves[file_name] for file_name in file_names]

                logger.info(f"Wallet import: saved {len(written)} files")

                # The coin caches belong to the old keys and rebuild from the chain;
                # the backup folder keeps them. Payment channel scripts are never
                # deleted here: they can't be rebuilt (a backup's own replace them).
                for role in ('alias', 'wallet'):
                    (keys_dir / (names[role][:-len('.yaml')] + '.cache.joblib')).unlink(missing_ok=True)

                # 6.5. Clear reward address from config since the wallet changed
                try:
                    # The last on-chain prediction time is the old alias's; the
                    # contract still refuses a second prediction in one round.
                    removed = config.remove('reward address', 'base predict last submit ts')
                    if 'reward address' in removed:
                        logger.info(f"Cleared old reward address '{removed['reward address']}' from config")
                    else:
                        logger.info("No reward address found in config to clear")
                except Exception as config_error:
                    logger.error(f"Error clearing reward address from config: {config_error}")
                    import traceback
                    logger.error(traceback.format_exc())
                    # Don't fail the import for this - it's not critical

            except Exception as e:
                # Error during file operations - ROLLBACK
                logger.error(f"Import failed during file operations: {e}. Rolling back...")

                # Put back what was changed, and no more: what still holds its old
                # bytes is not written, which a full disk would not allow
                failed = None
                for dst in written:
                    try:
                        spare = backup_dir / dst.name
                        if not spare.exists():
                            dst.unlink(missing_ok=True)  # the import added it
                        elif not dst.exists() or dst.read_bytes() != spare.read_bytes():
                            write_whole(dst, spare.read_bytes())
                    except Exception as rollback_error:
                        failed = rollback_error
                        logger.error(f"Rollback of {dst.name} failed: {rollback_error}")
                if failed:
                    return jsonify({
                        'error': f'Restore failed AND rollback failed: {str(e)}. Backup at: {backup_dir}',
                        'rolled_back': False
                    }), 500
                logger.info("Rollback completed. Old keys restored.")

                return jsonify({
                    'error': str(e),
                    'rolled_back': True
                }), 500

            finally:
                # Cleanup temp directory
                if temp_dir.exists():
                    shutil.rmtree(temp_dir)

            # 7. Schedule container restart (happens after response sent)
            def delayed_restart():
                import time
                time.sleep(2)  # Give response time to be sent
                startup = get_startup()
                if startup:
                    logger.info("Triggering restart after wallet import")
                    startup.triggerRestart()
                else:
                    logger.error("Cannot restart - startup instance not available")

            import threading
            threading.Thread(target=delayed_restart, daemon=True).start()

            return jsonify({
                'success': True,
                'message': 'Wallet restored successfully. Container restarting...',
                'backup_location': str(backup_dir)
            })

        except Exception as e:
            logger.error(f"Wallet import error: {e}")
            import traceback
            logger.error(traceback.format_exc())
            return jsonify({'error': str(e)}), 500

    @app.route('/api/settings/relay/status', methods=['GET'])
    @login_required
    def api_settings_relay_status():
        """Return status for the locally managed relay."""
        return jsonify(build_local_relay_status_payload())

    @app.route('/api/settings/relay/mode', methods=['POST'])
    @login_required
    def api_settings_relay_mode():
        """Persist and apply the desired local relay mode."""
        startup = get_startup()
        if startup is None or not hasattr(startup, 'localRelay'):
            return jsonify({'error': 'Relay manager unavailable'}), 500
        data = request.get_json(silent=True) or {}
        mode = str(data.get('mode', 'off')).strip().lower()
        public_port = data.get('public_port')
        private_port = data.get('private_port')
        public_host = data.get('public_host')
        private_host = data.get('private_host')
        if mode not in {'off', 'public', 'private'}:
            return jsonify({'error': 'mode must be one of: off, public, private'}), 400
        try:
            startup.localRelay.persist_mode(
                mode,
                public_port=public_port,
                private_port=private_port,
                public_host=public_host,
                private_host=private_host)
            # waited for: the page draws this answer and asks no more. Every wait in it has a limit.
            startup.localRelay.ensure_state()
            status = build_local_relay_status_payload()
            return jsonify({'success': True, 'status': status})
        except Exception as e:
            logger.error(f'Failed to apply relay mode {mode}: {e}')
            status = build_local_relay_status_payload()
            return jsonify({'error': str(e), 'status': status}), 500

    @app.route('/api/network/discover', methods=['POST'])
    @login_required
    def api_network_discover():
        """Kick off global stream discovery in the background.

        Returns 202 immediately. Clients should poll /api/network/streams
        afterwards to see the cache populate.
        """
        startup = get_startup()
        if not startup:
            return jsonify({'error': 'Startup not initialized'}), 503
        try:
            startup.triggerNetworkDiscover()
        except Exception as e:
            return jsonify({'error': str(e)}), 500
        return jsonify({'success': True, 'pending': True}), 202

    @app.route('/api/network/streams', methods=['GET'])
    @login_required
    def api_network_streams():
        """Return cached discovered streams (no global discovery trigger)."""
        startup = get_startup()
        if not startup:
            return jsonify({'error': 'Startup not initialized'}), 503
        connected = len(startup._networkClients) > 0
        my_pub_names = {
            p['stream_name']
            for p in startup.networkDB.get_active_publications()
        }
        my_pubkey = getattr(startup, 'nostrPubkey', None)

        def row(s):
            s_copy = dict(s)
            s_copy['subscribed'] = startup.networkDB.is_subscribed(
                s['stream_name'], s['nostr_pubkey'])
            s_copy['is_mine'] = (s['nostr_pubkey'] == my_pubkey
                                 and s['stream_name'] in my_pub_names)
            s_copy['central'] = _is_central_stream(startup, s['nostr_pubkey'])
            s_copy['predicting'] = (
                s_copy['central'] and s_copy['subscribed']
                and startup.networkDB.is_predicting(
                    s['stream_name'], s['nostr_pubkey']))
            return s_copy

        # `discovering` is read before the list: once it says a run is over,
        # the list and `cut` are that run's.
        return _streams_reply({
            'connected': connected,
            'discovering': bool(getattr(startup, '_networkDiscovering', False)),
            'cut': list(getattr(startup, 'networkDiscoveryCut', [])),
            'satori_network': _satori_network_summary(startup),
        }, map(row, startup.networkStreams))

    @app.route('/api/network/streams/relay', methods=['GET'])
    @login_required
    def api_network_streams_relay():
        """Discover streams on a single relay."""
        startup = get_startup()
        if not startup:
            return jsonify({'error': 'Startup not initialized'}), 503
        relay_url = request.args.get('url')
        if not relay_url:
            return jsonify({'error': 'Missing url parameter'}), 400
        streams, cut = startup.discoverRelaySync(relay_url)
        my_pub_names = {
            p['stream_name']
            for p in startup.networkDB.get_active_publications()
        }

        def row(s):
            s['subscribed'] = startup.networkDB.is_subscribed(
                s['stream_name'], s['nostr_pubkey'])
            s['is_mine'] = s['stream_name'] in my_pub_names
            return s

        return _streams_reply({'cut': cut}, map(row, streams))

    @app.route('/api/network/subscribe', methods=['POST'])
    @login_required
    def api_network_subscribe():
        """Subscribe to a datastream."""
        from satorineuron.network_db import (
            stream_cap_refusal, is_private, PRIVATE, PUBLIC)
        startup = get_startup()
        if not startup:
            return jsonify({'error': 'Startup not initialized'}), 503
        data = request.get_json()
        if not data or 'stream_name' not in data or 'nostr_pubkey' not in data:
            return jsonify({'error': 'Missing stream_name or nostr_pubkey'}), 400
        stream_name = data['stream_name']
        nostr_pubkey = data['nostr_pubkey']
        privacy = data.get('privacy')
        if privacy is not None and privacy not in (PUBLIC, PRIVATE):
            return jsonify({'error': "privacy must be 'public' or 'private'"}), 400
        # Combined per-neuron cap on active publications + subscriptions.
        # Re-subscribing to an already active subscription is a no-op.
        if not startup.networkDB.is_subscribed(stream_name, nostr_pubkey):
            refusal = stream_cap_refusal(startup.networkDB)
            if refusal:
                return jsonify({'error': refusal}), 400
        # Look up price server-side from discovered streams — don't trust the client value
        server_stream = next(
            (s for s in startup.networkStreams
             if s.get('stream_name') == stream_name and s.get('nostr_pubkey') == nostr_pubkey),
            None)
        price_per_obs = int((server_stream or {}).get('price_per_obs') or 0)
        # What is kept of the stream: what discovery lists for it, else what
        # the page sent, else what an earlier subscription holds. A
        # Resubscribe sends the keys only, and must not blank the rest: with
        # no cadence the stream would never be seen as stale again.
        earlier = next(
            (s for s in startup.networkDB.get_all()
             if s['stream_name'] == stream_name and s['provider_pubkey'] == nostr_pubkey),
            None) or {}
        # A paid channel names the stream, which a private one never does.
        # A resubscribe that names no privacy is as private as it was.
        if price_per_obs > 0 and (privacy or earlier.get('privacy', PUBLIC)) != PUBLIC:
            return jsonify({'error': (
                'A stream with a price cannot be subscribed to privately: a '
                'paid channel names the stream. Subscribe to it as public.')}), 400
        if price_per_obs > 0:
            # Buy: the wallet opens a channel on Base (Unlock, gas), then the
            # subscription names it (satorineuron.market).
            wallet_manager = get_or_create_session_wallet()
            try:
                wallet_key = wallet_manager.wallet.account.key.to_0x_hex()
            except Exception:
                wallet_key = None
            try:
                startup.marketBuySync(server_stream, wallet_key)
            except Exception as e:
                return jsonify({'error': str(e)}), 400
        given = lambda d: {k: v for k, v in (d or {}).items() if v not in (None, '')}
        stream = {
            'name': earlier.get('name') or '',
            'description': earlier.get('description') or '',
            'cadence_seconds': earlier.get('cadence_seconds'),
            'price_per_obs': earlier.get('price_per_obs') or 0,
            'encrypted': earlier.get('encrypted'),
            'tags': [t for t in (earlier.get('tags') or '').split(',') if t],
            **given(data),
            **given(server_stream),
            'stream_name': stream_name,
            'nostr_pubkey': nostr_pubkey,
            # Set after the merges: a listing cannot make a stream public.
            # None keeps what an earlier subscription holds.
            'privacy': privacy,
        }
        if isinstance(stream['tags'], str):
            stream['tags'] = [t for t in stream['tags'].split(',') if t]
        relay_url = data.get('relay_url') or earlier.get('relay_url') or ''
        public_before = {p['stream_name'] for p in startup.networkDB.get_active_publications()
                         if not is_private(p)}
        startup.networkDB.subscribe(stream, relay_url)
        startup.refreshFollowedSync()
        # A stream turning private makes private what predicts it and what is derived from it (and what reads
        # that): what any of them put on the relays comes down, once each.
        _tombstone_turned(startup, [p['stream_name'] for p in startup.networkDB.get_active_publications()
                                    if is_private(p) and p['stream_name'] in public_before])

        return jsonify({'success': True})

    @app.route('/api/network/unsubscribe', methods=['POST'])
    @login_required
    def api_network_unsubscribe():
        """Unsubscribe from a datastream (soft delete)."""
        startup = get_startup()
        if not startup:
            return jsonify({'error': 'Startup not initialized'}), 503
        data = request.get_json()
        if not data or 'stream_name' not in data or 'nostr_pubkey' not in data:
            return jsonify({'error': 'Missing stream_name or nostr_pubkey'}), 400
        # A bought stream: Stop (the alias asks to close the channel, then
        # the unsubscribe); the refund comes after the 7-day grace period.
        try:
            buying = startup.marketBuyingSync(
                data['nostr_pubkey'], data['stream_name'])
        except Exception:
            buying = False
        if buying:
            try:
                startup.marketStopSync(data['nostr_pubkey'], data['stream_name'])
            except Exception as e:
                return jsonify({'error': str(e)}), 400
        startup.networkDB.unsubscribe(data['stream_name'], data['nostr_pubkey'])
        startup.refreshFollowedSync()
        if not buying:
            # Notify the provider so they stop encrypting for us (Fix G)
            startup.publishUnsubscribeSync(
                data['stream_name'], data['nostr_pubkey'])
        # Its prediction stream goes with it, unless that one predicts
        # another provider's stream of the same name.
        pred_name = data['stream_name'] + '_pred'
        if startup.networkDB.prediction_source(pred_name) in (data['nostr_pubkey'], None):
            startup.networkDB.remove_publication(pred_name)
            startup.tombstonePublicationSync(pred_name)
        return jsonify({'success': True})

    @app.route('/api/network/predict', methods=['POST'])
    @login_required
    def api_network_predict():
        """Start predicting a subscribed stream."""
        startup = get_startup()
        if not startup:
            return jsonify({'error': 'Startup not initialized'}), 503
        data = request.get_json()
        if not data or 'stream_name' not in data or 'nostr_pubkey' not in data:
            return jsonify({'error': 'Missing stream_name or nostr_pubkey'}), 400
        stream_name = data['stream_name']
        if stream_name.endswith('_pred'):
            return jsonify({'error': 'Cannot predict on a prediction stream'}), 400
        provider_pubkey = data['nostr_pubkey']
        # Ingest's streams are raw points, a JSON object each (a phone's
        # position, its battery): the engine cannot predict one. The streams
        # made from them are what is predicted.
        if _is_ingest_stream(startup, provider_pubkey):
            return jsonify({'error': (
                "A stream of Ingest's is a raw point, which cannot be "
                'predicted: predict a stream derived from it.')}), 400
        # Look up the subscription for metadata
        subs = startup.networkDB.get_active()
        sub = next((s for s in subs
                     if s['stream_name'] == stream_name
                     and s['provider_pubkey'] == provider_pubkey), None)
        pred_name = stream_name + '_pred'
        # One prediction stream per name: taking it over would silently end
        # the prediction of the other provider's stream (one of the Satori
        # Network's, perhaps).
        from satorineuron.network_db import foreign_prediction_refusal
        refusal = foreign_prediction_refusal(startup.networkDB, stream_name, provider_pubkey)
        if refusal:
            return jsonify({'error': refusal}), 400
        startup.networkDB.set_stopped_predicting(stream_name, False, provider_pubkey)
        startup.networkDB.add_publication(
            stream_name=pred_name,
            name=f"Predictions for {sub.get('name') or stream_name}" if sub else f"Predictions for {stream_name}",
            cadence_seconds=sub.get('cadence_seconds') if sub else None,
            source_stream_name=stream_name,
            source_provider_pubkey=provider_pubkey)
        # Announce it now: the hourly pass announces only on a relay it newly
        # connects to, so on one already connected it waited for a restart.
        startup.announceNowSync()
        return jsonify({'success': True, 'publication': pred_name})

    @app.route('/api/network/stop-predict', methods=['POST'])
    @login_required
    def api_network_stop_predict():
        """Stop predicting a subscribed stream."""
        startup = get_startup()
        if not startup:
            return jsonify({'error': 'Startup not initialized'}), 503
        data = request.get_json()
        if not data or 'stream_name' not in data:
            return jsonify({'error': 'Missing stream_name'}), 400
        pred_name = data['stream_name'] + '_pred'
        # Whose stream of that name: the one named, else the one predicted.
        provider_pubkey = (data.get('nostr_pubkey')
                           or startup.networkDB.prediction_source(pred_name))
        startup.networkDB.set_stopped_predicting(
            data['stream_name'], True, provider_pubkey)
        if startup.networkDB.prediction_source(pred_name) in (provider_pubkey, None):
            startup.networkDB.remove_publication(pred_name)
            startup.tombstonePublicationSync(pred_name)
        return jsonify({'success': True})

    @app.route('/api/network/publication/remove', methods=['POST'])
    @login_required
    def api_network_publication_remove():
        """Remove a publication (data source or prediction) and its _pred counterpart."""
        startup = get_startup()
        if not startup:
            return jsonify({'error': 'Startup not initialized'}), 503
        data = request.get_json()
        if not data or 'stream_name' not in data:
            return jsonify({'error': 'Missing stream_name'}), 400
        stream_name = data['stream_name']
        derived_row = startup.networkDB.get_derived(stream_name)
        startup.networkDB.remove_publication(stream_name)
        startup.networkDB.remove_publication(stream_name + '_pred')
        startup.networkDB.remove_data_source(stream_name)
        startup.networkDB.remove_derived(stream_name)
        if derived_row and derived_row['active']:
            startup.derivedWakeSync()
        # Publish tombstone announcements so other nodes stop discovering these streams
        startup.tombstonePublicationSync(stream_name)
        startup.tombstonePublicationSync(stream_name + '_pred')
        return jsonify({'success': True})

    @app.route('/api/network/subscriptions', methods=['GET'])
    @login_required
    def api_network_subscriptions():
        """Return subscriptions. Pass ?all=1 to include inactive."""
        startup = get_startup()
        if not startup:
            return jsonify({'error': 'Startup not initialized'}), 503
        if request.args.get('all'):
            subs = startup.networkDB.get_all()
        else:
            subs = startup.networkDB.get_active()
        # Annotate each subscription with prediction status, and with its latest value and this neuron's forecast
        for sub in subs:
            sub['predicting'] = startup.networkDB.is_predicting(
                sub['stream_name'], sub['provider_pubkey'])
            latest = startup.networkDB.get_observations(sub['stream_name'], sub['provider_pubkey'], limit=1)
            sub['latest'] = latest[0]['value'] if latest else None
            made = sub['predicting'] and startup.networkDB.get_predictions(
                sub['stream_name'], sub['provider_pubkey'], limit=1)
            sub['forecast'] = made[0]['value'] if made else None
            sub['central'] = _is_central_stream(startup, sub['provider_pubkey'])
            sub['ingest'] = _is_ingest_stream(startup, sub['provider_pubkey'])
        return jsonify({
            'subscriptions': subs,
            'satori_network': _satori_network_summary(startup),
        })

    def _ingest_code_answer(method: str, more: dict = None):
        """What the 'Show my code' screen shows for the code the neuron's `method` gives: the code, the OwnTracks
        configuration made of it, the link that opens it in the app and the QR of that link, and `more`."""
        from satorineuron import ingest
        startup = get_startup()
        if not startup:
            return jsonify({'error': 'Startup not initialized'}), 503
        try:
            username, password = getattr(startup, method)()
        except RuntimeError as e:
            return jsonify({'error': str(e)}), 503
        if method == 'ingestMakeCode':   # Ingest retires the older codes only once it has heard of the new one
            try:
                ingest.ask_directory(startup.networkDB, startup._networkSecretHex, startup.ingestUrl)
                more = {'cut_off': True}
            except Exception as e:
                logger.warning(f'New code: Ingest has not taken it, so older codes still work there: {e}')
                more = {'cut_off': False}
        config = ingest.owntracks_config(startup.ingestUrl, username, password)
        link = ingest.owntracks_link(config)
        return jsonify({'username': username, 'password': password, 'config': config,
                        'link': link, 'qr_code': _qr_data_uri(link, box_size=6), **(more or {})})

    @app.route('/api/ingest/code', methods=['POST'])
    @login_required
    def api_ingest_code():
        """Show my code: the code made already, signed again, so showing it for a second phone does not cut off the
        first. A first code when none was made.

        The page sends the person's time zone (their browser's) as `tz`: the neuron keeps it, and a derived stream
        that never knew a zone follows it from its next window (derived.set_owner_tz). None sent, or a body that is
        no object, changes nothing. A value that is no zone never refuses the code, for a browser on an old system
        can send a name this neuron's tzdata lacks: the code is made as always, the zone is ignored and logged, and
        the answer says `tz_taken: false`."""
        from satorineuron import derived
        startup = get_startup()
        if not startup:
            return jsonify({'error': 'Startup not initialized'}), 503
        body = request.get_json(silent=True)
        tz = body.get('tz') if isinstance(body, dict) else None
        more = {}
        if tz is not None:
            try:
                moved = derived.set_owner_tz(startup.networkDB, tz)
                more['tz_taken'] = True
                if moved:
                    startup.derivedWakeSync()
            except ValueError:
                more['tz_taken'] = False
                logger.warning(f'Show my code: {str(tz)[:60]!r} is no time zone this node knows; it was ignored')
        return _ingest_code_answer('ingestShowCode', more)

    @app.route('/api/ingest/code/new', methods=['POST'])
    @login_required
    def api_ingest_code_new():
        """A new code, for a lost phone: it retires every older one, so every phone set up before is cut off. Ingest is
        told at once; `cut_off` False says it has not taken it yet (the asks after a new code go on telling it)."""
        return _ingest_code_answer('ingestMakeCode')

    @app.route('/api/ingest/phones', methods=['GET'])
    @login_required
    def api_ingest_phones():
        """The neuron's phone streams (subscriptions of Ingest's key): each one's name, a short phone name (the
        <phone> of owntracks-<phone>-<type>, else the whole name), how many points it holds and the time of the
        newest (None with no point). The Show my code panel polls it for a sign that a phone's first point came."""
        from satorineuron import ingest
        startup = get_startup()
        if not startup:
            return jsonify({'error': 'Startup not initialized'}), 503
        phones = []
        for sub in startup.networkDB.get_active():
            if not _is_ingest_stream(startup, sub['provider_pubkey']):
                continue
            name, key = sub['stream_name'], sub['provider_pubkey']
            found = ingest.phone_of(name)
            phones.append({'stream_name': name, 'phone': found[0] if found else name,
                           'points': startup.networkDB.observation_count(name, key),
                           'newest': startup.networkDB.last_observation_time(name, key)})
        return jsonify({'phones': phones})

    @app.route('/api/network/observations', methods=['GET'])
    @login_required
    def api_network_observations():
        """Return recent observations and predictions for a stream."""
        startup = get_startup()
        if not startup:
            return jsonify({'error': 'Startup not initialized'}), 503
        stream_name = request.args.get('stream_name')
        provider_pubkey = request.args.get('provider_pubkey')
        if not stream_name or not provider_pubkey:
            return jsonify({'error': 'Missing stream_name or provider_pubkey'}), 400
        limit = int(request.args.get('limit', 50))
        observations = startup.networkDB.get_observations(
            stream_name, provider_pubkey, limit=limit)
        predictions = startup.networkDB.get_predictions(
            stream_name, provider_pubkey, limit=limit)
        return jsonify({
            'observations': observations,
            'predictions': predictions,
            'observation_count': startup.networkDB.observation_count(stream_name, provider_pubkey),
            'prediction_count': startup.networkDB.prediction_count(stream_name, provider_pubkey),
        })

    @app.route('/api/network/publications', methods=['GET'])
    @login_required
    def api_network_publications():
        """Return publications. Pass ?all=1 to include inactive."""
        startup = get_startup()
        if not startup:
            return jsonify({'error': 'Startup not initialized'}), 503
        if request.args.get('all'):
            pubs = startup.networkDB.get_all_publications()
        else:
            pubs = startup.networkDB.get_active_publications()
        # What a derived stream derives, as the subscriptions route annotates `ingest`, so the page needs no second
        # call. A deleted one is annotated too (the page shows it with ?all=1), but not a name a person has taken
        # by hand since: its publication is active while its derivation is deleted.
        derived_rows = {d['stream_name']: d for d in startup.networkDB.get_all_derived()}
        for pub in pubs:
            row = derived_rows.get(pub['stream_name'])
            if row and (row['active'] or not pub['active']):
                pub['derived'] = _derived_annotation(row)
        return jsonify({'publications': pubs})

    @app.route('/api/network/data-source/test', methods=['POST'])
    @login_required
    def api_network_data_source_test():
        """Test a data source: fetch URL and run parser."""
        import requests as http_requests
        import json as json_mod
        data = request.get_json()
        url = data.get('url', '').strip()
        method = data.get('method', 'GET').upper()
        headers = None
        if data.get('headers'):
            try:
                headers = json_mod.loads(data['headers'])
            except Exception:
                return jsonify({'error': 'Invalid headers JSON', 'raw': ''})
        parser_type = data.get('parser_type', 'json_path')
        parser_config = data.get('parser_config', '')
        # Fetch
        try:
            if method == 'POST':
                resp = http_requests.post(url, headers=headers, timeout=15)
            else:
                resp = http_requests.get(url, headers=headers, timeout=15)
            resp.raise_for_status()
            raw = resp.text
        except Exception as e:
            return jsonify({'error': f'Fetch failed: {e}', 'raw': ''})
        # Parse
        try:
            if parser_type == 'json_path':
                obj = json_mod.loads(raw)
                for key in parser_config.split('.'):
                    if key.isdigit():
                        obj = obj[int(key)]
                    else:
                        obj = obj[key]
                value = str(obj)
            elif parser_type == 'python':
                local_vars = {'text': raw}
                exec_code = parser_config.strip()
                # Wrap in function if not already
                if 'return ' in exec_code and not exec_code.startswith('def '):
                    exec_code = ('def _parse(text):\n' +
                                 '\n'.join('    ' + l for l in exec_code.split('\n')) +
                                 '\n_result = _parse(text)')
                    exec(exec_code, {}, local_vars)
                    value = str(local_vars.get('_result', ''))
                else:
                    exec(exec_code, {}, local_vars)
                    value = str(local_vars.get('result', local_vars.get('_result', '')))
            else:
                value = ''
                return jsonify({'error': f'Unknown parser type: {parser_type}', 'raw': raw})
        except Exception as e:
            return jsonify({'error': f'Parse failed: {e}', 'raw': raw})
        return jsonify({'value': value, 'raw': raw})

    @app.route('/api/network/classifications', methods=['GET'])
    @login_required
    def api_network_classifications():
        """Return the canonical list of publication classifications."""
        from satorineuron.classifications import CLASSIFICATIONS
        return jsonify({
            'classifications': [
                {'value': v, 'label': l} for v, l in CLASSIFICATIONS
            ]
        })

    @app.route('/api/network/data-source', methods=['GET'])
    @login_required
    def api_network_data_source_get():
        """Return a single data source by stream_name."""
        from satorineuron.network_db import PUBLIC
        startup = get_startup()
        if not startup:
            return jsonify({'error': 'Startup not initialized'}), 503
        stream_name = request.args.get('stream_name')
        if not stream_name:
            return jsonify({'error': 'Missing stream_name'}), 400
        ds = startup.networkDB.get_data_source(stream_name)
        if not ds:
            return jsonify({'error': 'Not found'}), 404
        # Merge price_per_obs and tags from corresponding publication
        pubs = startup.networkDB.get_all_publications()
        pub = next((p for p in pubs if p['stream_name'] == stream_name), None)
        ds['price_per_obs'] = pub['price_per_obs'] if pub else 0
        ds['privacy'] = pub['privacy'] if pub else PUBLIC
        tag_str = (pub or {}).get('tags') or ''
        ds['tags'] = [t for t in tag_str.split(',') if t]
        return jsonify({'data_source': ds})

    @app.route('/api/network/data-source', methods=['POST'])
    @login_required
    def api_network_data_source_create():
        """Create a new data source and its corresponding publication."""
        from satorineuron.classifications import (
            CLASSIFICATIONS, CLASSIFICATION_VALUES)
        from satorineuron.network_db import (
            foreign_prediction_refusal, stream_cap_refusal, is_private, PRIVATE, PUBLIC)
        startup = get_startup()
        if not startup:
            return jsonify({'error': 'Startup not initialized'}), 503
        data = request.get_json()
        if not data or not data.get('stream_name'):
            return jsonify({'error': 'Missing stream_name'}), 400
        stream_name = data['stream_name']
        # Privacy: 'public' or 'private', and none given keeps the stream's
        # own. A private stream is predicted here and published nowhere, so it
        # has no price (a buyer is a path out), and it is always predicted.
        privacy = data.get('privacy')
        if privacy is not None and privacy not in (PUBLIC, PRIVATE):
            return jsonify({'error': "privacy must be 'public' or 'private'"}), 400
        pubs = {p['stream_name']: p
                for p in startup.networkDB.get_all_publications()}
        pred_name = stream_name + '_pred'
        existing = pubs.get(stream_name)
        was_private = existing is not None and is_private(existing)
        now_private = was_private if privacy is None else privacy == PRIVATE
        try:
            price_per_obs = int(data.get('price_per_obs', 0) or 0)
        except (ValueError, TypeError):
            price_per_obs = 0
        if now_private and price_per_obs > 0:
            return jsonify({'error': (
                'A private stream has no price: it is kept on this node '
                'and sold to no one.')}), 400
        # A prediction stream of a prediction stream is no stream to make.
        predicted = now_private and not stream_name.endswith('_pred')
        if predicted:
            # One prediction stream per name: taking it over would end the
            # prediction of another provider's stream (api_network_predict).
            if not startup.nostrPubkey:
                return jsonify({'error': 'This node has no network key yet.'}), 400
            refusal = foreign_prediction_refusal(
                startup.networkDB, stream_name, startup.nostrPubkey)
            if refusal:
                return jsonify({'error': refusal}), 400
        # Combined per-neuron cap on active publications + subscriptions.
        # Editing an already-active publication is allowed; net-new or
        # reactivated publications count toward the cap.
        # `_pred` streams are auto-generated by predictions and exempt.
        if not stream_name.endswith('_pred'):
            is_new_or_reactivated = (
                existing is None or not existing.get('active'))
            if is_new_or_reactivated:
                refusal = stream_cap_refusal(startup.networkDB)
                if refusal:
                    return jsonify({'error': refusal}), 400
        url = data.get('url', '').strip()
        cadence = data.get('cadence_seconds') or 0
        parser_type = data.get('parser_type', '') if url else ''
        parser_config = data.get('parser_config', '') if url else ''
        # If URL is provided, parser config is required
        if url and not parser_config:
            return jsonify({'error': 'Parser config required when URL is set'}), 400
        classification = (data.get('classification') or '').strip().lower()
        raw_tags = data.get('tags') or []
        if isinstance(raw_tags, str):
            raw_tags = raw_tags.split(',')
        tag_list = [
            t.strip().lower() for t in raw_tags
            if isinstance(t, str) and t.strip()
        ]
        if classification and classification not in CLASSIFICATION_VALUES:
            # Unknown classification — demote to a tag instead of rejecting
            if classification not in tag_list:
                tag_list.insert(0, classification)
            classification = ''
        extra_tags = [t for t in tag_list if t != classification]
        all_tags = ([classification] if classification else []) + extra_tags
        # Create the data source
        raw_offset = data.get('offset_seconds')
        offset = int(raw_offset) if raw_offset is not None else None
        startup.networkDB.add_data_source(
            stream_name=data['stream_name'],
            url=url,
            cadence_seconds=cadence,
            parser_type=parser_type,
            parser_config=parser_config,
            name=data.get('name', ''),
            description=data.get('description', ''),
            method=data.get('method', 'GET'),
            headers=data.get('headers'),
            offset_seconds=offset)
        # Create corresponding publication
        # Paid streams are always encrypted on the wire (publish path encrypts
        # per-subscriber when price > 0, regardless of this flag), so persist
        # the truth in the announce metadata to keep readers from being misled.
        encrypted = bool(data.get('encrypted', False)) or price_per_obs > 0
        if now_private and not was_private:
            # What a public stream put on the relays comes down once: this one
            # tombstone, forced because the stream is private by the time it
            # runs. A deleted one was tombstoned when it was deleted.
            for turning in (stream_name, pred_name):
                row = pubs.get(turning)
                if row and row['active'] and not is_private(row):
                    startup.tombstonePublicationSync(turning, force=True)
        startup.networkDB.add_publication(
            stream_name=data['stream_name'],
            name=data.get('name', ''),
            description=data.get('description', ''),
            cadence_seconds=cadence or None,
            price_per_obs=price_per_obs,
            encrypted=encrypted,
            tags=all_tags,
            privacy=privacy)
        if privacy is not None:
            # Whatever predicts this stream has its privacy. A public source's
            # prediction stream is never removed: predicting it may be the
            # user's own choice.
            turned = startup.networkDB.cascade_privacy(
                stream_name, startup.nostrPubkey, privacy)
            # Beside the two tombstoned above: what is derived from this stream, and what reads that.
            _tombstone_turned(startup, turned, done={stream_name, pred_name})
        if predicted:
            startup.networkDB.add_publication(
                stream_name=pred_name,
                name=f"Predictions for {data.get('name') or stream_name}",
                cadence_seconds=cadence or None,
                source_stream_name=stream_name,
                source_provider_pubkey=startup.nostrPubkey,
                privacy=PRIVATE)
        # If a URL is configured, immediately fetch and publish so the stream
        # is visible on relays without waiting for the next cadence cycle
        if url and parser_config:
            import requests as http_requests
            import json as json_mod
            try:
                headers = None
                if data.get('headers'):
                    try:
                        headers = json_mod.loads(data['headers'])
                    except Exception:
                        pass
                method = data.get('method', 'GET').upper()
                if method == 'POST':
                    resp = http_requests.post(url, headers=headers, timeout=15)
                else:
                    resp = http_requests.get(url, headers=headers, timeout=15)
                resp.raise_for_status()
                raw = resp.text
                if parser_type == 'python':
                    local_vars = {'text': raw}
                    exec_code = parser_config.strip()
                    if 'return ' in exec_code and not exec_code.startswith('def '):
                        exec_code = ('def _parse(text):\n' +
                                     '\n'.join('    ' + l for l in exec_code.split('\n')) +
                                     '\n_result = _parse(text)')
                        exec(exec_code, {}, local_vars)
                        value = str(local_vars.get('_result', ''))
                    else:
                        exec(exec_code, {}, local_vars)
                        value = str(local_vars.get('result', local_vars.get('_result', '')))
                else:
                    obj = json_mod.loads(raw)
                    for key in parser_config.split('.'):
                        obj = obj[int(key)] if key.isdigit() else obj[key]
                    value = str(obj)
                startup.publishNowSync(data['stream_name'], value)
            except Exception as e:
                logger.warning(f'publish-on-save failed for {data["stream_name"]}: {e}')
        else:
            # Push-only or metadata-only edit: re-announce so relays pick up
            # the latest publication metadata (price, tags, name) without
            # waiting for the next observation.
            try:
                startup.announceNowSync()
            except Exception as e:
                logger.warning(f'announce-on-save failed for {data["stream_name"]}: {e}')
        # Refresh the local discovery cache so the publisher's own marketplace
        # view reflects the edit on next render rather than next sweep.
        try:
            startup.triggerNetworkDiscover()
        except Exception:
            pass
        return jsonify({'success': True})

    @app.route('/api/network/derived', methods=['GET'])
    @login_required
    def api_network_derived_get():
        """The derived streams (docs/derived-streams.md, "Routes"). Pass ?all=1 to include deleted ones. Each row has
        its inputs, params, cursor, `values` (how many observations the stream holds) and `last_window_end` (the end
        of the window of its newest value, which is not the cursor when later windows had none)."""
        startup = get_startup()
        if not startup:
            return jsonify({'error': 'Startup not initialized'}), 503
        rows = (startup.networkDB.get_all_derived() if request.args.get('all')
                else startup.networkDB.get_active_derived())
        for row in rows:
            row['values'], row['last_window_end'] = startup.networkDB.observed_extent(
                row['stream_name'], row['provider_pubkey'])
        return jsonify({'derived': rows})

    @app.route('/api/network/derived', methods=['POST'])
    @login_required
    def api_network_derived_create():
        """Make a derived stream: `{transform, inputs: [{stream_name, nostr_pubkey}], params?, name?, stream_name?}`.
        The output is a publication of this neuron's, with its private `_pred`. A refusal writes nothing and wakes
        nothing; a success wakes the derived loop."""
        from satorineuron import derived
        from satorineuron.network_db import stream_cap_refusal
        startup = get_startup()
        if not startup:
            return jsonify({'error': 'Startup not initialized'}), 503
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({'error': 'Missing transform and inputs'}), 400
        transform = data.get('transform')
        if not isinstance(transform, str):
            return jsonify({'error': 'transform must be the name of a transform'}), 400
        # An input is named as a subscription is (nostr_pubkey), or as the storage names it (provider_pubkey).
        inputs = data.get('inputs')
        if isinstance(inputs, list):
            inputs = [{'stream_name': i.get('stream_name'),
                       'provider_pubkey': i.get('nostr_pubkey') or i.get('provider_pubkey')}
                      if isinstance(i, dict) else i for i in inputs]
        try:
            inputs = derived.check_inputs(inputs)
        except ValueError as e:
            return jsonify({'error': str(e)}), 400
        if not inputs:
            return jsonify({'error': 'A derived stream needs at least one input'}), 400
        stream_name = data.get('stream_name')
        if stream_name is None:
            stream_name = f"{inputs[0]['stream_name']}-{transform.replace('_', '-')}"
        elif not isinstance(stream_name, str) or not stream_name:
            return jsonify({'error': 'stream_name must be a name'}), 400
        name = data.get('name', '')
        if not isinstance(name, str):
            return jsonify({'error': 'name must be text'}), 400
        pubkey = startup.nostrPubkey
        if not pubkey:
            return jsonify({'error': 'This node has no network key yet.'}), 400
        if stream_name.endswith('_pred'):
            return jsonify({'error': 'A prediction stream is no stream to derive: its name ends in _pred.'}), 400
        db = startup.networkDB
        row = db.get_derived(stream_name)
        if row and row['active']:
            return jsonify({'error': (
                f'{stream_name} is a derived stream already: change its params with /api/network/derived/update, '
                'or delete it first.')}), 400
        held = {p['stream_name']: p for p in db.get_all_publications()}
        # A name is not taken over from a publication made by hand, a deleted one included; a deleted derived
        # stream's own publication is there to be made again, unless a person took its name by hand since.
        if stream_name in held and (row is None or held[stream_name]['active']):
            return jsonify({'error': f'A publication named {stream_name} is there already, not a derived stream.'}), 400
        pred_name = stream_name + '_pred'
        pred = held.get(pred_name)
        if pred and pred['active'] and (pred['source_stream_name'], pred['source_provider_pubkey']) != (
                stream_name, pubkey):
            return jsonify({'error': (
                f'{pred_name} is the prediction stream of something else already: one prediction stream per name.'
            )}), 400
        # Net-new or made again, so it counts as a new stream does (api_network_data_source_create).
        refusal = stream_cap_refusal(db)
        if refusal:
            return jsonify({'error': refusal}), 400
        try:
            made = derived.create(db, transform, inputs, pubkey, stream_name, params=data.get('params'), name=name)
        except ValueError as e:
            return jsonify({'error': str(e)}), 400
        startup.derivedWakeSync()
        return jsonify({'success': True, 'derived': made})

    @app.route('/api/network/derived/update', methods=['POST'])
    @login_required
    def api_network_derived_update():
        """Change the params of a derived stream for its windows to come: `{stream_name, params}`, the ones given
        laid over the stored ones. What was published stays as it was."""
        from satorineuron import derived
        startup = get_startup()
        if not startup:
            return jsonify({'error': 'Startup not initialized'}), 503
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({'error': 'Missing stream_name and params'}), 400
        stream_name, params = data.get('stream_name'), data.get('params')
        if not isinstance(stream_name, str) or not stream_name:
            return jsonify({'error': 'Missing stream_name'}), 400
        if not isinstance(params, dict) or not params:
            return jsonify({'error': 'params must be an object with something to change'}), 400
        try:
            row = derived.update(startup.networkDB, stream_name, params)
        except LookupError as e:
            return jsonify({'error': str(e)}), 404
        except ValueError as e:
            return jsonify({'error': str(e)}), 400
        startup.derivedWakeSync()
        return jsonify({'success': True, 'derived': row})

    @app.route('/api/network/publish', methods=['POST'])
    @login_required
    def api_network_publish():
        """Push a value to an existing publication.

        For externally-fed streams where the neuron doesn't fetch data itself.
        The caller provides the stream_name and value, and the neuron publishes
        it to all connected relays.
        """
        startup = get_startup()
        if not startup:
            return jsonify({'error': 'Startup not initialized'}), 503
        data = request.get_json()
        if not data or 'stream_name' not in data or 'value' not in data:
            return jsonify({'error': 'Missing stream_name or value'}), 400
        stream_name = data['stream_name']
        value = data['value']
        # Verify publication exists
        pubs = startup.networkDB.get_active_publications()
        pub = next((p for p in pubs if p['stream_name'] == stream_name), None)
        if not pub:
            return jsonify({'error': f'No active publication: {stream_name}'}), 404
        try:
            if startup.publishObservation(stream_name, value) is False:
                return jsonify({'error': (
                    'The node is not connected to the network yet, '
                    'the value was not published. Try again shortly.')}), 503
            return jsonify({'success': True, 'stream_name': stream_name})
        except Exception as e:
            logger.error(f"Publish error: {e}")
            return jsonify({'error': str(e)}), 500

    @app.route('/api/network/relays', methods=['GET'])
    @login_required
    def api_network_relays():
        """Return all known relays merged from central + local DB."""
        startup = get_startup()
        if not startup:
            return jsonify({'error': 'Startup not initialized'}), 503
        # Get relays from local DB (keyed by URL)
        db_relays = {r['relay_url']: r for r in startup.networkDB.get_relays()}
        # Merge in relays from central
        try:
            server_relays = startup.server.getRelays()
            for r in server_relays:
                url = r['relay_url']
                if url not in db_relays:
                    db_relays[url] = {
                        'relay_url': url,
                        'first_seen': None,
                        'last_active': None,
                        'source': 'server',
                    }
                else:
                    db_relays[url]['source'] = 'both'
        except Exception:
            pass
        # Mark source for DB-only relays
        for url, r in db_relays.items():
            if 'source' not in r:
                r['source'] = 'local'
        relays = sorted(db_relays.values(),
                        key=lambda r: r.get('last_active') or 0, reverse=True)
        # Direct links are not relays: their own list, from what the direct pass holds, never from the relay clients.
        direct = startup.networkDirectSnapshot()
        return jsonify({
            'relays': relays,
            'direct': {'on': direct['on'], 'off': direct['off']},
            'links': direct['links']})

    @app.route('/api/network/relay', methods=['POST'])
    @login_required
    def api_network_relay_add():
        """Add a relay to the local DB."""
        startup = get_startup()
        if not startup:
            return jsonify({'error': 'Startup not initialized'}), 503
        data = request.get_json()
        if not data or 'relay_url' not in data:
            return jsonify({'error': 'Missing relay_url'}), 400
        relay_url = data['relay_url'].strip()
        if not relay_url.startswith(('wss://', 'ws://')):
            return jsonify({'error': 'Relay URL must start with wss:// or ws://'}), 400
        startup.networkDB.upsert_relay(relay_url, user_added=True)
        return jsonify({'success': True})

    @app.route('/api/network/relay', methods=['DELETE'])
    @login_required
    def api_network_relay_delete():
        """Delete a relay from the local DB."""
        startup = get_startup()
        if not startup:
            return jsonify({'error': 'Startup not initialized'}), 503
        data = request.get_json()
        if not data or 'relay_url' not in data:
            return jsonify({'error': 'Missing relay_url'}), 400
        startup.networkDB.delete_relay(data['relay_url'])
        return jsonify({'success': True})

    @app.route('/api/wallet/download', methods=['GET'])
    @login_required
    def api_wallet_download():
        """Download everything needed to restore this neuron as a ZIP the import
        takes as is: the alias's and the wallet's files (named by this install's
        layout) with their .bak, their payment channel scripts, the Nostr key and
        the wallet link. Coin caches are left out (they rebuild from the chain)."""
        import io
        import zipfile
        import datetime
        from pathlib import Path
        from satorineuron import config

        try:
            keys_dir = Path(config.keysPath())
            if not keys_dir.exists():
                return jsonify({'error': 'Keys folder not found'}), 404

            names = config.keyFiles(str(keys_dir))
            required_files = [names['alias'], names['wallet']]
            allowed_files = (required_files + [name + '.bak' for name in required_files] +
                             [name[:-len('.yaml')] + '.scripts.json' for name in required_files] +
                             ['nostr.yaml', 'wallet-link.yaml'])

            missing_required = [name for name in required_files if not (keys_dir / name).exists()]
            if missing_required:
                return jsonify({
                    'error': f'Missing required wallet files: {", ".join(missing_required)}'
                }), 404

            archive = io.BytesIO()
            with zipfile.ZipFile(archive, mode='w', compression=zipfile.ZIP_DEFLATED) as zipf:
                for file_name in allowed_files:
                    src = keys_dir / file_name
                    if src.exists() and src.is_file():
                        # Keep top-level "wallet" folder so extracted content is import-compatible.
                        zipf.write(src, arcname=f'wallet/{file_name}')

            archive.seek(0)
            timestamp = datetime.datetime.utcnow().strftime('%Y%m%d_%H%M%S')
            return send_file(
                archive,
                mimetype='application/zip',
                as_attachment=True,
                download_name=f'wallet_backup_{timestamp}.zip'
            )
        except Exception as e:
            logger.error(f"Wallet download error: {e}")
            return jsonify({'error': str(e)}), 500

    @app.route('/access')
    @login_required
    def access_page():
        """Who may read this neuron's private streams, and asking others."""
        from satorineuron import VERSION
        return render_template('access.html', version=VERSION)

    @app.route('/api/market')
    @login_required
    def api_market():
        """Paid streams on Base: what we sell (each buyer's channel) and what
        we buy (satorineuron.market), amounts in SATORI."""
        startup = get_startup()
        if not startup:
            return jsonify({'error': 'Not ready'}), 503
        try:
            return jsonify(startup.marketStatusSync())
        except Exception as e:
            return jsonify({'selling': [], 'bought': [], 'error': str(e)})

    # ── Access request routes (approval-gated streams) ───────────────────────

    @app.route('/api/access/request', methods=['POST'])
    @login_required
    def api_access_request():
        """Request access to an approval-gated stream (subscriber side)."""
        startup = get_startup()
        if not startup:
            return jsonify({'error': 'Not ready'}), 503
        data = request.get_json() or {}
        stream_name = data.get('stream_name', '').strip()
        producer_pubkey = data.get('producer_pubkey', '').strip()
        message = data.get('message', '')
        if not stream_name or not producer_pubkey:
            return jsonify({'error': 'stream_name and producer_pubkey required'}), 400
        startup.requestAccessSync(
            stream_name=stream_name,
            producer_pubkey=producer_pubkey,
            message=message,
        )
        return jsonify({'success': True})

    @app.route('/api/access/requests', methods=['GET'])
    @login_required
    def api_access_requests():
        """Return access requests for a stream (producer side).

        Query params: stream_name (required), status (optional: pending/approved/rejected/revoked)
        """
        startup = get_startup()
        if not startup or not hasattr(startup, 'networkDB'):
            return jsonify({'error': 'Not ready'}), 503
        stream_name = request.args.get('stream_name', '').strip()
        if not stream_name:
            return jsonify({'error': 'stream_name required'}), 400
        status = request.args.get('status')
        rows = startup.networkDB.get_access_requests(stream_name, status=status)
        return jsonify({'requests': rows})

    @app.route('/api/access/requests/pending', methods=['GET'])
    @login_required
    def api_access_requests_all_pending():
        """Return all pending access requests across all streams (producer side)."""
        startup = get_startup()
        if not startup or not hasattr(startup, 'networkDB'):
            return jsonify({'error': 'Not ready'}), 503
        rows = startup.networkDB.get_all_pending_access_requests()
        return jsonify({'requests': rows})

    @app.route('/api/access/approve', methods=['POST'])
    @login_required
    def api_access_approve():
        """Approve an access request (producer side)."""
        startup = get_startup()
        if not startup:
            return jsonify({'error': 'Not ready'}), 503
        data = request.get_json() or {}
        stream_name = data.get('stream_name', '').strip()
        requester_pubkey = data.get('requester_pubkey', '').strip()
        if not stream_name or not requester_pubkey:
            return jsonify(
                {'error': 'stream_name and requester_pubkey required'}), 400
        startup.approveAccessRequestSync(stream_name, requester_pubkey)
        return jsonify({'success': True})

    @app.route('/api/access/reject', methods=['POST'])
    @login_required
    def api_access_reject():
        """Reject an access request (producer side)."""
        startup = get_startup()
        if not startup:
            return jsonify({'error': 'Not ready'}), 503
        data = request.get_json() or {}
        stream_name = data.get('stream_name', '').strip()
        requester_pubkey = data.get('requester_pubkey', '').strip()
        if not stream_name or not requester_pubkey:
            return jsonify(
                {'error': 'stream_name and requester_pubkey required'}), 400
        startup.rejectAccessRequestSync(stream_name, requester_pubkey)
        return jsonify({'success': True})

    @app.route('/api/access/revoke', methods=['POST'])
    @login_required
    def api_access_revoke():
        """Revoke a previously approved subscriber (producer side)."""
        startup = get_startup()
        if not startup:
            return jsonify({'error': 'Not ready'}), 503
        data = request.get_json() or {}
        stream_name = data.get('stream_name', '').strip()
        subscriber_pubkey = data.get('subscriber_pubkey', '').strip()
        if not stream_name or not subscriber_pubkey:
            return jsonify(
                {'error': 'stream_name and subscriber_pubkey required'}), 400
        startup.revokeSubscriberSync(stream_name, subscriber_pubkey)
        return jsonify({'success': True})

    @app.route('/api/access/approved', methods=['GET'])
    @login_required
    def api_access_approved():
        """Return approved subscribers for a stream (producer side)."""
        startup = get_startup()
        if not startup or not hasattr(startup, 'networkDB'):
            return jsonify({'error': 'Not ready'}), 503
        stream_name = request.args.get('stream_name', '').strip()
        if not stream_name:
            return jsonify({'error': 'stream_name required'}), 400
        rows = startup.networkDB.get_approved_subscribers(stream_name)
        return jsonify({'subscribers': rows})

    # ── Custom Relay Management ──────────────────────────────────

    @app.route('/api/relays/custom', methods=['GET'])
    @login_required
    def api_custom_relays():
        """Return user-added relay URLs."""
        startup = get_startup()
        if not startup or not hasattr(startup, 'networkDB'):
            return jsonify({'error': 'Not ready'}), 503
        relays = startup.networkDB.get_user_added_relays()
        return jsonify({'relays': relays})

    @app.route('/api/relays/custom', methods=['POST'])
    @login_required
    def api_add_custom_relay():
        """Add a custom relay URL."""
        startup = get_startup()
        if not startup or not hasattr(startup, 'networkDB'):
            return jsonify({'error': 'Not ready'}), 503
        data = request.get_json(force=True, silent=True) or {}
        relay_url = (data.get('relay_url') or '').strip()
        if not relay_url:
            return jsonify({'error': 'relay_url required'}), 400
        if not relay_url.startswith(('ws://', 'wss://')):
            return jsonify({'error': 'relay_url must start with ws:// or wss://'}), 400
        startup.networkDB.upsert_relay(relay_url, user_added=True)
        return jsonify({'ok': True, 'relay_url': relay_url})

    @app.route('/api/relays/custom', methods=['DELETE'])
    @login_required
    def api_delete_custom_relay():
        """Remove a custom relay URL."""
        startup = get_startup()
        if not startup or not hasattr(startup, 'networkDB'):
            return jsonify({'error': 'Not ready'}), 503
        data = request.get_json(force=True, silent=True) or {}
        relay_url = (data.get('relay_url') or '').strip()
        if not relay_url:
            return jsonify({'error': 'relay_url required'}), 400
        startup.networkDB.delete_relay(relay_url)
        return jsonify({'ok': True})

    # ── Relay reward address ─────────────────────────────────────

    @app.route('/api/nostr/relay-address', methods=['GET'])
    @login_required
    def api_nostr_relay_address():
        """The Base address central pays this node's relay at: the `address`
        of central's /peer/relays entry for our Nostr pubkey (None if central
        doesn't list our relay)."""
        startup = get_startup()
        if not startup or not getattr(startup, 'nostrPubkey', None):
            return jsonify({'error': 'Not ready'}), 503
        ours = startup.nostrPubkey.lower()
        try:
            relays = startup.server.getRelays()
        except Exception as e:
            return jsonify({'nostr_pubkey': startup.nostrPubkey, 'error': str(e)}), 502
        address = next((r.get('address') for r in relays
                        if (r.get('nostr_pubkey') or '').lower() == ours), None)
        return jsonify({'nostr_pubkey': startup.nostrPubkey, 'address': address})

    @app.route('/api/nostr/normalize-key', methods=['POST'])
    @login_required
    def api_nostr_normalize_key():
        """Normalize a Nostr private key for even-y address derivation.

        Takes a Nostr secret (hex or nsec) and returns the normalized key
        that produces the even-y (0x02) compressed public key, so the key
        controls the Base address central derives from the Nostr pubkey
        (`base_address`, where relay rewards are paid).
        """
        data = request.get_json(force=True, silent=True) or {}
        secret = (data.get('secret') or '').strip()
        if not secret:
            return jsonify({'error': 'secret required'}), 400
        # Convert nsec to hex if needed
        if secret.startswith('nsec'):
            try:
                from nostr_sdk import SecretKey
                sk = SecretKey.parse(secret)
                secret = sk.to_hex()
            except Exception as e:
                return jsonify({'error': f'Invalid nsec: {e}'}), 400
        if len(secret) != 64:
            return jsonify({'error': 'secret must be 64-char hex or nsec'}), 400
        try:
            from satorineuron.common.nostr_evrmore import (
                normalize_nostr_secret)
            from satorineuron.base_predict import evm_address_from_pubkey
            result = normalize_nostr_secret(secret)
            # the Base address central pays the relay at (same 02+x key)
            result['base_address'] = evm_address_from_pubkey(result['evr_compressed'])
            return jsonify(result)
        except Exception as e:
            return jsonify({'error': str(e)}), 400

    # An agent's access: its token's panel routes and the reads it makes (web/own.py).
    from web.own import own
    app.register_blueprint(own)

    # The My life page: each private stream's latest value, next prediction and past accuracy (web/my_life.py).
    from web.my_life import my_life
    app.register_blueprint(my_life)
