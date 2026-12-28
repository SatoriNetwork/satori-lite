"""The neuron's local relay: the files its embedded strfry runs on, and the
settings page that shows its state."""
import json
import os
import re
import subprocess
import urllib.request
import pytest
from unittest.mock import patch

from satorineuron.relay_manager import LocalRelayManager
from web import routes
from web.app import create_app


class DummyStartup:
    uiPort = 24601
    nostrPubkey = 'f89e11d67850764c3d7a4a2c3c81e0ec4b06aef83e74bce70df5c277d0547c74'
    ingestPubkey = None

    class RelayStub:
        @staticmethod
        def status():
            return {
                'desired_mode': 'off',
                'running_mode': 'off',
                'running': False,
                'public_port': 7777,
                'private_port': 7171,
                'public_host': 'testnet.satorinet.io',
                'private_host': 'relay.testnet.satorinet.io',
                'last_event_at': '2026-03-24T11:00:00Z',
                'last_health_check_at': '2026-03-24T11:01:00Z',
                'containers': {
                    'public': {'strfry': {'status': 'stopped', 'ports': {}, 'health': None}},
                    'private': {'strfry': {'status': 'stopped', 'ports': {}, 'health': None}},
                },
                'port_conflicts': {'public': None, 'private': None},
            }

    localRelay = RelayStub()


class DummyWallet:
    isDecrypted = True


class DummyWalletManager:
    wallet = DummyWallet()


def test_public_strfry_conf_listens_on_the_public_port():
    manager = LocalRelayManager(DummyStartup())
    conf = manager._render_strfry_conf('public', 'Relay', 'Desc')
    assert 'port = 7777' in conf


# ── The public relay stores Satori's events only ─────────────────────

# What Satori's programs write to a relay. 34600-34610 and 25050: satorilib's satori_nostr.models; 10002: a neuron's
# relay list; 34620-34624: Satori GO's notes.
SATORI_KINDS = (10002, 25050, 34600, 34601, 34602, 34603, 34609, 34610, 34620, 34621, 34622, 34623, 34624)


def _public_relay(tmp_path, monkeypatch):
    """The plugin the public relay's conf names, as the manager writes it, and a way to feed it lines as strfry does:
    one process, a line a request. Returns its answers."""
    monkeypatch.setattr(LocalRelayManager, '_mode_dir', lambda self, mode: tmp_path / mode)
    LocalRelayManager(DummyStartup())._write_mode_assets('public')
    conf = (tmp_path / 'public' / 'strfry.conf').read_text()
    plugin = re.search(r'plugin = "(.+)"', conf).group(1)
    assert plugin == str(tmp_path / 'public' / 'write-policy.py')
    assert os.access(plugin, os.X_OK)

    def feed(*lines):
        ran = subprocess.run([plugin], input=''.join(line + '\n' for line in lines),
                             capture_output=True, text=True, timeout=30)
        assert ran.returncode == 0, ran.stderr
        return [json.loads(answer) for answer in ran.stdout.splitlines()]
    return feed


def _new(event_id, kind, source='IP4', pubkey='0' * 64):
    event = {'id': event_id, 'pubkey': pubkey, 'kind': kind, 'tags': [['d', 'a-stream']]}
    return json.dumps({'type': 'new', 'event': event, 'sourceType': source})


def test_the_public_relay_takes_a_strangers_event_of_each_satori_kind(tmp_path, monkeypatch):
    feed = _public_relay(tmp_path, monkeypatch)
    answers = feed(*(_new(str(kind), kind) for kind in SATORI_KINDS))
    assert answers == [{'id': str(kind), 'action': 'accept'} for kind in SATORI_KINDS]


def test_every_kind_satorilib_names_is_one_the_public_relay_takes(tmp_path, monkeypatch):
    """A kind added to satorilib and not to the policy would be refused on every public relay."""
    from satorilib.satori_nostr import models
    named = {value for name, value in vars(models).items() if name.startswith('KIND_')}
    assert named and named <= set(SATORI_KINDS)


