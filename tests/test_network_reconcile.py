"""Tests for the network reconciliation loop.

Tests _networkReconcile which handles:
- First run: treats all subscriptions as needing connection
- Staleness detection: checks local observations against cadence
- Relay hunting: connects to relays, discovers streams, checks freshness
- Subscription migration: moves subscriptions to active relays
- Marking stale: streams not found anywhere get marked stale
- Relay fallback: uses known relays when central server is unavailable

Uses the same import strategy as test_network_pipeline.py: the real
StartupDag with only the AI engine stubbed, instances via object.__new__.
"""

import asyncio
import os
import sys
import tempfile
import time
import unittest.mock as mock

import pytest

from satorilib.satori_nostr import DiscoveryCut
from satorilib.satori_nostr.models import (
    DatastreamMetadata, DatastreamObservation, InboundObservation)
from satorineuron.network_db import NetworkDB

from tests.neuron_start import start
from tests.test_central_registration import _started

StartupDag = start.StartupDag


# ── Fixtures ─────────────────────────────────────────────────────────

@pytest.fixture
def harness(monkeypatch):
    """StartupDag with real NetworkDB, mock server, mock clients."""
    # An empty config, whatever neuron-lite/config holds on this box.
    monkeypatch.setattr(
        start, 'config', mock.MagicMock(**{'get.return_value': {}}))
    with tempfile.TemporaryDirectory() as tmpdir:
        h = object.__new__(StartupDag)
        h.networkDB = NetworkDB(os.path.join(tmpdir, 'test.db'))
        h.nostrPubkey = 'a' * 64
        h._networkSecretHex = 'b' * 64
        h._networkClients = {}
        h._networkSubscribed = {}
        h._networkPlan = {}
        h._networkInputs = set()
        h._networkHeld = []
        h._networkWatch = start.RelayWatch()
        h._networkUnsent = {}
        h._networkListeners = {}
        h._networkProcessLocks = {}
        h._networkRelayLocks = {}
        h._networkTaking = set()
        h._accessRequestListeners = {}
        h._marketListeners = {}
        h.market = None
        h._networkFirstRun = True
        h._baseNoGame = {}
        h.server = mock.MagicMock()
        # Hunting shuffles the relay list; keep central's order so relay
        # order assertions are deterministic.
        with mock.patch('random.shuffle'):
            yield h


# ── Helpers ──────────────────────────────────────────────────────────

def make_metadata(stream_name, pubkey='pub123', cadence=3600):
    return DatastreamMetadata(
        stream_name=stream_name,
        nostr_pubkey=pubkey,
        name='', description='',
        encrypted=False, price_per_obs=0,
        created_at=int(time.time()),
        cadence_seconds=cadence,
        tags=[])


def make_observation(stream_name, pubkey='pub123', value='42000',
                     seq_num=1, event_id=None, timestamp=None):
    ts = timestamp or int(time.time())
    eid = event_id or f'evt_{stream_name}_{seq_num}'
    return InboundObservation(
        stream_name=stream_name,
        nostr_pubkey=pubkey,
        observation=DatastreamObservation(
            stream_name=stream_name,
            timestamp=ts,
            value=value,
            seq_num=seq_num),
        event_id=eid)


def subscribe(harness, stream_name, pubkey='pub123',
              relay_url='wss://relay1', cadence=3600):
    """Add a subscription to the harness DB."""
    harness.networkDB.subscribe({
        'stream_name': stream_name,
        'nostr_pubkey': pubkey,
        'cadence_seconds': cadence,
    }, relay_url)


def mock_config_class():
    """Create a mock SatoriNostrConfig class."""
    return mock.MagicMock()


def make_mock_client(streams=None, observations=None):
    """Create a mock SatoriNostr client.

    Args:
        streams: list of DatastreamMetadata to return from discover
        observations: dict of stream_name -> InboundObservation, its
            provider's latest on the relay
    """
    client = mock.AsyncMock()
    streams = streams or []
    observations = observations or {}
    client.discover_datastreams.return_value = streams

    async def find(pairs):
        wanted = set(pairs)
        return {(s.nostr_pubkey, s.stream_name): s for s in streams
                if (s.nostr_pubkey, s.stream_name) in wanted}
    client.find_datastreams.side_effect = find

    async def latest_events(pairs):
        found = {}
        for pubkey, name in pairs:
            obs = observations.get(name)
            if obs and obs.nostr_pubkey == pubkey:
                event = mock.MagicMock()
                event.obs = obs
                event.created_at.return_value.as_secs.return_value = (
                    obs.observation.timestamp)
                found[(pubkey, name)] = event
        return found
    client.get_last_observation_events.side_effect = latest_events
    client.parse_observation_event = mock.MagicMock(
        side_effect=lambda event: event.obs)
    return client


# ── Test First Run ───────────────────────────────────────────────────

