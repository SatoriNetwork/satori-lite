"""
Unit tests for neuron web UI.

Tests the Flask application, routes, and templates.
"""
import base64
import errno
import hashlib
import json
import logging
import os

import pytest
from nostr_sdk import Event, Keys
from pathlib import Path
from unittest.mock import MagicMock, patch, Mock

from tests.dies import dies, kill_midway


@pytest.fixture
def app():
    """Create Flask app for testing."""
    from web.app import create_app

    app = create_app(testing=True)
    app.config['TESTING'] = True
    app.config['WTF_CSRF_ENABLED'] = False
    app.config['SECRET_KEY'] = 'test-secret-key'

    return app


@pytest.fixture
def client(app):
    """Create test client."""
    return app.test_client()


class TestAppCreation:
    """Test Flask app creation."""

    @pytest.mark.unit
    def test_app_creates_successfully(self, app):
        """App should be created without errors."""
        assert app is not None

    @pytest.mark.unit
    def test_the_session_secret_is_random_unless_one_is_given(self, monkeypatch):
        """Each start signs sessions with its own random secret (sessions
        already end with a restart), or SECRET_KEY when it is set."""
        from web.app import create_app
        monkeypatch.delenv('SECRET_KEY', raising=False)
        first, second = (create_app(testing=True).config['SECRET_KEY'] for _ in range(2))
        assert first != second and len(first) >= 32
        monkeypatch.setenv('SECRET_KEY', 'given')
        assert create_app(testing=True).config['SECRET_KEY'] == 'given'


class TestLoginPage:
    """Test login/wallet unlock page."""

    @pytest.mark.unit
    def test_login_page_renders(self, client):
        """Login page should render successfully."""
        with patch('web.routes.check_wallet_file_exists', return_value=True):
            response = client.get('/login')
        assert response.status_code == 200
        assert b'passphrase' in response.data.lower()

    @pytest.mark.unit
    def test_login_page_has_form(self, client):
        """Login page should contain a password form."""
        with patch('web.routes.check_wallet_file_exists', return_value=True):
            response = client.get('/login')
        assert b'<form' in response.data
        assert b'type="password"' in response.data

    @pytest.mark.unit
    def test_root_redirects_to_login_when_wallet_locked(self, client):
        """Root URL should redirect to login when wallet is locked."""
        with patch('web.routes.check_wallet_file_exists', return_value=True):
            response = client.get('/')
        assert response.status_code in [302, 303]
        assert b'/login' in response.data or '/login' in response.location


class TestWalletUnlock:
    """Test wallet unlock functionality."""

    @pytest.mark.unit
    def test_login_with_correct_password_redirects_to_dashboard(self, client):
        """Correct password should unlock wallet and redirect to dashboard."""
        mock_wallet_manager = MagicMock()
        mock_wallet = MagicMock()
        mock_wallet.isDecrypted = True
        mock_wallet_manager.openWallet.return_value = mock_wallet

        with patch('web.routes.check_wallet_file_exists', return_value=True):
            with patch('web.routes.get_or_create_session_wallet', return_value=mock_wallet_manager):
                response = client.post('/login', data={'password': 'correct_password'})

        assert response.status_code in [302, 303]
        assert '/dashboard' in response.location or b'/dashboard' in response.data

    @pytest.mark.unit
    def test_login_with_incorrect_password_shows_error(self, client):
        """Incorrect password should show error message."""
        mock_wallet_manager = MagicMock()
        mock_wallet_manager.openWallet.side_effect = Exception("Invalid password")

        with patch('web.routes.check_wallet_file_exists', return_value=True):
            with patch('web.routes.get_or_create_session_wallet', return_value=mock_wallet_manager):
                response = client.post('/login', data={'password': 'wrong_password'})

        assert response.status_code == 200
        assert b'error' in response.data.lower() or b'invalid' in response.data.lower()