def test_the_public_relay_refuses_every_other_kind_and_says_why(tmp_path, monkeypatch):
    feed = _public_relay(tmp_path, monkeypatch)
    kinds = (0, 1, 3, 4, 5, 6, 7, 1059, 27235, 30023, 30078, 34599, 34604, 34625)
    answers = feed(*(_new(str(kind), kind) for kind in kinds))
    assert answers == [{'id': str(kind), 'action': 'reject',
                        'msg': f'blocked: this relay stores only Satori Network events, not kind {kind}'}
                       for kind in kinds]


def test_no_key_and_no_source_gets_another_kind_into_the_public_relay(tmp_path, monkeypatch):
    feed = _public_relay(tmp_path, monkeypatch)
    answers = feed(*(_new(source, 1, source=source) for source in ('IP6', 'Stream', 'Import', 'Sync')),
                   _new('owner', 1, pubkey=DummyStartup.nostrPubkey))
    assert [answer['action'] for answer in answers] == ['reject'] * 5


def test_a_line_the_public_policy_cannot_read_lets_nothing_in_and_stops_nothing(tmp_path, monkeypatch):
    feed = _public_relay(tmp_path, monkeypatch)
    answers = feed('not json', '[1, 2]', '{"type": "new"}', '{"type": "new", "event": {"kind": 34601}}',
                   _new('no-kind', None), _new('text', '34601'), _new('list', [34601]), _new('next', 34601))
    assert [(answer['id'], answer['action']) for answer in answers] == [
        ('no-kind', 'reject'), ('text', 'reject'), ('list', 'reject'), ('next', 'accept')]


def test_private_relay_runs_the_policy_written_beside_its_conf(tmp_path, monkeypatch):
    """The private relay's conf names, as strfry's write policy plugin, the
    file the manager writes in the mode's folder; run as strfry runs it, it
    takes the owner's events and refuses a stranger's stream."""
    monkeypatch.setattr(LocalRelayManager, '_mode_dir', lambda self, mode: tmp_path / mode)
    LocalRelayManager(DummyStartup())._write_mode_assets('private')
    conf = (tmp_path / 'private' / 'strfry.conf').read_text()
    plugin = re.search(r'plugin = "(.+)"', conf).group(1)
    assert plugin == str(tmp_path / 'private' / 'write-policy.py')
    assert os.access(plugin, os.X_OK)

    def answer_to(pubkey):
        event = {'id': 'e1', 'pubkey': pubkey, 'kind': 34600, 'tags': [['d', 'a-stream']]}
        ran = subprocess.run(
            [plugin], input=json.dumps({'type': 'new', 'event': event, 'sourceType': 'IP4'}) + '\n',
            capture_output=True, text=True, timeout=30)
        return json.loads(ran.stdout)['action']

    assert answer_to(DummyStartup.nostrPubkey) == 'accept'
    assert answer_to('0' * 64) == 'reject'


def test_private_policy_contains_owner_pubkey_and_owned_stream_guard():
    manager = LocalRelayManager(DummyStartup())
    policy = manager._render_private_policy(DummyStartup.nostrPubkey)
    assert DummyStartup.nostrPubkey in policy
    assert 'foreign prediction for owned source stream' in policy
    assert 'foreign prediction does not target an owned source stream' in policy
    assert 'foreign pubkey may not publish non-prediction streams' in policy