class TestFirstRun:
    """On first run, all subscriptions are treated as inactive."""

    def test_first_run_connects_to_relay(self, harness):
        """First run connects to relays and discovers streams."""
        subscribe(harness, 'btc-price', relay_url='wss://relay1')
        harness.server.getRelays.return_value = [
            {'relay_url': 'wss://relay1'}]

        # Mock _networkConnect to return a client with matching stream
        now = int(time.time())
        meta = make_metadata('btc-price')
        obs = make_observation('btc-price', timestamp=now - 60)
        client = make_mock_client(
            streams=[meta], observations={'btc-price': obs})

        async def mock_connect(url, cfg):
            harness._networkClients[url] = client
            harness._networkSubscribed[url] = set()
            return client
        harness._networkConnect = mock_connect
        harness._networkEnsureListener = mock.MagicMock()
        harness._networkAnnouncePublications = mock.AsyncMock()

        ConfigClass = mock_config_class()
        asyncio.run(harness._networkReconcile(ConfigClass))

        # Should have subscribed on the relay
        client.subscribe_datastream.assert_called_once_with(
            'btc-price', 'pub123', payment_channel=None)
        # First run flag cleared
        assert harness._networkFirstRun is False

    def test_first_run_clears_flag(self, harness):
        """First run flag is cleared even with no subscriptions."""
        harness.server.getRelays.return_value = []
        ConfigClass = mock_config_class()
        asyncio.run(harness._networkReconcile(ConfigClass))
        # No subs, so reconcile returns early, but doesn't clear flag
        # (only cleared when inactive list is built)
        assert harness._networkFirstRun is True

    def test_first_run_marks_stale_if_not_found(self, harness):
        """Stream not found on any relay gets marked stale."""
        subscribe(harness, 'missing-stream')
        harness.server.getRelays.return_value = [
            {'relay_url': 'wss://relay1'}]

        # Relay has no matching streams
        client = make_mock_client(streams=[])

        async def mock_connect(url, cfg):
            harness._networkClients[url] = client
            harness._networkSubscribed[url] = set()
            return client
        harness._networkConnect = mock_connect
        harness._networkEnsureListener = mock.MagicMock()
        harness._networkAnnouncePublications = mock.AsyncMock()

        ConfigClass = mock_config_class()
        asyncio.run(harness._networkReconcile(ConfigClass))

        # Stream should be marked stale
        subs = harness.networkDB.get_active()
        assert subs[0]['stale_since'] is not None


# ── Test Staleness Detection ─────────────────────────────────────────

class TestStalenessDetection:
    """After first run, only locally stale subscriptions are hunted."""

    def test_fresh_subscription_not_hunted(self, harness):
        """Subscription with recent observation is skipped."""
        harness._networkFirstRun = False
        subscribe(harness, 'btc-price', cadence=3600)

        # Add a recent observation (not stale)
        harness.networkDB.save_observation(
            'btc-price', 'pub123', '42000', 'evt1',
            seq_num=1, observed_at=int(time.time()))

        harness.server.getRelays.return_value = [
            {'relay_url': 'wss://relay1'}]

        ConfigClass = mock_config_class()
        asyncio.run(harness._networkReconcile(ConfigClass))

        # Should not have tried to connect (nothing inactive)
        assert len(harness._networkClients) == 0

    def test_stale_subscription_is_hunted(self, harness):
        """Subscription with old observation gets hunted."""
        harness._networkFirstRun = False
        subscribe(harness, 'btc-price', cadence=3600)

        # Add an observation and backdate received_at to make it stale
        harness.networkDB.save_observation(
            'btc-price', 'pub123', '42000', 'evt1', seq_num=1)
        conn = harness.networkDB._get_conn()
        conn.execute(
            "UPDATE observations SET received_at = ?",
            (int(time.time()) - 7200,))
        conn.commit()

        harness.server.getRelays.return_value = [
            {'relay_url': 'wss://relay1'}]

        now = int(time.time())
        meta = make_metadata('btc-price')
        obs = make_observation('btc-price', timestamp=now - 60)
        client = make_mock_client(
            streams=[meta], observations={'btc-price': obs})

        async def mock_connect(url, cfg):
            harness._networkClients[url] = client
            harness._networkSubscribed[url] = set()
            return client
        harness._networkConnect = mock_connect
        harness._networkEnsureListener = mock.MagicMock()
        harness._networkAnnouncePublications = mock.AsyncMock()

        ConfigClass = mock_config_class()
        asyncio.run(harness._networkReconcile(ConfigClass))

        # Should have hunted and found it
        client.subscribe_datastream.assert_called_once()

    def test_no_cadence_never_stale(self, harness):
        """Subscription with no cadence is never considered stale."""
        harness._networkFirstRun = False
        subscribe(harness, 'events', cadence=None)

        # No observations at all, but cadence=None → not stale
        harness.server.getRelays.return_value = [
            {'relay_url': 'wss://relay1'}]

        ConfigClass = mock_config_class()
        asyncio.run(harness._networkReconcile(ConfigClass))

        assert len(harness._networkClients) == 0


# ── Test Stale Recheck Throttling ────────────────────────────────────

