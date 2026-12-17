"""Direct links in the neuron: start.py's side (lite-direct design sections 6 and 7, test 7). The core is direct.py, the
bridge direct_bridge.py; this is what start.py does with them.

D1, Lite answering (an app can follow Lite over a link):
- the config `direct links` (default on) and `_networkDirectInit`, at the reconcile loop's start: a Direct with the neuron's own
  key, publishing through `_networkSignal`, its ICE servers from Central. An image without aiortc runs as before: no Direct,
  no tag, no hooks;
- `_networkSignal`: a setup message the Direct signed goes out on every relay client at once (the `_networkSend` shape);
- `_networkConnect`: `direct=` in the client's config and the two hooks set before start();
- `_networkListen(relay_url, client=None)`: a client given is the one read;
- the loop stops the Direct in its finally;
- one setup message that two relay clients both dispatch makes one connection and one answer (design question 2), run with
  real relay clients on two in-process relays and a second Direct, real NIP-04, fake peer connections.
"""
import asyncio
import importlib.util
import json
import os
import sys
import time
import unittest.mock as mock
from types import SimpleNamespace

import pytest
from nostr_sdk import Keys

import satorilib
from satorilib.satori_nostr import SatoriNostr, SatoriNostrConfig
from satorineuron.direct import KIND_SIGNAL, Direct, Key
from tests.fake_direct import fakeRTC, until
from tests.neuron_start import start
from tests.test_network_pipeline import _RelayOf, harness, make_observation  # noqa: F401  (harness is a fixture)

_relay_spec = importlib.util.spec_from_file_location(
    'mini_relay', os.path.join(os.path.dirname(satorilib.__file__), '..', '..', 'tests', 'mini_relay.py'))
_relay_mod = importlib.util.module_from_spec(_relay_spec)
_relay_spec.loader.exec_module(_relay_mod)
MiniRelay = _relay_mod.MiniRelay

ICE = {'ice_servers': [{'urls': ['stun:stun.test']}], 'ttl': 3600}


# ── Fixtures ─────────────────────────────────────────────────────────

@pytest.fixture
def keys():
    return Keys.generate()


@pytest.fixture
def neuron(harness, keys):  # noqa: F811
    """The harness as a neuron with keys, a Central that answers for ICE, and what the network loop would have made."""
    h = harness
    h.nostrPubkey = keys.public_key().to_hex()
    h._networkSecretHex = keys.secret_key().to_hex()
    h._networkPlanLock = asyncio.Lock()
    h._marketListeners, h._accessRequestListeners = {}, {}
    h.market = None
    h.server = mock.MagicMock()
    h.server.getIceServers.return_value = ICE
    return h


@pytest.fixture
def rtc():
    return fakeRTC()


def direct_links(flag):
    """The config says `direct links: flag` (the harness's config is a mock that answers {})."""
    start.config.get.return_value = {'direct links': flag}


@pytest.fixture
async def relays():
    made = [MiniRelay(), MiniRelay()]
    for r in made:
        await r.start()
    yield made
    for r in made:
        await r.stop()


async def cleanup(neuron):
    """What a test that connected real clients leaves: their listeners, the clients, the Direct."""
    tasks = list(neuron._networkListeners.values()) + list(neuron._marketListeners.values())
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    for c in list(neuron._networkClients.values()):
        await c.stop()
    if neuron._direct is not None:
        neuron._direct.stop()


def ours(neuron, rtc, **kw):
    """The neuron's Direct, as _networkDirectInit makes it, over fake peer connections (and the real crypto)."""
    return Direct(key=Key(neuron._networkSecretHex, neuron.nostrPubkey), central=lambda: SimpleNamespace(ice=_ice),
                  RTCPeerConnection=rtc.RTCPeerConnection, publish=neuron._networkSignal, gatherMs=50, **kw)


async def _ice():
    return ICE


# ── The config flag ──────────────────────────────────────────────────

class TestFlag:

    def test_direct_links_are_on_by_default(self, neuron):
        assert neuron._directLinks() is True

    def test_and_off_when_the_config_says_so(self, neuron):
        direct_links(False)
        assert neuron._directLinks() is False

    def test_and_on_when_it_says_so(self, neuron):
        direct_links(True)
        assert neuron._directLinks() is True


# ── _networkDirectInit ───────────────────────────────────────────────

