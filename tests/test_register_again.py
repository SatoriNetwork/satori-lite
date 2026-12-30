"""A register that central did not take whole is asked again until it has linked
or refused for good: at the start (checkin), from the web unlock, and for a
separate on-chain alias, whose report central must get after the alias's.

The keys are real, satorilib's client is real; central is played by the class
below, at requests."""
import base64
import json
import logging
import threading
import types
from unittest.mock import patch

import pytest
import requests
import yaml
from nostr_sdk import Event, Keys

import web.routes as routes
from satorilib.server.server import SatoriServerClient
from satorineuron.init import onchain_alias as oa
from satorineuron.init.wallet import WalletManager
from tests.neuron_start import start

StartupDag = start.StartupDag

PASSWORD = 'wallet pass'
ONCHAIN_KEY = '0x' + '66' * 32
NOSTR_SECRET = '5e' * 32
NOSTR_PUBKEY = Keys.parse(NOSTR_SECRET).public_key().to_hex()
NO_PROOF = "moving this alias to another wallet needs the alias's signature of a challenge: "


def _response(status, body):
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(body).encode()
    return response


class Central:
    """Central's challenge and register as far as these tests need (central
    src/main.py): a new link is taken only with a challenge's proof, and the
    alias reported last for on-chain scoring is the wallet's pick."""

    def __init__(self):
        self.down = 0           # no challenge can be fetched before this many registers
        self.forgot = set()     # registers (by number) whose challenge central no longer knows
        self.statuses = {}      # register number -> an HTTP status in place of 200, None: no answer
        self.refusal = None     # a refusal of any new link
        self.links = {}         # alias pubkey -> the wallet-link held
        self.posts = []         # each register's headers
        self.bodies = []        # and body
        self.pick = None
        self.during = None      # called inside a register

    def get(self, url, **kwargs):
        assert url.endswith('/api/v1/auth/challenge')
        if len(self.posts) < self.down:
            return _response(503, {})
        return _response(200, {'challenge': f'challenge-{len(self.posts)}'})

    def post(self, url, headers=None, data=None, timeout=None):
        assert url.endswith('/api/v1/peer/register')
        number = len(self.posts)
        self.posts.append(headers)
        self.bodies.append(data)
        if self.during:
            self.during()
        status = self.statuses.get(number, 200)
        if status is None:
            raise requests.ConnectionError('no route')
        if status != 200:
            return _response(status, {'detail': 'refused'})
        alias, link = headers['alias-pubkey'], headers.get('wallet-link')
        if 'onchain' in headers['alias-scoring']:
            self.pick = alias
        error = None
        if link and self.links.get(alias) != link:
            if 'message' not in headers:
                error = NO_PROOF + 'none sent (message, signature)'
            elif number in self.forgot:
                error = NO_PROOF + 'the challenge is unknown or expired'
            error = self.refusal or error
            if error is None:
                self.links[alias] = link
        return _response(200, {'success': True, 'peer_id': 1, 'wallet_link_error': error,
                               'wallet_address': '0xW' if alias in self.links else None})


class Asked:
    """The Event registerAgain sets: its waits are kept, not waited."""

    def __init__(self):
        self.is_asked, self.waits, self.ask_at = False, [], set()

    def wait(self, timeout):
        self.waits.append(timeout)
        assert len(self.waits) < 100, 'asking without end'
        if len(self.waits) - 1 in self.ask_at:
            self.is_asked = True
        return self.is_asked

    def set(self):
        self.is_asked = True

    def clear(self):
        self.is_asked = False

    def is_set(self):
        return self.is_asked


@pytest.fixture
def keys(tmp_path, monkeypatch):
    monkeypatch.setattr(start.config, 'path', lambda of='data': str(tmp_path))
    (tmp_path / 'nostr.yaml').write_text(yaml.dump({'pubkey_hex': NOSTR_PUBKEY, 'secret_hex': NOSTR_SECRET}))
    return tmp_path


@pytest.fixture
def unlocked(keys):
    """The web session's wallet manager, unlocked: the wallet and its link are made."""
    manager = WalletManager.create()
    manager.openWallet(password=PASSWORD, create=True)
    return manager