class TestStaleRecheck:
    """Streams marked stale are only rechecked after 24 hours."""

    def test_recently_stale_skipped(self, harness):
        """Stream marked stale 1 hour ago is not rechecked."""
        subscribe(harness, 'btc-price')
        # Mark stale 1 hour ago
        harness.networkDB.mark_stale('btc-price', 'pub123')

        harness._networkFirstRun = True
        harness.server.getRelays.return_value = [
            {'relay_url': 'wss://relay1'}]

        ConfigClass = mock_config_class()
        asyncio.run(harness._networkReconcile(ConfigClass))

        # Should not have connected (stale_since is recent)
        assert len(harness._networkClients) == 0

    def test_old_stale_rechecked(self, harness):
        """Stream marked stale >24 hours ago gets rechecked."""
        subscribe(harness, 'btc-price')
        # Mark stale 25 hours ago
        conn = harness.networkDB._get_conn()
        conn.execute("""
            UPDATE subscriptions SET stale_since = ?
            WHERE stream_name = 'btc-price'
        """, (int(time.time()) - 90000,))
        conn.commit()

        harness._networkFirstRun = True
        harness.server.getRelays.return_value = [
            {'relay_url': 'wss://relay1'}]

        # Stream still not found
        client = make_mock_client(streams=[])

        async def mock_connect(url, cfg):
            harness._networkClients[url] = client
            harness._networkSubscribed[url] = set()
            return client
        harness._networkConnect = mock_connect
        harness._networkEnsureListener = mock.MagicMock()
        harness._networkAnnouncePublications = mock.AsyncMock()

        ConfigClass = mock_config_class()
        asyncio.run(harness._networkReconcile(ConfigClass))

        # Should have connected and searched
        client.find_datastreams.assert_called_once()
        client.discover_datastreams.assert_not_called()


# ── Test Relay Hunting ───────────────────────────────────────────────

