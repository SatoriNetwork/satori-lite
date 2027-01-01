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

D2, Lite dialing (Lite follows a publisher over a link): `_networkDirectPass` right after `_networkEnsurePublisherConnections`;
`_networkLinks` {publisher: link} (never `_networkClients`), each link a Bridge and a SatoriNostr of its own that follows only that
publisher's streams, read by `_networkListen(label, client)`; the follow refresh; the cap of 8; a link closed when its publisher is
no longer followed; the backoff after a drop; every link closed in the loop's finally; Central's ICE endpoint down when the
neuron starts (the pass is tried again each minute, the rest of the loop and its hour as before).
"""
import asyncio
import importlib.util
import json
import logging
import os
import re
import sys
import time
import unittest.mock as mock
from types import SimpleNamespace

import pytest
from nostr_sdk import Keys
from websockets.asyncio.client import connect

import satorilib
from satorilib.satori_nostr import SatoriNostr, SatoriNostrConfig
from satorineuron.direct import KIND_SIGNAL, Direct, Key, link_label
from satorineuron.direct_bridge import Bridge
from tests.fake_direct import Emitter, fakeRTC, until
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
    h._networkLinks = {}  # __init__'s and the loop's start
    h._networkDirectBackoff = {}  # __init__'s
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
                  RTCPeerConnection=rtc.RTCPeerConnection, **{'publish': neuron._networkSignal, 'gatherMs': 50, **kw})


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

    @pytest.fixture
    def aioice(self):
        """aioice's logger, as the process has it (unset), and put back."""
        logger = logging.getLogger('aioice')
        was = logger.level
        logger.setLevel(logging.NOTSET)
        yield logger
        logger.setLevel(was)

    async def test_aioice_says_only_warnings_at_the_neurons_level_of_info(self, neuron, aioice):
        """aioice writes about 19 INFO lines for each link (every candidate, every check); the link's own line is direct.py's."""
        neuron._networkDirectInit()
        assert aioice.level == logging.WARNING and not aioice.isEnabledFor(logging.INFO)

    async def test_aioice_is_left_as_it_is_when_the_config_asks_for_debug(self, neuron, aioice):
        start.config.get.return_value = {'logging level': 'debug'}
        neuron._networkDirectInit()
        assert aioice.level == logging.NOTSET

    @pytest.fixture
    def asyncioLog(self, monkeypatch):
        """asyncio's logger with no filter on it (an earlier test's neuron leaves one), on an image whose aioice is the leaking
        0.10 (the test venv's is not), put back."""
        logger = logging.getLogger('asyncio')
        filters = list(logger.filters)
        logger.filters.clear()
        monkeypatch.setattr('importlib.metadata.version', lambda name: '0.10.2')
        yield logger
        logger.filters[:] = filters

    async def test_asyncio_does_not_write_about_aioices_leak_at_the_neurons_level_of_info(self, neuron, aioice, asyncioLog):
        """aioice 0.10 leaves TURN send tasks running when a link's connection closes: asyncio writes 'socket.send() raised
        exception.' for each and, a minute on, 'Task exception was never retrieved' (direct_rtc.quietLibraries)."""
        from satorineuron.direct_rtc import _aioiceLeak
        neuron._networkDirectInit()
        assert _aioiceLeak in asyncioLog.filters

    async def test_asyncio_is_left_as_it_is_when_the_config_asks_for_debug(self, neuron, aioice, asyncioLog):
        from satorineuron.direct_rtc import _aioiceLeak
        start.config.get.return_value = {'logging level': 'debug'}
        neuron._networkDirectInit()
        assert _aioiceLeak not in asyncioLog.filters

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
        label = link_label(pub(5))
        assert label not in neuron._networkClients
        await neuron._networkListen(label, _RelayOf([make_observation(stream_name='gold', seq_num=4)]))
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
           '_networkIngestAsk', '_networkDirectPass')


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
    neuron.localRelay = SimpleNamespace(public_url=lambda: None)  # no relay of its own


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
        sent = []

        async def publish(ev):
            sent.append(ev)
            return 1
        d = ours(neuron, rtc, openMs=300, publish=publish)  # nobody opens the channel: the setup gives up on it after this
        neuron._direct = d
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


# ── D2: Lite dials ───────────────────────────────────────────────────

def pub(n):
    """A publisher's key, told apart by the start of its npub (a link's label)."""
    return f'{n:02x}' * 32


def follow(neuron, provider, *names):
    for name in names:
        neuron.networkDB.subscribe(
            {'stream_name': name, 'nostr_pubkey': provider, 'name': name, 'cadence_seconds': 3600}, 'ws://relay-a')


def relay(*tagged, raises=None):
    """A relay client of the neuron that says these providers' announcements carry the tag."""
    c = mock.Mock()
    c.find_direct_providers = mock.AsyncMock(return_value=set(tagged), side_effect=raises)
    c.set_followed_streams = mock.AsyncMock()
    return c


def streams(provider, *names):
    return [(provider, n) for n in names]


async def knock(link, times=1):
    """A socket on the link's bridge as nostr-sdk makes one, until the bridge has closed it (it dialed for it)."""
    for _ in range(times):
        async with connect(link.bridge.url) as ws:
            await asyncio.wait_for(ws.wait_closed(), 3)


async def refused(link):
    """The link's loopback listener is gone."""
    port = int(re.search(r':(\d+)/', link.bridge.url).group(1))
    end = time.monotonic() + 3
    while True:
        try:
            _, w = await asyncio.open_connection('127.0.0.1', port)
            w.close()
        except OSError:
            return
        assert time.monotonic() < end, 'the listener still takes connections'
        await asyncio.sleep(0.01)


@pytest.fixture
async def dialer(neuron, rtc, monkeypatch):
    """The neuron with a Direct whose ICE servers answer, and a fake in place of the SatoriNostr a link makes (what it was made
    with, started, followed, stopped; `hears[provider]` is what it delivers). Links are closed after the test."""
    neuron._direct = ours(neuron, rtc)
    # starting[provider], following[provider]: awaited with the client while its start(), its set_followed_streams() runs
    world = SimpleNamespace(made=[], hears={}, failing=set(), starting={}, following={})

    class Client:
        def __init__(self, config):
            self.config = config
            self.provider = config.relay_urls[0].rsplit('/', 1)[1]
            self.started = self.stopped = self.running = False  # satorilib's: running only once start() has returned
            self.listened = self.listening = 0  # listeners that began reading, and that are reading now
            self.follows = []
            world.made.append(self)

        async def start(self):
            if self.provider in world.starting:
                await world.starting[self.provider](self)
            if self.provider in world.failing:
                raise RuntimeError('cannot start')
            self.started = self.running = True

        async def stop(self):
            if not self.running:
                raise RuntimeError('Client is not running')  # as satorilib's, also while its start() has not returned
            self.running = False
            self.stopped = True

        async def set_followed_streams(self, streams):
            self.follows.append(list(streams))
            if self.provider in world.following:
                await world.following[self.provider](self)

        async def observations(self):
            self.listened += 1
            self.listening += 1
            try:
                for obs in world.hears.get(self.provider, []):
                    yield obs
                await asyncio.Event().wait()
            finally:
                self.listening -= 1
    monkeypatch.setattr(satorilib.satori_nostr, 'SatoriNostr', Client)
    world.of = lambda provider: next(c for c in world.made if c.provider == provider)
    yield world
    for link in list(neuron._networkLinks.values()):
        if link.task is not None:
            link.task.cancel()
        await link.bridge.close()


