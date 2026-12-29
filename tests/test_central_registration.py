"""Registering with central at the start: central being down does not hold the
start, and the registration is tried again until central takes it. It is handed
the Nostr key's secret, so satorilib can prove the key to central; the secret is
read once, with the key, as the neuron starts."""
import base64
import logging
import threading
import types
from unittest.mock import MagicMock, patch

import pytest
import yaml
from nostr_sdk import Event, Keys

from tests.neuron_start import start

StartupDag = start.StartupDag

SECRET = '5e' * 32


@pytest.fixture(autouse=True)
def keys(tmp_path, monkeypatch):
    """This neuron's keys folder: nostr.yaml as _initNostrKeys writes it."""
    monkeypatch.setattr(start.config, 'keysPath', lambda name: str(tmp_path / name))
    monkeypatch.setattr(start, 'readWalletLink', lambda: None)
    (tmp_path / 'nostr.yaml').write_text(yaml.dump({'pubkey_hex': 'a' * 64, 'secret_hex': SECRET}))
    return tmp_path


def _neuron(answers):
    """A neuron whose central gives these answers to checkin, in order."""
    asked = []

    def checkin(**kwargs):
        asked.append(kwargs)
        answer = answers[min(len(asked), len(answers)) - 1]
        if isinstance(answer, Exception):
            raise answer
        return answer

    fake = types.SimpleNamespace(
        server=types.SimpleNamespace(checkin=checkin),
        nostrPubkey='a' * 64, nostrSecret=SECRET, linkedWalletAddress=None, asked=asked,
        _registerLock=threading.Lock(), _registerThread=None)
    fake.waits = []
    fake._registerAsked = types.SimpleNamespace(
        wait=lambda seconds: fake.waits.append(seconds), set=lambda: None, clear=lambda: None, is_set=lambda: False)
    fake.registerAgain = lambda: StartupDag.registerAgain(fake)
    fake._registerBoth = lambda: StartupDag._registerBoth(fake)
    fake._registerOnchainWithCentral = lambda: True     # no separate on-chain alias: test_register_again.py
    fake._registerWithCentral = lambda: StartupDag._registerWithCentral(fake)
    fake._registerUntilTaken = lambda: StartupDag._registerUntilTaken(fake)
    return fake


def test_an_older_satorilib_takes_the_registration_without_the_secret():
    """Its checkin has no nostrSecret: the image copies satorilib from the checkout beside the neuron's."""
    asked = []

    def checkin(walletLink=None, nostrPubkey=None, version=None):
        asked.append(nostrPubkey)
        return {'registered': True, 'walletAddress': '0xabc'}

    fake = _neuron([])
    fake.server = types.SimpleNamespace(checkin=checkin)
    assert StartupDag._registerWithCentral(fake)
    assert asked == ['a' * 64] and fake.linkedWalletAddress == '0xabc'


def _started(monkeypatch):
    """A neuron as its own __init__ makes it, without what starts a thread or opens a database or a wallet."""
    monkeypatch.setattr(start.config, 'get', lambda *a, **k: {'disable restart': True})
    monkeypatch.setattr(start, 'LocalRelayManager', lambda neuron: None)
    monkeypatch.setattr(StartupDag, 'getUiPort', staticmethod(lambda: 0))
    monkeypatch.setattr(StartupDag, '_initNetworkDB', lambda self: None)
    monkeypatch.setattr(StartupDag, 'setupWalletManager', lambda self: None)
    monkeypatch.setattr(start.threading, 'Thread', lambda **kw: types.SimpleNamespace(start=lambda: None))
    neuron = object.__new__(StartupDag)     # not StartupDag(): that keeps one instance for every test
    neuron.__init__()
    neuron._startBasePredictLoop = lambda: None
    return neuron


def _write(keys, nostr):
    (keys / 'nostr.yaml').write_text(yaml.dump(
        {'pubkey_hex': nostr.public_key().to_hex(), 'secret_hex': nostr.secret_key().to_hex()}))


def _proven_key(post):
    """The key a register's post names, its proof verified as that key's."""
    headers = post.call_args.kwargs['headers']
    event = Event.from_json(base64.b64decode(headers['Authorization'].removeprefix('Nostr ')).decode())
    assert event.verify() and event.author().to_hex() == headers['nostr-pubkey']
    return headers['nostr-pubkey']