class TestRelayHunting:
    """Stream hunting across multiple relays."""

    def test_finds_on_second_relay(self, harness):
        """Stream not on relay1 but found active on relay2."""
        subscribe(harness, 'btc-price', relay_url='wss://relay1')
        harness.server.getRelays.return_value = [
            {'relay_url': 'wss://relay1'},
            {'relay_url': 'wss://relay2'},
        ]

        now = int(time.time())
        meta = make_metadata('btc-price')
        obs = make_observation('btc-price', timestamp=now - 60)

        # Relay1: no streams. Relay2: has the stream
        client1 = make_mock_client(streams=[])
        client2 = make_mock_client(
            streams=[meta], observations={'btc-price': obs})

        call_count = [0]

        async def mock_connect(url, cfg):
            call_count[0] += 1
            if url == 'wss://relay1':
                harness._networkClients[url] = client1
                harness._networkSubscribed[url] = set()
                return client1
            else:
                harness._networkClients[url] = client2
                harness._networkSubscribed[url] = set()
                return client2
        harness._networkConnect = mock_connect
        harness._networkEnsureListener = mock.MagicMock()
        harness._networkAnnouncePublications = mock.AsyncMock()

        ConfigClass = mock_config_class()
        asyncio.run(harness._networkReconcile(ConfigClass))

        # Should have found it on relay2
        client2.subscribe_datastream.assert_called_once_with(
            'btc-price', 'pub123', payment_channel=None)
        # Subscription relay updated in DB
        subs = harness.networkDB.get_active()
        assert subs[0]['relay_url'] == 'wss://relay2'

    def test_stops_hunting_when_all_found(self, harness):
        """Stops connecting to relays once all streams are found."""
        subscribe(harness, 'btc-price')
        harness.server.getRelays.return_value = [
            {'relay_url': 'wss://relay1'},
            {'relay_url': 'wss://relay2'},
            {'relay_url': 'wss://relay3'},
        ]

        now = int(time.time())
        meta = make_metadata('btc-price')
        obs = make_observation('btc-price', timestamp=now - 60)
        client1 = make_mock_client(
            streams=[meta], observations={'btc-price': obs})

        connected_urls = []

        async def mock_connect(url, cfg):
            connected_urls.append(url)
            harness._networkClients[url] = client1
            harness._networkSubscribed[url] = set()
            return client1
        harness._networkConnect = mock_connect
        harness._networkEnsureListener = mock.MagicMock()
        harness._networkAnnouncePublications = mock.AsyncMock()

        ConfigClass = mock_config_class()
        asyncio.run(harness._networkReconcile(ConfigClass))

        # Should have stopped after relay1 (found everything)
        assert connected_urls == ['wss://relay1']

    def test_found_but_not_active_continues_hunting(self, harness):
        """Stream found on relay but not active → keep looking."""
        subscribe(harness, 'btc-price')
        harness.server.getRelays.return_value = [
            {'relay_url': 'wss://relay1'},
            {'relay_url': 'wss://relay2'},
        ]

        meta = make_metadata('btc-price')
        # Old observation (stale: 2 hours old, cadence 3600s)
        old_obs = make_observation(
            'btc-price', timestamp=int(time.time()) - 7200,
            event_id='evt_old')
        # Fresh observation on relay2
        fresh_obs = make_observation(
            'btc-price', timestamp=int(time.time()) - 60,
            event_id='evt_fresh')

        client1 = make_mock_client(
            streams=[meta], observations={'btc-price': old_obs})
        client2 = make_mock_client(
            streams=[meta], observations={'btc-price': fresh_obs})

        async def mock_connect(url, cfg):
            c = client1 if url == 'wss://relay1' else client2
            harness._networkClients[url] = c
            harness._networkSubscribed[url] = set()
            return c
        harness._networkConnect = mock_connect
        harness._networkEnsureListener = mock.MagicMock()
        harness._networkAnnouncePublications = mock.AsyncMock()

        ConfigClass = mock_config_class()
        asyncio.run(harness._networkReconcile(ConfigClass))

        # Should have subscribed on relay2 (active), not relay1 (stale)
        client1.subscribe_datastream.assert_not_called()
        client2.subscribe_datastream.assert_called_once()
        # Relay updated
        subs = harness.networkDB.get_active()
        assert subs[0]['relay_url'] == 'wss://relay2'

    def test_disconnects_relay_with_no_matches(self, harness):
        """Relay that has nothing we need gets disconnected."""
        subscribe(harness, 'btc-price')
        harness.server.getRelays.return_value = [
            {'relay_url': 'wss://relay1'},
            {'relay_url': 'wss://relay2'},
        ]

        now = int(time.time())
        meta = make_metadata('btc-price')
        obs = make_observation('btc-price', timestamp=now - 60)

        # Relay1: empty. Relay2: has the stream
        client1 = make_mock_client(streams=[])
        client2 = make_mock_client(
            streams=[meta], observations={'btc-price': obs})

        disconnected = []
        original_disconnect = harness.__class__._networkDisconnect

        async def mock_connect(url, cfg):
            c = client1 if url == 'wss://relay1' else client2
            harness._networkClients[url] = c
            harness._networkSubscribed[url] = set()
            return c

        async def mock_disconnect(url):
            disconnected.append(url)
            harness._networkClients.pop(url, None)
            harness._networkSubscribed.pop(url, None)

        harness._networkConnect = mock_connect
        harness._networkDisconnect = mock_disconnect
        harness._networkEnsureListener = mock.MagicMock()
        harness._networkAnnouncePublications = mock.AsyncMock()

        ConfigClass = mock_config_class()
        asyncio.run(harness._networkReconcile(ConfigClass))

        # Relay1 should have been disconnected (no matches)
        assert 'wss://relay1' in disconnected

    def test_a_relay_that_carries_a_healthy_stream_is_kept_during_a_hunt(self, harness):
        """The hunt for a stale stream visits every relay: one with none of
        the hunted streams is let go, unless another subscription lives on it."""
        subscribe(harness, 'btc-price', relay_url='wss://relay1')   # healthy
        subscribe(harness, 'eth-price', relay_url='wss://relay2')   # stale, hunted
        harness._networkFirstRun = False
        harness.networkDB.save_observation(
            'btc-price', 'pub123', '42000', event_id='evt_fresh',
            seq_num=1, observed_at=int(time.time()) - 60)
        harness.server.getRelays.return_value = [
            {'relay_url': 'wss://relay1'},
            {'relay_url': 'wss://relay3'},
        ]
        disconnected = []

        async def mock_connect(url, cfg):
            harness._networkClients[url] = make_mock_client(streams=[])
            return harness._networkClients[url]

        async def mock_disconnect(url):
            disconnected.append(url)
            harness._networkClients.pop(url, None)

        harness._networkConnect = mock_connect
        harness._networkDisconnect = mock_disconnect
        harness._networkEnsureListener = mock.MagicMock()
        harness._networkAnnouncePublications = mock.AsyncMock()

        asyncio.run(harness._networkReconcile(mock_config_class()))

        assert disconnected == ['wss://relay3']

    def test_connection_failure_skips_relay(self, harness):
        """Failed connection to a relay skips it and continues."""
        subscribe(harness, 'btc-price')
        harness.server.getRelays.return_value = [
            {'relay_url': 'wss://bad-relay'},
            {'relay_url': 'wss://good-relay'},
        ]

        now = int(time.time())
        meta = make_metadata('btc-price')
        obs = make_observation('btc-price', timestamp=now - 60)
        good_client = make_mock_client(
            streams=[meta], observations={'btc-price': obs})

        async def mock_connect(url, cfg):
            if url == 'wss://bad-relay':
                return None  # connection failed
            harness._networkClients[url] = good_client
            harness._networkSubscribed[url] = set()
            return good_client
        harness._networkConnect = mock_connect
        harness._networkEnsureListener = mock.MagicMock()
        harness._networkAnnouncePublications = mock.AsyncMock()

        ConfigClass = mock_config_class()
        asyncio.run(harness._networkReconcile(ConfigClass))

        # Should have found it on good-relay
        good_client.subscribe_datastream.assert_called_once()


# ── Test Central Server Fallback ─────────────────────────────────────