async def dial_pass(neuron):
    await neuron._networkDirectPass(SatoriNostrConfig)


class TestOpen:

    async def test_a_followed_provider_that_takes_links_gets_a_loopback_socket_a_client_of_its_own_and_a_listener(self, neuron, dialer):
        follow(neuron, pub(1), 'a', 'b')
        follow(neuron, pub(2), 'x')
        neuron._networkClients = {'ws://a': relay(pub(1))}
        await dial_pass(neuron)
        assert list(neuron._networkLinks) == [pub(1)]
        link = neuron._networkLinks[pub(1)]
        assert re.fullmatch(f'ws://127.0.0.1:\\d+/webrtc/{pub(1)}', link.bridge.url)
        client = link.client
        assert client is dialer.of(pub(1)) and client.started
        assert client.config.relay_urls == [link.bridge.url]
        assert client.config.keys == neuron._networkSecretHex
        assert client.config.follow_public is False and client.config.direct is False
        assert client.config.link is True  # satorilib holds a quarter as much of a link's unread
        assert link.label == link_label(pub(1)) and link.label.startswith('webrtc:npub1')
        assert link.task is not None and not link.task.done()

    async def test_what_no_honest_link_sends_does_not_reach_the_links_client_and_is_told(self, neuron, dialer, caplog):
        class Channel(Emitter):
            def send(self, data):
                pass

            def close(self):
                pass
        channel = Channel()
        neuron._direct.dial = mock.AsyncMock(return_value=channel)
        follow(neuron, pub(1), 'a')
        neuron._networkClients = {'ws://a': relay(pub(1))}
        await dial_pass(neuron)
        link = neuron._networkLinks[pub(1)]
        said = f'direct link {link.label}: dropped 1 frames no honest link sends '

        async with connect(link.bridge.url) as ws:  # as the link's client dials it
            await until(lambda: link.bridge.state == 'open')
            for message in ('["EVENT","f",[]]', '["EVENT","f",[]]', '["EOSE","f"]'):
                channel.emit('message', message)
            assert await asyncio.wait_for(ws.recv(), 3) == '["EOSE","f"]'
        assert [m for m in caplog.messages if m.startswith(said)] == [said + '(1 in all)']

        await neuron._networkLinkEnd(pub(1))

        assert [m for m in caplog.messages if m.startswith(said)] == [said + '(1 in all)', said + '(2 in all)']

    async def test_it_follows_only_its_publishers_streams(self, neuron, dialer):
        follow(neuron, pub(1), 'a', 'b')
        follow(neuron, pub(2), 'x')
        follow(neuron, pub(3), 'm')
        neuron._networkClients = {'ws://a': relay(pub(1), pub(2))}
        await dial_pass(neuron)
        assert set(neuron._networkLinks) == {pub(1), pub(2)}
        assert dialer.of(pub(1)).follows == [streams(pub(1), 'a', 'b')]
        assert dialer.of(pub(2)).follows == [streams(pub(2), 'x')]

    async def test_the_listener_is_listen_given_the_label_and_the_client(self, neuron, dialer):
        follow(neuron, pub(1), 'a')
        neuron._networkClients = {'ws://a': relay(pub(1))}
        listened = []

        async def listen(label, client=None):
            listened.append((label, client))
            await asyncio.Event().wait()
        neuron._networkListen = listen
        await dial_pass(neuron)
        await until(lambda: len(listened) == 1)
        assert listened == [(link_label(pub(1)), dialer.of(pub(1)))]

    async def test_what_a_link_delivers_is_taken_as_what_a_relay_delivers(self, neuron, dialer):
        follow(neuron, pub(1), 'a')
        neuron._networkClients = {'ws://a': relay(pub(1))}
        dialer.hears[pub(1)] = [make_observation(stream_name='a', pubkey=pub(1), seq_num=7)]
        got = []

        async def process(obs):
            got.append((obs.stream_name, obs.nostr_pubkey, obs.observation.seq_num))
        neuron._networkProcessObservation = process
        await dial_pass(neuron)
        await until(lambda: got == [('a', pub(1), 7)])

    async def test_a_link_is_not_a_relay(self, neuron, dialer):
        follow(neuron, pub(1), 'a')
        neuron._networkClients = {'ws://a': relay(pub(1))}
        await dial_pass(neuron)
        assert neuron._networkLinks
        assert list(neuron._networkClients) == ['ws://a']
        assert not neuron._networkSubscribed and not neuron._networkListeners
        assert not neuron._marketListeners and not neuron._accessRequestListeners
        assert [r['relay_url'] for r in neuron.networkDB.get_relays()] == ['ws://relay-a']

    async def test_a_provider_whose_announcement_has_no_tag_gets_none(self, neuron, dialer):
        follow(neuron, pub(1), 'a')
        follow(neuron, pub(2), 'x')
        neuron._networkClients = {'ws://a': relay(pub(2))}
        await dial_pass(neuron)
        assert list(neuron._networkLinks) == [pub(2)]

    async def test_a_tagged_provider_we_do_not_follow_gets_none(self, neuron, dialer):
        follow(neuron, pub(1), 'a')
        neuron._networkClients = {'ws://a': relay(pub(1), pub(9))}
        await dial_pass(neuron)
        assert list(neuron._networkLinks) == [pub(1)]

    async def test_our_own_key_is_never_dialed_nor_asked_about(self, neuron, dialer):
        follow(neuron, neuron.nostrPubkey, 'mine')
        follow(neuron, pub(1), 'a')
        asked = relay(neuron.nostrPubkey, pub(1))
        neuron._networkClients = {'ws://a': asked}
        await dial_pass(neuron)
        assert list(neuron._networkLinks) == [pub(1)]
        asked.find_direct_providers.assert_awaited_once_with(streams(pub(1), 'a'))

    async def test_every_relay_is_asked_about_the_streams_followed_and_what_they_say_is_joined(self, neuron, dialer):
        follow(neuron, pub(1), 'a', 'b')
        follow(neuron, pub(2), 'x')
        follow(neuron, pub(3), 'm')
        first, second, nothing = relay(pub(1)), relay(pub(2)), relay()
        neuron._networkClients = {'ws://a': first, 'ws://b': second, 'ws://c': nothing}
        await dial_pass(neuron)
        assert set(neuron._networkLinks) == {pub(1), pub(2)}
        for c in (first, second, nothing):
            c.find_direct_providers.assert_awaited_once_with(streams(pub(1), 'a', 'b') + streams(pub(2), 'x') + streams(pub(3), 'm'))

    async def test_a_relay_that_fails_to_answer_does_not_stop_the_others(self, neuron, dialer):
        follow(neuron, pub(1), 'a')
        neuron._networkClients = {'ws://a': relay(raises=RuntimeError('Client not running')), 'ws://b': relay(pub(1))}
        await dial_pass(neuron)
        assert list(neuron._networkLinks) == [pub(1)]

    async def test_no_relay_no_link_and_no_failure(self, neuron, dialer):
        follow(neuron, pub(1), 'a')
        await dial_pass(neuron)
        assert neuron._networkLinks == {}

    async def test_a_client_that_will_not_start_leaves_no_link_nor_listener_and_the_next_provider_is_still_tried(self, neuron, dialer, monkeypatch):
        opened = []
        real = Bridge.open.__func__

        async def open_(cls, *a, **k):
            opened.append(await real(cls, *a, **k))
            return opened[-1]
        monkeypatch.setattr(Bridge, 'open', classmethod(open_))
        follow(neuron, pub(1), 'a')
        follow(neuron, pub(2), 'x')
        neuron._networkClients = {'ws://a': relay(pub(1), pub(2))}
        dialer.failing.add(pub(1))
        await dial_pass(neuron)
        assert list(neuron._networkLinks) == [pub(2)]
        assert len(opened) == 2
        await refused(SimpleNamespace(bridge=opened[0]))  # the failed one's listener is closed again