def test_nostr_yaml_changed_after_the_start_every_proof_is_still_by_the_named_key(keys, monkeypatch, client_instance):
    import web.routes as routes
    named, other = Keys.generate(), Keys.generate()
    _write(keys, named)
    neuron = _started(monkeypatch)
    _write(keys, other)     # restored from a backup, or edited, while the neuron runs
    neuron.server = client_instance
    answer = MagicMock(status_code=200, ok=True)
    answer.json.return_value = {'success': True, 'challenge': 'c1'}
    manager = MagicMock(alias=client_instance.alias, walletLink=None, onchainAlias=None)
    manager.ensureWalletLink.return_value = None
    with patch('requests.get', return_value=answer), patch('requests.post', return_value=answer) as post:
        assert neuron._registerWithCentral()                        # the register at the start
        assert _proven_key(post) == named.public_key().to_hex()
        monkeypatch.setattr(routes, 'get_startup', lambda: neuron)  # the web app's register
        assert routes.ensure_peer_registered(types.SimpleNamespace(config={}), manager, max_retries=1)
        assert post.call_count == 2 and _proven_key(post) == named.public_key().to_hex()
    neuron.startNetworkClient()
    assert neuron._networkSecretHex == named.secret_key().to_hex()


@pytest.mark.parametrize('nostrYaml', [None, ''], ids=['no file', 'empty file'])
def test_a_new_install_has_the_secret_of_the_key_it_made(keys, monkeypatch, nostrYaml):
    if nostrYaml is None:
        (keys / 'nostr.yaml').unlink()
    else:
        (keys / 'nostr.yaml').write_text(nostrYaml)
    neuron = _started(monkeypatch)
    assert Keys.parse(neuron.nostrSecret).public_key().to_hex() == neuron.nostrPubkey
    assert yaml.safe_load((keys / 'nostr.yaml').read_text()) == {
        'pubkey_hex': neuron.nostrPubkey, 'secret_hex': neuron.nostrSecret}


@pytest.mark.parametrize('nostrYaml, why', [
    (f'secret_hex: *{SECRET}\n', 'Network client not started: missing keys'),
    ('pubkey_hex: only\n', 'Nostr secret key is empty')], ids=['not YAML', 'no secret'])
def test_a_secret_that_cannot_be_read_costs_no_registration_and_is_not_said(
        keys, monkeypatch, caplog, capfd, nostrYaml, why):
    caplog.set_level(logging.DEBUG)
    (keys / 'nostr.yaml').write_text(nostrYaml)
    neuron = _started(monkeypatch)
    asked = []
    neuron.server = types.SimpleNamespace(
        checkin=lambda **kw: asked.append(kw) or {'registered': True, 'walletAddress': None})
    assert neuron._registerWithCentral() and asked[0]['nostrSecret'] is None
    neuron.startNetworkClient()
    assert not hasattr(neuron, '_networkSecretHex')     # what the rest reads as: the network client is up
    out, err = capfd.readouterr()
    heard = caplog.text + out + err
    assert why in heard and SECRET[:16] not in heard


def test_a_registration_central_took_is_not_tried_again(monkeypatch):
    fake = _neuron([{'registered': True, 'walletAddress': '0xabc'}])
    threads = []
    monkeypatch.setattr(start.threading, 'Thread', lambda **kw: threads.append(kw) or types.SimpleNamespace(start=lambda: None))
    StartupDag.authWithCentral(fake)
    assert len(fake.asked) == 1 and threads == [] and fake.linkedWalletAddress == '0xabc'


def test_with_central_down_the_start_goes_on_and_the_registration_is_tried_until_taken(monkeypatch):
    fake = _neuron([
        {'registered': False, 'walletAddress': None},     # central unreachable
        OSError('still down'),
        {'registered': True, 'walletAddress': '0xabc'}])
    started = []

    class Thread:
        def __init__(self, target, daemon):
            self.target = target

        def start(self):
            started.append(self.target)
    monkeypatch.setattr(start.threading, 'Thread', Thread)

    StartupDag.authWithCentral(fake)          # returns at once
    assert len(fake.asked) == 1 and len(started) == 1 and fake.linkedWalletAddress is None
    started[0]()                              # what the background thread does
    assert len(fake.asked) == 3 and fake.linkedWalletAddress == '0xabc'
    assert fake.waits == [60, 90]


def test_publishing_says_whether_the_value_was_taken():
    """publishObservation hands the value to the network loop: with no loop
    it says so (the route answers 503 instead of success)."""
    fake = types.SimpleNamespace()
    assert StartupDag.publishObservation(fake, 'rain', 3) is False      # no keys yet
    fake._networkSecretHex = 'k'
    fake._networkLoop = None
    assert StartupDag.publishObservation(fake, 'rain', 3) is False      # no loop