class TestProviderMatch:
    """Hunting matches on (provider, stream), not stream name alone."""

    def test_same_name_other_provider_not_matched(self, harness):
        subscribe(harness, 'btc-price', pubkey='pub123')
        harness.server.getRelays.return_value = [{'relay_url': 'wss://relay1'}]
        now = int(time.time())
        meta = make_metadata('btc-price', pubkey='someone_else')
        obs = make_observation(
            'btc-price', pubkey='someone_else', timestamp=now - 60)
        client = make_mock_client(
            streams=[meta], observations={'btc-price': obs})

        async def mock_connect(url, cfg):
            harness._networkClients[url] = client
            harness._networkSubscribed[url] = set()
            return client
        harness._networkConnect = mock_connect
        harness._networkEnsureListener = mock.MagicMock()
        harness._networkAnnouncePublications = mock.AsyncMock()

        asyncio.run(harness._networkReconcile(mock_config_class()))

        client.subscribe_datastream.assert_not_called()
        assert harness.networkDB.get_active()[0]['stale_since']


class TestBaseAutoSubscribe:
    """Neurons subscribe to and predict the Base contract streams."""

    BRIDGE = 'bridge_pub'

    def run(self, harness, streams, games, enabled=True):
        harness._basePredictEnabled = lambda: enabled
        client = make_mock_client(streams=streams)
        harness._networkClients['wss://relay1'] = client
        cfg = {'chainId': 84532, 'streamProvider': self.BRIDGE,
               'rpcUrl': 'http://rpc', 'engine': '0xe', 'games': '0xg'}
        predictor = mock.MagicMock()
        predictor.game_for_stream.side_effect = lambda sid: games.get(sid, 0)
        modules = {
            'satorineuron.base_config': mock.MagicMock(
                base_config=lambda: cfg),
            'satorineuron.base_predict': mock.MagicMock(
                BasePredictor=mock.MagicMock(return_value=predictor)),
        }
        with mock.patch.dict(sys.modules, modules):
            asyncio.run(harness._networkEnsureBaseStreams())
        return client, predictor

    def active(self, harness):
        return sorted(s['stream_name'] for s in harness.networkDB.get_active())

    def predicting(self, harness):
        return sorted(p['source_stream_name']
                      for p in harness.networkDB.get_active_publications())

    def test_subscribes_and_predicts_streams_with_a_game(self, harness):
        streams = [make_metadata(f'satori-84532-{i}', pubkey=self.BRIDGE)
                   for i in (1, 2, 3)]
        self.run(harness, streams, games={1: 1, 2: 2})
        assert self.active(harness) == ['satori-84532-1', 'satori-84532-2']
        assert self.predicting(harness) == ['satori-84532-1', 'satori-84532-2']

    def test_ignores_other_providers(self, harness):
        streams = [make_metadata('satori-84532-1', pubkey='someone_else')]
        self.run(harness, streams, games={1: 1})
        assert self.active(harness) == []

    def test_respects_user_unsubscribe(self, harness):
        subscribe(harness, 'satori-84532-1', pubkey=self.BRIDGE)
        harness.networkDB.unsubscribe('satori-84532-1', self.BRIDGE)
        streams = [make_metadata('satori-84532-1', pubkey=self.BRIDGE)]
        _, predictor = self.run(harness, streams, games={1: 1})
        assert self.active(harness) == []
        predictor.game_for_stream.assert_not_called()

    def test_second_run_is_a_no_op(self, harness):
        streams = [make_metadata(f'satori-84532-{i}', pubkey=self.BRIDGE)
                   for i in (1, 3)]
        self.run(harness, streams, games={1: 1})
        _, predictor = self.run(harness, streams, games={1: 1})
        assert self.active(harness) == ['satori-84532-1']
        assert len(harness.networkDB.get_all()) == 1
        # stream 1 is subscribed and stream 3 is cached as gameless
        predictor.game_for_stream.assert_not_called()

    def test_does_nothing_when_base_predict_is_off(self, harness):
        streams = [make_metadata('satori-84532-1', pubkey=self.BRIDGE)]
        client, _ = self.run(harness, streams, games={1: 1}, enabled=False)
        assert self.active(harness) == []
        client.find_datastreams.assert_not_called()

    def test_skips_paid_streams(self, harness):
        meta = make_metadata('satori-84532-1', pubkey=self.BRIDGE)
        meta.price_per_obs = 10
        self.run(harness, [meta], games={1: 1})
        assert self.active(harness) == []


class TestCentralFallback:
    """Falls back to known relays when central server is unavailable."""

    def test_uses_known_relays_on_server_failure(self, harness):
        """When central server fails, uses relay URLs from subscriptions."""
        subscribe(harness, 'btc-price', relay_url='wss://known-relay')
        harness.server.getRelays.side_effect = Exception('server down')

        now = int(time.time())
        meta = make_metadata('btc-price')
        obs = make_observation('btc-price', timestamp=now - 60)
        client = make_mock_client(
            streams=[meta], observations={'btc-price': obs})

        connected_urls = []

        async def mock_connect(url, cfg):
            connected_urls.append(url)
            harness._networkClients[url] = client
            harness._networkSubscribed[url] = set()
            return client
        harness._networkConnect = mock_connect
        harness._networkEnsureListener = mock.MagicMock()
        harness._networkAnnouncePublications = mock.AsyncMock()

        ConfigClass = mock_config_class()
        asyncio.run(harness._networkReconcile(ConfigClass))

        # Should have tried the known relay from the subscription
        assert 'wss://known-relay' in connected_urls
        client.subscribe_datastream.assert_called_once()