def test_settings_page_shows_the_local_relay_as_its_manager_reports_it():
    """/settings shows a logged-in session the local relay's state from the
    manager's status: the ports, the advertised hosts and the URLs made of
    them, the last event and the last health check."""
    client = create_app(testing=True).test_client()
    with client.session_transaction() as sess:
        sess['session_id'] = 'test-session'
        sess['wallet_open'] = True
    with patch.dict(routes._session_wallets, {'test-session': DummyWalletManager()}), \
            patch.object(routes, 'get_startup', return_value=DummyStartup()):
        resp = client.get('/settings')
    assert resp.status_code == 200
    page = resp.get_data(as_text=True)
    for shown in (
            f'id="relayNostrPubkey">{DummyStartup.nostrPubkey}<',
            'id="relayPublicPortInput" value="7777"',
            'id="relayPrivatePortInput" value="7171"',
            'id="relayPublicHostInput" value="testnet.satorinet.io"',
            'id="relayPrivateHostInput" value="relay.testnet.satorinet.io"',
            'id="relayPublicUrl">ws://testnet.satorinet.io:7777<',
            'id="relayPrivateUrl">ws://relay.testnet.satorinet.io:7171<',
            'id="relayLastEvent">2026-03-24T11:00:00Z<',
            'id="relayLastHealth">2026-03-24T11:01:00Z<'):
        assert shown in page
    assert 'Docker' not in page


def test_status_names_no_docker(tmp_path, monkeypatch):
    """The relay is a strfry process inside the neuron, so the status the
    settings page reads says nothing of Docker."""
    monkeypatch.setattr(LocalRelayManager, '_mode_dir', lambda self, mode: tmp_path / mode)
    status = LocalRelayManager(DummyStartup()).status()
    assert status['running'] is False
    assert [key for key in status if 'docker' in key] == []


def test_a_relay_that_has_exited_is_not_alive(tmp_path):
    """A process this one started stays a zombie until waited for, and a
    zombie answers a signal: it counted as running, and stopping it waited
    its full eight seconds."""
    import sys
    import time
    child = subprocess.Popen([sys.executable, '-c', 'pass'])
    pid = child.pid
    deadline = time.time() + 5
    while time.time() < deadline and LocalRelayManager._is_process_alive(pid):
        time.sleep(0.05)
    assert not LocalRelayManager._is_process_alive(pid)


def test_saving_the_mode_that_runs_already_restarts_the_relay(tmp_path, monkeypatch):
    """The running relay holds the port the new one binds: without stopping it
    first the save reported "cannot bind to port" beside a healthy relay."""
    monkeypatch.setattr(LocalRelayManager, '_mode_dir', lambda self, mode: tmp_path / mode)
    manager = LocalRelayManager(DummyStartup())
    steps = []
    monkeypatch.setattr(manager, 'desired_mode', lambda: 'public')
    monkeypatch.setattr(manager, '_refresh_ports', lambda: None)
    monkeypatch.setattr(manager, '_port_conflicts', lambda: {'public': None, 'private': None})
    monkeypatch.setattr(manager, '_stop_mode_process', lambda mode: steps.append(('stop', mode)))
    monkeypatch.setattr(manager, '_write_mode_assets', lambda mode: steps.append(('write', mode)))
    monkeypatch.setattr(manager, '_start_mode_process', lambda mode: steps.append(('start', mode)))
    monkeypatch.setattr(manager, 'status', lambda: {'running': True})
    manager._ensure_state_locked()
    assert steps == [('stop', 'private'), ('stop', 'public'), ('write', 'public'), ('start', 'public')]


# ── Ingest's key (central ingest/SPEC.md part 4, 6) ─────────────────

INGEST_KEY = 'ab' * 32


class IngestStartup(DummyStartup):
    ingestPubkey = INGEST_KEY


def _policy_of(tmp_path, monkeypatch, startup):
    """The private relay's policy as the manager writes it for `startup`, and a way to run it as strfry does."""
    monkeypatch.setattr(LocalRelayManager, '_mode_dir', lambda self, mode: tmp_path / mode)
    LocalRelayManager(startup)._write_mode_assets('private')
    plugin = str(tmp_path / 'private' / 'write-policy.py')

    def answer_to(pubkey, kind=34601, source='IP4', tags=(('d', 'a-label'),)):
        event = {'id': 'e1', 'pubkey': pubkey, 'kind': kind, 'tags': [list(t) for t in tags]}
        ran = subprocess.run(
            [plugin], input=json.dumps({'type': 'new', 'event': event, 'sourceType': source}) + '\n',
            capture_output=True, text=True, timeout=30)
        return json.loads(ran.stdout)['action']
    return answer_to