@pytest.fixture
def onchain(unlocked):
    """A separate on-chain alias, linked: its pubkey."""
    oa.setOnchainAlias(ONCHAIN_KEY, own_alias=unlocked.alias.ethAddress, wallet=unlocked.wallet.ethAddress)
    assert unlocked.ensureOnchainLink()
    return oa.readOnchainAlias().pubkey


@pytest.fixture
def central(monkeypatch):
    central = Central()
    monkeypatch.setattr(requests, 'get', central.get)
    monkeypatch.setattr(requests, 'post', central.post)
    monkeypatch.setattr(routes.time, 'sleep', lambda seconds: None)
    return central


@pytest.fixture
def neuron(unlocked, central, monkeypatch):
    """The running neuron: its own wallet manager is never unlocked. The retry
    thread is kept in `threads`, and runs when a test calls it."""
    fake = types.SimpleNamespace(
        walletManager=WalletManager.create(), nostrPubkey=NOSTR_PUBKEY, nostrSecret=NOSTR_SECRET, linkedWalletAddress=None,
        threads=[], _registerLock=threading.Lock(), _registerThread=None, _registerAsked=Asked())
    fake.server = SatoriServerClient(fake.walletManager.alias, url='http://central')
    for name in ('authWithCentral', '_registerBoth', '_registerWithCentral',
                 '_registerOnchainWithCentral', 'registerAgain', '_registerUntilTaken'):
        setattr(fake, name, types.MethodType(getattr(StartupDag, name), fake))

    class Thread:
        def __init__(self, target, daemon):
            self.target = target

        def start(self):
            fake.threads.append(self.target)
    monkeypatch.setattr(start.threading, 'Thread', Thread)
    # the start registers before startWebUI hands the web app its neuron: unlock() does
    monkeypatch.setattr(routes, 'get_startup', lambda: None)
    return fake


def unlock(neuron, manager):
    """The web session's register, the web app up and holding the neuron."""
    app = types.SimpleNamespace(config={'SATORI_API_URL': 'http://central'})
    with patch.object(routes, 'get_startup', lambda: neuron):
        return routes.ensure_peer_registered(app, manager, max_retries=2)


def run(neuron):
    """What the one retry thread does, to its end."""
    assert len(neuron.threads) == 1
    neuron.threads.pop()()
    assert neuron._registerThread is None


def who(central):
    """Each register, as (scoring, whether it carried the proof)."""
    return [(p['alias-scoring'], 'message' in p) for p in central.posts]


def proofs(central):
    """The Nostr key each register proved (None: no proof), each proof checked
    to be that key's, over that register's own alias and challenge."""
    keys = []
    for headers, data in zip(central.posts, central.bodies):
        if 'Authorization' not in headers:
            keys.append(None)
            continue
        event = Event.from_json(base64.b64decode(headers['Authorization'].removeprefix('Nostr ')).decode())
        assert event.verify() and event.author().to_hex() == headers['nostr-pubkey']
        assert json.loads(data) == {'alias-pubkey': headers['alias-pubkey'], 'challenge': headers['message']}
        keys.append(headers['nostr-pubkey'])
    return keys


# the start ################################################################


def test_a_challenge_that_failed_once_is_asked_again_and_links(neuron, central):
    central.down = 1
    neuron.authWithCentral()
    assert neuron.linkedWalletAddress is None and central.links == {}
    run(neuron)
    assert [proved for _, proved in who(central)] == [False, True]
    assert neuron.linkedWalletAddress == '0xW' and neuron._registerAsked.waits == [60]


def test_a_link_refused_for_want_of_the_proof_once_is_asked_again_and_links(neuron, central):
    central.forgot = {0}
    neuron.authWithCentral()
    run(neuron)
    assert len(central.posts) == 2 and neuron.linkedWalletAddress == '0xW'


@pytest.mark.parametrize('refusal', [
    'the link is older than the one held for this alias',
    'this alias is a wallet with aliases of its own',
    "the wallet conflicts with another peer's keys",
    NO_PROOF + 'the signature is not by this alias'])
def test_a_link_refused_for_good_is_not_asked_again_and_it_says_so(neuron, central, caplog, capfd, refusal):
    central.refusal = refusal
    neuron.authWithCentral()
    assert neuron.threads == [] and len(central.posts) == 1
    out, err = capfd.readouterr()
    said = caplog.text + out + err
    assert refusal in said and 'not trying again' in said