class TestDashboard:
    """Test dashboard page."""

    @pytest.mark.unit
    def test_dashboard_requires_login(self, client):
        """Dashboard should redirect to login when not authenticated."""
        with patch('web.routes.check_wallet_file_exists', return_value=True):
            response = client.get('/dashboard')
        assert response.status_code in [302, 303]
        assert '/login' in response.location or b'/login' in response.data

    @pytest.mark.unit
    def test_dashboard_renders_when_logged_in(self, client):
        """Dashboard should render when wallet is open."""
        mock_wallet_manager = MagicMock()
        mock_wallet_manager.wallet = MagicMock(isDecrypted=True)

        # Simulate logged in session
        with client.session_transaction() as sess:
            sess['wallet_open'] = True
            sess['session_id'] = 'test-session-id'

        with patch.dict('web.routes._session_wallets', {'test-session-id': mock_wallet_manager}), \
                patch('web.routes.get_or_create_session_wallet', return_value=mock_wallet_manager):
            response = client.get('/dashboard')

        assert response.status_code == 200
        assert b'dashboard' in response.data.lower()


class TestLogout:
    """Test logout functionality."""

    @pytest.mark.unit
    def test_logout_clears_session(self, client):
        """Logout should clear session and redirect to login."""
        # Simulate logged in session
        with client.session_transaction() as sess:
            sess['wallet_open'] = True
            sess['session_id'] = 'test-session-id'

        with patch('web.routes.cleanup_session_wallet') as mock_cleanup:
            response = client.get('/logout')

        assert response.status_code in [302, 303]
        assert '/login' in response.location or b'/login' in response.data
        mock_cleanup.assert_called_once_with('test-session-id')


class TestHealthCheck:
    """Test health check endpoint."""

    @pytest.mark.unit
    def test_health_endpoint_returns_ok(self, client):
        """Health endpoint should return status ok."""
        response = client.get('/health')
        assert response.status_code == 200
        data = response.get_json()
        assert data['status'] == 'ok'


# The Satori Network register: the current form ############################

ALIAS_PUBKEY = '02' + '11' * 32
NOSTR_SECRET = '5e' * 32
NOSTR_PUBKEY = Keys.parse(NOSTR_SECRET).public_key().to_hex()


def _register_answer(body):
    response = MagicMock(status_code=200)
    response.json.return_value = body
    return response


def _manager(link=None):
    manager = MagicMock()
    manager.alias.pubkey = ALIAS_PUBKEY
    manager.alias.ethSign = lambda message: f'signed:{message}'
    manager.ensureWalletLink.return_value = link
    manager.walletLink = link
    return manager


def _startup(secret=None):
    """The neuron as the web register sees it: its Nostr key and its secret (None: none was read)."""
    return MagicMock(nostrPubkey=NOSTR_PUBKEY, nostrSecret=secret)


def _nostr_proof(call):
    """The Nostr key's proof a register's post carries: (the event, its body as JSON)."""
    (url,), sent = call
    scheme, _, payload = sent['headers']['Authorization'].partition(' ')
    event = Event.from_json(base64.b64decode(payload, validate=True).decode())
    assert scheme == 'Nostr' and event.verify() and sent['headers']['Content-Type'] == 'application/json'
    assert [tag.to_vec() for tag in event.tags()] == [
        ['u', url], ['method', 'POST'], ['payload', hashlib.sha256(sent['data']).hexdigest()]]
    return event, json.loads(sent['data'])


def _challenges(*challenges):
    """GET /api/v1/auth/challenge answers, one per challenge (None: no challenge given)."""
    answers = []
    for challenge in challenges:
        answer = MagicMock(status_code=200 if challenge else 503)
        answer.json.return_value = {'challenge': challenge}
        answers.append(answer)
    return answers