def test_the_private_relay_admits_ingests_observation_from_ingests_key(tmp_path, monkeypatch):
    answer_to = _policy_of(tmp_path, monkeypatch, IngestStartup())
    assert answer_to(INGEST_KEY, 34601) == 'accept'


def test_and_nothing_else_of_ingests_key(tmp_path, monkeypatch):
    answer_to = _policy_of(tmp_path, monkeypatch, IngestStartup())
    for kind in (34600, 10002, 1, 0, 30078):
        assert answer_to(INGEST_KEY, kind) == 'reject', kind
    # a relay sync does not bring in what a client could not post
    assert answer_to(INGEST_KEY, 1, source='Sync') == 'reject'


def test_kind_34601_of_a_stranger_is_still_refused(tmp_path, monkeypatch):
    answer_to = _policy_of(tmp_path, monkeypatch, IngestStartup())
    assert answer_to('0' * 64, 34601) == 'reject'
    assert answer_to('cd' * 32, 34601) == 'reject'


def test_the_owner_and_the_rest_of_the_policy_are_as_they_were(tmp_path, monkeypatch):
    answer_to = _policy_of(tmp_path, monkeypatch, IngestStartup())
    assert answer_to(DummyStartup.nostrPubkey, 34600) == 'accept'
    assert answer_to('0' * 64, 10002) == 'accept'                       # the relay list is allowed
    assert answer_to('0' * 64, 1, source='Sync') == 'accept'            # relay-to-relay sync


def test_with_no_key_of_ingests_known_kind_34601_is_refused_of_anyone(tmp_path, monkeypatch):
    answer_to = _policy_of(tmp_path, monkeypatch, DummyStartup())
    assert answer_to(INGEST_KEY, 34601) == 'reject'
    assert answer_to(DummyStartup.nostrPubkey, 34601) == 'accept'


def test_ingests_key_is_in_the_policy_as_the_manager_was_given_it():
    manager = LocalRelayManager(DummyStartup())
    policy = manager._render_private_policy(DummyStartup.nostrPubkey, INGEST_KEY.upper())
    assert INGEST_KEY in policy
    compile(manager._render_private_policy(DummyStartup.nostrPubkey), 'policy', 'exec')
    compile(policy, 'policy', 'exec')


def test_a_key_of_ingests_that_arrives_later_is_in_the_next_policy_written(tmp_path, monkeypatch):
    startup = DummyStartup()
    monkeypatch.setattr(LocalRelayManager, '_mode_dir', lambda self, mode: tmp_path / mode)
    manager = LocalRelayManager(startup)
    manager._write_mode_assets('private')
    assert INGEST_KEY not in (tmp_path / 'private' / 'write-policy.py').read_text()
    startup.ingestPubkey = INGEST_KEY
    manager._write_mode_assets('private')
    assert INGEST_KEY in (tmp_path / 'private' / 'write-policy.py').read_text()


def _alive_pid(tmp_path, monkeypatch, *modes, dead=()):
    """A manager whose given modes have a pid file: a real `sleep` child for each of `modes`, a finished process's for `dead`."""
    import sys
    monkeypatch.setattr(LocalRelayManager, '_mode_dir', lambda self, mode: tmp_path / mode)
    manager = LocalRelayManager(DummyStartup())
    children = []
    for mode in (*modes, *dead):
        manager._ensure_mode_dir(mode)
        child = subprocess.Popen([sys.executable, '-c', 'pass' if mode in dead else 'import time; time.sleep(60)'])
        children.append(child)
        if mode in dead:
            child.wait()
        manager._write_pid(mode, child.pid)
    return manager, children


def test_local_url_is_the_ws_address_of_the_relay_that_runs(tmp_path, monkeypatch):
    manager, children = _alive_pid(tmp_path, monkeypatch, 'public')
    try:
        assert manager.local_url() == f'ws://127.0.0.1:{manager.default_public_port}'
    finally:
        for child in children:
            child.kill()
            child.wait()


