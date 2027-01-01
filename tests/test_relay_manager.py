"""The neuron's local relay: the files its embedded strfry runs on, and the
settings page that shows its state."""
import asyncio
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
import pytest
from unittest import mock
from unittest.mock import patch

from satorineuron import relay_manager
from satorineuron.relay_manager import LocalRelayManager
from tests.test_direct_links import end, keys, loop_of, neuron  # noqa: F401  (keys and neuron are fixtures)
from tests.test_direct_links_page import needs_node, run
from tests.test_network_pipeline import harness  # noqa: F401  (a fixture)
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


@pytest.mark.parametrize('ceiling, asked', [
    (524288, 131072),                 # docker's usual ceiling: the relay bundle's number
    (relay_manager.resource.RLIM_INFINITY, 131072),
    (4096, 4096),                     # a lower ceiling: strfry refuses to start on a limit past it
])
def test_the_relay_asks_for_the_open_files_of_a_node_a_connection(monkeypatch, ceiling, asked):
    """Left at docker's 1024 a relay takes no new connection once about 1,000 nodes hold one."""
    monkeypatch.setattr(relay_manager.resource, 'getrlimit', lambda what: (1024, ceiling))
    manager = LocalRelayManager(DummyStartup())
    for mode in ('public', 'private'):
        assert f'\n    nofiles = {asked}\n' in manager._render_strfry_conf(mode, 'Relay', 'Desc')


# ── The public relay stores Satori's events only ─────────────────────

# What Satori's programs write to a relay. 34600-34610 and 25050: satorilib's satori_nostr.models; 10002: a neuron's
# relay list; 34620-34624: Satori GO's notes.
SATORI_KINDS = (10002, 25050, 34600, 34601, 34602, 34603, 34609, 34610, 34620, 34621, 34622, 34623, 34624)


def _relay_policy(tmp_path, monkeypatch, mode='public'):
    """The plugin the mode's conf names, as the manager writes it, and a way to feed it lines as strfry does:
    one process, a line a request. Returns its answers."""
    monkeypatch.setattr(LocalRelayManager, '_mode_dir', lambda self, mode: tmp_path / mode)
    LocalRelayManager(DummyStartup())._write_mode_assets(mode)
    _store(tmp_path, 0, mode)       # strfry makes its store before it asks about an event
    conf = (tmp_path / mode / 'strfry.conf').read_text()
    plugin = re.search(r'plugin = "(.+)"', conf).group(1)
    assert plugin == str(tmp_path / mode / 'write-policy.py')
    assert os.access(plugin, os.X_OK)

    def feed(*lines):
        ran = subprocess.run([plugin], input=''.join(line + '\n' for line in lines),
                             capture_output=True, text=True, timeout=30)
        assert ran.returncode == 0, ran.stderr
        return [json.loads(answer) for answer in ran.stdout.splitlines()]
    return feed


def _store(tmp_path, size, mode='public'):
    """The mode's store, its file `size` bytes long, none of them on the disk."""
    with open(tmp_path / mode / 'strfry-db' / 'data.mdb', 'wb') as store:
        store.truncate(size)


def _new(event_id, kind, source='IP4', pubkey='0' * 64, d='a-stream'):
    event = {'id': event_id, 'pubkey': pubkey, 'kind': kind, 'tags': [['d', d]]}
    return json.dumps({'type': 'new', 'event': event, 'sourceType': source})


def test_the_public_relay_takes_a_strangers_event_of_each_satori_kind(tmp_path, monkeypatch):
    feed = _relay_policy(tmp_path, monkeypatch)
    answers = feed(*(_new(str(kind), kind) for kind in SATORI_KINDS))
    assert answers == [{'id': str(kind), 'action': 'accept'} for kind in SATORI_KINDS]


def test_every_kind_satorilib_names_is_one_the_public_relay_takes():
    """A kind added to satorilib and not to the policy would be refused on every public relay."""
    from satorilib.satori_nostr import models
    named = {value for name, value in vars(models).items() if name.startswith('KIND_')}
    assert named and named <= set(SATORI_KINDS)


def test_the_public_relay_refuses_every_other_kind_and_says_why(tmp_path, monkeypatch):
    feed = _relay_policy(tmp_path, monkeypatch)
    kinds = (0, 1, 3, 4, 5, 6, 7, 1059, 27235, 30023, 30078, 34599, 34604, 34625)
    answers = feed(*(_new(str(kind), kind) for kind in kinds))
    assert answers == [{'id': str(kind), 'action': 'reject',
                        'msg': f'blocked: this relay stores only Satori Network events, not kind {kind}'}
                       for kind in kinds]


def test_no_key_and_no_source_gets_another_kind_into_the_public_relay(tmp_path, monkeypatch):
    feed = _relay_policy(tmp_path, monkeypatch)
    answers = feed(*(_new(source, 1, source=source) for source in ('IP6', 'Stream', 'Import', 'Sync')),
                   _new('owner', 1, pubkey=DummyStartup.nostrPubkey))
    assert [answer['action'] for answer in answers] == ['reject'] * 5