class TestEnsurePeerRegistered:
    """Register sends alias-pubkey, what it is for (off-chain and on-chain,
    by a neuron), nostr-pubkey, neuron-version, the wallet's link when
    there is one and the alias's proof (its signature of a fresh challenge);
    nothing named for the older roles. With the Nostr key's secret it also
    proves that key over the same challenge."""

    def _register(self, app, manager, answer, challenges=('c1',), secret=None):
        import web.routes as routes
        startup = _startup(secret)
        with app.test_request_context(), \
                patch.object(routes, 'get_startup', return_value=startup), \
                patch.object(routes.requests, 'post', return_value=_register_answer(answer)) as post, \
                patch.object(routes.requests, 'get', side_effect=_challenges(*challenges)) as get:
            result = routes.ensure_peer_registered(app, manager, max_retries=1)
        return result, post, get, startup

    @pytest.mark.unit
    def test_without_a_link_the_alias_registers_alone(self, app):
        from satorineuron import VERSION
        result, post, get, startup = self._register(
            app, _manager(), {'success': True, 'peer_id': 7, 'wallet_address': None})
        (url,), kwargs = post.call_args
        assert url.endswith('/api/v1/peer/register')
        assert kwargs['headers'] == {
            'alias-pubkey': ALIAS_PUBKEY,
            'alias-scoring': 'offchain,onchain',
            'alias-reported-by': 'neuron',
            'nostr-pubkey': NOSTR_PUBKEY,
            'neuron-version': VERSION,
            'message': 'c1',
            'signature': 'signed:c1'}
        assert set(kwargs) == {'headers', 'timeout'}  # no secret: no body, no proof of the Nostr key
        (url,), _ = get.call_args  # the challenge, and no peer/login check
        assert get.call_count == 1 and url.endswith('/api/v1/auth/challenge')
        assert result['peer_id'] == 7
        assert startup.linkedWalletAddress is None

    @pytest.mark.unit
    def test_with_a_link_it_sends_the_link_and_reads_the_wallet_address(self, app):
        link = {'message': 'Satori: link this alias to my wallet\nalias: 0xA\nwallet: 0xW\nissued: 1',
                'signature': '0x' + 'cd' * 65}
        result, post, get, startup = self._register(
            app, _manager(link), {'success': True, 'peer_id': 7, 'wallet_address': '0xW'})
        headers = post.call_args.kwargs['headers']
        assert set(headers) == {
            'alias-pubkey', 'alias-scoring', 'alias-reported-by', 'nostr-pubkey', 'neuron-version',
            'wallet-link', 'wallet-signature', 'message', 'signature'}
        assert base64.b64decode(headers['wallet-link']).decode('utf-8') == link['message']
        assert headers['wallet-signature'] == link['signature']
        assert get.call_count == 1
        assert startup.linkedWalletAddress == '0xW'

    @pytest.mark.unit
    def test_each_attempt_signs_a_fresh_challenge(self, app):
        """A challenge is used up when sent, so a retry takes a new one."""
        import web.routes as routes
        busy = MagicMock(status_code=503, text='busy')
        with app.test_request_context(), \
                patch.object(routes, 'get_startup', return_value=_startup(NOSTR_SECRET)), \
                patch.object(routes.requests, 'post',
                             side_effect=[busy, _register_answer({'success': True, 'peer_id': 7})]) as post, \
                patch.object(routes.requests, 'get', side_effect=_challenges('c1', 'c2')), \
                patch.object(routes.time, 'sleep'):
            result = routes.ensure_peer_registered(app, _manager(), max_retries=2)
        assert [(c.kwargs['headers']['message'], c.kwargs['headers']['signature'])
                for c in post.call_args_list] == [('c1', 'signed:c1'), ('c2', 'signed:c2')]
        assert [_nostr_proof(c)[1]['challenge'] for c in post.call_args_list] == ['c1', 'c2']
        assert result['peer_id'] == 7

    @pytest.mark.unit
    def test_without_a_challenge_it_registers_without_the_proof(self, app):
        """Central lets such a register through, logged, until it requires the proof."""
        result, post, get, startup = self._register(
            app, _manager(), {'success': True, 'peer_id': 7}, challenges=(None,), secret=NOSTR_SECRET)
        assert not {'message', 'signature', 'Authorization'} & set(post.call_args.kwargs['headers'])
        assert 'data' not in post.call_args.kwargs
        assert result['peer_id'] == 7

    @pytest.mark.unit
    def test_with_the_nostr_secret_it_proves_the_key_over_the_same_challenge(self, app, caplog, capfd):
        """The proof is by the key named in nostr-pubkey, its body naming this alias and the challenge the alias
        signed; the rest of the register is as without it."""
        caplog.set_level(logging.DEBUG)
        answer = {'success': True, 'peer_id': 7}
        _, unproven, _, _ = self._register(app, _manager(), answer)
        result, post, get, _ = self._register(app, _manager(), answer, secret=NOSTR_SECRET)
        event, body = _nostr_proof(post.call_args)
        headers = post.call_args.kwargs['headers']
        assert event.author().to_hex() == headers['nostr-pubkey'] == NOSTR_PUBKEY
        assert body == {'alias-pubkey': ALIAS_PUBKEY, 'challenge': headers['message']}
        assert get.call_count == 1
        before = unproven.call_args.kwargs['headers']
        assert {k: v for k, v in headers.items() if k not in ('Authorization', 'Content-Type')} == before
        assert result['peer_id'] == 7
        out, err = capfd.readouterr()
        assert NOSTR_SECRET not in repr(post.call_args) + caplog.text + out + err

    @pytest.mark.unit
    def test_with_no_neuron_to_ask_it_names_no_nostr_key_and_registers(self, app):
        """get_startup() is None: nothing is read for a proof, and the register goes through."""
        import web.routes as routes
        answer = _register_answer({'success': True, 'peer_id': 7})
        with app.test_request_context(), \
                patch.object(routes, 'get_startup', return_value=None), \
                patch.object(routes.requests, 'post', return_value=answer) as post, \
                patch.object(routes.requests, 'get', side_effect=_challenges('c1')):
            result = routes.ensure_peer_registered(app, _manager(), max_retries=1)
        assert result['peer_id'] == 7
        assert not {'nostr-pubkey', 'Authorization'} & set(post.call_args.kwargs['headers'])
        assert 'data' not in post.call_args.kwargs

    @pytest.mark.unit
    def test_under_a_satorilib_from_before_the_proof_it_registers_without_it(self, app, monkeypatch):
        """The image copies satorilib from the checkout beside the neuron's."""
        import satorilib.server.server
        monkeypatch.delattr(satorilib.server.server, 'registerProof')
        result, post, _, _ = self._register(
            app, _manager(), {'success': True, 'peer_id': 7}, secret=NOSTR_SECRET)
        assert 'Authorization' not in post.call_args.kwargs['headers'] and 'data' not in post.call_args.kwargs
        assert post.call_args.kwargs['headers']['signature'] == 'signed:c1'
        assert result['peer_id'] == 7