def test_local_url_names_the_private_relay_when_both_run_as_status_does(tmp_path, monkeypatch):
    manager, children = _alive_pid(tmp_path, monkeypatch, 'public', 'private')
    try:
        assert manager.local_url() == f'ws://127.0.0.1:{manager.default_private_port}'
    finally:
        for child in children:
            child.kill()
            child.wait()


def test_local_url_is_none_with_no_relay_a_dead_pid_or_no_pid_file(tmp_path, monkeypatch):
    manager, children = _alive_pid(tmp_path, monkeypatch)
    assert manager.local_url() is None  # no pid files
    manager, children = _alive_pid(tmp_path, monkeypatch, dead=('private', 'public'))
    assert manager.local_url() is None  # a relay that exited


def test_local_url_does_not_probe_the_relay(tmp_path, monkeypatch):
    """It is asked on the event loop for each REQ: a pid check and nothing over the network."""
    manager, children = _alive_pid(tmp_path, monkeypatch, 'private')
    try:
        monkeypatch.setattr(LocalRelayManager, '_service_status', lambda self, mode: (_ for _ in ()).throw(AssertionError('probed')))
        monkeypatch.setattr(urllib.request, 'urlopen', lambda *a, **k: (_ for _ in ()).throw(AssertionError('probed')))
        assert manager.local_url() is not None
    finally:
        for child in children:
            child.kill()
            child.wait()


# ── A Wipe of the phone's location takes Ingest's events out of this relay ──

def _strfry(tmp_path, monkeypatch, exit_code=0):
    said = tmp_path / 'strfry-said'
    bin_ = tmp_path / 'strfry'
    bin_.write_text(f'#!/bin/sh\nfor a in "$@"; do echo "$a" >> {said}; done\necho "strfry error: no" >&2\nexit {exit_code}\n')
    bin_.chmod(0o755)
    monkeypatch.setattr('satorineuron.relay_manager.shutil.which', lambda name: str(bin_))
    manager = LocalRelayManager(DummyStartup())
    monkeypatch.setattr(manager, '_mode_dir', lambda mode: tmp_path / mode)
    return manager, said


def _database(tmp_path, mode):
    (tmp_path / mode / 'strfry-db').mkdir(parents=True)
    (tmp_path / mode / 'strfry-db' / 'data.mdb').write_bytes(b'x')


def test_delete_events_deletes_those_keys_from_each_relay_database(tmp_path, monkeypatch):
    manager, said = _strfry(tmp_path, monkeypatch)
    _database(tmp_path, 'private')
    (tmp_path / 'public' / 'strfry-db').mkdir(parents=True)     # turned on once, never held an event
    manager.delete_events({'bb', 'aa'})
    assert said.read_text().splitlines() == [
        f"--config={tmp_path / 'private' / 'strfry.conf'}", 'delete', '--filter={"authors": ["aa", "bb"]}']


def test_delete_events_with_no_relay_or_no_key_is_nothing_to_do(tmp_path, monkeypatch):
    manager, said = _strfry(tmp_path, monkeypatch, exit_code=1)
    manager.delete_events({'aa'})
    _database(tmp_path, 'private')
    manager.delete_events(set())                                # no key is not "every author"
    assert not said.exists()


def test_delete_events_that_fails_says_so(tmp_path, monkeypatch):
    manager, _ = _strfry(tmp_path, monkeypatch, exit_code=1)
    _database(tmp_path, 'private')
    with pytest.raises(RuntimeError, match='strfry error: no'):
        manager.delete_events({'aa'})
    monkeypatch.setattr('satorineuron.relay_manager.shutil.which', lambda name: None)
    monkeypatch.setattr('satorineuron.relay_manager.DEFAULT_STRFRY_BIN', str(tmp_path / 'none'))
    with pytest.raises(RuntimeError, match='strfry'):
        manager.delete_events({'aa'})