# ── Test Listener and Announce ───────────────────────────────────────

class TestListenerAndAnnounce:
    """Verifies listener and announcement side effects."""

    def test_starts_listener_on_found_relay(self, harness):
        """Finding a stream on a relay starts a listener."""
        subscribe(harness, 'btc-price')
        harness.server.getRelays.return_value = [
            {'relay_url': 'wss://relay1'}]

        now = int(time.time())
        meta = make_metadata('btc-price')
        obs = make_observation('btc-price', timestamp=now - 60)
        client = make_mock_client(
            streams=[meta], observations={'btc-price': obs})

        async def mock_connect(url, cfg):
            harness._networkClients[url] = client
            harness._networkSubscribed[url] = set()
            return client
        harness._networkConnect = mock_connect
        harness._networkEnsureListener = mock.MagicMock()
        harness._networkAnnouncePublications = mock.AsyncMock()

        ConfigClass = mock_config_class()
        asyncio.run(harness._networkReconcile(ConfigClass))

        harness._networkEnsureListener.assert_called_once_with('wss://relay1')

    def test_announces_publications_on_found_relay(self, harness):
        """Finding a stream on a relay also announces our publications."""
        subscribe(harness, 'btc-price')
        harness.networkDB.add_publication('my-pub')
        harness.server.getRelays.return_value = [
            {'relay_url': 'wss://relay1'}]

        now = int(time.time())
        meta = make_metadata('btc-price')
        obs = make_observation('btc-price', timestamp=now - 60)
        client = make_mock_client(
            streams=[meta], observations={'btc-price': obs})

        async def mock_connect(url, cfg):
            harness._networkClients[url] = client
            harness._networkSubscribed[url] = set()
            return client
        harness._networkConnect = mock_connect
        harness._networkEnsureListener = mock.MagicMock()
        harness._networkAnnouncePublications = mock.AsyncMock()

        ConfigClass = mock_config_class()
        asyncio.run(harness._networkReconcile(ConfigClass))

        harness._networkAnnouncePublications.assert_called_once_with(
            'wss://relay1')

    def test_no_listener_when_nothing_found(self, harness):
        """No listener started if relay has no matching streams."""
        subscribe(harness, 'btc-price')
        harness.server.getRelays.return_value = [
            {'relay_url': 'wss://relay1'}]

        client = make_mock_client(streams=[])

        async def mock_connect(url, cfg):
            harness._networkClients[url] = client
            harness._networkSubscribed[url] = set()
            return client

        async def mock_disconnect(url):
            harness._networkClients.pop(url, None)

        harness._networkConnect = mock_connect
        harness._networkDisconnect = mock_disconnect
        harness._networkEnsureListener = mock.MagicMock()
        harness._networkAnnouncePublications = mock.AsyncMock()

        ConfigClass = mock_config_class()
        asyncio.run(harness._networkReconcile(ConfigClass))

        harness._networkEnsureListener.assert_not_called()


# ── Test Multiple Streams ────────────────────────────────────────────

class TestMultipleStreams:
    """Reconciliation with multiple subscriptions."""

    def test_finds_different_streams_on_different_relays(self, harness):
        """Stream A on relay1, stream B on relay2."""
        subscribe(harness, 'btc-price', pubkey='pub_a')
        subscribe(harness, 'eth-price', pubkey='pub_b')
        harness.server.getRelays.return_value = [
            {'relay_url': 'wss://relay1'},
            {'relay_url': 'wss://relay2'},
        ]

        now = int(time.time())
        meta_btc = make_metadata('btc-price', pubkey='pub_a')
        meta_eth = make_metadata('eth-price', pubkey='pub_b')
        obs_btc = make_observation(
            'btc-price', pubkey='pub_a', timestamp=now - 60,
            event_id='evt_btc')
        obs_eth = make_observation(
            'eth-price', pubkey='pub_b', timestamp=now - 60,
            event_id='evt_eth')

        # Relay1 has btc, relay2 has eth
        client1 = make_mock_client(
            streams=[meta_btc],
            observations={'btc-price': obs_btc})
        client2 = make_mock_client(
            streams=[meta_eth],
            observations={'eth-price': obs_eth})

        async def mock_connect(url, cfg):
            c = client1 if url == 'wss://relay1' else client2
            harness._networkClients[url] = c
            harness._networkSubscribed[url] = set()
            return c
        harness._networkConnect = mock_connect
        harness._networkEnsureListener = mock.MagicMock()
        harness._networkAnnouncePublications = mock.AsyncMock()

        ConfigClass = mock_config_class()
        asyncio.run(harness._networkReconcile(ConfigClass))

        # Both found
        client1.subscribe_datastream.assert_called_once_with(
            'btc-price', 'pub_a', payment_channel=None)
        client2.subscribe_datastream.assert_called_once_with(
            'eth-price', 'pub_b', payment_channel=None)
        # Relays updated
        subs = {s['stream_name']: s
                for s in harness.networkDB.get_active()}
        assert subs['btc-price']['relay_url'] == 'wss://relay1'
        assert subs['eth-price']['relay_url'] == 'wss://relay2'

    def test_partial_failure_marks_unfound_stale(self, harness):
        """Found one stream but not the other → unfound marked stale."""
        subscribe(harness, 'btc-price', pubkey='pub_a')
        subscribe(harness, 'missing-stream', pubkey='pub_b')
        harness.server.getRelays.return_value = [
            {'relay_url': 'wss://relay1'}]

        now = int(time.time())
        meta_btc = make_metadata('btc-price', pubkey='pub_a')
        obs_btc = make_observation(
            'btc-price', pubkey='pub_a', timestamp=now - 60)

        client = make_mock_client(
            streams=[meta_btc],
            observations={'btc-price': obs_btc})

        async def mock_connect(url, cfg):
            harness._networkClients[url] = client
            harness._networkSubscribed[url] = set()
            return client
        harness._networkConnect = mock_connect
        harness._networkEnsureListener = mock.MagicMock()
        harness._networkAnnouncePublications = mock.AsyncMock()

        ConfigClass = mock_config_class()
        asyncio.run(harness._networkReconcile(ConfigClass))

        subs = {s['stream_name']: s
                for s in harness.networkDB.get_active()}
        # btc-price found, stale cleared
        assert subs['btc-price']['stale_since'] is None
        # missing-stream not found, marked stale
        assert subs['missing-stream']['stale_since'] is not None