async def _no_ice():
    raise RuntimeError('central does not answer')


def no_ice(neuron):
    neuron._direct.central = lambda: SimpleNamespace(ice=_no_ice)


class TestIce:

    async def test_with_no_direct_it_does_nothing(self, neuron, dialer):
        neuron._direct = None
        follow(neuron, pub(1), 'a')
        asked = relay(pub(1))
        neuron._networkClients = {'ws://a': asked}
        await dial_pass(neuron)
        assert neuron._networkLinks == {} and dialer.made == []
        asked.find_direct_providers.assert_not_awaited()

    async def test_with_no_ice_servers_nothing_is_opened_nor_asked(self, neuron, dialer):
        no_ice(neuron)
        follow(neuron, pub(1), 'a')
        asked = relay(pub(1))
        neuron._networkClients = {'ws://a': asked}
        await dial_pass(neuron)
        assert neuron._networkLinks == {} and dialer.made == []
        asked.find_direct_providers.assert_not_awaited()

    async def test_and_a_link_open_then_stays_as_it_is_whatever_else_changed(self, neuron, dialer):
        follow(neuron, pub(1), 'a')
        asked = relay(pub(1), pub(2))
        neuron._networkClients = {'ws://a': asked}
        await dial_pass(neuron)
        link = neuron._networkLinks[pub(1)]
        neuron.networkDB.unsubscribe('a', pub(1))   # it would be closed...
        follow(neuron, pub(2), 'x')                  # ...and this one opened
        no_ice(neuron)
        neuron._direct.now = lambda: time.time() + 100_000   # the servers it had have run out
        asked.find_direct_providers.reset_mock()
        await dial_pass(neuron)
        assert neuron._networkLinks == {pub(1): link} and not link.client.stopped
        asked.find_direct_providers.assert_not_awaited()


class TestCap:

    @staticmethod
    def ten(neuron):
        for i in range(1, 11):
            follow(neuron, pub(i), 'a')
        follow(neuron, pub(3), 'b', 'c')   # 3 streams
        follow(neuron, pub(7), 'b')        # 2 streams

    async def test_at_most_8_links_the_ones_with_most_streams_first_then_by_key(self, neuron, dialer):
        self.ten(neuron)
        neuron._networkClients = {'ws://a': relay(*(pub(i) for i in range(1, 11)))}
        await dial_pass(neuron)
        assert len(neuron._networkLinks) == 8
        assert set(neuron._networkLinks) == {pub(i) for i in (1, 2, 3, 4, 5, 6, 7, 8)}   # not 9 and 10 (0a)

    async def test_with_more_streams_followed_a_provider_takes_a_place_before_one_with_a_lower_key(self, neuron, dialer):
        self.ten(neuron)
        follow(neuron, pub(10), 'b', 'c', 'd')   # 4 streams: the most
        neuron._networkClients = {'ws://a': relay(*(pub(i) for i in range(1, 11)))}
        await dial_pass(neuron)
        assert pub(10) in neuron._networkLinks and pub(8) not in neuron._networkLinks

    async def test_at_the_cap_nobody_is_asked_and_nothing_is_opened(self, neuron, dialer):
        self.ten(neuron)
        asked = relay(*(pub(i) for i in range(1, 11)))
        neuron._networkClients = {'ws://a': asked}
        await dial_pass(neuron)
        made, links = len(dialer.made), dict(neuron._networkLinks)
        asked.find_direct_providers.reset_mock()
        await dial_pass(neuron)
        assert len(dialer.made) == made == 8 and neuron._networkLinks == links
        asked.find_direct_providers.assert_not_awaited()

    async def test_a_link_closed_in_the_pass_makes_room_for_one_that_waits(self, neuron, dialer):
        self.ten(neuron)
        neuron._networkClients = {'ws://a': relay(*(pub(i) for i in range(1, 11)))}
        await dial_pass(neuron)
        neuron.networkDB.unsubscribe('a', pub(1))
        await dial_pass(neuron)
        assert set(neuron._networkLinks) == {pub(i) for i in (2, 3, 4, 5, 6, 7, 8, 9)}

    async def test_a_provider_already_linked_is_not_asked_about_again(self, neuron, dialer):
        follow(neuron, pub(1), 'a')
        follow(neuron, pub(2), 'x')
        asked = relay(pub(1))
        neuron._networkClients = {'ws://a': asked}
        await dial_pass(neuron)
        asked.find_direct_providers.reset_mock()
        await dial_pass(neuron)
        asked.find_direct_providers.assert_awaited_once_with(streams(pub(2), 'x'))