def test_a_409_is_not_asked_again_and_it_says_so(neuron, central, caplog, capfd):
    central.statuses = {0: 409}
    neuron.authWithCentral()
    assert neuron.threads == [] and len(central.posts) == 1
    out, err = capfd.readouterr()
    assert 'not trying again' in caplog.text + out + err


def test_a_409_ends_the_asking_that_no_answer_began(neuron, central):
    central.statuses = {0: None, 1: 409}
    neuron.authWithCentral()
    run(neuron)
    assert len(central.posts) == 2


def test_linked_at_first_asks_nothing_more(neuron, central):
    neuron.authWithCentral()
    assert neuron.threads == [] and len(central.posts) == 1 and neuron.linkedWalletAddress == '0xW'


def test_no_answer_and_other_refusals_are_asked_again_spaced_out(neuron, central):
    central.statuses = {0: None, 1: 500, 2: 429, 3: 400, 4: 401, 5: 502}
    neuron.authWithCentral()
    run(neuron)
    assert len(central.posts) == 7 and neuron.linkedWalletAddress == '0xW'
    assert neuron._registerAsked.waits == [60, 90, 135, 202.5, 303.75, 455.625]


def test_the_waits_grow_to_six_hours_and_no_further(neuron, central):
    central.statuses = {n: 503 for n in range(20)}
    neuron.authWithCentral()
    run(neuron)
    assert max(neuron._registerAsked.waits) == neuron._registerAsked.waits[-1] == 6 * 60 * 60


# the unlock ###############################################################


@pytest.mark.parametrize('fault', ['challenge', 'forgot'])
def test_an_unlock_refused_for_want_of_the_proof_is_asked_again_and_links(neuron, central, unlocked, fault):
    if fault == 'challenge':
        central.down = 1
    else:
        central.forgot = {0}
    unlock(neuron, unlocked)
    assert central.links == {} and len(central.posts) == 1
    unlocked.closeWallet()              # the retry needs no unlocked wallet
    run(neuron)
    assert len(central.posts) == 2 and neuron.linkedWalletAddress == '0xW'


def test_an_unlock_neither_try_of_which_was_answered_is_asked_again(neuron, central, unlocked):
    central.statuses = {0: 503, 1: None}
    unlock(neuron, unlocked)
    run(neuron)
    assert len(central.posts) == 3 and neuron.linkedWalletAddress == '0xW'


def test_an_unlock_refused_with_a_401_is_asked_again(neuron, central, unlocked):
    central.statuses = {0: 401}
    unlock(neuron, unlocked)
    run(neuron)
    assert neuron.linkedWalletAddress == '0xW'


@pytest.mark.parametrize('statuses, refusal', [
    ({}, None), ({0: 409}, None), ({}, 'the link is older than the one held for this alias')],
    ids=['linked', '409', 'refused for good'])
def test_an_unlock_linked_or_refused_for_good_asks_nothing_more(neuron, central, unlocked, statuses, refusal):
    central.statuses, central.refusal = statuses, refusal
    unlock(neuron, unlocked)
    assert neuron.threads == [] and len(central.posts) == 1


# a separate on-chain alias ################################################


def test_a_start_makes_an_unmade_onchain_link_and_keeps_the_pick_on_it(neuron, central, unlocked, onchain):
    """checkin reports the alias for the contract too: the on-chain alias's own register follows it
    at the start, as a restart must, the wallet locked."""
    unlocked.closeWallet()
    neuron.authWithCentral()
    assert who(central) == [('offchain,onchain', True), ('onchain', True)]
    assert central.pick == onchain and onchain in central.links and neuron.threads == []


def test_every_ask_again_registers_the_onchain_alias_after_the_alias(neuron, central, unlocked, onchain):
    central.down = 1
    neuron.authWithCentral()
    run(neuron)
    assert who(central) == [('offchain,onchain', False), ('onchain', True),
                            ('offchain,onchain', True), ('onchain', True)]
    assert central.pick == onchain and onchain in central.links


