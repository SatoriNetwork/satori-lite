"""Registering with central at the start: central being down does not hold the
start, and the registration is tried again until central takes it."""
import types

from tests.neuron_start import start

StartupDag = start.StartupDag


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
    fake._registerWithCentral = lambda: StartupDag._registerWithCentral(fake)
    fake._registerUntilTaken = lambda: StartupDag._registerUntilTaken(fake)
    return fake


def test_a_registration_central_took_is_not_tried_again(monkeypatch):
    monkeypatch.setattr(start, 'readWalletLink', lambda: None)
    fake = _neuron([{'registered': True, 'walletAddress': '0xabc'}])
    threads = []
    monkeypatch.setattr(start.threading, 'Thread', lambda **kw: threads.append(kw) or types.SimpleNamespace(start=lambda: None))
    StartupDag.authWithCentral(fake)
    assert len(fake.asked) == 1 and threads == [] and fake.linkedWalletAddress == '0xabc'


def test_with_central_down_the_start_goes_on_and_the_registration_is_tried_until_taken(monkeypatch):
    monkeypatch.setattr(start, 'readWalletLink', lambda: None)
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