# Download and import of the key files, by layout ##########################


@pytest.fixture
def keys_client(app, tmp_path):
    """(client, keys folder): a logged-in session whose keys folder is tmp_path."""
    import web.routes as routes
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['wallet_open'] = True
        sess['session_id'] = 'sid'
    manager = MagicMock()
    manager.wallet.isDecrypted = True
    # an import takes keys out of config.yaml: a temporary one, never this checkout's
    from functools import partial
    from satorilib.config import config as files
    (tmp_path / 'config').mkdir()
    with patch.dict(routes._session_wallets, {'sid': manager}), \
            patch('satorineuron.config.remove', partial(files.remove, path=str(tmp_path / 'config' / 'config.yaml'))), \
            patch('satorineuron.config.keysPath',
                  side_effect=lambda filename=None: str(tmp_path / filename) if filename else str(tmp_path)), \
            patch('satorineuron.config.get', return_value={}), \
            patch.object(routes, 'get_startup', return_value=MagicMock()):
        yield client, tmp_path


def _zip_names(response):
    import io
    import zipfile
    return sorted(zipfile.ZipFile(io.BytesIO(response.data)).namelist())


class TestKeyFilesDownload:

    @pytest.mark.unit
    def test_older_layout_downloads_wallet_and_vault(self, keys_client):
        client, keys = keys_client
        (keys / 'wallet.yaml').write_text('alias: 1\n')
        (keys / 'vault.yaml').write_text('wallet: 1\n')
        response = client.get('/api/wallet/download')
        assert response.status_code == 200
        assert _zip_names(response) == ['wallet/vault.yaml', 'wallet/wallet.yaml']

    @pytest.mark.unit
    def test_download_has_everything_needed_and_no_caches(self, keys_client):
        client, keys = keys_client
        for name in ('wallet.yaml', 'vault.yaml', 'vault.yaml.bak', 'wallet.scripts.json',
                     'vault.scripts.json', 'nostr.yaml', 'wallet-link.yaml'):
            (keys / name).write_text('x: 1\n')
        (keys / 'vault.cache.joblib').write_text('coins')
        (keys / 'backup_20260101_000000').mkdir()
        response = client.get('/api/wallet/download')
        assert _zip_names(response) == sorted('wallet/' + n for n in (
            'wallet.yaml', 'vault.yaml', 'vault.yaml.bak', 'wallet.scripts.json',
            'vault.scripts.json', 'nostr.yaml', 'wallet-link.yaml'))

    @pytest.mark.unit
    def test_newer_layout_downloads_alias_and_wallet(self, keys_client):
        client, keys = keys_client
        (keys / 'alias.yaml').write_text('alias: 1\n')
        (keys / 'wallet.yaml').write_text('wallet: 1\n')
        (keys / 'alias.yaml.bak').write_text('alias: 1\n')
        response = client.get('/api/wallet/download')
        assert response.status_code == 200
        assert _zip_names(response) == [
            'wallet/alias.yaml', 'wallet/alias.yaml.bak', 'wallet/wallet.yaml']