def test_every_register_of_the_start_and_its_asking_again_proves_the_nostr_key(
        neuron, central, unlocked, onchain):
    central.statuses = {0: None}
    neuron.authWithCentral()
    run(neuron)
    assert {p['alias-pubkey'] for p in central.posts} == {unlocked.alias.pubkey, onchain}
    assert proofs(central) == [NOSTR_PUBKEY] * len(central.posts)


def test_under_a_satorilib_from_before_the_retry_rule_the_registers_still_go_through(
        neuron, central, unlocked, onchain, monkeypatch):
    """The image copies satorilib from the checkout beside the neuron's."""
    import satorilib.server.server
    monkeypatch.delattr(satorilib.server.server, 'registerRetry')
    assert unlock(neuron, unlocked)['success']
    assert neuron._registerOnchainWithCentral()
    assert neuron.threads == [] and len(central.posts) == 3


def test_an_unlock_whose_onchain_link_alone_was_refused_for_want_of_the_proof_is_asked_again(
        neuron, central, unlocked, onchain):
    central.forgot = {1}
    unlock(neuron, unlocked)
    assert list(central.links) == [unlocked.alias.pubkey]
    unlocked.closeWallet()
    run(neuron)
    assert onchain in central.links and central.pick == onchain
    assert [p['alias-pubkey'] for p in central.posts[2:]] == [unlocked.alias.pubkey, onchain]


@pytest.mark.parametrize('status', [None, 503, 401], ids=['no answer', '503', '401'])
def test_an_onchain_register_not_taken_is_asked_again_after_the_alias(neuron, central, unlocked, onchain, status):
    central.statuses = {1: status}              # the start's on-chain one
    neuron.authWithCentral()
    run(neuron)
    assert [p['alias-scoring'] for p in central.posts] == ['offchain,onchain', 'onchain'] * 2
    assert central.pick == onchain and onchain in central.links


@pytest.mark.parametrize('statuses, asks', [({1: 409}, 0), ({0: None, 3: 409}, 1)],
                         ids=['at the start', 'asked again'])
def test_an_onchain_register_refused_for_good_ends_the_asking_and_says_so(
        neuron, central, unlocked, onchain, caplog, capfd, statuses, asks):
    central.statuses = statuses
    neuron.authWithCentral()
    assert len(neuron.threads) == asks
    if asks:
        run(neuron)
    assert len(central.posts) == 2 + 2 * asks
    out, err = capfd.readouterr()
    assert 'of the on-chain alias: not trying again' in caplog.text + out + err


@pytest.mark.parametrize('text', [f'privateKey: *{ONCHAIN_KEY}\n', f'privateKey: [{ONCHAIN_KEY}\n'],
                         ids=['an unknown YAML alias', 'unclosed'])
def test_an_unreadable_onchain_key_is_not_said(neuron, central, unlocked, keys, caplog, capfd, text):
    caplog.set_level(logging.DEBUG)
    (keys / 'onchain-alias.yaml').write_text(text)
    central.statuses = {0: None}
    neuron.authWithCentral()
    run(neuron)
    assert unlocked.ensureOnchainLink() is None
    out, err = capfd.readouterr()
    assert ONCHAIN_KEY[2:18] not in caplog.text + out + err


# one thread ###############################################################


def test_one_thread_asks_and_a_new_reason_counts_from_a_minute_again(neuron, central):
    central.statuses = {0: None, 1: None, 2: None}
    neuron.authWithCentral()
    neuron.registerAgain()
    assert len(neuron.threads) == 1
    neuron._registerAsked.clear()
    neuron._registerAsked.ask_at = {2}      # an unlock arrives in the third wait
    run(neuron)
    assert neuron._registerAsked.waits == [60, 90, 135, 60]


def test_a_reason_that_comes_during_the_last_ask_is_not_lost(neuron, central):
    central.statuses = {0: None}
    neuron.authWithCentral()

    def unlock_meanwhile():
        central.during = None
        neuron.registerAgain()
    central.during = unlock_meanwhile
    run(neuron)
    assert len(central.posts) == 3 and neuron._registerAsked.waits == [60, 90, 60]


def test_after_the_thread_has_ended_a_new_one_starts(neuron, central):
    central.statuses = {0: None}
    neuron.authWithCentral()
    run(neuron)
    neuron.registerAgain()
    run(neuron)