class TestInit:

    async def test_it_makes_the_direct_with_the_neurons_own_key_publishing_through_the_signal(self, neuron):
        neuron._networkDirectInit()
        d = neuron._direct
        assert isinstance(d, Direct)
        assert d.key == Key(neuron._networkSecretHex, neuron.nostrPubkey)
        assert d._send == neuron._networkSignal
        assert d.supported  # aiortc's peer connection, from direct_rtc's seam

    async def test_with_the_flag_off_there_is_none(self, neuron):
        direct_links(False)
        neuron._networkDirectInit()
        assert neuron._direct is None

    async def test_a_direct_of_an_earlier_loop_does_not_outlive_a_flag_turned_off(self, neuron):
        neuron._direct = object()
        direct_links(False)
        neuron._networkDirectInit()
        assert neuron._direct is None

    async def test_an_image_without_aiortc_runs_as_before(self, neuron, monkeypatch):
        monkeypatch.setitem(sys.modules, 'aiortc', None)  # `import aiortc` raises ImportError
        monkeypatch.delitem(sys.modules, 'satorineuron.direct_rtc', raising=False)
        neuron._networkDirectInit()
        assert neuron._direct is None

    async def test_anything_else_that_goes_wrong_leaves_none_too(self, neuron, monkeypatch):
        monkeypatch.setattr('satorineuron.direct.Direct', mock.Mock(side_effect=RuntimeError('no')))
        neuron._networkDirectInit()
        assert neuron._direct is None

    async def test_the_ice_servers_are_centrals_asked_off_the_loop(self, neuron):
        neuron._networkDirectInit()
        assert await neuron._direct.iceServers() == ICE['ice_servers']
        neuron.server.getIceServers.assert_called_once_with()

    async def test_no_server_yet_is_no_servers_not_a_failure(self, neuron):
        neuron.server = None  # not logged in yet
        neuron._networkDirectInit()
        assert await neuron._direct.iceServers() is None


# ── _networkSignal ───────────────────────────────────────────────────

class TestSignal:

    @staticmethod
    def client(result=True, gate=None, wait=None):
        c = mock.Mock()

        async def publish_event(event):
            if gate is not None:
                gate.set()
            if wait is not None:
                try:
                    await asyncio.wait_for(wait.wait(), 2)
                except asyncio.TimeoutError:
                    return False
            if isinstance(result, Exception):
                raise result
            return result
        c.publish_event = mock.AsyncMock(side_effect=publish_event)
        return c

    async def test_the_event_goes_out_on_every_client_and_the_count_is_who_took_it(self, neuron):
        a, b, refused = self.client(), self.client(), self.client(False)
        neuron._networkClients = {'ws://a': a, 'ws://b': b, 'ws://c': refused}
        ev = {'id': 'x', 'kind': KIND_SIGNAL}
        assert await neuron._networkSignal(ev) == 2
        for c in (a, b, refused):
            c.publish_event.assert_awaited_once_with(ev)

    async def test_a_client_that_raises_is_not_counted_and_does_not_stop_the_others(self, neuron):
        neuron._networkClients = {'ws://a': self.client(RuntimeError('Client not running')), 'ws://b': self.client()}
        assert await neuron._networkSignal({'id': 'x'}) == 1

    async def test_no_relay_no_count(self, neuron):
        assert await neuron._networkSignal({'id': 'x'}) == 0

    async def test_the_clients_are_asked_at_the_same_time(self, neuron):
        """The first waits for the second to be asked: asked one after the other, it gives up and only one took the event."""
        gate = asyncio.Event()
        neuron._networkClients = {'ws://a': self.client(wait=gate), 'ws://b': self.client(gate=gate)}
        assert await neuron._networkSignal({'id': 'x'}) == 2


# ── _networkConnect ──────────────────────────────────────────────────

class TestConnect:

    async def test_a_relay_client_takes_links_when_the_neuron_has_a_direct_and_gets_its_two_ends(self, neuron, relays, rtc):
        neuron._direct = ours(neuron, rtc)
        try:
            client = await neuron._networkConnect(relays[0].url, SatoriNostrConfig)
            assert client.config.direct is True
            assert client._on_signal == neuron._direct.onSignal
            assert client._record == neuron._direct.record
        finally:
            await cleanup(neuron)

    async def test_without_one_it_promises_none(self, neuron, relays):
        assert neuron._direct is None
        try:
            client = await neuron._networkConnect(relays[0].url, SatoriNostrConfig)
            assert client.config.direct is False
            assert client._on_signal is None and client._record is None
        finally:
            await cleanup(neuron)

    async def test_the_hooks_are_set_before_the_client_starts(self, neuron, relays, rtc, monkeypatch):
        """start() subscribes: a setup message that comes at once must find its handler."""
        neuron._direct = ours(neuron, rtc)
        seen = []
        original = SatoriNostr.start

        async def start_(self):
            seen.append((self._on_signal, self._record))
            return await original(self)
        monkeypatch.setattr(SatoriNostr, 'start', start_)
        try:
            await neuron._networkConnect(relays[0].url, SatoriNostrConfig)
            assert seen == [(neuron._direct.onSignal, neuron._direct.record)]
        finally:
            await cleanup(neuron)

    async def test_a_value_published_by_the_neuron_is_recorded_for_the_link_it_serves(self, neuron, relays, rtc):
        """The record hook through the real client: what _networkSend publishes is what a follower is served."""
        from satorilib.satori_nostr.models import DatastreamMetadata, DatastreamObservation
        neuron._direct = ours(neuron, rtc)
        try:
            client = await neuron._networkConnect(relays[0].url, SatoriNostrConfig)
            meta = DatastreamMetadata(stream_name='s', nostr_pubkey=neuron.nostrPubkey, name='', description='',
                                      encrypted=False, price_per_obs=0, created_at=1, cadence_seconds=60, tags=[])
            assert await client.publish_observation(
                DatastreamObservation(stream_name='s', timestamp=1000, value=1, seq_num=1), meta)
            assert [e['kind'] for e in neuron._direct.kept()] == [34601]
        finally:
            await cleanup(neuron)