class TestClose:

    async def test_a_link_whose_publisher_is_no_longer_followed_is_closed_whole(self, neuron, dialer):
        follow(neuron, pub(1), 'a')
        follow(neuron, pub(2), 'x')
        neuron._networkClients = {'ws://a': relay(pub(1), pub(2))}
        await dial_pass(neuron)
        gone, kept = neuron._networkLinks[pub(1)], neuron._networkLinks[pub(2)]
        neuron.networkDB.unsubscribe('a', pub(1))
        await dial_pass(neuron)
        assert list(neuron._networkLinks) == [pub(2)] and neuron._networkLinks[pub(2)] is kept
        assert gone.client.stopped and not kept.client.stopped
        await until(lambda: gone.task.done())
        assert not kept.task.done()
        await refused(gone)

    async def test_a_publisher_that_lost_its_tag_keeps_its_link(self, neuron, dialer):
        follow(neuron, pub(1), 'a')
        asked = relay(pub(1))
        neuron._networkClients = {'ws://a': asked}
        await dial_pass(neuron)
        link = neuron._networkLinks[pub(1)]
        asked.find_direct_providers.return_value = set()
        await dial_pass(neuron)
        assert neuron._networkLinks == {pub(1): link} and not link.client.stopped

    @pytest.mark.parametrize('says', ['nobody', 'only the other'])
    async def test_a_link_stays_in_a_pass_that_asks_about_another_publisher_and_is_told_nothing_of_its_own(self, neuron, dialer, says):
        """The pass that returns early (nobody waits) never reads an answer; this one does, and the relay names only the
        other publisher or nobody: the link that has no tag in that answer is not closed on it."""
        follow(neuron, pub(1), 'a')
        asked = relay(pub(1))
        neuron._networkClients = {'ws://a': asked}
        await dial_pass(neuron)
        link = neuron._networkLinks[pub(1)]
        follow(neuron, pub(2), 'x')
        asked.find_direct_providers.return_value = {pub(2)} if says == 'only the other' else set()
        await dial_pass(neuron)
        asked.find_direct_providers.assert_awaited_with(streams(pub(2), 'x'))
        assert neuron._networkLinks.get(pub(1)) is link and not link.client.stopped and not link.task.done()
        assert (pub(2) in neuron._networkLinks) == (says == 'only the other')

    async def test_a_relay_that_cannot_answer_does_not_close_a_healthy_link(self, neuron, dialer):
        follow(neuron, pub(1), 'a')
        asked = relay(pub(1))
        neuron._networkClients = {'ws://a': asked}
        await dial_pass(neuron)
        link = neuron._networkLinks[pub(1)]
        neuron._networkClients = {}
        await dial_pass(neuron)
        neuron._networkClients = {'ws://a': relay(raises=RuntimeError('timeout'))}
        await dial_pass(neuron)
        assert neuron._networkLinks == {pub(1): link} and not link.client.stopped

    async def test_a_part_that_will_not_close_is_said_at_debug_and_the_others_are_closed(self, neuron, caplog):
        caplog.set_level(logging.DEBUG)
        stop = mock.AsyncMock(side_effect=RuntimeError('Client is not running'))
        bridge = mock.Mock(close=mock.AsyncMock())
        neuron._networkLinks = {pub(1): SimpleNamespace(client=mock.Mock(stop=stop), bridge=bridge, frames=mock.Mock(), task=None, label=link_label(pub(1)))}
        await neuron._networkLinkEnd(pub(1))
        bridge.close.assert_awaited_once_with()
        [line] = [r for r in caplog.records if 'Client is not running' in r.getMessage()]
        assert line.levelno == logging.DEBUG and link_label(pub(1)) in line.getMessage()

    async def test_nothing_followed_closes_every_link(self, neuron, dialer):
        follow(neuron, pub(1), 'a')
        follow(neuron, pub(2), 'x')
        neuron._networkClients = {'ws://a': relay(pub(1), pub(2))}
        await dial_pass(neuron)
        links = list(neuron._networkLinks.values())
        neuron.networkDB.unsubscribe('a', pub(1))
        neuron.networkDB.unsubscribe('x', pub(2))
        await dial_pass(neuron)
        assert neuron._networkLinks == {} and all(l.client.stopped for l in links)


class TestBackoff:

    @staticmethod
    def failing(neuron):
        neuron._direct.dial = mock.AsyncMock(side_effect=RuntimeError('No answer came through the relays.'))

    async def test_a_publisher_in_backoff_is_neither_dialed_nor_asked_about_until_its_time(self, neuron, dialer):
        follow(neuron, pub(1), 'a')
        follow(neuron, pub(2), 'x')
        asked = relay(pub(1), pub(2))
        neuron._networkClients = {'ws://a': asked}
        neuron._networkDirectBackoff[pub(1)] = (1, time.monotonic() + 3600)
        await dial_pass(neuron)
        assert list(neuron._networkLinks) == [pub(2)]
        asked.find_direct_providers.assert_awaited_once_with(streams(pub(2), 'x'))

    async def test_when_its_time_has_come_it_is_dialed_again(self, neuron, dialer):
        follow(neuron, pub(1), 'a')
        neuron._networkClients = {'ws://a': relay(pub(1))}
        neuron._networkDirectBackoff[pub(1)] = (1, time.monotonic() - 1)
        await dial_pass(neuron)
        assert list(neuron._networkLinks) == [pub(1)]

    async def test_a_link_that_does_not_come_up_is_ended_and_its_publisher_waits_an_hour(self, neuron, dialer):
        self.failing(neuron)
        follow(neuron, pub(1), 'a')
        neuron._networkClients = {'ws://a': relay(pub(1))}
        await dial_pass(neuron)
        link = neuron._networkLinks[pub(1)]
        await knock(link, 3)
        await until(lambda: neuron._networkLinks == {})
        await until(lambda: link.client.stopped and link.task.done())
        await refused(link)
        drops, not_before = neuron._networkDirectBackoff[pub(1)]
        assert drops == 1 and 3590 <= not_before - time.monotonic() <= 3600

    @pytest.mark.parametrize('during', ['start', 'follow'])
    async def test_a_bridge_that_gives_up_while_its_client_is_still_starting_or_following_ends_the_link_all_the_same(
            self, neuron, dialer, during):
        """The link is in the table before its client starts (nostr-sdk dials the bridge from start(), and the bridge can give up
        on it from then on): a drop then finds the link to end. satorilib's start() is running only when it returns, so the
        stop the drop makes during it raises and is of no use: the client comes up running after it, and a link that is gone
        from the table (the loop's finally walks only the table) must not be left with a client retrying a dead port and a
        listener reading it."""
        self.failing(neuron)
        follow(neuron, pub(1), 'a')
        neuron._networkClients = {'ws://a': relay(pub(1))}

        async def refused_three_times(client):
            await knock(SimpleNamespace(bridge=SimpleNamespace(url=client.config.relay_urls[0])), 3)
        getattr(dialer, {'start': 'starting', 'follow': 'following'}[during])[pub(1)] = refused_three_times
        await dial_pass(neuron)
        client = dialer.of(pub(1))
        await until(lambda: neuron._networkLinks == {} and client.stopped)
        await asyncio.sleep(0.05)  # a listener made after the drop would be reading by now
        assert not client.running and client.listened == 0 and client.listening == 0
        assert len(client.follows) == (0 if during == 'start' else 1)  # a link gone before its follow asks for nothing
        assert neuron._networkDirectBackoff[pub(1)][0] == 1
        await refused(SimpleNamespace(bridge=SimpleNamespace(url=client.config.relay_urls[0])))

    async def test_two_failed_dials_do_not_end_it(self, neuron, dialer):
        self.failing(neuron)
        follow(neuron, pub(1), 'a')
        neuron._networkClients = {'ws://a': relay(pub(1))}
        await dial_pass(neuron)
        link = neuron._networkLinks[pub(1)]
        await knock(link, 2)
        await asyncio.sleep(0.05)
        assert neuron._networkLinks == {pub(1): link} and not link.client.stopped
        assert pub(1) not in neuron._networkDirectBackoff

    async def test_each_drop_doubles_the_wait_to_a_day_at_most(self, neuron, dialer):
        self.failing(neuron)
        follow(neuron, pub(1), 'a')
        neuron._networkClients = {'ws://a': relay(pub(1))}
        for before, waits in ((1, 7200), (5, 86400), (30, 86400)):
            neuron._networkDirectBackoff[pub(1)] = (before, time.monotonic() - 1)
            await dial_pass(neuron)
            link = neuron._networkLinks[pub(1)]
            await knock(link, 3)
            await until(lambda: neuron._networkLinks == {})
            drops, not_before = neuron._networkDirectBackoff[pub(1)]
            assert drops == before + 1 and waits - 10 <= not_before - time.monotonic() <= waits, before

    async def test_the_drop_of_one_link_leaves_the_others(self, neuron, dialer):
        self.failing(neuron)
        follow(neuron, pub(1), 'a')
        follow(neuron, pub(2), 'x')
        neuron._networkClients = {'ws://a': relay(pub(1), pub(2))}
        await dial_pass(neuron)
        first, second = neuron._networkLinks[pub(1)], neuron._networkLinks[pub(2)]
        await knock(first, 3)
        await until(lambda: list(neuron._networkLinks) == [pub(2)])
        assert neuron._networkLinks[pub(2)] is second and not second.client.stopped and not second.task.done()
        assert pub(2) not in neuron._networkDirectBackoff

    async def test_a_link_that_opens_clears_the_count(self, neuron, dialer):
        channel = Emitter()
        channel.send, channel.close = mock.Mock(), mock.Mock()
        neuron._direct.dial = mock.AsyncMock(return_value=channel)
        follow(neuron, pub(1), 'a')
        neuron._networkClients = {'ws://a': relay(pub(1))}
        neuron._networkDirectBackoff[pub(1)] = (2, time.monotonic() - 1)
        await dial_pass(neuron)
        link = neuron._networkLinks[pub(1)]
        assert neuron._networkDirectBackoff[pub(1)][0] == 2   # opening the bridge is not an open link
        async with connect(link.bridge.url):
            await until(lambda: pub(1) not in neuron._networkDirectBackoff)
        neuron._direct.dial.assert_awaited_once_with(pub(1))
        assert neuron._networkLinks == {pub(1): link}