def test_a_line_the_public_policy_cannot_read_lets_nothing_in_and_stops_nothing(tmp_path, monkeypatch):
    feed = _relay_policy(tmp_path, monkeypatch)
    answers = feed('not json', '[1, 2]', '{"type": "new"}', '{"type": "new", "event": {"kind": 34601}}',
                   _new('no-kind', None), _new('text', '34601'), _new('list', [34601]), _new('next', 34601))
    assert [(answer['id'], answer['action']) for answer in answers] == [
        ('no-kind', 'reject'), ('text', 'reject'), ('list', 'reject'), ('next', 'accept')]


def test_the_public_relay_runs_the_relay_bundles_policy(tmp_path, monkeypatch):
    """One write policy for every public Satori relay: the relay bundle's, which satorilib holds a copy of."""
    import satorilib
    _relay_policy(tmp_path, monkeypatch)
    assert ((tmp_path / 'public' / 'write-policy.py').read_text()
            == (Path(satorilib.__file__).parent / 'relay' / 'write-policy.py').read_text())


def test_a_full_public_relay_refuses_every_event_and_says_why(tmp_path, monkeypatch):
    """Full is the store's file at 15/16 of its cap, the conf's mapsize. At the cap's last page strfry itself stops,
    and nothing starts a node's relay again."""
    feed = _relay_policy(tmp_path, monkeypatch)
    cap = int(re.search(r'mapsize = (\d+)', (tmp_path / 'public' / 'strfry.conf').read_text()).group(1))
    events = [_new(str(kind), kind) for kind in SATORI_KINDS]
    _store(tmp_path, cap // 16 * 15 - 1)
    assert feed(*events) == [{'id': str(kind), 'action': 'accept'} for kind in SATORI_KINDS]
    _store(tmp_path, cap // 16 * 15)
    assert feed(*events) == [{'id': str(kind), 'action': 'reject', 'msg': "error: this relay's store is full"}
                             for kind in SATORI_KINDS]
    assert feed(_new('other', 1)) == [{'id': 'other', 'action': 'reject',
                                       'msg': 'blocked: this relay stores only Satori Network events, not kind 1'}]


def test_private_relay_runs_the_policy_written_beside_its_conf(tmp_path, monkeypatch):
    """The private relay's conf names, as strfry's write policy plugin, the
    file the manager writes in the mode's folder; run as strfry runs it, it
    takes the owner's events and refuses a stranger's stream."""
    feed = _relay_policy(tmp_path, monkeypatch, 'private')
    answers = feed(_new('mine', 34600, pubkey=DummyStartup.nostrPubkey), _new('theirs', 34600))
    assert [answer['action'] for answer in answers] == ['accept', 'reject']


def test_the_private_relay_takes_a_strangers_prediction_of_a_stream_its_owner_publishes(tmp_path, monkeypatch):
    """The policy asks strfry for one event of the owner's that announces the stream or carries its value, never for
    the whole store: here a strfry that answers a scan from three events it holds."""
    held = [{'pubkey': DummyStartup.nostrPubkey, 'kind': 34600, 'tags': [['d', 'a-stream']]},
            {'pubkey': 'cd' * 32, 'kind': 34601, 'tags': [['d', 'b-stream']]},
            {'pubkey': DummyStartup.nostrPubkey, 'kind': 1, 'tags': [['d', 'c-stream']]}]
    strfry = tmp_path / 'strfry'
    strfry.write_text(f"""#!{sys.executable}
import json, sys
assert sys.argv[1] == '--config={tmp_path / 'private' / 'strfry.conf'}' and sys.argv[2] == 'scan', sys.argv
wanted = json.loads(sys.argv[3])
assert wanted['limit'] == 1
for event in {held!r}:
    if event['pubkey'] in wanted['authors'] and event['kind'] in wanted['kinds'] and event['tags'][0][1] in wanted['#d']:
        print(json.dumps(event))
""")
    strfry.chmod(0o755)
    monkeypatch.setattr(relay_manager, 'DEFAULT_STRFRY_BIN', str(strfry))
    feed = _relay_policy(tmp_path, monkeypatch, 'private')
    answers = feed(_new('of-mine', 34601, d='a-stream_pred'), _new('of-anothers', 34601, d='b-stream_pred'),
                   _new('of-no-stream', 34601, d='c-stream_pred'), _new('a-stream', 34601))
    assert answers[0] == {'id': 'of-mine', 'action': 'accept'}
    assert [answer['action'] for answer in answers[1:]] == ['reject'] * 3
    for answer in answers[1:3]:
        assert answer['msg'].startswith('blocked: foreign prediction does not target an owned source stream (')
    assert answers[3]['msg'].startswith('blocked: foreign pubkey may not publish non-prediction streams (')


def test_a_line_the_private_policy_cannot_read_lets_nothing_in_and_stops_nothing(tmp_path, monkeypatch):
    feed = _relay_policy(tmp_path, monkeypatch, 'private')
    mine = DummyStartup.nostrPubkey
    answers = feed('not json', '[1, 2]', '{"type": "new"}', '{"type": "new", "event": {"kind": 34601}}',
                   json.dumps({'type': 'lookback', 'event': {'id': 'old', 'pubkey': mine}}),
                   _new('no-key', 34601, pubkey=None), _new('next', 34601, pubkey=mine))
    assert answers == [{'id': 'no-key', 'action': 'reject', 'msg': 'blocked: missing pubkey'},
                       {'id': 'next', 'action': 'accept'}]


def test_the_private_relays_policy_runs_the_relay_bundles_beside_it(tmp_path, monkeypatch):
    """Its loop and its full store are the bundle's, in a copy that reads the private relay's own conf."""
    import satorilib
    _relay_policy(tmp_path, monkeypatch, 'private')
    assert ((tmp_path / 'private' / 'bundle-policy.py').read_text()
            == (Path(satorilib.__file__).parent / 'relay' / 'write-policy.py').read_text())


def test_a_full_private_relay_refuses_what_it_took_and_says_why(tmp_path, monkeypatch):
    """It takes a relay list from any key, so a stranger who reaches its port can fill it: full as the public relay
    is, at 15/16 of its conf's mapsize, and it too stays up."""
    feed = _relay_policy(tmp_path, monkeypatch, 'private')
    cap = int(re.search(r'mapsize = (\d+)', (tmp_path / 'private' / 'strfry.conf').read_text()).group(1))
    taken = ('mine', 'a-list', 'synced')
    events = [_new('mine', 34600, pubkey=DummyStartup.nostrPubkey), _new('a-list', 10002), _new('synced', 1, source='Sync')]
    _store(tmp_path, cap // 16 * 15 - 1, 'private')
    assert feed(*events) == [{'id': event_id, 'action': 'accept'} for event_id in taken]
    _store(tmp_path, cap // 16 * 15, 'private')
    assert feed(*events) == [{'id': event_id, 'action': 'reject', 'msg': "error: this relay's store is full"}
                             for event_id in taken]
    assert feed(_new('theirs', 34600))[0]['msg'].startswith('blocked: foreign pubkey may not publish')


def _logged_in():
    client = create_app(testing=True).test_client()
    with client.session_transaction() as sess:
        sess['session_id'] = 'test-session'
        sess['wallet_open'] = True
    return client


def _settings_page():
    """/settings as a logged-in session gets it."""
    client = _logged_in()
    with patch.dict(routes._session_wallets, {'test-session': DummyWalletManager()}), \
            patch.object(routes, 'get_startup', return_value=DummyStartup()):
        resp = client.get('/settings')
    assert resp.status_code == 200
    return resp.get_data(as_text=True)


def test_settings_page_shows_the_local_relay_as_its_manager_reports_it():
    """/settings shows a logged-in session the local relay's state from the
    manager's status: the ports, the advertised hosts and the URLs made of
    them, the last event and the last health check."""
    page = _settings_page()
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
    _store(tmp_path, 0, 'private')      # strfry makes its store before it asks about an event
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


# The running relay is stopped for the delete: two processes must not have
# the database open at once (MDB_BAD_RSLOT kills the relay on a bind mount).

def _running_relay(tmp_path, monkeypatch, exit_code=0, start_error=None):
    """A manager whose private relay runs, and what was done to it, in the order done."""
    manager, said = _strfry(tmp_path, monkeypatch, exit_code=exit_code)
    _database(tmp_path, 'private')

    def note(step):
        with said.open('a') as out:     # the fake strfry writes its arguments here too
            out.write(step + '\n')

    def start(mode):
        note(f'start {mode}')
        if start_error:
            raise start_error
    monkeypatch.setattr(manager, '_stop_mode_process', lambda mode: note(f'stop {mode}') or True)
    monkeypatch.setattr(manager, '_start_mode_process', start)
    return manager, lambda: [line for line in said.read_text().splitlines() if not line.startswith('--')]


def test_delete_events_stops_the_running_relay_for_the_delete_and_starts_it_again(tmp_path, monkeypatch):
    manager, done = _running_relay(tmp_path, monkeypatch)
    assert manager.delete_events({'aa'}) is True        # a running relay was stopped for it
    assert done() == ['stop private', 'delete', 'start private']


def test_delete_events_leaves_a_relay_that_was_not_running_off(tmp_path, monkeypatch):
    manager, _ = _strfry(tmp_path, monkeypatch)
    _database(tmp_path, 'private')
    started = []
    monkeypatch.setattr(manager, '_start_mode_process', started.append)
    assert manager.delete_events({'aa'}) is False
    assert manager.delete_events(set()) is False
    assert started == []


@pytest.mark.parametrize('failure', ['exit', 'timeout'])
def test_delete_events_that_fails_starts_the_relay_again_and_says_so(tmp_path, monkeypatch, failure):
    manager, done = _running_relay(tmp_path, monkeypatch, exit_code=1)
    error, said = RuntimeError, 'strfry error: no'
    if failure == 'timeout':
        error, said = subprocess.TimeoutExpired, 'timed out'

        def time_out(args, **kwargs):
            raise subprocess.TimeoutExpired(args, kwargs['timeout'])
        monkeypatch.setattr('satorineuron.relay_manager.subprocess.run', time_out)
    with pytest.raises(error, match=said):
        manager.delete_events({'aa'})
    assert done()[-1] == 'start private'


def test_delete_events_with_a_relay_that_does_not_start_again_keeps_the_error_for_settings(tmp_path, monkeypatch):
    manager, done = _running_relay(tmp_path, monkeypatch, start_error=RuntimeError('cannot bind to port 7171'))
    assert manager.delete_events({'aa'}) is True        # the events are deleted: no raise
    assert done() == ['stop private', 'delete', 'start private']
    assert 'cannot bind to port 7171' in manager.status()['last_error']


def test_a_relay_that_does_not_start_again_does_not_hide_why_the_delete_failed(tmp_path, monkeypatch):
    manager, _ = _running_relay(tmp_path, monkeypatch, exit_code=1, start_error=RuntimeError('cannot bind'))
    with pytest.raises(RuntimeError, match='strfry error: no'):
        manager.delete_events({'aa'})
    assert 'cannot bind' in manager._last_error


# ── Its own public relay is in the neuron's list without being dialled ──
# Behind a host firewall or NAT a neuron cannot open its own published port while everyone else can: listing only what it
# had connected to, it left its own relay out, and nothing looked wrong.

HOST = '203.0.113.10'
OWN = f'ws://{HOST}:7777'
OTHER = 'ws://relay.example:7777'


@pytest.fixture
def relay_of(tmp_path, monkeypatch):
    """A manager with this config, and a real process standing in for each relay that runs (`dead`: one that has exited)."""
    started = []

    def make(mode='public', host=HOST, alive=('public',), dead=()):
        monkeypatch.setattr('satorineuron.relay_manager.config.get', lambda *a, **k: {
            'nostr relay mode': mode, 'nostr relay enabled': mode != 'off', 'nostr relay public host': host})
        manager, children = _alive_pid(tmp_path, monkeypatch, *alive, dead=dead)
        started.extend(children)
        return manager
    yield make
    for child in started:
        child.kill()
        child.wait()


def test_a_public_relay_with_a_host_that_runs_has_a_public_url(relay_of):
    assert relay_of().public_url() == OWN


def test_the_public_url_has_the_port_this_container_publishes(relay_of, monkeypatch):
    monkeypatch.setenv('SATORI_RELAY_PUBLIC_PORT', '7801')
    assert relay_of(host='relay.example.org').public_url() == 'ws://relay.example.org:7801'


@pytest.mark.parametrize('how', [
    {'mode': 'off'},
    {'mode': 'private', 'alive': ('private', 'public')},
    {'host': ''},
    {'alive': (), 'dead': ('public',)},
    {'alive': ('private',)},        # public is wanted and only the private one still runs
], ids=['off', 'private', 'no-host', 'dead', 'only-private-runs'])
def test_no_public_url_otherwise(relay_of, how):
    assert relay_of(**how).public_url() is None


@pytest.mark.parametrize('typed, url', [
    ('2001:db8::1', 'ws://[2001:db8::1]:7777'),
    ('[2001:db8::1]', 'ws://[2001:db8::1]:7777'),
    ('wss://[2001:db8::1]:7777', 'ws://[2001:db8::1]:7777'),
    ('ws://203.0.113.10:7777', OWN),            # as the box next door takes it
    ('203.0.113.10:7777', OWN),
    ('HTTPS://relay.example.org/', 'ws://relay.example.org:7777'),
    ('relay.example.org/nostr', 'ws://relay.example.org:7777'),
])
def test_the_public_url_is_made_of_the_host_in_what_was_typed(relay_of, typed, url):
    assert relay_of(host=typed).public_url() == url


NO_HOSTS = ['my relay', 'ws:/203.0.113.10', 'me@203.0.113.10', '2001:db8::zz', '[relay.example.org]', 'ws://',
            'YOUR_IP',     # an underscore is in no host name: the word to replace, left in a line pasted as printed
            'fe80::1%eth0', '[::1%"><img src=x>]', '::1%a\nplugin = x']   # after % ipaddress takes any text as a zone id


@pytest.mark.parametrize('typed', NO_HOSTS)
def test_an_entry_with_no_host_in_it_has_no_public_url(relay_of, typed):
    assert relay_of(host=typed).public_url() is None


def _saving(held, **hosts):
    """What a save from the Settings page with these hosts writes to the config `held`."""
    LocalRelayManager(DummyStartup()).persist_mode('public', **{'public_host': '', 'private_host': '', **hosts})
    return held


@pytest.mark.parametrize('field', ['public_host', 'private_host'])
def test_saving_an_entry_with_no_host_in_it_is_refused_and_says_why(neuron_config, field):
    with pytest.raises(ValueError) as refused:
        _saving(neuron_config, **{field: 'my relay'})
    assert str(refused.value) == ('"my relay" is not an IP address or a domain name. Enter only that in Advertised host / '
                                  'domain.')


def test_saving_a_blank_host_is_still_taken(neuron_config):
    assert _saving(neuron_config, public_host='  ')['nostr relay public host'] == ''


def test_the_host_alone_is_what_is_saved_and_so_what_the_page_shows(neuron_config):
    assert _saving(neuron_config, public_host=' ws://203.0.113.10:7777 ')['nostr relay public host'] == '203.0.113.10'


async def _published(neuron, manager, *answering):
    """One pass of the network loop with the relays `answering` connected: the list it sent them, and whom it dialled."""
    calls = []
    loop_of(neuron, calls)
    del neuron._networkConnectedRelays, neuron._networkPublishRelayList  # the real ones
    neuron.localRelay = manager
    neuron._networkConnect = mock.AsyncMock()
    clients = {url: mock.Mock(is_connected=mock.AsyncMock(return_value=True), publish_relay_list=mock.AsyncMock())
               for url in answering}

    async def connect(*a, **k):  # the loop clears the clients at its start
        neuron._networkClients = dict(clients)
    neuron._networkEnsurePublisherConnections = connect
    task = asyncio.ensure_future(neuron._networkReconcileLoop())
    try:
        first = clients[answering[0]]
        for _ in range(500):
            if first.publish_relay_list.await_count:
                break
            await asyncio.sleep(0.01)
    finally:
        await end(task)
    assert list(neuron._networkClients) == list(answering)
    neuron._networkConnect.assert_not_awaited()
    return first.publish_relay_list.await_args.args[0]


async def test_the_neuron_lists_its_own_public_relay_and_does_not_dial_it(neuron, relay_of):
    assert await _published(neuron, relay_of(), OTHER) == [OTHER, OWN]


async def test_its_own_relay_connected_as_well_is_listed_once(neuron, relay_of):
    assert await _published(neuron, relay_of(), OTHER, OWN) == [OTHER, OWN]


async def test_with_no_public_url_the_list_is_the_connected_relays(neuron, relay_of):
    assert await _published(neuron, relay_of(host=''), OTHER) == [OTHER]


# ── The Settings page says so when a public relay has no advertised host ──

NO_HOST = ('Advertised host / domain is blank, so this node does not list your relay by itself. The network may never '
           'find it, and a relay it never finds earns nothing. Enter the public IPv4 address or domain of this machine '
           'there, then press Apply relay mode.')


def _warning_box(*statuses):
    """The page's own `renderRelayStatus` for each status in turn: the card's warning box after each, None while hidden."""
    return run(_settings_page(), ['renderRelayStatus', 'describeRelayStatus', 'relayDirectLine'], '''
        const els = {};
        const el = (id) => (els[id] ||= {textContent: '', innerHTML: '', hidden: false,
            classList: {add(c) { if (c === 'd-none') els[id].hidden = true; }, remove(c) { if (c === 'd-none') els[id].hidden = false; },
                toggle() {}},
            appendChild() {}});
        const document = {getElementById: el, createElement: () => ({})};
        let currentRelayStatus = null;
        function updateModeCards() {}
        function updateHeroPill() {}
        const out = [];
        for (const s of %s) {
            renderRelayStatus(s);
            const box = els.relayWarningBox;
            out.push(box.hidden ? null : box.innerHTML.replace(/<i [^>]*>[^<]*<\/i>|<\/?div>/g, ''));
        }
        console.log(JSON.stringify(out));
    ''' % json.dumps(list(statuses)))


@needs_node
def test_a_public_relay_with_no_advertised_host_is_told_it_is_not_listed():
    blank = {'desired_mode': 'public', 'public_host': ''}
    assert _warning_box(blank) == [NO_HOST]
    assert _warning_box(blank, {'desired_mode': 'public', 'public_host': HOST}) == [NO_HOST, None]


@needs_node
def test_no_other_relay_setting_gets_that_warning():
    assert _warning_box({'desired_mode': 'off', 'public_host': ''},
                        {'desired_mode': 'private', 'public_host': ''}) == [None, None]


def test_the_public_host_field_says_what_leaving_it_blank_does():
    page = _settings_page()
    field = page[page.index('id="relayPublicHostInput"'):page.index('id="relayModeCardPrivate"')]
    assert 'Left blank, this node does not list your relay by itself.' in field
    assert 'The public IPv4 address or domain of this machine' in field     # Central's relay watcher reaches no IPv6
    assert 'Optional' not in field


# ── The line that starts the neuron turns its public relay on ──
# SATORI_RELAY_PUBLIC_HOST, so that a relay needs no visit to the web page. The container keeps its environment through
# restarts and updates, so each value is taken once: what is changed in Settings afterwards stays.

LINE = 'SATORI_RELAY_PUBLIC_HOST'


@pytest.fixture
def neuron_config(monkeypatch):
    """The neuron's config, held in memory."""
    held = {}
    monkeypatch.delenv(LINE, raising=False)
    monkeypatch.setattr('satorineuron.relay_manager.config.get', lambda *a, **k: dict(held))
    monkeypatch.setattr('satorineuron.relay_manager.config.add', lambda *a, data=None, **k: held.update(data))
    return held


def _started(monkeypatch, value=None):
    """A neuron starting with this value on its line."""
    if value is None:
        monkeypatch.delenv(LINE, raising=False)
    else:
        monkeypatch.setenv(LINE, value)
    return LocalRelayManager(DummyStartup())


def _relay(held):
    return {key: held.get(f'nostr relay {key}') for key in ('mode', 'enabled', 'public host')}


def test_the_host_on_the_line_turns_the_public_relay_on(monkeypatch, neuron_config):
    manager = _started(monkeypatch, HOST)
    assert _relay(neuron_config) == {'mode': 'public', 'enabled': True, 'public host': HOST}
    assert manager.desired_mode() == 'public'


def test_a_value_already_taken_is_not_taken_again(monkeypatch, neuron_config):
    _started(monkeypatch, f'ws://{HOST}:7777')
    neuron_config.update({'nostr relay mode': 'off', 'nostr relay enabled': False, 'nostr relay public host': 'mine.example'})
    for again in (HOST, f' ws://{HOST}:7777 '):     # the same host, however it is typed
        _started(monkeypatch, again)
        assert _relay(neuron_config) == {'mode': 'off', 'enabled': False, 'public host': 'mine.example'}


def test_a_new_value_is_taken(monkeypatch, neuron_config):
    _started(monkeypatch, HOST)
    neuron_config.update({'nostr relay mode': 'off', 'nostr relay enabled': False})
    _started(monkeypatch, 'relay.example.org')
    assert _relay(neuron_config) == {'mode': 'public', 'enabled': True, 'public host': 'relay.example.org'}


def test_a_saved_private_host_stays(monkeypatch, neuron_config):
    neuron_config['nostr relay private host'] = 'relay.lan'
    _started(monkeypatch, HOST)
    assert neuron_config['nostr relay private host'] == 'relay.lan'


def test_a_saved_port_this_container_does_not_publish_does_not_stop_the_start(monkeypatch, neuron_config):
    neuron_config['nostr relay public port'] = 7799
    _started(monkeypatch, HOST)
    assert neuron_config['nostr relay public port'] == 7777
    assert neuron_config['nostr relay mode'] == 'public'


@pytest.mark.parametrize('value', [None, '', '  '])
def test_a_neuron_never_given_the_value_is_left_as_it_was(monkeypatch, neuron_config, capsys, value):
    neuron_config.update({'nostr relay mode': 'private', 'nostr relay enabled': True})
    before = dict(neuron_config)
    _started(monkeypatch, value)
    assert neuron_config == before
    assert capsys.readouterr().out == ''


NOT_A_HOST = ('Relay: SATORI_RELAY_PUBLIC_HOST is "{}", which is not an IP address or a domain name, so no relay was '
              'turned on. Start the node again with SATORI_RELAY_PUBLIC_HOST set to the public IPv4 address or domain '
              'of this machine.')


@pytest.mark.parametrize('value', ['my relay', 'YOUR_IP'])
def test_a_value_with_no_host_in_it_turns_nothing_on_and_says_why(monkeypatch, neuron_config, capsys, caplog, value):
    _started(monkeypatch, value)
    assert neuron_config == {}
    assert NOT_A_HOST.format(value) in capsys.readouterr().out
    assert NOT_A_HOST.format(value) in caplog.text
    # not taken, so the same neuron given a host later still takes it
    _started(monkeypatch, HOST)
    assert neuron_config['nostr relay mode'] == 'public'


def test_why_is_in_docker_logs_at_once():
    """A container's output is a pipe, which Python fills a block at a time: unflushed, `docker logs` shows nothing for as
    long as the neuron says little more."""
    ran = subprocess.run(
        [sys.executable, '-c',
         'import os\n'
         'from satorineuron.relay_manager import LocalRelayManager\n'
         'LocalRelayManager(type("S", (), {"uiPort": 24601}))\n'
         'os._exit(0)\n'],      # nothing left in a buffer is written
        env={**{k: v for k, v in os.environ.items() if k != 'PYTHONUNBUFFERED'}, LINE: 'my relay'},
        capture_output=True, text=True, timeout=60)
    assert 'SATORI_RELAY_PUBLIC_HOST is "my relay"' in ran.stdout, ran.stderr


# ── Apply relay mode answers with what the relay came to ─────────────
# The card draws that answer and asks nothing more. Answered before the relay had started or stopped, it kept "Relay Off"
# over a relay that went on to run, until Refresh was pressed.

# Stands in for strfry. `runs` listens a moment after its start and takes a moment to go; `exits` is a relay that fails at
# once; `silent` one that never answers; `talks` runs and writes a numbered line every few ms, as strfry logs each event.
STAND_IN = """
import http.server, re, signal, sys, threading, time
if HOW == 'exits':
    sys.exit(1)
if HOW == 'silent':
    time.sleep(60)
port = int(re.search(r'port = ([0-9]+)', open(sys.argv[1].split('=', 1)[1]).read()).group(1))
signal.signal(signal.SIGTERM, lambda *a: (time.sleep(0.5), sys.exit(0)))


def talk(n=0):
    while True:
        print(f'line {n:06d} ' + 'x' * 80, flush=True)
        n += 1
        time.sleep(0.002)


if HOW == 'talks':
    threading.Thread(target=talk, daemon=True).start()
time.sleep(0.5)


class Answer(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, *a):
        pass


http.server.HTTPServer(('127.0.0.1', port), Answer).serve_forever()
"""


def _free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


@pytest.fixture
def relay_page(tmp_path, monkeypatch, neuron_config):
    """A neuron whose strfry is the stand-in, and its settings page. `apply(mode)` sends what the button sends;
    `card(status)` is the label the page's own function puts on the card for it."""
    ports = {mode: _free_port() for mode in ('public', 'private')}
    for mode, port in ports.items():
        monkeypatch.setenv(f'SATORI_RELAY_{mode.upper()}_PORT', str(port))
    startup = DummyStartup()
    startup.directOn = False
    manager = startup.localRelay = LocalRelayManager(startup)
    monkeypatch.setattr(manager, '_mode_dir', lambda mode: tmp_path / mode)
    relay = tmp_path / 'strfry'
    monkeypatch.setattr(manager, '_strfry_bin', lambda: str(relay))
    page, client = _settings_page(), _logged_in()

    class Page:
        def stand_in(self, how):
            relay.write_text(f'#!{sys.executable}\nHOW = {how!r}{STAND_IN}')
            relay.chmod(0o755)

        def apply(self, mode):
            return client.post('/api/settings/relay/mode', json={
                'mode': mode, 'public_port': ports['public'], 'private_port': ports['private']})

        def refresh(self):
            return client.get('/api/settings/relay/status').get_json()

        def card(self, status):
            return run(page, ['describeRelayStatus'],
                       f'console.log(JSON.stringify(describeRelayStatus({json.dumps(status)}).label));')

    seen = Page()
    seen.manager = manager
    seen.stand_in('runs')
    with patch.dict(routes._session_wallets, {'test-session': DummyWalletManager()}), \
            patch.object(routes, 'get_startup', return_value=startup):
        try:
            yield seen
        finally:
            manager.stop_all()


@needs_node
@pytest.mark.parametrize('mode, label', [('public', 'Public Relay Active'), ('private', 'Private Relay Active')])
def test_apply_answers_once_the_relay_runs(relay_page, mode, label):
    answer = relay_page.apply(mode)
    assert answer.status_code == 200
    assert answer.get_json()['status']['containers'][mode]['strfry']['health'] == 'healthy'   # it answers, not only lives
    assert relay_page.card(answer.get_json()['status']) == label


@needs_node
def test_apply_off_answers_once_the_relay_has_stopped(relay_page):
    relay_page.manager.persist_mode('public')
    relay_page.manager.ensure_state()
    answer = relay_page.apply('off')
    assert answer.status_code == 200
    assert answer.get_json()['status']['running'] is False
    assert relay_page.card(answer.get_json()['status']) == 'Relay Off'


@needs_node
@pytest.mark.parametrize('how', ['exits', 'silent'])
def test_a_relay_that_does_not_come_up_is_answered_as_a_failure(relay_page, monkeypatch, how):
    monkeypatch.setattr('satorineuron.relay_manager.STARTUP_WAIT_SECONDS', 2)
    relay_page.stand_in(how)
    answer = relay_page.apply('public')
    assert answer.status_code == 500
    assert 'failed health check' in answer.get_json()['error']
    assert relay_page.card(answer.get_json()['status']) == 'Relay Error'
    # and it still is on the next read: Refresh, or the page opened again
    assert relay_page.refresh()['last_error'] == answer.get_json()['error']


# ── The relay's disk has a cap ───────────────────────────────────────
# Anyone can write to a relay, a private one too (a relay list or a prediction, of any key), so what a writer grows is
# bounded: the store by strfry's mapsize, the relay bundle's own, and strfry's log, a line for each event taken or refused,
# by a cut to its last lines.

@pytest.mark.parametrize('mode', ['public', 'private'])
def test_the_store_stops_where_the_bundles_does(mode):
    """One cap for every Satori relay, said in the relay bundle's strfry.conf, which satorilib holds a copy of."""
    import satorilib
    bundle = (Path(satorilib.__file__).parent / 'relay' / 'strfry.conf').read_text()
    conf = LocalRelayManager(DummyStartup())._render_strfry_conf(mode, 'Relay', 'Desc')
    cap = re.findall(r'^ *mapsize = (\d+)$', bundle, re.M)
    assert len(cap) == 1 and re.findall(r'^ *mapsize = (\d+)$', conf, re.M) == cap


INSERTED = '2026-12-31 10:00:00.250 (  12.001s) [Writer          ]INFO| Inserted event. id=ab levId=7\n'
REFUSED = '2026-12-31 10:00:01.000 (  13.001s) [Writer          ]INFO| [ab] write policy blocked event\n'


def _log_of(tmp_path, monkeypatch, mode='public'):
    """A manager whose relay folders are under tmp_path, and the path of that mode's log."""
    monkeypatch.setattr(LocalRelayManager, '_mode_dir', lambda self, mode: tmp_path / mode)
    manager = LocalRelayManager(DummyStartup())
    manager._ensure_mode_dir(mode)
    return manager, tmp_path / mode / 'strfry.log'


def test_the_last_event_is_read_from_the_logs_last_bytes(tmp_path, monkeypatch):
    """The settings page's status reads the log's last LOG_TAIL_BYTES, however long the log: an event within them is
    found, one before them is not looked for. Read whole, each status cost the log's size."""
    manager, log = _log_of(tmp_path, monkeypatch)
    log.write_bytes(b'\xff no text\n' + INSERTED.encode())     # a young relay's log, shorter than that, and a byte that is no text
    assert manager.status()['last_event_at'] == '2026-12-31T10:00:00.250000Z'
    room = relay_manager.LOG_TAIL_BYTES - len(INSERTED)
    refused = REFUSED * (room // len(REFUSED) - 1)
    log.write_text(INSERTED + refused + 'x' * (room - len(refused) - 1) + '\n')
    assert log.stat().st_size == relay_manager.LOG_TAIL_BYTES
    assert manager.status()['last_event_at'] == '2026-12-31T10:00:00.250000Z'
    with open(log, 'a') as more:
        more.write(REFUSED)     # the event's line is no longer whole in those bytes
    assert manager.status()['last_event_at'] is None


def test_a_log_past_its_cap_is_cut_to_its_last_whole_lines(tmp_path, monkeypatch):
    manager, log = _log_of(tmp_path, monkeypatch)
    monkeypatch.setattr(relay_manager, 'LOG_MAX_BYTES', 5000)
    monkeypatch.setattr(relay_manager, 'LOG_KEEP_BYTES', 1005)
    lines = [f'line {n:04d}\n' for n in range(600)]     # 10 bytes each
    log.write_text(''.join(lines[:500]))
    manager._cut_log('public')
    assert log.read_text() == ''.join(lines[:500])      # at the cap, not past it
    log.write_text(''.join(lines))
    manager._cut_log('public')
    assert log.read_text() == ''.join(lines[-100:])     # the last 1005 bytes begin inside line 499, which goes
    manager._cut_log('private')                         # no log yet: nothing to do


def _until(true, seconds=30):
    deadline = time.time() + seconds
    while not true():
        assert time.time() < deadline, 'waited too long'
        time.sleep(0.02)


def _numbers(log):
    """The number of each line the talking stand-in wrote; a line that is not whole is an error."""
    return [int(re.fullmatch(r'line (\d+) x+', line).group(1)) for line in log.read_text().splitlines()]


def test_a_cut_under_a_relay_that_writes_leaves_whole_lines_in_order(relay_page, tmp_path, monkeypatch):
    """strfry holds its log open for as long as it runs. It was opened to append, so what it writes after a cut lands at
    the new end; opened any other way it would go on where it was, past a hole of NUL bytes as long as all that was cut."""
    monkeypatch.setattr(relay_manager, 'LOG_MAX_BYTES', 20_000)
    monkeypatch.setattr(relay_manager, 'LOG_KEEP_BYTES', 5_000)
    manager, log = relay_page.manager, tmp_path / 'public' / 'strfry.log'
    relay_page.stand_in('talks')
    manager.persist_mode('public')
    manager.ensure_state()
    _until(lambda: log.stat().st_size > 20_000)
    manager._cut_log('public')
    cut = log.stat().st_size
    assert cut < 20_000
    _until(lambda: log.stat().st_size > cut + 2_000)
    numbers = _numbers(log)
    assert numbers[0] > 0 and numbers == sorted(set(numbers))


@pytest.mark.parametrize('mode', ['public', 'private'])
def test_a_running_relays_log_is_cut_on_a_clock_and_a_stopped_ones_is_left(relay_page, tmp_path, monkeypatch, mode):
    """Nothing else in the manager runs on a clock, and a relay nobody looks at is written to all the same: from its start
    to its stop a relay's log is looked at every LOG_CHECK_SECONDS. The first look cuts a log grown before there was a cap."""
    monkeypatch.setattr(relay_manager, 'LOG_MAX_BYTES', 20_000)
    monkeypatch.setattr(relay_manager, 'LOG_KEEP_BYTES', 5_000)
    monkeypatch.setattr(relay_manager, 'LOG_CHECK_SECONDS', 0.05)
    manager, log = relay_page.manager, tmp_path / mode / 'strfry.log'
    log.parent.mkdir()
    log.write_text('an old line\n' * 10_000)
    relay_page.stand_in('talks')
    manager.persist_mode(mode)
    manager.ensure_state()

    def first():
        with open(log) as lines:
            return lines.readline()
    _until(lambda: log.stat().st_size < 20_000)         # the old log, cut
    _until(lambda: first().startswith('line '))         # cut again, past the old lines
    seen = first()
    _until(lambda: first() > seen)                      # and again
    manager.stop_all()
    log.write_text('an old line\n' * 10_000)
    time.sleep(0.5)
    assert log.stat().st_size == 120_000