# ── _networkListen ───────────────────────────────────────────────────

class TestListen:

    @staticmethod
    def subscribe(neuron, name='gold', pubkey='pub123'):
        neuron.networkDB.subscribe({'stream_name': name, 'nostr_pubkey': pubkey, 'name': name, 'cadence_seconds': 3600},
                                   'ws://relay-a')

    async def test_a_client_given_is_the_one_read_though_no_relay_table_holds_it(self, neuron):
        self.subscribe(neuron)
        processed = []

        async def process(obs):
            processed.append(obs.observation.seq_num)
        neuron._networkProcessObservation = process
        assert 'webrtc:abcd1234' not in neuron._networkClients
        await neuron._networkListen('webrtc:abcd1234', _RelayOf([make_observation(stream_name='gold', seq_num=4)]))
        assert processed == [4]

    async def test_a_client_given_wins_over_the_one_the_url_names(self, neuron):
        self.subscribe(neuron)
        processed = []

        async def process(obs):
            processed.append(obs.observation.seq_num)
        neuron._networkProcessObservation = process
        neuron._networkClients['ws://relay-a'] = _RelayOf([make_observation(stream_name='gold', seq_num=1)])
        await neuron._networkListen('ws://relay-a', _RelayOf([make_observation(stream_name='gold', seq_num=2)]))
        assert processed == [2]

    async def test_with_none_given_it_reads_the_relay_the_url_names_as_before(self, neuron):
        self.subscribe(neuron)
        processed = []

        async def process(obs):
            processed.append(obs.observation.seq_num)
        neuron._networkProcessObservation = process
        neuron._networkClients['ws://relay-a'] = _RelayOf([make_observation(stream_name='gold', seq_num=1)])
        await neuron._networkListen('ws://relay-a')
        assert processed == [1]

    async def test_with_none_given_and_none_held_it_returns(self, neuron):
        await neuron._networkListen('ws://nowhere')


# ── The reconcile loop ───────────────────────────────────────────────

STUBBED = ('_networkRefreshPlan', '_networkFollowAssigned', '_networkReconcile', '_networkEnsureBaseStreams',
           '_networkRefreshFollowed', '_networkEnsurePublisherConnections', '_networkPrune', '_networkWatchLoop',
           '_networkExploreLoop', '_networkDerivedLoop', '_networkDataSourceManager', '_networkPublishRelayList',
           '_networkIngestAsk')


def loop_of(neuron, calls):
    """The loop with everything it calls stubbed, each noting its name; _networkHoldPlan notes what the Direct is then."""
    def note(name, value=None):
        async def f(*a, **k):
            calls.append(name)
            return value
        return f
    for name in STUBBED:
        setattr(neuron, name, note(name))

    async def hold(*a, **k):
        calls.append(('_networkHoldPlan', neuron._direct))
    neuron._networkHoldPlan = hold
    neuron._networkConnectedRelays = note('_networkConnectedRelays', [])
    neuron._networkCreateMarket = lambda: None
    neuron._dataSourceTasks = {}


async def one_pass(neuron, calls):
    task = asyncio.ensure_future(neuron._networkReconcileLoop())
    while '_networkPublishRelayList' not in calls:
        await asyncio.sleep(0.01)
    return task


async def end(task):
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


class TestLoop:

    async def test_the_direct_is_there_before_the_first_relay_is_held_and_stopped_when_the_loop_ends(self, neuron):
        calls = []
        loop_of(neuron, calls)
        task = await one_pass(neuron, calls)
        d = neuron._direct
        assert isinstance(d, Direct)
        assert [c[1] for c in calls if isinstance(c, tuple)] == [d]
        d.stop = mock.Mock()
        await end(task)
        d.stop.assert_called_once_with()

    async def test_with_the_flag_off_the_loop_runs_as_before(self, neuron):
        direct_links(False)
        calls = []
        loop_of(neuron, calls)
        task = await one_pass(neuron, calls)
        assert [c[1] for c in calls if isinstance(c, tuple)] == [None]
        await end(task)  # nothing to stop, and no failure in the finally

    async def test_a_direct_of_the_loop_before_is_not_the_loops(self, neuron):
        old = mock.Mock()
        neuron._direct = old
        calls = []
        loop_of(neuron, calls)
        task = await one_pass(neuron, calls)
        assert neuron._direct is not old
        await end(task)
        old.stop.assert_not_called()