class TestWhatTheLogSays:
    """The dialer's own lines for a link, in the words of `_networkLinkOpen`'s others ('Network: direct link to <label>' when it is
    followed, '... dropped' when the bridge gives up): from then on, when the link ends and why, and when it is back. The first open
    is the open line alone, and a link this neuron ended itself is not said to have ended."""

    @pytest.fixture
    def said(self, monkeypatch):
        lines = []
        monkeypatch.setattr('satorineuron.logging.info', lambda text, **k: lines.append((text, k.get('color'))))
        return lines

    @staticmethod
    def told(said, link):
        return [line for line in said if link.label in line[0]]

    class Channels(list):
        """The channels a link's dials opened; `fail`, an error for its dials to raise instead (the bridge was given the dial at its
        making, so the test cannot swap it later)."""
        fail = None

    @staticmethod
    async def up(neuron, dialer):
        """A link whose dials open a channel (`made` has them), and nostr-sdk's first socket on it, once it is open."""
        follow(neuron, pub(1), 'a')
        neuron._networkClients = {'ws://a': relay(pub(1))}
        made = TestWhatTheLogSays.Channels()

        async def dial(peer):
            if made.fail is not None:
                raise made.fail
            channel = Emitter()
            channel.send, channel.close = mock.Mock(), mock.Mock()
            made.append(channel)
            return channel
        neuron._direct.dial = dial
        await dial_pass(neuron)
        link = neuron._networkLinks[pub(1)]
        ws = await connect(link.bridge.url)
        await until(lambda: link.bridge.state == 'open')
        return link, made, ws

    async def test_the_first_open_is_the_open_line_alone(self, neuron, dialer, said):
        link, made, ws = await self.up(neuron, dialer)
        await asyncio.sleep(0.1)
        assert self.told(said, link) == [(f'Network: direct link to {link.label}', 'cyan')]

    @pytest.mark.parametrize('how, why', [('channel', 'the channel closed'), ('socket', 'its socket closed')])
    async def test_a_link_that_ended_says_why_in_yellow(self, neuron, dialer, said, how, why):
        link, made, ws = await self.up(neuron, dialer)
        if how == 'channel':
            made[0].emit('close')
        else:
            await ws.close()
        await until(lambda: len(self.told(said, link)) == 2)
        await asyncio.sleep(0.1)
        assert self.told(said, link)[1:] == [(f'Network: direct link to {link.label} ended: {why}', 'yellow')]

    async def test_the_link_that_opens_again_says_it_is_back_in_cyan_each_time(self, neuron, dialer, said):
        link, made, ws = await self.up(neuron, dialer)
        for n in (1, 2):
            made[-1].emit('close')
            await until(lambda: link.bridge.state == 'connecting')
            ws = await connect(link.bridge.url)  # nostr-sdk's dial again
            await until(lambda: link.bridge.state == 'open')
        await asyncio.sleep(0.1)
        ended, back = (f'Network: direct link to {link.label} ended: the channel closed', 'yellow'), (f'Network: direct link to {link.label} is back', 'cyan')
        assert self.told(said, link)[1:] == [ended, back, ended, back]

    async def test_a_redial_that_does_not_open_says_nothing_of_a_return(self, neuron, dialer, said):
        link, made, ws = await self.up(neuron, dialer)
        made[0].emit('close')
        await until(lambda: len(self.told(said, link)) == 2)
        made.fail = RuntimeError('No answer came through the relays.')
        await knock(link)
        await asyncio.sleep(0.1)
        assert [t for t, _ in self.told(said, link)][1:] == [f'Network: direct link to {link.label} ended: the channel closed']

    async def test_a_link_this_neuron_ended_is_not_said_to_have_ended(self, neuron, dialer, said):
        link, made, ws = await self.up(neuron, dialer)
        await neuron._networkLinkEnd(pub(1))
        await asyncio.sleep(0.1)
        assert self.told(said, link) == [(f'Network: direct link to {link.label}', 'cyan')]

    async def test_nor_when_its_socket_closes_after_the_link_left_the_table(self, neuron, dialer, said):
        """_networkLinkEnd takes the link out of the table first, then stops the client, which closes nostr-sdk's socket: the end it
        hears of is ours."""
        link, made, ws = await self.up(neuron, dialer)
        del neuron._networkLinks[pub(1)]
        await ws.close()
        await asyncio.sleep(0.1)
        assert self.told(said, link) == [(f'Network: direct link to {link.label}', 'cyan')]
        neuron._networkLinks[pub(1)] = link  # for the fixture to close


class Behind:
    """Our one relay, and a publisher's Direct behind it, joined as a relay joins them: a setup message the neuron's Direct signs reaches
    the publisher's onSignal, and its answer the neuron's. `down` is an outage of ours: the relay takes no setup message. `deaf` is a
    peer that cannot link: it is offered the link (its `_offers` count it) and its answer reaches no one. `offers` are the setup
    messages the relay took."""

    def __init__(self, neuron, rtc):
        self.neuron, self.peer = neuron, Peer([], rtc)
        self.down = self.deaf = False
        self.offers, self.tasks = [], []
        self.client = relay(self.peer.key.pubkey)
        self.client.publish_event = self.publish
        self.peer.direct._send = self.answer

    async def publish(self, event):
        if self.down:
            return False
        self.offers.append(event)
        self.tasks.append(asyncio.ensure_future(self.peer.direct.onSignal(event)))
        return True

    async def answer(self, event):
        if self.deaf:
            return 0
        self.tasks.append(asyncio.ensure_future(self.neuron._direct.onSignal(event)))
        return 1

    async def linked(self, neuron, *names):
        """The neuron follows the publisher and has its link made (the bridge is up, and no socket has dialed it yet)."""
        follow(neuron, self.peer.key.pubkey, *names)
        neuron._networkClients = {'ws://a': self.client}
        await dial_pass(neuron)
        return neuron._networkLinks[self.peer.key.pubkey]


