"""Registering with central at the start: central being down does not hold the
start, and the registration is tried again until central takes it. It is handed
the Nostr key's secret, so satorilib can prove the key to central."""
import logging
import types

import pytest
import yaml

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
        nostrPubkey='a' * 64, linkedWalletAddress=None, asked=asked)
    fake._nostrSecret = lambda: StartupDag._nostrSecret(fake)
    fake._registerWithCentral = lambda: StartupDag._registerWithCentral(fake)
    fake._registerUntilTaken = lambda: StartupDag._registerUntilTaken(fake)
    return fake


def test_the_registration_is_handed_the_nostr_secret():
    fake = _neuron([{'registered': True, 'walletAddress': None}])
    assert StartupDag._registerWithCentral(fake)
    assert fake.asked[0]['nostrSecret'] == SECRET and fake.asked[0]['nostrPubkey'] == 'a' * 64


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


@pytest.mark.parametrize('nostrYaml', [None, f'secret_hex: *{SECRET}\n', 'pubkey_hex: only\n', ''],
                         ids=['no file', 'not YAML', 'no secret', 'empty'])
def test_a_secret_that_cannot_be_read_costs_no_registration_and_is_not_said(keys, caplog, capfd, nostrYaml):
    caplog.set_level(logging.DEBUG)
    if nostrYaml is None:
        (keys / 'nostr.yaml').unlink()
    else:
        (keys / 'nostr.yaml').write_text(nostrYaml)
    fake = _neuron([{'registered': True, 'walletAddress': None}])
    assert StartupDag._registerWithCentral(fake)
    assert fake.asked[0]['nostrSecret'] is None
    out, err = capfd.readouterr()
    assert SECRET[:16] not in caplog.text + out + err


def test_the_network_client_reads_the_same_secret(monkeypatch):
    started = []
    monkeypatch.setattr(start.threading, 'Thread', lambda **kw: types.SimpleNamespace(start=lambda: started.append(kw)))
    fake = _neuron([])
    fake._runNetworkClient = fake._startBasePredictLoop = lambda: None
    StartupDag.startNetworkClient(fake)
    assert fake._networkSecretHex == SECRET and len(started) == 1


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
    waits = []
    monkeypatch.setattr(start.time, 'sleep', waits.append)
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
    assert waits == [30, 45]


def test_publishing_says_whether_the_value_was_taken():
    """publishObservation hands the value to the network loop: with no loop
    it says so (the route answers 503 instead of success)."""
    fake = types.SimpleNamespace()
    assert StartupDag.publishObservation(fake, 'rain', 3) is False      # no keys yet
    fake._networkSecretHex = 'k'
    fake._networkLoop = None
    assert StartupDag.publishObservation(fake, 'rain', 3) is False      # no loop