# ── One setup message through two relays (design question 2) ─────────

class Peer:
    """An app's side of a link: its Direct and a relay client on each relay, as the neuron wires its own (hooks on)."""

    def __init__(self, relays, rtc):
        k = Keys.generate()
        self.key = Key(k.secret_key().to_hex(), k.public_key().to_hex())
        self.clients = [SatoriNostr(SatoriNostrConfig(keys=self.key.secret, relay_urls=[r.url], follow_public=False,
                                                      direct=True)) for r in relays]
        self.direct = Direct(key=self.key, central=lambda: SimpleNamespace(ice=_ice), RTCPeerConnection=rtc.RTCPeerConnection,
                             publish=self.publish, gatherMs=50)

    async def publish(self, event):
        return sum(await asyncio.gather(*(c.publish_event(event) for c in self.clients)))

    async def start(self):
        for c in self.clients:
            c.set_direct_hooks(on_signal=self.direct.onSignal)
            await c.start()

    async def stop(self):
        self.direct.stop()
        for c in self.clients:
            await c.stop()


class TestOneAnswer:

    async def test_one_setup_message_through_two_relay_clients_gets_one_connection_and_one_answer(self, neuron, relays, rtc):
        d = ours(neuron, rtc)
        neuron._direct = d
        dispatched = []
        original = d.onSignal

        async def counted(e):
            dispatched.append(e['id'])
            await original(e)
        d.onSignal = counted  # what the clients are handed: both of them dispatch the offer
        peer = Peer(relays, rtc)
        try:
            for r in relays:
                await neuron._networkConnect(r.url, SatoriNostrConfig)
            await peer.start()
            await until(lambda: all(r.req_count >= 2 for r in relays))
            channel = await peer.direct.dial(neuron.nostrPubkey)  # one offer, signed once, on both relays
            await asyncio.sleep(0.5)  # a copy of it, or of the answer, would be here by now
            assert channel.readyState == 'open'
            assert len(dispatched) == 2 and len(set(dispatched)) == 1  # both clients got the same offer
            assert len(rtc.made) == 2  # the peer's and ours: not a third for the copy
            assert len(d._incoming) == 1
            assert len(d._offers[peer.key.pubkey]) == 1  # the copy did not use up the 6 offers in 600 s
            answers = [[e['id'] for e in r.events if e['kind'] == KIND_SIGNAL and e['pubkey'] == neuron.nostrPubkey]
                       for r in relays]
            assert len(answers[0]) == 1 and answers[0] == answers[1]  # one answer, on both relays
        finally:
            await peer.stop()
            await cleanup(neuron)

    async def test_the_same_offer_dispatched_by_two_real_clients_directly(self, neuron, rtc):
        """The same, with no relay: satorilib's own _dispatch_signal on two clients handed the SAME nostr-sdk event."""
        from nostr_sdk import Event
        d = ours(neuron, rtc, openMs=300)  # nobody opens the channel: the setup gives up on it after this
        neuron._direct = d
        sent = []

        async def publish(ev):
            sent.append(ev)
            return 1
        d.use(publish=publish)
        peerKey = Keys.generate()
        peer = Key(peerKey.secret_key().to_hex(), peerKey.public_key().to_hex())
        pc = rtc.RTCPeerConnection({})
        offer = d.signEvent({
            'created_at': int(time.time()), 'kind': KIND_SIGNAL, 'tags': [['p', neuron.nostrPubkey]],
            'content': d.nip04Encrypt(peer.secret, neuron.nostrPubkey, json.dumps(
                {'v': 1, 'type': 'offer', 'sid': 'zz', 'sdp': f'v=0 offer {pc.id}'}))}, peer.secret)
        event = Event.from_json(json.dumps(offer))
        clients = []
        for i in range(2):
            c = SatoriNostr(SatoriNostrConfig(keys=neuron._networkSecretHex, relay_urls=[f'wss://relay{i}.test'],
                                              follow_public=False, direct=True))
            c.set_direct_hooks(on_signal=d.onSignal, record=d.record)
            clients.append(c)
        for c in clients:
            c._dispatch_signal(event)
        await until(lambda: len(sent) >= 1)
        await asyncio.sleep(0.1)
        assert len(sent) == 1  # one answer, handed to publish once
        assert len(rtc.made) == 2  # the peer's pc above and ours
        assert len(d._incoming) == 1
        await until(lambda: not any(c._signal_tasks for c in clients))  # the setup gave up, as nobody opened the channel
        d.stop()