class TestOurOutage:
    """A network outage of ours (a router restart of about two minutes) leaves every out link with about eight dials of nostr-sdk's
    redial (each about 13 s after the one before), and no relay of ours takes the offer of any: nothing reaches the publisher, so the
    link is not the fault, and does not cost the hour (the backoff of a link that does not come up)."""

    async def test_the_links_stay_through_the_outage_and_open_at_the_first_dial_after_it(self, neuron, dialer, rtc):
        behind = Behind(neuron, rtc)
        key = behind.peer.key.pubkey
        link = await behind.linked(neuron, 'a')
        behind.down = True
        await knock(link, 8)
        assert neuron._networkLinks == {key: link} and not link.client.stopped and not link.task.done()
        assert key not in neuron._networkDirectBackoff
        assert behind.offers == [] and behind.peer.direct._offers == {}  # the publisher was asked nothing
        behind.down = False
        async with connect(link.bridge.url):
            await until(lambda: link.bridge.state == 'open')
            assert neuron._networkLinks == {key: link} and key not in neuron._networkDirectBackoff
            assert len(behind.offers) == 1 and len(behind.peer.direct._offers[neuron.nostrPubkey]) == 1  # one of the 6 in 10 minutes

    async def test_a_peer_that_cannot_link_has_3_offers_and_then_its_hour_as_before(self, neuron, dialer, rtc):
        neuron._direct = ours(neuron, rtc, answerMs=150)
        behind = Behind(neuron, rtc)
        behind.deaf = True
        link = await behind.linked(neuron, 'a')
        await knock(link, 3)
        await until(lambda: neuron._networkLinks == {})
        await until(lambda: link.client.stopped and link.task.done())
        await refused(link)
        drops, not_before = neuron._networkDirectBackoff[behind.peer.key.pubkey]
        assert drops == 1 and 3590 <= not_before - time.monotonic() <= 3600
        assert len(behind.offers) == 3 and len(behind.peer.direct._offers[neuron.nostrPubkey]) == 3
        await dial_pass(neuron)  # within the hour: not dialed again
        assert neuron._networkLinks == {} and len(behind.offers) == 3

    async def test_the_outage_is_between_the_offers_of_a_peer_that_cannot_link_and_it_has_the_same_3_not_more(self, neuron, dialer, rtc):
        """The dials of an outage send no offer, and neither add to the failures of the peer's nor clear them: its third offer ends the
        link, never later (the publisher refuses from its 7th in 10 minutes), never sooner."""
        neuron._direct = ours(neuron, rtc, answerMs=150)
        behind = Behind(neuron, rtc)
        behind.deaf = True
        key = behind.peer.key.pubkey
        link = await behind.linked(neuron, 'a')
        await knock(link)
        behind.down = True
        await knock(link, 3)
        behind.down = False
        await knock(link)
        behind.down = True
        await knock(link, 2)
        behind.down = False
        assert neuron._networkLinks == {key: link} and key not in neuron._networkDirectBackoff  # two offers of three
        await knock(link)
        await until(lambda: neuron._networkLinks == {})
        assert neuron._networkDirectBackoff[key][0] == 1
        assert len(behind.offers) == 3 and len(behind.peer.direct._offers[neuron.nostrPubkey]) == 3 < behind.peer.direct.offersPer


class TestFollowRefresh:

    async def test_each_link_is_given_its_publishers_streams_and_the_relays_all(self, neuron, dialer):
        follow(neuron, pub(1), 'a')
        follow(neuron, pub(2), 'x')
        asked = relay(pub(1), pub(2))
        neuron._networkClients = {'ws://a': asked}
        await dial_pass(neuron)
        follow(neuron, pub(1), 'b')
        follow(neuron, pub(3), 'm')
        await neuron._networkRefreshFollowed()
        assert dialer.of(pub(1)).follows[-1] == streams(pub(1), 'a', 'b')
        assert dialer.of(pub(2)).follows[-1] == streams(pub(2), 'x')
        asked.set_followed_streams.assert_awaited_once_with(
            streams(pub(1), 'a', 'b') + streams(pub(2), 'x') + streams(pub(3), 'm'))

    async def test_a_publisher_no_longer_followed_gets_nothing_to_follow(self, neuron, dialer):
        follow(neuron, pub(1), 'a')
        neuron._networkClients = {'ws://a': relay(pub(1))}
        await dial_pass(neuron)
        neuron.networkDB.unsubscribe('a', pub(1))
        await neuron._networkRefreshFollowed()
        assert dialer.of(pub(1)).follows[-1] == []

    async def test_a_link_that_cannot_be_updated_does_not_stop_the_rest(self, neuron, dialer):
        follow(neuron, pub(1), 'a')
        follow(neuron, pub(2), 'x')
        asked = relay(pub(1), pub(2))
        neuron._networkClients = {'ws://a': asked}
        await dial_pass(neuron)
        dialer.of(pub(1)).set_followed_streams = mock.AsyncMock(side_effect=RuntimeError('Client not running'))
        follow(neuron, pub(2), 'y')
        await neuron._networkRefreshFollowed()
        assert dialer.of(pub(2)).follows[-1] == streams(pub(2), 'x', 'y')
        asked.set_followed_streams.assert_awaited_once()

    async def test_a_refresh_with_no_link_is_what_it_was(self, neuron):
        follow(neuron, pub(1), 'a')
        asked = relay()
        neuron._networkClients = {'ws://a': asked}
        await neuron._networkRefreshFollowed()
        asked.set_followed_streams.assert_awaited_once_with(streams(pub(1), 'a'))


class TestNotARelay:

    async def test_sending_the_relay_list_the_connected_list_and_the_prune_never_touch_a_link(self, neuron):
        client = mock.Mock()   # any call on it is noted
        neuron._networkLinks = {pub(1): SimpleNamespace(client=client, bridge=mock.Mock(), frames=mock.Mock(), task=None, label=link_label(pub(1)))}
        kept, other = relay(), relay()
        for c in (kept, other):
            c.is_connected = mock.AsyncMock(return_value=True)
            c.publish_observation = mock.AsyncMock(return_value=True)
            c.publish_relay_list = mock.AsyncMock()
            c.stop = mock.AsyncMock()
        neuron._networkClients = {'ws://kept': kept, 'ws://other': other}
        neuron._networkSubscribed = {'ws://kept': set(), 'ws://other': set()}
        neuron._networkPlan = {'relays': ['ws://kept', 'ws://other']}
        neuron._networkHeld = ['ws://kept']
        obs = SimpleNamespace(stream_name='s', seq_num=1, value=1)
        assert await neuron._networkSend(obs, mock.Mock()) == 2
        assert await neuron._networkConnectedRelays() == ['ws://kept', 'ws://other']
        await neuron._networkPublishRelayList(['ws://kept'])
        await neuron._networkPrune()
        assert list(neuron._networkClients) == ['ws://kept']   # the prune let the other go: it does act
        assert client.mock_calls == []
        assert list(neuron._networkLinks) == [pub(1)]