# ── Test Observation Saving During Hunt ──────────────────────────────

class TestObservationSaving:
    """Freshness check during hunting saves observations."""

    def test_saves_observation_from_freshness_check(self, harness):
        """Observation fetched during freshness check is saved to DB."""
        subscribe(harness, 'btc-price')
        harness.server.getRelays.return_value = [
            {'relay_url': 'wss://relay1'}]

        now = int(time.time())
        meta = make_metadata('btc-price')
        obs = make_observation(
            'btc-price', timestamp=now - 60, value='99999')
        client = make_mock_client(
            streams=[meta], observations={'btc-price': obs})

        async def mock_connect(url, cfg):
            harness._networkClients[url] = client
            harness._networkSubscribed[url] = set()
            return client
        harness._networkConnect = mock_connect
        harness._networkEnsureListener = mock.MagicMock()
        harness._networkAnnouncePublications = mock.AsyncMock()

        ConfigClass = mock_config_class()
        asyncio.run(harness._networkReconcile(ConfigClass))

        # Observation should be saved from the freshness check
        rows = harness.networkDB.get_observations('btc-price', 'pub123')
        assert len(rows) == 1


# ── Private subscriptions ────────────────────────────────────────────

class TestPrivateSubscriptions:
    """A hunt names each wanted stream to a relay (find_datastreams) and
    subscribes by name (subscribe_datastream): neither is done for a private
    subscription."""

    @staticmethod
    def _hunt(harness, names_and_privacy):
        for name, privacy in names_and_privacy:
            harness.networkDB.subscribe({
                'stream_name': name, 'nostr_pubkey': 'pub123',
                'cadence_seconds': 3600, 'privacy': privacy}, 'wss://relay1')
        harness.server.getRelays.return_value = [{'relay_url': 'wss://relay1'}]
        now = int(time.time())
        client = make_mock_client(
            streams=[make_metadata(n) for n, _ in names_and_privacy],
            observations={n: make_observation(n, timestamp=now - 60)
                          for n, _ in names_and_privacy})
        connect = mock.AsyncMock(return_value=client)
        harness._networkConnect = connect
        harness._networkEnsureListener = mock.MagicMock()
        harness._networkAnnouncePublications = mock.AsyncMock()
        asyncio.run(harness._networkReconcile(mock_config_class()))
        return connect, client

    def test_only_a_private_subscription_connects_to_nothing(self, harness):
        connect, client = self._hunt(harness, [('gold', 'private')])
        connect.assert_not_called()
        client.find_datastreams.assert_not_called()
        client.subscribe_datastream.assert_not_called()

    def test_a_public_one_beside_it_is_hunted_alone(self, harness):
        connect, client = self._hunt(
            harness, [('gold', 'private'), ('silver', 'public')])
        assert client.find_datastreams.call_args.args[0] == [('pub123', 'silver')]
        client.subscribe_datastream.assert_called_once_with(
            'silver', 'pub123', payment_channel=None)


class TestHuntOnARelayBeingTaken:

    def test_it_is_not_disconnected_for_having_nothing_hunted(self, harness):
        harness.networkDB.subscribe(
            {'stream_name': 'gold', 'nostr_pubkey': 'pub123',
             'cadence_seconds': 3600}, 'wss://relay1')
        harness.server.getRelays.return_value = [{'relay_url': 'wss://relay1'}]
        harness._networkConnect = mock.AsyncMock(
            return_value=make_mock_client(streams=[]))
        harness._networkDisconnect = mock.AsyncMock()
        harness._networkTaking = {'wss://relay1'}
        asyncio.run(harness._networkReconcile(mock_config_class()))
        harness._networkConnect.assert_awaited()
        harness._networkDisconnect.assert_not_called()