def _key(tag):
    """A key file's body; tag makes it a different key."""
    return f'publicKey: pub-{tag}\nentropy: ent-{tag}\nprivateKey: priv-{tag}\n'


NOSTR = 'pubkey_hex: ab\nsecret_hex: cd\n'


class TestKeyFilesImport:

    def _upload(self, client, files):
        import io
        data = {'files': [(io.BytesIO(body.encode() if isinstance(body, str) else body), name)
                          for name, body in files.items()]}
        return client.post('/api/wallet/import', data=data, content_type='multipart/form-data')

    def _zip(self, files):
        import io
        import zipfile
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as z:
            for name, body in files.items():
                z.writestr(name, body)
        return buf.getvalue()

    @pytest.mark.unit
    def test_older_layout_upload_into_a_newer_install_is_written_by_role(self, keys_client):
        client, keys = keys_client
        (keys / 'alias.yaml').write_text('old: alias\n')
        response = self._upload(client, {'wallet.yaml': _key('a'), 'vault.yaml': _key('w')})
        assert response.status_code == 200, response.get_json()
        assert (keys / 'alias.yaml').read_text() == _key('a')
        assert (keys / 'wallet.yaml').read_text() == _key('w')
        assert not (keys / 'vault.yaml').exists()

    @pytest.mark.unit
    def test_newer_layout_upload_into_an_older_install_is_written_by_role(self, keys_client):
        client, keys = keys_client
        (keys / 'wallet.yaml').write_text('old: alias\n')
        (keys / 'vault.yaml').write_text('old: wallet\n')
        response = self._upload(client, {'alias.yaml': _key('a'), 'wallet.yaml': _key('w')})
        assert response.status_code == 200, response.get_json()
        assert (keys / 'wallet.yaml').read_text() == _key('a')
        assert (keys / 'vault.yaml').read_text() == _key('w')
        assert not (keys / 'alias.yaml').exists()

    @pytest.mark.unit
    def test_upload_without_the_wallet_file_is_refused(self, keys_client):
        client, keys = keys_client
        (keys / 'alias.yaml').write_text('old: alias\n')
        response = self._upload(client, {'alias.yaml': _key('a')})
        assert response.status_code == 400
        assert 'wallet.yaml' in response.get_json()['error']
        assert (keys / 'alias.yaml').read_text() == 'old: alias\n'

    def _restore(self, client, keys, monkeypatch, at, then):
        """Upload new keys over the old ones; `then` runs at the log line that starts with `at`."""
        import web.routes as routes
        real_rename = os.rename

        def rename(src, dst, *args, **kwargs):  # the keys folder is a mount of its own in the container
            if not str(src).startswith(str(keys)):
                raise OSError(errno.EXDEV, 'another mount')
            return real_rename(src, dst, *args, **kwargs)
        monkeypatch.setattr(os, 'rename', rename)
        for level in ('info', 'error'):
            real = getattr(routes.logger, level)

            def log(text, *args, real=real):
                if str(text).startswith(at):
                    then()
                real(text, *args)
            monkeypatch.setattr(routes.logger, level, log)
        return self._upload(client, {'alias.yaml': _key('a'), 'wallet.yaml': _key('w'), 'nostr.yaml': NOSTR})

    def _old_keys(self, keys):
        (keys / 'alias.yaml').write_text(_key('old-a'))
        (keys / 'wallet.yaml').write_text(_key('old-w'))

    def _fail_after_the_keys(self, monkeypatch):
        """The import fails once its files are written, so it rolls back."""
        real = Path.unlink

        def unlink(path, *args, **kwargs):
            if path.name.endswith('.cache.joblib'):
                raise OSError('busy')
            return real(path, *args, **kwargs)
        monkeypatch.setattr(Path, 'unlink', unlink)

    @pytest.mark.unit
    def test_a_death_midway_through_a_restore_leaves_each_key_file_whole(self, keys_client, monkeypatch):
        client, keys = keys_client
        self._old_keys(keys)
        dies(lambda: self._restore(client, keys, monkeypatch, 'Created backup', kill_midway), armed=False)
        assert (keys / 'alias.yaml').read_text() in (_key('old-a'), _key('a'))
        assert (keys / 'wallet.yaml').read_text() in (_key('old-w'), _key('w'))

    @pytest.mark.unit
    def test_a_restore_that_fails_puts_the_old_files_back(self, keys_client, monkeypatch):
        client, keys = keys_client
        self._old_keys(keys)
        self._fail_after_the_keys(monkeypatch)
        response = self._restore(client, keys, monkeypatch, 'never', None)
        assert response.status_code == 500 and response.get_json()['rolled_back'] is True
        assert (keys / 'alias.yaml').read_text() == _key('old-a')
        assert (keys / 'wallet.yaml').read_text() == _key('old-w')
        assert not (keys / 'nostr.yaml').exists()  # the upload's: there was none

    @pytest.mark.unit
    @pytest.mark.parametrize('written', [0, 1, 2])
    def test_a_disk_that_fills_during_a_restore_changes_no_key_file(self, keys_client, monkeypatch, written):
        """Full once `written` new files are on it, and it stays full: a rollback could write nothing."""
        client, keys = keys_client
        self._old_keys(keys)
        real, done = os.fsync, []

        def fsync(fd):
            if len(done) == written:
                raise OSError(errno.ENOSPC, 'No space left on device')
            done.append(real(fd))
        monkeypatch.setattr(os, 'fsync', fsync)
        response = self._restore(client, keys, monkeypatch, 'never', None)
        assert response.status_code == 500 and response.get_json()['rolled_back'] is True
        assert (keys / 'alias.yaml').read_text() == _key('old-a')
        assert (keys / 'wallet.yaml').read_text() == _key('old-w')
        assert not (keys / 'nostr.yaml').exists() and not list(keys.glob('*.tmp'))

    @pytest.mark.unit
    def test_a_key_file_that_cannot_take_its_place_puts_the_others_back(self, keys_client, monkeypatch):
        client, keys = keys_client
        self._old_keys(keys)
        real = os.replace

        def replace(source, target):
            if str(target).endswith('wallet.yaml'):
                raise OSError(errno.EBUSY, 'Device or resource busy')
            real(source, target)
        monkeypatch.setattr(os, 'replace', replace)
        response = self._restore(client, keys, monkeypatch, 'never', None)
        assert response.status_code == 500 and response.get_json()['rolled_back'] is True
        assert (keys / 'alias.yaml').read_text() == _key('old-a')
        assert (keys / 'wallet.yaml').read_text() == _key('old-w')
        assert not (keys / 'nostr.yaml').exists() and not list(keys.glob('*.tmp'))

    @pytest.mark.unit
    def test_a_death_midway_through_a_rollback_leaves_each_key_file_whole(self, keys_client, monkeypatch):
        client, keys = keys_client
        self._old_keys(keys)
        self._fail_after_the_keys(monkeypatch)
        dies(lambda: self._restore(client, keys, monkeypatch, 'Import failed', kill_midway), armed=False)
        assert (keys / 'alias.yaml').read_text() in (_key('old-a'), _key('a'))
        assert (keys / 'wallet.yaml').read_text() in (_key('old-w'), _key('w'))

    @pytest.mark.unit
    def test_the_downloaded_zip_imports_as_is(self, keys_client):
        client, keys = keys_client
        (keys / 'alias.yaml').write_text(_key('old-a'))
        (keys / 'wallet.yaml').write_text(_key('old-w'))
        backup = self._zip({'wallet/wallet.yaml': _key('a'), 'wallet/vault.yaml': _key('w'),
                            'wallet/vault.yaml.bak': _key('w'), 'wallet/nostr.yaml': NOSTR})
        response = self._upload(client, {'wallet_backup.zip': backup})
        assert response.status_code == 200, response.get_json()
        assert (keys / 'alias.yaml').read_text() == _key('a')
        assert (keys / 'wallet.yaml').read_text() == _key('w')
        assert (keys / 'wallet.yaml.bak').read_text() == _key('w')
        assert (keys / 'nostr.yaml').read_text() == NOSTR

    @pytest.mark.unit
    def test_download_then_import_round_trip(self, keys_client):
        client, keys = keys_client
        (keys / 'alias.yaml').write_text(_key('a'))
        (keys / 'wallet.yaml').write_text(_key('w'))
        (keys / 'nostr.yaml').write_text(NOSTR)
        backup = client.get('/api/wallet/download').data
        for f in ('alias.yaml', 'wallet.yaml', 'nostr.yaml'):
            (keys / f).write_text('replaced: true\n')
        response = self._upload(client, {'wallet_backup.zip': backup})
        assert response.status_code == 200, response.get_json()
        assert (keys / 'alias.yaml').read_text() == _key('a')
        assert (keys / 'wallet.yaml').read_text() == _key('w')
        assert (keys / 'nostr.yaml').read_text() == NOSTR

    @pytest.mark.unit
    def test_without_a_nostr_key_this_neurons_is_kept(self, keys_client):
        client, keys = keys_client
        (keys / 'nostr.yaml').write_text('pubkey_hex: mine\nsecret_hex: mine\n')
        response = self._upload(client, {'alias.yaml': _key('a'), 'wallet.yaml': _key('w')})
        assert response.status_code == 200, response.get_json()
        assert 'mine' in (keys / 'nostr.yaml').read_text()

    @pytest.mark.unit
    def test_coin_caches_go_but_channel_scripts_are_never_deleted(self, keys_client):
        client, keys = keys_client
        (keys / 'wallet.yaml').write_text(_key('old-a'))
        (keys / 'vault.yaml').write_text(_key('old-w'))
        for cache in ('wallet.cache.joblib', 'vault.cache.joblib'):
            (keys / cache).write_text('old coins')
        for scripts in ('wallet.scripts.json', 'vault.scripts.json'):
            (keys / scripts).write_text('{"p2sh": {"status": "funded"}}')
        response = self._upload(client, {'wallet.yaml': _key('old-a'), 'vault.yaml': _key('old-w')})
        assert response.status_code == 200, response.get_json()
        assert not list(keys.glob('*.cache.joblib'))
        assert (keys / 'wallet.scripts.json').read_text() == '{"p2sh": {"status": "funded"}}'
        assert (keys / 'vault.scripts.json').read_text() == '{"p2sh": {"status": "funded"}}'
        backup = Path(response.get_json()['backup_location'])
        assert (backup / 'vault.cache.joblib').read_text() == 'old coins'

    @pytest.mark.unit
    def test_channel_scripts_and_link_in_a_backup_are_restored_by_role(self, keys_client):
        client, keys = keys_client
        (keys / 'alias.yaml').write_text(_key('old-a'))
        (keys / 'wallet.yaml').write_text(_key('old-w'))
        backup = self._zip({'wallet/wallet.yaml': _key('a'), 'wallet/vault.yaml': _key('w'),
                            'wallet/wallet.scripts.json': '{"alias-channel": {}}',
                            'wallet/vault.scripts.json': '{"wallet-channel": {}}',
                            'wallet/wallet-link.yaml': 'message: m\nsignature: s\n'})
        response = self._upload(client, {'b.zip': backup})
        assert response.status_code == 200, response.get_json()
        # old-layout names in the backup, newer layout here: scripts follow their key
        assert (keys / 'alias.scripts.json').read_text() == '{"alias-channel": {}}'
        assert (keys / 'wallet.scripts.json').read_text() == '{"wallet-channel": {}}'
        assert (keys / 'wallet-link.yaml').read_text() == 'message: m\nsignature: s\n'

    @pytest.mark.unit
    def test_a_broken_scripts_file_is_refused(self, keys_client):
        client, keys = keys_client
        response = self._upload(client, {'alias.yaml': _key('a'), 'wallet.yaml': _key('w'),
                                         'alias.scripts.json': 'not json'})
        assert response.status_code == 400
        assert 'payment channel scripts' in response.get_json()['error']

    @pytest.mark.unit
    @pytest.mark.parametrize('files, why', [
        ({'alias.yaml': 'ui port: 24601\n', 'wallet.yaml': _key('w')}, 'not an alias or wallet key file'),
        ({'alias.yaml': _key('same'), 'wallet.yaml': _key('same')}, 'same key'),
        ({'alias.yaml': _key('a'), 'wallet.yaml': _key('w'), 'nostr.yaml': 'x: 1\n'}, 'not a Nostr key file'),
        ({'alias.yaml': _key('a'), 'config.yaml': _key('w')}, 'Missing required files'),
        ({'notes.txt': 'hi'}, 'not a wallet file'),
    ])
    def test_wrong_files_are_refused_and_nothing_changes(self, keys_client, files, why):
        client, keys = keys_client
        (keys / 'alias.yaml').write_text(_key('old-a'))
        (keys / 'wallet.yaml').write_text(_key('old-w'))
        response = self._upload(client, files)
        assert response.status_code == 400
        assert why in response.get_json()['error']
        assert (keys / 'alias.yaml').read_text() == _key('old-a')
        assert (keys / 'wallet.yaml').read_text() == _key('old-w')

    @pytest.mark.unit
    def test_a_zip_with_other_files_is_refused(self, keys_client):
        client, keys = keys_client
        backup = self._zip({'wallet/alias.yaml': _key('a'), 'wallet/wallet.yaml': _key('w'), 'evil.sh': 'rm -rf /'})
        response = self._upload(client, {'backup.zip': backup})
        assert response.status_code == 400
        assert 'not a wallet file' in response.get_json()['error']

    @pytest.mark.unit
    def test_check_says_what_each_file_is_and_changes_nothing(self, keys_client):
        client, keys = keys_client
        (keys / 'alias.yaml').write_text(_key('old-a'))
        (keys / 'wallet.yaml').write_text(_key('old-w'))
        backup = self._zip({'wallet/wallet.yaml': _key('a'), 'wallet/vault.yaml': _key('w'),
                            'wallet/vault.yaml.bak': _key('w'), 'wallet/nostr.yaml': NOSTR})
        import io
        response = client.post('/api/wallet/import?check=1', content_type='multipart/form-data',
                               data={'files': [(io.BytesIO(backup), 'wallet_backup.zip')]})
        assert response.status_code == 200, response.get_json()
        assert response.get_json()['files'] == [
            {'name': 'wallet.yaml', 'role': 'Alias'},
            {'name': 'vault.yaml', 'role': 'Wallet'},
            {'name': 'vault.yaml.bak', 'role': 'Wallet (spare copy)'},
            {'name': 'nostr.yaml', 'role': 'Nostr key'},
        ]
        assert (keys / 'alias.yaml').read_text() == _key('old-a')
        assert not list(keys.glob('backup_*'))

    @pytest.mark.unit
    def test_import_clears_the_old_aliases_last_prediction_time(self, keys_client):
        client, keys = keys_client
        import yaml
        cfg = keys / 'config' / 'config.yaml'
        cfg.write_text(yaml.dump({'base predict last submit ts': 123, 'reward address': '0xabc', 'ui port': 1}))
        response = self._upload(client, {'alias.yaml': _key('a'), 'wallet.yaml': _key('w')})
        assert response.status_code == 200, response.get_json()
        assert yaml.safe_load(cfg.read_text()) == {'ui port': 1}