class TestTheLoop:

    async def test_the_pass_comes_right_after_the_publisher_connections_with_the_config_class(self, neuron):
        calls, given = [], []
        loop_of(neuron, calls)

        async def dial_pass_(ConfigClass):
            calls.append('_networkDirectPass')
            given.append(ConfigClass)
        neuron._networkDirectPass = dial_pass_
        task = await one_pass(neuron, calls)
        i = calls.index('_networkEnsurePublisherConnections')
        assert calls[i + 1:i + 3] == ['_networkDirectPass', '_networkPrune']
        assert given == [SatoriNostrConfig]
        await end(task)

    async def test_a_pass_that_fails_does_not_stop_the_loop(self, neuron):
        calls = []
        loop_of(neuron, calls)

        async def broken(ConfigClass):
            calls.append('_networkDirectPass')
            raise RuntimeError('unforeseen')
        neuron._networkDirectPass = broken
        task = await one_pass(neuron, calls)   # reaches the end of the pass
        assert '_networkPrune' in calls and '_networkDirectPass' in calls
        await end(task)

    async def test_the_loop_starts_with_no_links_and_ends_closing_every_one_and_stopping_the_direct(self, neuron):
        calls = []
        loop_of(neuron, calls)
        stale = SimpleNamespace(client=mock.Mock(), bridge=mock.Mock(), frames=mock.Mock(), task=None, label=link_label(pub(9)))
        neuron._networkLinks = {pub(9): stale}

        def link():
            task = asyncio.ensure_future(asyncio.Event().wait())
            c = SimpleNamespace(client=mock.Mock(stop=mock.AsyncMock()), bridge=mock.Mock(close=mock.AsyncMock()), frames=mock.Mock(), task=task,
                                label=link_label(pub(1)))
            return c
        made = [link(), link()]

        async def dial_pass_(ConfigClass):
            assert neuron._networkLinks == {}   # not the last loop's
            neuron._networkLinks = {pub(1): made[0], pub(2): made[1]}
            calls.append('_networkDirectPass')
        neuron._networkDirectPass = dial_pass_
        task = await one_pass(neuron, calls)
        d = neuron._direct
        d.stop = mock.Mock()
        await end(task)
        for l in made:
            l.client.stop.assert_awaited_once_with()
            l.bridge.close.assert_awaited_once_with()
            assert l.task.cancelled() or l.task.done()
        assert neuron._networkLinks == {}
        d.stop.assert_called_once_with()
        stale.client.stop.assert_not_called()   # the loop before's, bound to its dead loop: dropped, not touched

    async def test_a_link_that_will_not_close_does_not_keep_the_direct_running(self, neuron):
        calls = []
        loop_of(neuron, calls)

        async def dial_pass_(ConfigClass):
            neuron._networkLinks = {pub(1): SimpleNamespace(
                client=mock.Mock(stop=mock.AsyncMock(side_effect=RuntimeError('Client is not running'))),
                bridge=mock.Mock(close=mock.AsyncMock(side_effect=OSError('gone'))), frames=mock.Mock(), task=None,
                label=link_label(pub(1)))}
            calls.append('_networkDirectPass')
        neuron._networkDirectPass = dial_pass_
        task = await one_pass(neuron, calls)
        neuron._direct.stop = mock.Mock()
        d = neuron._direct
        await end(task)
        d.stop.assert_called_once_with()


# ── Central's ICE endpoint down when the neuron starts ───────────────

@pytest.fixture
def clock(monkeypatch):
    """The loop's waits in virtual time: one of a second or more is noted (when it began, how long it asked) and ends at once, the
    time moving on by it; one of 600 s or more, the rest of the hour, never ends. Shorter waits are the tests' own, in real time."""
    real = asyncio.sleep
    c = SimpleNamespace(now=0.0, asked=[])

    async def sleep(delay, *a):
        if delay < 1:
            return await real(delay, *a)
        c.asked.append((c.now, delay))
        if delay >= 600:
            await asyncio.Event().wait()
        c.now += delay
        await real(0)
    monkeypatch.setattr(asyncio, 'sleep', sleep)
    return c


def central_back_after(neuron, clock, refusals):
    """Central refuses the ICE servers to the first `refusals` asks and gives them to the rest. -> the virtual times it was asked at."""
    asked = []

    def ice():
        asked.append(clock.now)
        if len(asked) <= refusals:
            raise ConnectionError('Connection refused')
        return ICE
    neuron.server.getIceServers.side_effect = ice
    return asked


def ice_loop(neuron, calls, opened, clock):
    """The loop, started, on a neuron that follows a publisher that takes links: everything it calls stubbed but the direct pass
    and the link it opens (the step that connects the relays gives the pass its relay), its Direct on the virtual time.
    `opened` gets the virtual time of each link."""
    follow(neuron, pub(1), 'a')
    loop_of(neuron, calls)
    del neuron._networkDirectPass  # the real one

    async def connect(*a, **k):  # the loop clears the clients at its start
        calls.append('_networkEnsurePublisherConnections')
        neuron._networkClients = {'ws://a': relay(pub(1))}
    neuron._networkEnsurePublisherConnections = connect
    real = neuron._networkLinkOpen

    async def link_open(provider, ConfigClass):
        opened.append(clock.now)
        await real(provider, ConfigClass)
    neuron._networkLinkOpen = link_open
    init = neuron._networkDirectInit
    base = time.time()

    def init_on_the_clock():  # its Direct holds off a failed ask for a minute: of the virtual time the waits above move
        init()
        neuron._direct.now = lambda: base + clock.now
    neuron._networkDirectInit = init_on_the_clock
    return asyncio.ensure_future(neuron._networkReconcileLoop())


def once_each(calls):
    """The loop's steps, in the pass, each named once at most: the rest of the loop has not run again."""
    names = [c for c in calls if isinstance(c, str)]
    return all(names.count(n) == 1 for n in names)