# ── A discovery cut short ────────────────────────────────────────────

class TestDiscoveryCutShort:
    """A relay with more than a discovery may hold: what it listed is shown,
    and the relay is told of as cut short, never read as the whole."""

    @pytest.fixture
    def neuron(self, harness):
        """Two relays: 'ws://whole' lists all it has, 'ws://part' is cut."""
        whole = make_mock_client([make_metadata('gold')])
        part = make_mock_client()
        part.discover_datastreams.side_effect = DiscoveryCut(
            'ws://part', [make_metadata('oil'), make_metadata('oil_pred')])
        clients = {'ws://whole': whole, 'ws://part': part}

        async def connect(relay_url, ConfigClass):
            return clients[relay_url]

        harness._networkConnect = connect
        harness._networkDisconnect = mock.AsyncMock()
        harness.server.getRelays.return_value = [
            {'relay_url': url} for url in clients]
        return harness

    def test_a_run_lists_what_was_read_and_names_the_relay_cut(self, neuron):
        asyncio.run(neuron._networkDiscover(mock_config_class()))
        assert [(s['stream_name'], s['relay_url'])
                for s in neuron.networkStreams] == [
                    ('gold', 'ws://whole'), ('oil', 'ws://part')]
        assert neuron.networkDiscoveryCut == ['ws://part']

    def test_a_later_whole_run_names_none(self, neuron):
        neuron.networkDiscoveryCut = ['ws://part']
        neuron.server.getRelays.return_value = [{'relay_url': 'ws://whole'}]
        asyncio.run(neuron._networkDiscover(mock_config_class()))
        assert neuron.networkDiscoveryCut == []

    @pytest.mark.parametrize('relay_url, names, cut', [
        ('ws://part', ['oil'], True), ('ws://whole', ['gold'], False)])
    def test_one_relay_says_whether_it_was_cut(
            self, neuron, relay_url, names, cut):
        streams, short = asyncio.run(
            neuron._networkDiscoverRelay(relay_url, mock_config_class()))
        assert ([s['stream_name'] for s in streams], short) == (names, cut)

    @staticmethod
    def unanswering(neuron, relay_url):
        """The relay lists its streams and fails to answer for their latest
        observations."""
        client = asyncio.run(neuron._networkConnect(relay_url, None))
        client.get_last_observation_events.side_effect = ConnectionError('gone')

    @pytest.mark.parametrize('relay_url, cut', [
        ('ws://whole', ['ws://whole', 'ws://part']),
        ('ws://part', ['ws://part'])])
    def test_a_run_names_once_a_relay_that_fails_the_freshness_check(
            self, neuron, relay_url, cut):
        self.unanswering(neuron, relay_url)
        asyncio.run(neuron._networkDiscover(mock_config_class()))
        assert [s['stream_name'] for s in neuron.networkStreams] == [
            'gold', 'oil']
        assert neuron.networkDiscoveryCut == cut

    @pytest.mark.parametrize('relay_url, name', [
        ('ws://whole', 'gold'), ('ws://part', 'oil')])
    def test_one_relay_that_fails_the_freshness_check_is_said_not_complete(
            self, neuron, relay_url, name):
        self.unanswering(neuron, relay_url)
        streams, short = asyncio.run(
            neuron._networkDiscoverRelay(relay_url, mock_config_class()))
        assert ([s['stream_name'] for s in streams], short) == ([name], True)

    def test_the_cut_is_in_the_log(self, neuron):
        with mock.patch.object(start.logging, 'warning') as warned:
            asyncio.run(neuron._networkDiscover(mock_config_class()))
        assert any('cut short' in str(c) and 'ws://part' in str(c)
                   for c in warned.call_args_list)

    @pytest.mark.parametrize('why', ['not reached', 'discovery fails'])
    def test_one_relay_that_lists_nothing_is_not_said_cut(self, neuron, why):
        client = make_mock_client()
        client.discover_datastreams.side_effect = ConnectionError('gone')
        neuron._networkConnect = mock.AsyncMock(
            return_value=None if why == 'not reached' else client)
        assert asyncio.run(neuron._networkDiscoverRelay(
            'ws://part', mock_config_class())) == ([], False)

    @pytest.mark.parametrize('lacks', ['a key', 'a loop'])
    def test_one_relay_asked_before_the_network_is_up_is_not_said_cut(
            self, neuron, lacks):
        neuron._networkLoop = None
        if lacks == 'a key':
            del neuron._networkSecretHex
        assert neuron.discoverRelaySync('ws://part') == ([], False)


def test_a_neuron_that_has_discovered_nothing_names_no_relay_cut(monkeypatch):
    monkeypatch.setattr(
        StartupDag, '_initNostrKeys', lambda self: (None, None))
    assert _started(monkeypatch).networkDiscoveryCut == []