class TestIceDownAtStart:
    """A Lite that starts while Central's ICE endpoint is down has no servers at the loop's first pass and so no link, and the loop's
    next pass is an hour away: an outage of Central's must not cost an hour of links. The direct pass is tried again (alone) a minute
    on, and again until Central answers; the rest of the loop is not run more often, and the hour is kept."""

    async def test_the_link_comes_within_a_minute_of_central_being_back(self, neuron, dialer, clock):
        calls, opened = [], []
        asked = central_back_after(neuron, clock, 10)
        task = ice_loop(neuron, calls, opened, clock)
        try:
            await until(lambda: len(opened) == 1)
            await until(lambda: pub(1) in neuron._networkLinks)
        finally:
            await end(task)
        back = asked[9] + 1  # Central is back a second after the tenth refusal
        assert len(asked) == 11 and asked[-1] == opened[0]  # the next ask was answered, and the link opened in that pass
        assert opened[0] - back < 75  # the pass: 60 s after the ask, and 75 at the most

    async def test_it_asks_central_no_oftener_than_a_minute_while_it_stays_down(self, neuron, dialer, clock):
        calls, opened = [], []
        asked = central_back_after(neuron, clock, 10 ** 9)
        task = ice_loop(neuron, calls, opened, clock)
        try:
            await until(lambda: clock.now >= 1800)
        finally:
            await end(task)
        asked = [t for t in asked if t <= 1800]  # the clock runs on till the poll sees it, and past the hour a pass comes between
        assert asked[0] == 0 and len(asked) >= 20  # at the first pass, and about once a minute after it
        gaps = [b - a for a, b in zip(asked, asked[1:])]
        assert all(60 <= g <= 75 for g in gaps)
        assert len({round(g, 3) for g in gaps}) > 1  # not in step: neurons that began together do not ask Central together
        assert opened == [] and neuron._networkLinks == {}

    async def test_the_rest_of_the_loop_does_not_run_while_it_waits_and_the_hour_is_kept(self, neuron, dialer, clock):
        calls, opened = [], []
        central_back_after(neuron, clock, 10)
        task = ice_loop(neuron, calls, opened, clock)
        try:
            await until(lambda: len(opened) == 1)
            await until(lambda: clock.asked and clock.asked[-1][1] >= 600)  # the rest of the hour: the loop sits in it
            assert once_each(calls)  # the plan, the reconcile, the market, the relays... as at the first pass, not again
            assert 3600 <= sum(d for _, d in clock.asked) <= 3900  # the retries and the rest add up to the hour as it was
            assert len(clock.asked) > 5  # the minutes were waited in steps
        finally:
            await end(task)

    async def test_with_central_there_at_the_start_the_loop_waits_its_hour_in_one_wait_as_before(self, neuron, dialer, clock):
        calls, opened = [], []
        asked = central_back_after(neuron, clock, 0)
        task = ice_loop(neuron, calls, opened, clock)
        try:
            await until(lambda: len(opened) == 1 and clock.asked)
            assert opened == [0.0] and asked == [0.0]
            assert len(clock.asked) == 1 and 3600 <= clock.asked[0][1] <= 3900
            assert once_each(calls)
        finally:
            await end(task)

    async def test_a_retry_that_fails_ends_the_retries_and_the_hour_is_waited_out(self, neuron, dialer, clock, caplog):
        calls, opened = [], []
        task = ice_loop(neuron, calls, opened, clock)
        passes = []

        async def dial_pass_(ConfigClass):
            passes.append(clock.now)
            if len(passes) == 2:
                raise RuntimeError('unforeseen')
            return True  # no servers yet
        neuron._networkDirectPass = dial_pass_
        try:
            await until(lambda: clock.asked and clock.asked[-1][1] >= 600)
            assert len(passes) == 2  # the first pass of the loop, and the retry that failed: no third
            assert 3600 <= sum(d for _, d in clock.asked) <= 3900
            assert 'unforeseen' in caplog.text
        finally:
            await end(task)


class TestIceWaitIsToldByThePass:

    async def test_a_pass_with_no_ice_servers_says_it_stopped_for_them(self, neuron, dialer):
        no_ice(neuron)
        follow(neuron, pub(1), 'a')
        neuron._networkClients = {'ws://a': relay(pub(1))}
        assert await neuron._networkDirectPass(SatoriNostrConfig) is True

    async def test_a_pass_with_them_says_it_did_not(self, neuron, dialer):
        follow(neuron, pub(1), 'a')
        neuron._networkClients = {'ws://a': relay(pub(1))}
        assert not await neuron._networkDirectPass(SatoriNostrConfig)
        assert list(neuron._networkLinks) == [pub(1)]

    async def test_and_one_with_no_direct_says_it_did_not(self, neuron, dialer):
        neuron._direct = None
        assert not await neuron._networkDirectPass(SatoriNostrConfig)


# ── D2 end to end: a value over a link ───────────────────────────────

class Publisher(Peer):
    """A second neuron's side: its Direct hooked both ways (as _networkConnect hooks ours) to a relay client of its own on the
    one relay, which announces a stream (with the tag, the client's `direct` flag) and publishes its values."""

    async def start(self):
        for c in self.clients:
            c.set_direct_hooks(on_signal=self.direct.onSignal, record=self.direct.record)
            await c.start()

    def meta(self, name):
        from satorilib.satori_nostr.models import DatastreamMetadata
        return DatastreamMetadata(stream_name=name, nostr_pubkey=self.key.pubkey, name=name, description='', encrypted=False,
                                  price_per_obs=0, created_at=int(time.time()), cadence_seconds=60, tags=[])

    async def announce(self, name):
        return await self.clients[0].announce_datastream(self.meta(name))

    async def say(self, name, seq, value):
        from satorilib.satori_nostr.models import DatastreamObservation
        return await self.clients[0].publish_observation(
            DatastreamObservation(stream_name=name, timestamp=int(time.time()), value=value, seq_num=seq), self.meta(name))


class TestEndToEnd:

    async def test_a_value_the_publisher_made_arrives_over_the_link_a_real_client_dialed_over_a_real_bridge(self, neuron, relays, rtc):
        """The whole of D2 with nothing of ours faked but the peer connections: the neuron finds the tag on the publisher's
        announcement through its relay client, dials through the Direct (its offer and the answer on the relay), the link's
        SatoriNostr follows the stream over the bridge and the channel, and the publisher's Direct serves what it kept and pushes
        what comes after. The neuron's own relay client follows nothing, so the relay is not the way a value comes."""
        relay = relays[0]
        neuron._direct = ours(neuron, rtc)
        pub = Publisher([relay], rtc)
        got = []

        async def process(obs):
            got.append((obs.stream_name, obs.nostr_pubkey, obs.observation.seq_num, obs.observation.value))
        neuron._networkProcessObservation = process
        try:
            await pub.start()
            assert await pub.announce('gold')
            assert await pub.say('gold', 1, 42.5)
            await neuron._networkConnect(relay.url, SatoriNostrConfig)  # before the follow: the relay client asks for no stream
            follow(neuron, pub.key.pubkey, 'gold')
            await neuron._networkDirectPass(SatoriNostrConfig)
            link = neuron._networkLinks[pub.key.pubkey]
            assert link.client is not neuron._networkClients[relay.url] and list(neuron._networkClients) == [relay.url]
            await until(lambda: got == [('gold', pub.key.pubkey, 1, 42.5)], seconds=10)  # the one kept, served on the link's REQ
            await pub.say('gold', 2, 43.5)
            await until(lambda: len(got) == 2, seconds=10)  # and one made after the link was up, pushed
            assert got[1] == ('gold', pub.key.pubkey, 2, 43.5)
            # it came over the channel: the publisher's Direct holds one link, with the neuron's stream asked of it
            (served,) = pub.direct._incoming.values()
            assert served.subs
            assert sum(json.loads(f)[0] == 'EVENT' for f in served.channel.sent) == 2
            assert len(rtc.made) == 2  # one connection each side, one link
        finally:
            for link in list(neuron._networkLinks.values()):
                await neuron._networkLinkEnd(link.provider)
            await pub.stop()
            await cleanup(neuron)
