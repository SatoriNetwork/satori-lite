"""Tests for the network processing pipeline.

Tests the async methods in StartupDag that handle observation processing,
freshness checking, data source fetching, engine, and publishing.

Strategy: import start.py for StartupDag's real methods, with only the AI
engine stubbed. Create instances via object.__new__ to skip __init__, then
manually set just the attributes needed for testing.
"""

import asyncio
import gc
import json
import os
import sys
import tempfile
import threading
import time
import types
import unittest.mock as mock
import weakref
from datetime import datetime, timezone

import pytest

from satorilib.satori_nostr.models import (
    DatastreamMetadata, DatastreamObservation, InboundObservation)
from satorineuron.network_db import NetworkDB

from tests.neuron_start import start

StartupDag = start.StartupDag


# ── Fixtures ─────────────────────────────────────────────────────────

@pytest.fixture
def harness(monkeypatch):
    """Create a StartupDag instance with real NetworkDB and mock clients.

    Uses object.__new__ to skip __init__ (which needs wallet, config, etc.),
    then manually sets just the attributes the pipeline methods need.
    """
    # An empty config, whatever neuron-lite/config holds on this box.
    monkeypatch.setattr(
        start, 'config', mock.MagicMock(**{'get.return_value': {}}))
    with tempfile.TemporaryDirectory() as tmpdir:
        h = object.__new__(StartupDag)
        h.networkDB = NetworkDB(os.path.join(tmpdir, 'test.db'))
        h.nostrPubkey = 'a' * 64
        h._networkClients = {}
        h._networkLinks = {}
        h._networkDirectBackoff = {}
        h._networkSubscribed = {}
        h._networkListeners = {}
        h._networkRecentSeqs = {}
        h._networkProcessLocks = {}
        h._networkRelayLocks = {}
        h._networkTaking = set()
        h._networkPlan = {}
        h._networkInputs = set()
        h._networkHeld = []
        h._networkWatch = start.RelayWatch()
        h._networkUnsent = {}
        # No engine: a prediction echoes its observation (_networkRunEngine's
        # fallback). A test of a forecast sets _relayPredict.
        h.ensureEngine = lambda: None
        yield h


# ── Helpers ──────────────────────────────────────────────────────────

def make_observation(stream_name='btc-price', pubkey='pub123',
                     value='42000', seq_num=1, event_id='evt1',
                     timestamp=None):
    """Create an InboundObservation for testing."""
    ts = timestamp or int(time.time())
    return InboundObservation(
        stream_name=stream_name,
        nostr_pubkey=pubkey,
        observation=DatastreamObservation(
            stream_name=stream_name,
            timestamp=ts,
            value=value,
            seq_num=seq_num),
        event_id=event_id)


def make_metadata(stream_name='btc-price', pubkey='pub123',
                  cadence_seconds=3600):
    """Create a DatastreamMetadata for testing."""
    return DatastreamMetadata(
        stream_name=stream_name,
        nostr_pubkey=pubkey,
        name='', description='',
        encrypted=False, price_per_obs=0,
        created_at=int(time.time()),
        cadence_seconds=cadence_seconds,
        tags=[])


# ── TestProcessObservation ───────────────────────────────────────────

class TestProcessObservation:

    def test_saves_to_db(self, harness):
        obs = make_observation()
        asyncio.run(harness._networkProcessObservation(obs))
        rows = harness.networkDB.get_observations('btc-price', 'pub123')
        assert len(rows) == 1

    def test_dedup_by_event_id(self, harness):
        obs = make_observation()
        asyncio.run(harness._networkProcessObservation(obs))
        asyncio.run(harness._networkProcessObservation(obs))
        rows = harness.networkDB.get_observations('btc-price', 'pub123')
        assert len(rows) == 1

    def test_multiple_events_saved(self, harness):
        obs1 = make_observation(event_id='evt1', seq_num=1, value='41000')
        obs2 = make_observation(event_id='evt2', seq_num=2, value='42000')
        asyncio.run(harness._networkProcessObservation(obs1))
        asyncio.run(harness._networkProcessObservation(obs2))
        rows = harness.networkDB.get_observations('btc-price', 'pub123')
        assert len(rows) == 2

    def test_no_engine_when_not_predicting(self, harness):
        obs = make_observation()
        asyncio.run(harness._networkProcessObservation(obs))
        preds = harness.networkDB.get_predictions('btc-price', 'pub123')
        assert len(preds) == 0

    def test_engine_runs_when_predicting(self, harness):
        # Subscribe and set up prediction publication
        harness.networkDB.subscribe({
            'stream_name': 'btc-price',
            'nostr_pubkey': 'pub123',
        }, 'wss://relay1')
        harness.networkDB.add_publication(
            'btc-price_pred',
            source_stream_name='btc-price',
            source_provider_pubkey='pub123')

        obs = make_observation()
        asyncio.run(harness._networkProcessObservation(obs))

        preds = harness.networkDB.get_predictions('btc-price', 'pub123')
        assert len(preds) == 1
        assert preds[0]['value'] == '42000'

    def test_two_values_of_a_stream_are_processed_one_after_the_other(self, harness):
        """Relay-a is on 7 when relay-b, which recorded 8 meanwhile, starts on it. The save of 7 is
        slow, and waits here until 8 is saved: unserialized, 8 is saved and fed to the
        model first. Serialized, 8 is not started until 7 is done, so the wait runs out."""
        harness.networkDB.subscribe({
            'stream_name': 'btc-price',
            'nostr_pubkey': 'pub123',
        }, 'wss://relay1')
        harness.networkDB.add_publication(
            'btc-price_pred',
            source_stream_name='btc-price',
            source_provider_pubkey='pub123')
        saved, fed = [], []
        eight_was_saved = threading.Event()
        save_observation = harness.networkDB.save_observation

        def slow_save(*args):
            if args[0] != 'btc-price':   # the forecast's own save
                return save_observation(*args)
            seq = args[4]
            if seq == 7:
                eight_was_saved.wait(0.3)
            is_new = save_observation(*args)
            saved.append(seq)
            if seq == 8:
                eight_was_saved.set()
            return is_new
        harness.networkDB.save_observation = slow_save
        harness._relayPredict = lambda name, pubkey, observation, value, predict=True: (
            fed.append(observation.seq_num) or str(value))

        async def both():
            await asyncio.gather(
                harness._networkProcessObservation(make_observation(seq_num=7, event_id='evt7')),
                harness._networkProcessObservation(make_observation(seq_num=8, event_id='evt8')))
        asyncio.run(both())
        assert saved == [7, 8]
        assert fed == [7, 8]

    def test_null_observation(self, harness):
        """Observation with None body still gets saved (as null value)."""
        obs = InboundObservation(
            stream_name='btc-price',
            nostr_pubkey='pub123',
            observation=None,
            event_id='evt_null')
        asyncio.run(harness._networkProcessObservation(obs))
        rows = harness.networkDB.get_observations('btc-price', 'pub123')
        assert len(rows) == 1


# ── TestRunEngine ────────────────────────────────────────────────────

class TestRunEngine:

    def _setup_prediction(self, harness):
        """Set up subscription + prediction publication."""
        harness.networkDB.subscribe({
            'stream_name': 'btc-price',
            'nostr_pubkey': 'pub123',
        }, 'wss://relay1')
        harness.networkDB.add_publication(
            'btc-price_pred',
            source_stream_name='btc-price',
            source_provider_pubkey='pub123')

    def test_saves_prediction(self, harness):
        self._setup_prediction(harness)
        obs_data = DatastreamObservation(
            stream_name='btc-price',
            timestamp=int(time.time()),
            value='42000',
            seq_num=1)
        asyncio.run(harness._networkRunEngine(
            'btc-price', 'pub123', obs_data))

        preds = harness.networkDB.get_predictions('btc-price', 'pub123')
        assert len(preds) == 1
        assert preds[0]['value'] == '42000'

    def test_publishes_to_relay(self, harness):
        self._setup_prediction(harness)
        mock_client = mock.AsyncMock()
        harness._networkClients['wss://relay1'] = mock_client

        obs_data = DatastreamObservation(
            stream_name='btc-price',
            timestamp=int(time.time()),
            value='42000',
            seq_num=1)
        asyncio.run(harness._networkRunEngine(
            'btc-price', 'pub123', obs_data))

        mock_client.publish_observation.assert_called_once()
        published_obs = mock_client.publish_observation.call_args[0][0]
        assert published_obs.stream_name == 'btc-price_pred'

    def test_marks_prediction_published(self, harness):
        self._setup_prediction(harness)
        obs_data = DatastreamObservation(
            stream_name='btc-price',
            timestamp=int(time.time()),
            value='42000',
            seq_num=1)
        asyncio.run(harness._networkRunEngine(
            'btc-price', 'pub123', obs_data))

        preds = harness.networkDB.get_predictions('btc-price', 'pub123')
        assert preds[0]['published'] == 1

    def test_echo_engine_preserves_value(self, harness):
        """With no forecast, the prediction is the exact observation value."""
        self._setup_prediction(harness)
        obs_data = DatastreamObservation(
            stream_name='btc-price',
            timestamp=int(time.time()),
            value='99.99',
            seq_num=5)
        asyncio.run(harness._networkRunEngine(
            'btc-price', 'pub123', obs_data))

        preds = harness.networkDB.get_predictions('btc-price', 'pub123')
        assert preds[0]['value'] == '99.99'
        assert preds[0]['observation_seq'] == 5


# ── TestPublishObservation ───────────────────────────────────────────

class TestPublishObservation:

    def test_publishes_to_all_clients(self, harness):
        harness.networkDB.add_publication('my-stream')
        c1 = mock.AsyncMock()
        c2 = mock.AsyncMock()
        harness._networkClients['wss://r1'] = c1
        harness._networkClients['wss://r2'] = c2

        asyncio.run(harness._networkPublishObservation('my-stream', '42'))

        c1.publish_observation.assert_called_once()
        c2.publish_observation.assert_called_once()

    def test_increments_seq_num(self, harness):
        harness.networkDB.add_publication('my-stream')
        c = mock.AsyncMock()
        harness._networkClients['wss://r1'] = c

        asyncio.run(harness._networkPublishObservation('my-stream', '1'))
        asyncio.run(harness._networkPublishObservation('my-stream', '2'))

        calls = c.publish_observation.call_args_list
        assert calls[0][0][0].seq_num == 1
        assert calls[1][0][0].seq_num == 2

    def test_creates_correct_metadata(self, harness):
        harness.networkDB.add_publication(
            'pred-stream',
            source_stream_name='btc-price',
            source_provider_pubkey='pub123')
        c = mock.AsyncMock()
        harness._networkClients['wss://r1'] = c

        asyncio.run(harness._networkPublishObservation('pred-stream', '42'))

        metadata = c.publish_observation.call_args[0][1]
        assert metadata.stream_name == 'pred-stream'
        assert metadata.nostr_pubkey == 'a' * 64
        assert metadata.metadata['source_stream_name'] == 'btc-price'

    def test_skips_missing_publication(self, harness):
        c = mock.AsyncMock()
        harness._networkClients['wss://r1'] = c

        asyncio.run(harness._networkPublishObservation('nonexistent', '42'))

        c.publish_observation.assert_not_called()

    def test_handles_client_error(self, harness):
        harness.networkDB.add_publication('my-stream')
        c1 = mock.AsyncMock()
        c1.publish_observation.side_effect = Exception('connection lost')
        c2 = mock.AsyncMock()
        harness._networkClients['wss://r1'] = c1
        harness._networkClients['wss://r2'] = c2

        asyncio.run(harness._networkPublishObservation('my-stream', '42'))

        # c2 should still be called even though c1 failed
        c2.publish_observation.assert_called_once()


# ── TestCheckFreshness ───────────────────────────────────────────────

def check_freshness(harness, metadata, obs=None, created_at=None,
                    error=None):
    """What the freshness check says of one stream: (last_obs_time, active).

    The relay's latest event for it reads as `obs`; with only `created_at`
    it is one this neuron can't read (a paid stream's), stamped then; with
    neither the relay has none. `error` is what asking the relay raises.
    """
    key = (metadata.nostr_pubkey, metadata.stream_name)
    client = mock.AsyncMock()
    event = mock.MagicMock()
    event.created_at.return_value.as_secs.return_value = created_at
    client.get_last_observation_events.return_value = (
        {key: event} if obs or created_at else {})
    client.get_last_observation_events.side_effect = error
    client.parse_observation_event = mock.MagicMock(return_value=obs)
    fresh = asyncio.run(
        harness._networkCheckFreshnessBatch(client, [metadata]))
    client.get_last_observation_events.assert_called_once_with([key])
    return fresh[key]


class TestCheckFreshness:

    def test_active_stream(self, harness):
        now = int(time.time())
        obs = make_observation(event_id='evt_fresh', timestamp=now - 100)

        last_obs, active = check_freshness(
            harness, make_metadata(cadence_seconds=3600), obs)

        assert active is True
        assert last_obs == now - 100

    def test_stale_stream(self, harness):
        now = int(time.time())
        obs = make_observation(event_id='evt_stale', timestamp=now - 7200)

        last_obs, active = check_freshness(
            harness, make_metadata(cadence_seconds=3600), obs)

        assert active is False
        assert last_obs == now - 7200

    def test_no_observation_returns_false(self, harness):
        last_obs, active = check_freshness(harness, make_metadata())

        assert active is False
        assert last_obs is None

    def test_a_time_that_is_not_a_number_is_not_active_and_does_not_raise(self, harness):
        """One such stream used to fail the discovery of its whole relay."""
        obs = make_observation(event_id='evt_odd')
        obs.observation.timestamp = 'yesterday'

        assert check_freshness(
            harness, make_metadata(cadence_seconds=3600), obs) == (None, False)

    def test_a_cadence_that_is_not_a_number_is_not_active_and_does_not_raise(self, harness):
        obs = make_observation(event_id='evt_odd2')

        assert check_freshness(
            harness, make_metadata(cadence_seconds='hourly'), obs) == (None, False)

    def test_saves_observation_of_a_followed_stream(self, harness):
        harness.networkDB.subscribe({
            'stream_name': 'btc-price', 'nostr_pubkey': 'pub123'},
            'wss://r1')
        obs = make_observation(event_id='evt_disc')

        check_freshness(harness, make_metadata(), obs)

        rows = harness.networkDB.get_observations('btc-price', 'pub123')
        assert len(rows) == 1

    def test_does_not_save_a_stream_not_followed(self, harness):
        """Discovery passes every stream of a relay: only followed ones
        are kept."""
        now = int(time.time())
        obs = make_observation(event_id='evt_other', timestamp=now - 100)

        last_obs, active = check_freshness(
            harness, make_metadata(cadence_seconds=3600), obs)

        assert (last_obs, active) == (now - 100, True)
        assert harness.networkDB.get_observations('btc-price', 'pub123') == []

    def test_no_cadence_always_active(self, harness):
        now = int(time.time())
        obs = make_observation(event_id='evt_nocad', timestamp=now - 86400)

        _, active = check_freshness(
            harness, make_metadata(cadence_seconds=None), obs)

        assert active is True

    def test_client_error_returns_false(self, harness):
        last_obs, active = check_freshness(
            harness, make_metadata(), error=Exception('timeout'))

        assert active is False
        assert last_obs is None

    def test_unreadable_observation_is_as_fresh_as_its_event(self, harness):
        """A paid stream's observation, which only its buyers can read."""
        now = int(time.time())

        last_obs, active = check_freshness(
            harness, make_metadata(cadence_seconds=3600),
            created_at=now - 100)

        assert active is True
        assert last_obs == now - 100
        assert harness.networkDB.get_observations('btc-price', 'pub123') == []


class TestCheckFreshnessInBatches:
    """Latest observations are asked for FRESHNESS_BATCH streams at a time."""

    class Event:
        def __init__(self, at):
            self.at = at

        def created_at(self):
            return types.SimpleNamespace(as_secs=lambda: self.at)

    def relay(self, harness, streams, fails_at=None):
        """A client whose relay has an observation of every stream, and the
        batches it was asked, with how many of the events given before each
        were still held."""
        harness.FRESHNESS_BATCH = 2
        now = int(time.time())
        asked, held, given = [], [], []
        client = mock.MagicMock()

        async def latest(pairs):
            gc.collect()
            held.append(sum(1 for event in given if event() is not None))
            asked.append([name for _, name in pairs])
            if len(asked) == fails_at:
                raise ConnectionError('relay gone')
            events = {key: self.Event(now) for key in pairs}
            given.extend(weakref.ref(e) for e in events.values())
            return events

        client.get_last_observation_events = latest
        client.parse_observation_event = lambda event: None
        fresh = asyncio.run(
            harness._networkCheckFreshnessBatch(client, streams))
        return fresh, asked, held, now

    def test_every_stream_is_asked_and_a_batch_let_go_before_the_next(
            self, harness):
        streams = [make_metadata(f's{i}') for i in range(7)]

        fresh, asked, held, now = self.relay(harness, streams)

        assert asked == [['s0', 's1'], ['s2', 's3'], ['s4', 's5'], ['s6']]
        assert fresh == {('pub123', f's{i}'): (now, True) for i in range(7)}
        # one event of the last batch is still in the loop's hand
        assert max(held) <= 1

    def test_a_batch_is_500_streams(self, harness):
        asked = []
        client = mock.MagicMock()

        async def latest(pairs):
            asked.append(len(pairs))
            return {}

        client.get_last_observation_events = latest
        asyncio.run(harness._networkCheckFreshnessBatch(
            client, [make_metadata(f's{i}') for i in range(501)]))

        assert asked == [500, 1]

    def test_a_batch_not_answered_ends_the_asking(self, harness):
        streams = [make_metadata(f's{i}') for i in range(7)]

        fresh, asked, _, now = self.relay(harness, streams, fails_at=2)

        assert asked == [['s0', 's1'], ['s2', 's3']]
        assert fresh == {
            ('pub123', f's{i}'): (now, True) if i < 2 else (None, False)
            for i in range(7)}

    def test_a_stream_with_no_observation_does_not_end_its_batch(
            self, harness):
        now = int(time.time())
        client = mock.MagicMock()

        async def latest(pairs):
            return {key: self.Event(now) for key in pairs if key[1] != 's1'}

        client.get_last_observation_events = latest
        client.parse_observation_event = lambda event: None

        fresh = asyncio.run(harness._networkCheckFreshnessBatch(
            client, [make_metadata(f's{i}') for i in range(4)]))

        assert fresh == {
            ('pub123', f's{i}'): (None, False) if i == 1 else (now, True)
            for i in range(4)}


# ── TestIsPrediction ─────────────────────────────────────────────────

class TestIsPrediction:
    """Which listed streams discovery leaves out."""

    def test_a_data_stream_is_kept(self):
        assert not StartupDag._networkIsPrediction(make_metadata())

    def test_a_pred_name_is_left_out(self):
        assert StartupDag._networkIsPrediction(
            make_metadata(stream_name='btc-price_pred'))

    def test_a_stream_naming_its_source_is_left_out(self):
        meta = make_metadata(stream_name='my-forecast')
        meta.metadata = {'source_stream_name': 'btc-price'}
        assert StartupDag._networkIsPrediction(meta)

    def test_an_announcement_of_odd_types_does_not_raise(self):
        meta = make_metadata()
        meta.metadata = 'not a dict'
        meta.stream_name = 7
        assert not StartupDag._networkIsPrediction(meta)


# ── TestFetchDataSources ─────────────────────────────────────────────

class TestFetchDataSources:

    @staticmethod
    def _mock_response(text, status=200):
        resp = mock.MagicMock()
        resp.text = text
        resp.status_code = status
        resp.raise_for_status = mock.MagicMock()
        if status >= 400:
            resp.raise_for_status.side_effect = Exception(f'HTTP {status}')
        return resp

    @staticmethod
    def _fetch_all(harness):
        """Fetch all active data sources (replaces old batch method)."""
        sources = harness.networkDB.get_active_data_sources()
        for src in sources:
            if not src.get('url') or not src.get('cadence_seconds'):
                continue
            pub_map = {p['stream_name']: p
                       for p in harness.networkDB.get_active_publications()}
            if src['stream_name'] not in pub_map:
                continue
            asyncio.run(harness._networkFetchOneDataSource(src))

    def test_json_path_fetch_and_publish(self, harness):
        harness.networkDB.add_data_source(
            stream_name='btc-price',
            url='https://api.example.com/price',
            cadence_seconds=60,
            parser_type='json_path',
            parser_config='data.price')
        harness.networkDB.add_publication('btc-price', cadence_seconds=60)

        mock_client = mock.AsyncMock()
        harness._networkClients['wss://r1'] = mock_client

        mock_requests = mock.MagicMock()
        mock_requests.get.return_value = self._mock_response(
            '{"data": {"price": "42000"}}')

        with mock.patch.dict(sys.modules, {'requests': mock_requests}):
            self._fetch_all(harness)

        mock_client.publish_observation.assert_called_once()
        obs = mock_client.publish_observation.call_args[0][0]
        assert obs.value == '42000'

    def test_json_path_nested_array(self, harness):
        harness.networkDB.add_data_source(
            stream_name='eth-price',
            url='https://api.example.com/prices',
            cadence_seconds=60,
            parser_type='json_path',
            parser_config='markets.0.price')
        harness.networkDB.add_publication('eth-price', cadence_seconds=60)

        mock_client = mock.AsyncMock()
        harness._networkClients['wss://r1'] = mock_client

        mock_requests = mock.MagicMock()
        mock_requests.get.return_value = self._mock_response(
            '{"markets": [{"price": 3200}]}')

        with mock.patch.dict(sys.modules, {'requests': mock_requests}):
            self._fetch_all(harness)

        obs = mock_client.publish_observation.call_args[0][0]
        assert obs.value == '3200'

    def test_python_parser(self, harness):
        harness.networkDB.add_data_source(
            stream_name='custom',
            url='https://api.example.com/data',
            cadence_seconds=60,
            parser_type='python',
            parser_config='return str(float(text) * 2)')
        harness.networkDB.add_publication('custom', cadence_seconds=60)

        mock_client = mock.AsyncMock()
        harness._networkClients['wss://r1'] = mock_client

        mock_requests = mock.MagicMock()
        mock_requests.get.return_value = self._mock_response('21.5')

        with mock.patch.dict(sys.modules, {'requests': mock_requests}):
            self._fetch_all(harness)

        mock_client.publish_observation.assert_called_once()
        obs = mock_client.publish_observation.call_args[0][0]
        assert obs.value == '43.0'

    def test_post_method(self, harness):
        harness.networkDB.add_data_source(
            stream_name='post-stream',
            url='https://api.example.com/data',
            cadence_seconds=60,
            parser_type='json_path',
            parser_config='value',
            method='POST')
        harness.networkDB.add_publication('post-stream', cadence_seconds=60)

        mock_client = mock.AsyncMock()
        harness._networkClients['wss://r1'] = mock_client

        mock_requests = mock.MagicMock()
        mock_requests.post.return_value = self._mock_response('{"value": "99"}')

        with mock.patch.dict(sys.modules, {'requests': mock_requests}):
            self._fetch_all(harness)

        # Should have used POST, not GET
        mock_requests.post.assert_called_once()
        mock_requests.get.assert_not_called()

    def test_skips_no_url(self, harness):
        harness.networkDB.add_data_source(
            stream_name='ext', url='', cadence_seconds=60)
        harness.networkDB.add_publication('ext', cadence_seconds=60)

        mock_requests = mock.MagicMock()
        with mock.patch.dict(sys.modules, {'requests': mock_requests}):
            self._fetch_all(harness)

        mock_requests.get.assert_not_called()

    def test_skips_no_cadence(self, harness):
        harness.networkDB.add_data_source(
            stream_name='nocad',
            url='https://example.com',
            cadence_seconds=0,
            parser_type='json_path',
            parser_config='x')
        harness.networkDB.add_publication('nocad')

        mock_requests = mock.MagicMock()
        with mock.patch.dict(sys.modules, {'requests': mock_requests}):
            self._fetch_all(harness)

        mock_requests.get.assert_not_called()

    def test_handles_fetch_error(self, harness):
        harness.networkDB.add_data_source(
            stream_name='fail',
            url='https://example.com/fail',
            cadence_seconds=60,
            parser_type='json_path',
            parser_config='x')
        harness.networkDB.add_publication('fail', cadence_seconds=60)

        mock_client = mock.AsyncMock()
        harness._networkClients['wss://r1'] = mock_client

        mock_requests = mock.MagicMock()
        mock_requests.get.side_effect = Exception('Connection refused')

        with mock.patch.dict(sys.modules, {'requests': mock_requests}):
            self._fetch_all(harness)

        mock_client.publish_observation.assert_not_called()

    def test_handles_parse_error(self, harness):
        harness.networkDB.add_data_source(
            stream_name='badparse',
            url='https://example.com',
            cadence_seconds=60,
            parser_type='json_path',
            parser_config='nonexistent.key')
        harness.networkDB.add_publication('badparse', cadence_seconds=60)

        mock_client = mock.AsyncMock()
        harness._networkClients['wss://r1'] = mock_client

        mock_requests = mock.MagicMock()
        mock_requests.get.return_value = self._mock_response('{"other": 1}')

        with mock.patch.dict(sys.modules, {'requests': mock_requests}):
            self._fetch_all(harness)

        mock_client.publish_observation.assert_not_called()


# ── TestEndToEnd ─────────────────────────────────────────────────────

class TestEndToEnd:

    def test_observation_triggers_prediction_and_publish(self, harness):
        """Full pipeline: observation → save → engine → prediction → publish."""
        # Setup: subscribe + predict
        harness.networkDB.subscribe({
            'stream_name': 'btc-price',
            'nostr_pubkey': 'pub123',
        }, 'wss://relay1')
        harness.networkDB.add_publication(
            'btc-price_pred',
            source_stream_name='btc-price',
            source_provider_pubkey='pub123')

        mock_client = mock.AsyncMock()
        harness._networkClients['wss://relay1'] = mock_client

        # Process observation
        obs = make_observation(value='50000', seq_num=1)
        asyncio.run(harness._networkProcessObservation(obs))

        # Observation saved
        rows = harness.networkDB.get_observations('btc-price', 'pub123')
        assert len(rows) == 1

        # Prediction saved (echo engine)
        preds = harness.networkDB.get_predictions('btc-price', 'pub123')
        assert len(preds) == 1
        assert preds[0]['value'] == '50000'
        assert preds[0]['published'] == 1

        # Published to relay
        mock_client.publish_observation.assert_called_once()
        pub_obs = mock_client.publish_observation.call_args[0][0]
        assert pub_obs.stream_name == 'btc-price_pred'
        assert pub_obs.seq_num == 1

    def test_freshness_check_saves_and_predicts(self, harness):
        """Freshness check saves observation and triggers engine."""
        # Setup: subscribe + predict
        harness.networkDB.subscribe({
            'stream_name': 'btc-price',
            'nostr_pubkey': 'pub123',
        }, 'wss://relay1')
        harness.networkDB.add_publication(
            'btc-price_pred',
            source_stream_name='btc-price',
            source_provider_pubkey='pub123')

        mock_relay = mock.AsyncMock()
        harness._networkClients['wss://relay1'] = mock_relay

        # Mock relay returns a fresh observation
        now = int(time.time())
        obs = make_observation(event_id='evt_disc', value='48000',
                               seq_num=5, timestamp=now - 60)
        last_obs, active = check_freshness(
            harness, make_metadata(cadence_seconds=3600), obs)

        assert active is True

        # Observation was saved
        rows = harness.networkDB.get_observations('btc-price', 'pub123')
        assert len(rows) == 1

        # Prediction was generated
        preds = harness.networkDB.get_predictions('btc-price', 'pub123')
        assert len(preds) == 1
        assert preds[0]['value'] == '48000'

    def test_data_source_full_cycle(self, harness):
        """Data source fetch → parse → publish → seq increment."""
        harness.networkDB.add_data_source(
            stream_name='sensor',
            url='https://api.example.com/sensor',
            cadence_seconds=60,
            parser_type='json_path',
            parser_config='reading')
        harness.networkDB.add_publication('sensor', cadence_seconds=60)

        mock_client = mock.AsyncMock()
        harness._networkClients['wss://r1'] = mock_client

        mock_requests = mock.MagicMock()

        # First fetch
        mock_requests.get.return_value = TestFetchDataSources._mock_response(
            '{"reading": "23.5"}')
        with mock.patch.dict(sys.modules, {'requests': mock_requests}):
            TestFetchDataSources._fetch_all(harness)

        assert mock_client.publish_observation.call_count == 1
        obs1 = mock_client.publish_observation.call_args[0][0]
        assert obs1.value == '23.5'
        assert obs1.seq_num == 1

        # Verify publication was updated
        pubs = harness.networkDB.get_active_publications()
        pub = next(p for p in pubs if p['stream_name'] == 'sensor')
        assert pub['last_seq_num'] == 1
        assert pub['last_published_at'] is not None


# ── TestBridgeObservationValues ──────────────────────────────────────

class TestBridgeObservationValues:
    """Base bridge streams carry an OBJECT as the observation value.

    Ordinary streams carry a scalar ('42000'). The Base bridge publishes one
    object per on-chain write:

        {"chainId": 84532, "streamId": 1, "block": 45772737,
         "round": 41373, "raw": "1"}

    Before _numericObservationValue existed, float() on that dict raised and
    every bridge observation silently took the echo path: stored correctly,
    never predicted on.
    """

    @staticmethod
    def _bridge(raw='1', value=None):
        v = {'chainId': 84532, 'streamId': 1,
             'block': 45772737, 'round': 41373, 'raw': raw}
        if value is not None:
            v['value'] = value
        return v

    # -- the helper itself --

    def test_plain_string_scalar_unchanged(self):
        assert StartupDag._numericObservationValue('42000') == 42000.0

    def test_plain_number_scalar_unchanged(self):
        assert StartupDag._numericObservationValue(99.5) == 99.5

    def test_non_numeric_scalar_is_none(self):
        assert StartupDag._numericObservationValue('sunny') is None
        assert StartupDag._numericObservationValue(None) is None

    @pytest.mark.parametrize('value', ['nan', 'NaN', 'inf', '-Infinity', float('nan'), float('inf')])
    def test_a_value_that_is_not_finite_is_none(self, value):
        # float() reads these, and one in a model's history made its forecasts nan or inf
        assert StartupDag._numericObservationValue(value) is None
        assert StartupDag._numericObservationValue({'raw': value}) is None

    def test_bridge_object_uses_raw(self):
        assert StartupDag._numericObservationValue(self._bridge(raw='1')) == 1.0

    def test_bridge_object_prefers_converted_value(self):
        """value is the economically meaningful number when a conversion existed."""
        v = self._bridge(raw='201360', value='3421.77')
        assert StartupDag._numericObservationValue(v) == 3421.77

    def test_missing_value_falls_back_to_raw_not_zero(self):
        """Absent 'value' means no conversion existed. It must NOT become 0."""
        v = self._bridge(raw='7')
        assert 'value' not in v
        assert StartupDag._numericObservationValue(v) == 7.0

    def test_zero_value_is_a_real_zero(self):
        """value=0 is a legitimate reading, distinct from value absent."""
        assert StartupDag._numericObservationValue(
            self._bridge(raw='5', value=0)) == 0.0

    def test_zero_raw_is_a_real_zero(self):
        assert StartupDag._numericObservationValue(self._bridge(raw='0')) == 0.0

    def test_negative_raw(self):
        """int256 is signed; negatives occur."""
        assert StartupDag._numericObservationValue(
            self._bridge(raw='-42')) == -42.0

    def test_raw_wider_than_float64(self):
        """int256 exceeds 2**53. Must convert, not crash."""
        big = str(2 ** 200)
        out = StartupDag._numericObservationValue(self._bridge(raw=big))
        assert out == pytest.approx(float(big))

    def test_object_without_raw_or_value_is_none(self):
        assert StartupDag._numericObservationValue(
            {'chainId': 84532, 'round': 41373}) is None

    def test_object_with_garbage_raw_is_none(self):
        assert StartupDag._numericObservationValue(
            self._bridge(raw='0xdeadbeef')) is None

    # -- the ingest path --

    def _setup(self, harness, stream='satori-84532-1', pub='bridgepub'):
        harness.networkDB.subscribe(
            {'stream_name': stream, 'nostr_pubkey': pub}, 'wss://r1')
        harness.networkDB.add_publication(
            f'{stream}_pred',
            source_stream_name=stream,
            source_provider_pubkey=pub)

    def test_bridge_observation_reaches_engine_not_echo(self, harness):
        """The regression this whole change exists for."""
        self._setup(harness)
        seen = {}

        def fake_predict(stream_name, provider_pubkey, observation, numeric):
            seen['numeric'] = numeric
            return '0.5'

        harness._relayPredict = fake_predict
        obs = DatastreamObservation(
            stream_name='satori-84532-1',
            timestamp=1787313600,
            value=self._bridge(raw='1'),
            seq_num=1)
        asyncio.run(harness._networkRunEngine(
            'satori-84532-1', 'bridgepub', obs))

        # the engine was reached, and got the unwrapped number
        assert seen.get('numeric') == 1.0
        # the stored prediction is the engine's forecast, not an echoed object
        preds = harness.networkDB.get_predictions(
            'satori-84532-1', 'bridgepub')
        assert len(preds) == 1
        assert preds[0]['value'] == '0.5'

    def test_ordinary_scalar_stream_still_works(self, harness):
        """Regression guard: scalar streams behave exactly as before."""
        self._setup(harness, stream='btc-price', pub='pub123')
        seen = {}

        def fake_predict(stream_name, provider_pubkey, observation, numeric):
            seen['numeric'] = numeric
            return '43000'

        harness._relayPredict = fake_predict
        obs = DatastreamObservation(
            stream_name='btc-price', timestamp=int(time.time()),
            value='42000', seq_num=1)
        asyncio.run(harness._networkRunEngine('btc-price', 'pub123', obs))

        assert seen.get('numeric') == 42000.0
        preds = harness.networkDB.get_predictions('btc-price', 'pub123')
        assert preds[0]['value'] == '43000'

    def test_unparseable_object_still_echoes(self, harness):
        """No raw, no value: cannot predict, must fall back to echo safely."""
        self._setup(harness, stream='weird', pub='pub9')
        harness._relayPredict = lambda *a, **k: pytest.fail(
            'engine must not be reached for an unparseable value')
        obs = DatastreamObservation(
            stream_name='weird', timestamp=int(time.time()),
            value={'chainId': 84532}, seq_num=1)
        asyncio.run(harness._networkRunEngine('weird', 'pub9', obs))

        preds = harness.networkDB.get_predictions('weird', 'pub9')
        assert len(preds) == 1
        assert json.loads(preds[0]['value']) == {'chainId': 84532}


    # -- ticks: labelled, unconverted, and never a value --

    def test_unconverted_tick_is_not_a_number(self):
        """A tick is the logarithm of a price. Feeding tick 213397 into the
        same series that later carries price 540.44 mixes two bases; the
        helper must refuse it and let the observation echo."""
        v = self._bridge(raw='213397')
        v['unit'] = 'tick'
        assert StartupDag._numericObservationValue(v) is None

    def test_converted_tick_uses_the_price(self):
        v = self._bridge(raw='213397', value=540.44)
        v['unit'] = 'tick'
        assert StartupDag._numericObservationValue(v) == 540.44

    def test_raw_unit_streams_unaffected_by_tick_guard(self):
        v = self._bridge(raw='7')
        v['unit'] = 'raw'
        assert StartupDag._numericObservationValue(v) == 7.0

    # -- replay across the whole ingest path --

    def test_republished_round_does_not_reach_the_engine_twice(self, harness):
        """The failure the round column exists for: a bridge restart republishes
        round 41373 with a fresh event id and a bumped seq_num, which passes
        the event_id and seq_num guards. It must be dropped as a duplicate."""
        self._setup(harness)
        calls = []

        def fake_predict(stream_name, provider_pubkey, observation, numeric):
            calls.append(numeric)
            return '0.5'

        harness._relayPredict = fake_predict

        def inbound(event_id, seq):
            return types.SimpleNamespace(
                stream_name='satori-84532-1', nostr_pubkey='bridgepub',
                event_id=event_id, paid=False,
                observation=DatastreamObservation(
                    stream_name='satori-84532-1', timestamp=1787313600,
                    value=self._bridge(raw='1'), seq_num=seq))

        asyncio.run(harness._networkProcessObservation(inbound('evt-a', 1)))
        asyncio.run(harness._networkProcessObservation(inbound('evt-b', 7)))

        assert len(calls) == 1, 'the replayed round must not re-run the engine'
        obs = harness.networkDB.get_observations('satori-84532-1', 'bridgepub')
        assert len(obs) == 1


# ── What a relay is asked for, and copies from several relays ────────

class _RelayOf:
    """A relay client that delivers these observations, then goes quiet."""

    def __init__(self, observations):
        self._observations = observations

    async def observations(self):
        for obs in self._observations:
            await asyncio.sleep(0)  # let the other relay's listener run in between
            yield obs


class TestFollowedStreams:

    def _subscribe(self, harness, name, pubkey='pub123'):
        harness.networkDB.subscribe({
            'stream_name': name, 'nostr_pubkey': pubkey,
            'name': name, 'cadence_seconds': 3600}, 'ws://relay-a')

    def test_a_relay_is_asked_for_the_subscribed_streams_by_name(self, harness):
        self._subscribe(harness, 'gold')
        self._subscribe(harness, 'bitcoin')
        self._subscribe(harness, 'gold', 'otherpub')
        streams = asyncio.run(harness._networkFollowed())
        assert streams == [('otherpub', 'gold'), ('pub123', 'bitcoin'), ('pub123', 'gold')]

    def test_the_same_value_from_three_relays_is_processed_once(self, harness):
        self._subscribe(harness, 'gold')
        processed = []

        async def process(obs):
            processed.append((obs.stream_name, obs.observation.seq_num))
            await asyncio.sleep(0.01)  # a real save and prediction take a while
        harness._networkProcessObservation = process

        def copy(seq, event_id):
            return make_observation(stream_name='gold', seq_num=seq, event_id=event_id)
        # Each relay's copy is its own event (its own id), with the value's seq.
        for n in ('a', 'b', 'c'):
            harness._networkClients[f'ws://relay-{n}'] = _RelayOf(
                [copy(7, f'evt7-{n}'), copy(8, f'evt8-{n}')])

        async def listen_on_all():
            await asyncio.gather(*(harness._networkListen(url) for url in harness._networkClients))
        asyncio.run(listen_on_all())
        assert processed == [('gold', 7), ('gold', 8)]

    def test_a_slow_privacy_lookup_does_not_let_a_newer_value_be_processed_first(self, harness):
        """The log line asks whether the stream is private, in a thread. That ask must not sit
        between a value's record and its processing: the relay that recorded 7 waits on it while
        the other relay, which skipped 7 as taken, records and processes 8. The first ask here
        waits until a value has been processed, so a listener that records before it asks
        processes 8 first, every time."""
        self._subscribe(harness, 'gold')
        processed = []
        a_value_was_processed = threading.Event()
        asks = []

        async def process(obs):
            processed.append(obs.observation.seq_num)
            a_value_was_processed.set()
            await asyncio.sleep(0.01)
        harness._networkProcessObservation = process

        def is_private(stream_name, pubkey):
            asks.append(stream_name)
            if len(asks) == 1:
                assert a_value_was_processed.wait(5), 'no value was processed while the first ask waited'
            return False
        harness.networkDB.is_private_subscription = is_private

        def copy(seq, relay):
            return make_observation(stream_name='gold', seq_num=seq, event_id=f'evt{seq}-{relay}')
        for n in ('a', 'b'):
            harness._networkClients[f'ws://relay-{n}'] = _RelayOf([copy(7, n), copy(8, n)])

        async def listen_on_all():
            await asyncio.gather(*(harness._networkListen(url) for url in harness._networkClients))
        asyncio.run(listen_on_all())
        assert processed == [7, 8]

    def test_a_value_that_cannot_be_taken_does_not_end_the_listener(self, harness):
        """Nothing starts a listener again while its relay stays connected, so
        one bad value must cost that value only."""
        self._subscribe(harness, 'gold')
        processed = []

        async def process(obs):
            if obs.observation.seq_num == 7:
                raise ValueError('a value no column holds')
            processed.append(obs.observation.seq_num)
        harness._networkProcessObservation = process

        def copy(seq, relay):
            return make_observation(stream_name='gold', seq_num=seq, event_id=f'evt{seq}-{relay}')
        harness._networkClients['ws://relay-a'] = _RelayOf([copy(7, 'a'), copy(8, 'a')])
        asyncio.run(harness._networkListen('ws://relay-a'))
        assert processed == [8]
        # and another relay's copy of the failed value is still tried
        assert 7 not in harness._networkRecentSeqs[('gold', 'pub123')]

    def test_a_copy_that_fails_before_its_record_does_not_unrecord_a_value_another_relay_took(self, harness):
        """Relay-a took 7. Relay-b's copy of it fails before it is recorded (the privacy lookup of
        a busy database): only a copy that recorded a seq gives it back, so relay-c's copy is still
        skipped, not processed twice."""
        self._subscribe(harness, 'gold')
        processed, asks = [], []

        async def process(obs):
            processed.append(obs.observation.seq_num)
        harness._networkProcessObservation = process

        def is_private(stream_name, pubkey):
            asks.append(stream_name)
            if len(asks) == 2:
                raise ValueError('a database that is busy')
            return False
        harness.networkDB.is_private_subscription = is_private

        for n in ('a', 'b', 'c'):
            harness._networkClients[f'ws://relay-{n}'] = _RelayOf(
                [make_observation(stream_name='gold', seq_num=7, event_id=f'evt7-{n}')])
            asyncio.run(harness._networkListen(f'ws://relay-{n}'))
        assert len(asks) == 3  # relay-b's copy did fail, in the lookup
        assert processed == [7]

    def test_a_slower_relays_copy_of_an_older_value_is_not_taken_again(self, harness):
        self._subscribe(harness, 'gold')
        processed = []

        async def process(obs):
            processed.append(obs.observation.seq_num)
        harness._networkProcessObservation = process

        def copy(seq, relay):
            return make_observation(stream_name='gold', seq_num=seq, event_id=f'evt{seq}-{relay}')
        # relay-a is level; relay-b delivers 7 only after 8 was taken, then 8 and a new 9.
        harness._networkClients['ws://relay-a'] = _RelayOf([copy(7, 'a'), copy(8, 'a')])
        asyncio.run(harness._networkListen('ws://relay-a'))
        harness._networkClients['ws://relay-b'] = _RelayOf([copy(7, 'b'), copy(8, 'b'), copy(9, 'b')])
        asyncio.run(harness._networkListen('ws://relay-b'))
        assert processed == [7, 8, 9]

    def test_a_stream_not_subscribed_is_dropped(self, harness):
        self._subscribe(harness, 'gold')
        processed = []

        async def process(obs):
            processed.append(obs.stream_name)
        harness._networkProcessObservation = process
        harness._networkClients['ws://relay-a'] = _RelayOf(
            [make_observation(stream_name='eth'), make_observation(stream_name='gold')])
        asyncio.run(harness._networkListen('ws://relay-a'))
        assert processed == ['gold']

    def test_a_stream_followed_as_an_input_is_asked_for_and_kept_without_a_prediction(self, harness):
        """One of central's streams a model takes as an input (_networkExploreOnce): the relays are asked
        for it, and its values go to the engine alone."""
        self._subscribe(harness, 'gold', 'central-pub')
        harness._networkPlan = {'publisher': 'central-pub'}
        harness._networkInputs = {'silver'}
        streams = asyncio.run(harness._networkFollowed())
        assert streams == [('central-pub', 'gold'), ('central-pub', 'silver')]
        processed, taken = [], []

        async def process(obs):
            processed.append(obs.stream_name)
        harness._networkProcessObservation = process
        harness._networkTakeInput = lambda obs: taken.append(obs.stream_name)
        harness._networkClients['ws://relay-a'] = _RelayOf([
            make_observation(stream_name='silver', pubkey='central-pub'),
            make_observation(stream_name='silver', pubkey='another'),       # not central's: dropped
            make_observation(stream_name='copper', pubkey='central-pub'),   # not an input: dropped
            make_observation(stream_name='gold', pubkey='central-pub')])
        asyncio.run(harness._networkListen('ws://relay-a'))
        assert (processed, taken) == (['gold'], ['silver'])


# ── Central's relay plan: a neuron holds the relays central gave it ──

CENTRAL = 'c' * 64   # the key that signs central's streams


class _Central:
    """Central as the neuron sees it: /peer/relay-config and /peer/relays."""

    def __init__(self, relays=None, config=None, down=False):
        self.relays = relays
        self.config = {'max_streams': 60, 'stream_publisher_pubkey': CENTRAL, 'keep': 2} if config is None else config
        self.down = down
        self.asked = []

    def getRelayConfig(self, forPubkey=None):
        self.config_asked_for = forPubkey
        return {} if self.down else self.config

    def getRelays(self, forPubkey=None):
        self.asked.append(forPubkey)
        if self.down:
            raise ConnectionError('central is down')
        return self.relays


def _planned(*names, healthy=True):
    return [{'relay_url': f'ws://relay-{n}', 'nostr_pubkey': None, 'address': None, 'healthy': healthy}
            for n in names]


class _Held:
    """A relay client: connected or not."""

    def __init__(self, connected=True):
        self.connected = connected

    async def is_connected(self):
        return self.connected


@pytest.fixture
def planned(harness):
    """The harness with relays that connect on request; `harness.unreachable` do not answer."""
    harness.unreachable = set()
    harness.announced, harness.dropped = [], []

    async def connect(relay_url, ConfigClass):
        if relay_url not in harness._networkClients:
            harness._networkClients[relay_url] = _Held(relay_url not in harness.unreachable)
        return harness._networkClients[relay_url]

    async def announce(relay_url):
        harness.announced.append(relay_url)

    async def disconnect(relay_url):
        harness._networkClients.pop(relay_url, None)
        harness.dropped.append(relay_url)

    harness._networkConnect = connect
    harness._networkAnnouncePublications = announce
    harness._networkDisconnect = disconnect
    harness._networkEnsureAccessRequestListener = lambda relay_url: None
    harness.server = _Central(_planned('a', 'b', 'c'))
    return harness


def _refresh_and_hold(h):
    async def run():
        await h._networkRefreshPlan()
        await h._networkHoldPlan(None)
    asyncio.run(run())


class TestRelayPlan:

    def _subscribe(self, harness, name, pubkey, relay_url):
        harness.networkDB.subscribe({
            'stream_name': name, 'nostr_pubkey': pubkey,
            'name': name, 'cadence_seconds': 3600}, relay_url)

    def test_it_asks_with_its_own_key_and_holds_the_first_two(self, planned):
        _refresh_and_hold(planned)
        assert planned.server.asked == ['a' * 64]
        assert planned._networkPlanRelays() == ['ws://relay-a', 'ws://relay-b', 'ws://relay-c']
        assert planned._networkHeld == ['ws://relay-a', 'ws://relay-b']
        assert set(planned._networkClients) == {'ws://relay-a', 'ws://relay-b'}   # the third is never dialled
        assert planned.announced == ['ws://relay-a', 'ws://relay-b']

    def test_a_relay_that_does_not_answer_is_passed_over(self, planned):
        planned.unreachable = {'ws://relay-a'}
        _refresh_and_hold(planned)
        assert planned._networkHeld == ['ws://relay-b', 'ws://relay-c']
        asyncio.run(planned._networkPrune())
        assert set(planned._networkClients) == {'ws://relay-b', 'ws://relay-c'}

    def test_central_says_how_many_to_hold(self, planned):
        for keep, held in ((1, 1), (3, 3), (None, 2), (0, 2), (9, 3), ('x', 2)):
            planned.server.config = {'keep': keep}
            _refresh_and_hold(planned)
            assert len(planned._networkHeld) == held, keep

    def test_holding_again_changes_nothing_and_announces_nothing_new(self, planned):
        _refresh_and_hold(planned)
        _refresh_and_hold(planned)
        assert planned._networkHeld == ['ws://relay-a', 'ws://relay-b']
        assert planned.announced == ['ws://relay-a', 'ws://relay-b']

    def test_a_held_relay_central_calls_unhealthy_gives_way_to_the_next(self, planned):
        _refresh_and_hold(planned)
        # Central moved relay-a to the end of the list (unhealthy).
        planned.server.relays = _planned('b', 'c') + _planned('a', healthy=False)
        _refresh_and_hold(planned)
        assert planned._networkHeld == ['ws://relay-b', 'ws://relay-c']
        asyncio.run(planned._networkPrune())
        assert planned.dropped == ['ws://relay-a']

    def test_an_older_central_answers_with_every_relay_which_is_not_a_plan(self, planned):
        planned.server.relays = [{'relay_url': f'wss://r{i}.example', 'nostr_pubkey': None, 'address': None}
                                 for i in range(40)]
        planned.server.config = {'max_streams': 60}
        _refresh_and_hold(planned)
        assert planned._networkPlanRelays() == [] and planned._networkHeld == []
        assert planned._networkClients == {}

    def test_an_empty_list_is_no_plan(self, planned):
        _refresh_and_hold(planned)
        planned.server.relays = []
        _refresh_and_hold(planned)
        assert planned._networkPlanRelays() == [] and planned._networkHeld == []

    def test_when_central_does_not_answer_the_last_list_is_used_also_after_a_restart(self, planned):
        _refresh_and_hold(planned)
        planned.server.down = True
        _refresh_and_hold(planned)
        assert planned._networkHeld == ['ws://relay-a', 'ws://relay-b']
        # A restart: nothing in memory, central still down.
        planned._networkPlan, planned._networkHeld, planned._networkClients = {}, [], {}
        _refresh_and_hold(planned)
        assert planned._networkPlanRelays() == ['ws://relay-a', 'ws://relay-b', 'ws://relay-c']
        assert planned._networkHeld == ['ws://relay-a', 'ws://relay-b']
        assert planned._networkPlanKeep() == 2 and planned._networkPlan['publisher'] == CENTRAL

    def test_needed_relays_are_the_held_ones_a_community_streams_relay_and_those_added_in_settings(self, planned):
        self._subscribe(planned, 'gold', CENTRAL, 'ws://relay-c')          # central's: arrives on the held relays
        self._subscribe(planned, 'weather', 'pub123', 'ws://community')    # someone else's stream
        planned.networkDB.upsert_relay('ws://mine', user_added=True)
        planned.networkDB.upsert_relay('ws://seen-once')
        _refresh_and_hold(planned)
        assert planned._neededRelays() == {'ws://relay-a', 'ws://relay-b', 'ws://community'}
        planned.networkDB.add_publication('gold_pred')
        assert planned._neededRelays() == {'ws://relay-a', 'ws://relay-b', 'ws://community', 'ws://mine'}

    def test_without_a_plan_the_needed_relays_are_as_before(self, harness):
        self._subscribe(harness, 'gold', CENTRAL, 'ws://relay-c')
        harness.networkDB.upsert_relay('ws://seen-once')
        assert harness._neededRelays() == {'ws://relay-c'}
        harness.networkDB.add_publication('gold_pred')
        assert harness._neededRelays() == {'ws://relay-c', 'ws://seen-once'}

    def test_a_predicting_neuron_connects_to_the_needed_relays_and_no_others(self, planned):
        planned.networkDB.add_publication('gold_pred')
        planned.networkDB.upsert_relay('ws://mine', user_added=True)
        for i in range(20):
            planned.networkDB.upsert_relay(f'ws://seen-{i}')
        _refresh_and_hold(planned)
        asked = len(planned.server.asked)

        async def run():
            await planned._networkEnsurePublisherConnections(None)
            await planned._networkPrune()
        asyncio.run(run())
        assert set(planned._networkClients) == {'ws://relay-a', 'ws://relay-b', 'ws://mine'}
        assert len(planned.server.asked) == asked   # central's every-relay list is not fetched
        assert planned.dropped == []

    def test_prune_lets_go_of_what_is_not_needed_only_with_a_plan(self, planned):
        planned._networkClients['ws://left-over'] = _Held()
        asyncio.run(planned._networkPrune())
        assert 'ws://left-over' in planned._networkClients   # no plan yet: nothing is dropped
        _refresh_and_hold(planned)
        asyncio.run(planned._networkPrune())
        assert set(planned._networkClients) == {'ws://relay-a', 'ws://relay-b'}

    def test_centrals_streams_are_not_hunted_relay_by_relay(self, planned):
        self._subscribe(planned, 'gold', CENTRAL, 'ws://relay-c')
        planned._networkFirstRun = True
        _refresh_and_hold(planned)
        asked = len(planned.server.asked)
        asyncio.run(planned._networkReconcile(None))
        assert len(planned.server.asked) == asked           # no relay list fetched to hunt with
        assert planned._networkHeld == ['ws://relay-a', 'ws://relay-b'] and planned.dropped == []


class _Clock:
    def __init__(self):
        self.now = 5000.0

    def __call__(self):
        return self.now


@pytest.fixture
def watched(planned, monkeypatch):
    """A neuron holding relay-a and relay-b, with a clock the test moves."""
    clock = _Clock()
    planned._networkWatch = start.RelayWatch(clock=clock, spread=lambda low, high: low)
    planned.clock = clock
    _refresh_and_hold(planned)
    assert planned._networkHeld == ['ws://relay-a', 'ws://relay-b']
    return planned


def _look(h, seconds=0):
    h.clock.now += seconds
    asyncio.run(h._networkWatchHeld(None))


def _delivers(h, relay_url, stream, at):
    h._networkWatch.delivered(relay_url, stream, at)


class TestRelayWatch:
    """Between the hourly passes a failed relay is left for the next one on the list."""

    def test_a_relay_that_stops_answering_is_replaced_after_a_minute(self, watched):
        watched._networkClients['ws://relay-a'].connected = False
        _look(watched)
        _look(watched, 59)
        assert watched._networkHeld == ['ws://relay-a', 'ws://relay-b']   # not yet
        _look(watched, 1)
        assert watched._networkHeld == ['ws://relay-c', 'ws://relay-b']
        assert watched.dropped == ['ws://relay-a'] and 'ws://relay-c' in watched.announced

    def test_a_short_drop_moves_nobody(self, watched):
        watched._networkClients['ws://relay-a'].connected = False
        _look(watched)
        _look(watched, 30)
        watched._networkClients['ws://relay-a'].connected = True
        _look(watched, 30)
        _look(watched, 120)
        assert watched._networkHeld == ['ws://relay-a', 'ws://relay-b'] and watched.dropped == []

    def _follow_gold(self, h):
        h.networkDB.subscribe({'stream_name': 'gold', 'nostr_pubkey': CENTRAL}, 'ws://relay-a')

    def test_a_relay_that_is_connected_but_not_fed_is_left(self, watched):
        self._follow_gold(watched)
        for relay_url in watched._networkHeld:
            _delivers(watched, relay_url, 'gold', 1000)
        _delivers(watched, 'ws://relay-a', 'gold', 4600)    # relay-b did not get the next value
        _look(watched)
        _look(watched, 60)
        assert watched._networkHeld == ['ws://relay-a', 'ws://relay-c']

    def test_a_relay_not_fed_a_stream_no_longer_followed_is_kept(self, watched):
        for relay_url in watched._networkHeld:
            _delivers(watched, relay_url, 'gold', 1000)
        _delivers(watched, 'ws://relay-a', 'gold', 4600)    # gold has left the list since
        _look(watched)
        _look(watched, 120)
        assert watched._networkHeld == ['ws://relay-a', 'ws://relay-b']

    def test_a_relay_that_catches_up_in_time_is_kept(self, watched):
        self._follow_gold(watched)
        for relay_url in watched._networkHeld:
            _delivers(watched, relay_url, 'gold', 1000)
        _delivers(watched, 'ws://relay-a', 'gold', 4600)
        _look(watched)
        _delivers(watched, 'ws://relay-b', 'gold', 4600)    # the publisher sent it again
        _look(watched, 60)
        _look(watched, 60)
        assert watched._networkHeld == ['ws://relay-a', 'ws://relay-b']

    def test_with_no_other_relay_answering_the_failed_one_stays_held(self, watched):
        watched.unreachable = {'ws://relay-c'}
        watched._networkClients['ws://relay-a'].connected = False
        _look(watched)
        _look(watched, 60)
        assert watched._networkHeld == ['ws://relay-a', 'ws://relay-b']
        assert 'ws://relay-c' not in watched._networkClients    # the one tried is let go again
        watched._networkClients['ws://relay-a'].connected = True
        _look(watched, 15)
        assert watched._networkWatch.faults == {}

    def test_an_empty_place_is_filled(self, planned, monkeypatch):
        clock = _Clock()
        planned._networkWatch = start.RelayWatch(clock=clock)
        planned.clock = clock
        planned.unreachable = {'ws://relay-b', 'ws://relay-c'}
        _refresh_and_hold(planned)
        asyncio.run(planned._networkPrune())
        assert planned._networkHeld == ['ws://relay-a']
        planned.unreachable = set()
        _look(planned)
        assert planned._networkHeld == ['ws://relay-a', 'ws://relay-b']

    def _overdue_gold(self, h, keep=2):
        h.networkDB.subscribe({'stream_name': 'gold', 'nostr_pubkey': CENTRAL,
                               'name': 'gold', 'cadence_seconds': 3600}, 'ws://relay-a')
        last = int(time.time()) - 3600 - 600      # the next value is 10 minutes late
        for relay_url in h._networkHeld:
            _delivers(h, relay_url, 'gold', last)
        return last

    def test_an_overdue_value_makes_it_try_the_next_relay_and_take_it_if_it_has_the_value(self, watched):
        last = self._overdue_gold(watched)
        _look(watched)
        assert 'ws://relay-c' in watched._networkClients and watched._networkHeld == ['ws://relay-a', 'ws://relay-b']
        _delivers(watched, 'ws://relay-c', 'gold', last + 3600)   # relay-c holds the new value
        _look(watched, 10)
        assert watched._networkHeld == ['ws://relay-a', 'ws://relay-c']
        # relay-a is now behind relay-c and is left in turn, for the only relay there is.
        _look(watched, 15)
        _look(watched, 60)
        assert watched._networkHeld == ['ws://relay-b', 'ws://relay-c']

    def test_when_the_publisher_is_late_nobody_moves(self, watched):
        last = self._overdue_gold(watched)
        _look(watched)
        _delivers(watched, 'ws://relay-c', 'gold', last)          # relay-c has nothing newer
        _look(watched, 10)
        assert watched._networkHeld == ['ws://relay-a', 'ws://relay-b']
        assert 'ws://relay-c' not in watched._networkClients
        clients_before = dict(watched._networkClients)
        _look(watched, 300)                                       # and it is not tried again at once
        assert watched._networkClients == clients_before
        _look(watched, 300)
        assert 'ws://relay-c' in watched._networkClients          # ten minutes on, once more

    def test_holding_one_relay_an_unfed_relay_is_left_through_the_overdue_value(self, planned, monkeypatch):
        planned.server.config = {'keep': 1, 'stream_publisher_pubkey': CENTRAL}
        clock = _Clock()
        planned._networkWatch = start.RelayWatch(clock=clock, spread=lambda low, high: low)
        planned.clock = clock
        _refresh_and_hold(planned)
        assert planned._networkHeld == ['ws://relay-a']
        last = self._overdue_gold(planned)
        _look(planned)
        _delivers(planned, 'ws://relay-b', 'gold', last + 3600)
        _look(planned, 10)
        assert planned._networkHeld == ['ws://relay-b'] and planned.dropped == ['ws://relay-a']

    def test_the_hourly_pass_returns_to_centrals_first_choices(self, watched):
        watched._networkClients['ws://relay-a'].connected = False
        _look(watched)
        _look(watched, 60)
        assert watched._networkHeld == ['ws://relay-c', 'ws://relay-b']
        _look(watched, 600)                                       # relay-a is back; nothing moves by itself
        assert watched._networkHeld == ['ws://relay-c', 'ws://relay-b']
        _refresh_and_hold(watched)
        asyncio.run(watched._networkPrune())
        assert watched._networkHeld == ['ws://relay-a', 'ws://relay-b']
        assert set(watched._networkClients) == {'ws://relay-a', 'ws://relay-b'}

    def test_without_a_plan_nothing_is_watched(self, harness):
        asyncio.run(harness._networkWatchHeld(None))
        assert harness._networkClients == {}


class _Publishes:
    def __init__(self, takes=True, delay=0.0):
        self.takes, self.delay, self.sent = takes, delay, []

    async def publish_observation(self, observation, metadata):
        await asyncio.sleep(self.delay)
        self.sent.append(observation.seq_num)
        return self.takes


class TestUnsubscribeWhileRelaysChange:

    def test_a_relay_leaving_meanwhile_does_not_stop_the_others_being_told(self, harness):
        told = []

        class _Relay:
            def __init__(self, url):
                self.url = url

            async def unsubscribe_datastream(self, stream_name, provider_pubkey):
                told.append(self.url)
                # the watch lets another relay go while this one is waited on
                harness._networkClients.pop('ws://relay-b', None)
                await asyncio.sleep(0)

        for n in ('a', 'b', 'c'):
            harness._networkClients[f'ws://relay-{n}'] = _Relay(f'ws://relay-{n}')
        asyncio.run(harness._publishUnsubscribeNow('gold', 'pub123'))
        assert told == ['ws://relay-a', 'ws://relay-b', 'ws://relay-c']


class TestDataSources:

    def test_slots_missed_meanwhile_are_passed_over_not_fetched_one_after_another(self, harness, monkeypatch):
        """After the machine slept, or a publish that took longer than the
        cadence, the worker fetched once for every slot it had missed."""
        clock = [1_000_000.0]
        fetches = []
        monkeypatch.setattr(start.time, 'time', lambda: clock[0])

        async def sleep(seconds):
            clock[0] += seconds
        monkeypatch.setattr(start.asyncio, 'sleep', sleep)

        async def fetch(src):
            fetches.append(clock[0])
            if len(fetches) == 1:
                clock[0] += 8 * 3600        # the machine slept through 480 slots
            if len(fetches) == 4:
                raise asyncio.CancelledError
        harness._networkFetchOneDataSource = fetch

        src = {'stream_name': 'gold', 'cadence_seconds': 60, 'offset_seconds': 0}
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(harness._networkDataSourceWorker(src, {}))
        # one fetch a minute again after the sleep, not 480 at once
        assert [round(b - a) for a, b in zip(fetches[1:], fetches[2:])] == [60, 60]
        assert fetches[1] - fetches[0] >= 8 * 3600

    def test_an_edited_source_gets_a_new_worker_though_its_cadence_is_the_same(self, harness, monkeypatch):
        harness._dataSourceTasks = {}
        harness.networkDB.add_publication('gold')
        harness.networkDB.add_data_source(
            'gold', url='https://old.example/price', cadence_seconds=60,
            parser_type='json_path', parser_config='price')
        started = []
        real_sleep = asyncio.sleep
        passes = []

        async def worker(src, pub):
            started.append(src['url'])
            await asyncio.Event().wait()
        harness._networkDataSourceWorker = worker

        async def sleep(seconds):
            passes.append(seconds)
            await real_sleep(0)
            if len(passes) == 1:      # unchanged at the second pass
                return
            if len(passes) == 2:      # edited before the third
                harness.networkDB.add_data_source(
                    'gold', url='https://new.example/price', cadence_seconds=60,
                    parser_type='json_path', parser_config='price')
                return
            raise asyncio.CancelledError
        monkeypatch.setattr(start.asyncio, 'sleep', sleep)

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(harness._networkDataSourceManager())
        assert started == ['https://old.example/price', 'https://new.example/price']


class TestTombstone:

    def test_it_runs_on_the_network_loop_not_one_of_its_own(self, harness):
        import threading
        loop = asyncio.new_event_loop()
        thread = threading.Thread(target=loop.run_forever, daemon=True)
        thread.start()
        ran_on = []
        done = threading.Event()

        async def tombstone(stream_name, ConfigClass, force=False):
            ran_on.append(asyncio.get_running_loop())
            done.set()
        harness._tombstoneNow = tombstone
        harness._networkSecretHex = 'aa' * 32
        harness._networkLoop = loop
        try:
            harness.tombstonePublicationSync('gold_pred')
            assert done.wait(5)
            assert ran_on == [loop]
        finally:
            loop.call_soon_threadsafe(loop.stop)
            thread.join(5)
            loop.close()


class TestSending:

    def _publish(self, h, value='1.5'):
        h.market = None
        return asyncio.run(h._networkPublishObservation('gold_pred', value))

    def test_a_value_no_relay_took_is_sent_again_when_one_answers(self, harness):
        harness.networkDB.add_publication('gold_pred')
        down = harness._networkClients['ws://relay-a'] = _Publishes(takes=False)
        assert self._publish(harness) == 0
        assert list(harness._networkUnsent) == ['gold_pred']
        down.takes = True
        asyncio.run(harness._networkResendUnsent())
        assert harness._networkUnsent == {} and down.sent == [1, 1]   # the same value, the same seq

    def test_it_is_sent_again_with_no_relay_plan_from_central_too(self, harness):
        harness.networkDB.add_publication('gold_pred')
        down = harness._networkClients['ws://relay-a'] = _Publishes(takes=False)
        self._publish(harness)
        down.takes = True
        assert not harness._networkPlanRelays()
        asyncio.run(harness._networkWatchHeld(None))
        assert harness._networkUnsent == {} and down.sent == [1, 1]

    def test_only_the_newest_value_of_a_stream_is_kept_for_sending_again(self, harness):
        harness.networkDB.add_publication('gold_pred')
        down = harness._networkClients['ws://relay-a'] = _Publishes(takes=False)
        self._publish(harness, '1.5')
        self._publish(harness, '1.6')
        down.takes = True
        down.sent.clear()
        asyncio.run(harness._networkResendUnsent())
        assert down.sent == [2]

    def test_one_relay_taking_it_is_enough(self, harness):
        harness.networkDB.add_publication('gold_pred')
        harness._networkClients['ws://relay-a'] = _Publishes(takes=False)
        harness._networkClients['ws://relay-b'] = _Publishes()
        assert self._publish(harness) == 1 and harness._networkUnsent == {}

    def test_a_relay_that_hangs_does_not_hold_back_the_other(self, harness):
        harness.networkDB.add_publication('gold_pred')
        harness._networkClients['ws://slow'] = _Publishes(delay=0.3)
        harness._networkClients['ws://quick'] = _Publishes(delay=0.3)
        began = time.monotonic()
        assert self._publish(harness) == 2
        assert time.monotonic() - began < 0.5    # together, not one after the other


class TestAssignedStreams:
    """Central lists every stream it rewards; the neuron predicts them all by default, and which it
    predicts is its own choice."""

    def _central_lists(self, h, *names, cadence=3600, a_day=None):
        h.server.config = {'max_streams': 60, 'stream_publisher_pubkey': CENTRAL, 'keep': 2,
                           'streams': [{'name': n, 'cadence_seconds': cadence} for n in names]}
        if a_day is not None:
            h.server.config['streams_a_day'] = a_day

    def _pass(self, h):
        async def run():
            await h._networkRefreshPlan()
            await h._networkFollowAssigned()
        asyncio.run(run())

    def _subs(self, h):
        return sorted(s['stream_name'] for s in h.networkDB.get_active() if s['provider_pubkey'] == CENTRAL)

    def _predicted(self, h):
        return sorted(p['source_stream_name'] for p in h.networkDB.get_active_publications())

    def test_a_neuron_with_nothing_subscribed_ends_up_predicting_its_streams(self, planned):
        self._central_lists(planned, 'bitcoin', 'safetrade_sat', 'gold')
        self._pass(planned)
        assert planned.server.asked == ['a' * 64] and planned.server.config_asked_for == 'a' * 64
        assert self._subs(planned) == ['bitcoin', 'gold', 'safetrade_sat'] == self._predicted(planned)
        gold = next(s for s in planned.networkDB.get_active() if s['stream_name'] == 'gold')
        assert gold['assigned'] == 1 and gold['cadence_seconds'] == 3600 and gold['relay_url'] == 'ws://relay-a'
        pred = next(p for p in planned.networkDB.get_active_publications() if p['stream_name'] == 'gold_pred')
        assert pred['source_provider_pubkey'] == CENTRAL
        # The relays are asked for exactly these streams.
        streams = asyncio.run(planned._networkFollowed())
        assert streams == [(CENTRAL, 'bitcoin'), (CENTRAL, 'gold'), (CENTRAL, 'safetrade_sat')]

    def test_a_prediction_of_another_providers_stream_of_that_name_is_left_alone(self, planned):
        """`gold_pred` is one row: the user's prediction of another provider's
        gold is neither taken over when central lists a gold nor removed when
        central's gold leaves the list."""
        planned.networkDB.subscribe({'stream_name': 'gold', 'nostr_pubkey': 'otherpub'}, 'ws://relay-x')
        planned.networkDB.add_publication(
            'gold_pred', source_stream_name='gold', source_provider_pubkey='otherpub')
        self._central_lists(planned, 'bitcoin', 'gold')
        self._pass(planned)
        assert planned.networkDB.prediction_source('gold_pred') == 'otherpub'
        self._central_lists(planned, 'bitcoin')
        self._pass(planned)
        assert planned.networkDB.prediction_source('gold_pred') == 'otherpub'

    def test_a_stream_that_leaves_the_list_is_unsubscribed_and_a_new_one_is_taken(self, planned):
        self._central_lists(planned, 'bitcoin', 'gold')
        self._pass(planned)
        self._central_lists(planned, 'bitcoin', 'eth')
        self._pass(planned)
        assert self._subs(planned) == ['bitcoin', 'eth'] == self._predicted(planned)
        left = next(s for s in planned.networkDB.get_all() if s['stream_name'] == 'gold')
        assert left['active'] == 0
        # And back: the same subscription row is taken up again.
        self._central_lists(planned, 'bitcoin', 'gold')
        self._pass(planned)
        assert self._subs(planned) == ['bitcoin', 'gold'] == self._predicted(planned)

    def test_an_empty_list_unsubscribes_them_all_but_no_list_touches_nothing(self, planned):
        self._central_lists(planned, 'bitcoin', 'gold')
        self._pass(planned)
        planned.server.config = {'stream_publisher_pubkey': CENTRAL, 'keep': 2, 'streams': None}
        self._pass(planned)
        assert self._subs(planned) == ['bitcoin', 'gold']          # not in the rollout any more: left as it is
        planned.server.config = {'stream_publisher_pubkey': CENTRAL, 'keep': 2}
        self._pass(planned)
        assert self._subs(planned) == ['bitcoin', 'gold']          # an older central
        planned.server.down = True
        self._pass(planned)
        assert self._subs(planned) == ['bitcoin', 'gold']          # central does not answer
        planned.server.down = False
        self._central_lists(planned)
        self._pass(planned)
        assert self._subs(planned) == [] == self._predicted(planned)

    def test_a_subscription_the_user_made_is_theirs(self, planned):
        planned.networkDB.subscribe({'stream_name': 'crypto_fear_greed', 'nostr_pubkey': CENTRAL,
                                     'name': 'Fear and greed', 'cadence_seconds': 3600}, 'ws://relay-a')
        planned.networkDB.subscribe({'stream_name': 'gold', 'nostr_pubkey': CENTRAL,
                                     'name': 'Gold', 'cadence_seconds': 3600}, 'ws://relay-a')
        self._central_lists(planned, 'bitcoin', 'gold')
        self._pass(planned)
        # gold was the user's and central lists it: kept as the user's, and predicted.
        assert self._subs(planned) == ['bitcoin', 'crypto_fear_greed', 'gold']
        assert self._predicted(planned) == ['bitcoin', 'gold']
        self._central_lists(planned, 'bitcoin')
        self._pass(planned)
        assert self._subs(planned) == ['bitcoin', 'crypto_fear_greed', 'gold']     # neither is unsubscribed

    def test_stop_predicting_one_of_centrals_streams_stays_so_also_after_a_restart(self, planned):
        self._central_lists(planned, 'bitcoin', 'gold', 'safetrade_sat')
        self._pass(planned)
        planned.networkDB.set_stopped_predicting('gold', True)     # Stop Predicting on the page (web/routes.py)
        planned.networkDB.remove_publication('gold_pred')
        self._pass(planned)
        assert self._subs(planned) == ['bitcoin', 'gold', 'safetrade_sat']   # still subscribed
        assert self._predicted(planned) == ['bitcoin', 'safetrade_sat']
        # A restart: what is kept is the database.
        planned.networkDB = NetworkDB(planned.networkDB._db_path)
        planned._networkPlan = {}
        self._pass(planned)
        assert self._predicted(planned) == ['bitcoin', 'safetrade_sat']
        # It leaves central's list and comes back: still not predicted.
        self._central_lists(planned, 'bitcoin', 'safetrade_sat')
        self._pass(planned)
        self._central_lists(planned, 'bitcoin', 'gold', 'safetrade_sat')
        self._pass(planned)
        assert self._predicted(planned) == ['bitcoin', 'safetrade_sat']
        # Start Predicting: the user's choice again.
        planned.networkDB.set_stopped_predicting('gold', False)
        self._pass(planned)
        assert self._predicted(planned) == ['bitcoin', 'gold', 'safetrade_sat']

    def test_a_stream_the_user_unsubscribed_from_stays_so_also_after_a_restart(self, planned):
        self._central_lists(planned, 'bitcoin', 'gold', 'safetrade_sat')
        self._pass(planned)
        planned.networkDB.unsubscribe('gold', CENTRAL)          # Unsubscribe on the page (web/routes.py)
        planned.networkDB.remove_publication('gold_pred')
        self._pass(planned)
        assert self._subs(planned) == ['bitcoin', 'safetrade_sat'] == self._predicted(planned)
        # A restart: what is kept is the database.
        planned.networkDB = NetworkDB(planned.networkDB._db_path)
        planned._networkPlan = {}
        self._pass(planned)
        assert self._subs(planned) == ['bitcoin', 'safetrade_sat'] == self._predicted(planned)
        # It leaves central's list and comes back: still the user's choice.
        self._central_lists(planned, 'bitcoin', 'safetrade_sat')
        self._pass(planned)
        self._central_lists(planned, 'bitcoin', 'gold', 'safetrade_sat')
        self._pass(planned)
        assert self._subs(planned) == ['bitcoin', 'safetrade_sat']
        # Subscribed again by hand, it is the user's, and predicted while central lists it.
        planned.networkDB.subscribe({'stream_name': 'gold', 'nostr_pubkey': CENTRAL,
                                     'name': 'gold', 'cadence_seconds': 3600}, 'ws://relay-a')
        self._pass(planned)
        assert self._subs(planned) == ['bitcoin', 'gold', 'safetrade_sat'] == self._predicted(planned)

    COINS = [f'coin{i}' for i in range(30)]

    def test_it_predicts_as_many_as_central_says_its_own_and_the_same_each_pass(self, planned):
        self._central_lists(planned, *self.COINS, a_day=10)
        self._pass(planned)
        mine = self._predicted(planned)
        assert len(mine) == 10 and self._subs(planned) == mine
        self._pass(planned)
        planned.networkDB = NetworkDB(planned.networkDB._db_path)   # and after a restart
        planned._networkPlan = {}
        self._pass(planned)
        assert self._predicted(planned) == mine
        # Another neuron's key chooses its own ten.
        planned.nostrPubkey = 'b' * 64
        assert sorted(planned._networkChooseStreams(self.COINS, {}, 10)) != mine

    def test_the_network_spreads_evenly_over_central_s_streams(self, planned):
        counts = dict.fromkeys(self.COINS, 0)
        for i in range(600):
            planned.nostrPubkey = f'{i:064x}'
            for name in planned._networkChooseStreams(self.COINS, {}, 10):
                counts[name] += 1
        assert min(counts.values()) > 140 and max(counts.values()) < 260   # 200 each on average

    def test_a_stream_it_gives_up_or_that_leaves_lets_the_next_in(self, planned):
        self._central_lists(planned, *self.COINS, a_day=10)
        self._pass(planned)
        first = self._predicted(planned)
        planned.networkDB.unsubscribe(first[0], CENTRAL)               # Unsubscribe on the page
        planned.networkDB.remove_publication(first[0] + '_pred')
        planned.networkDB.set_stopped_predicting(first[1], True)       # Stop Predicting on the page
        planned.networkDB.remove_publication(first[1] + '_pred')
        self._central_lists(planned, *[c for c in self.COINS if c != first[2]], a_day=10)  # left the list
        self._pass(planned)
        now = self._predicted(planned)
        assert len(now) == 10 and set(first[3:]) < set(now)
        assert not set(now) & set(first[:3])
        assert first[1] in self._subs(planned) and first[0] not in self._subs(planned)

    def test_one_no_longer_chosen_is_unsubscribed(self, planned):
        self._central_lists(planned, *self.COINS)                       # an older central: all
        self._pass(planned)
        assert len(self._predicted(planned)) == 30
        self._central_lists(planned, *self.COINS, a_day=10)
        self._pass(planned)
        assert len(self._predicted(planned)) == 10 and len(self._subs(planned)) == 10

    def test_the_users_own_subscription_to_one_of_centrals_streams_comes_first(self, planned):
        last = planned._networkChooseStreams(self.COINS, {}, 30)[-1]     # its own order's last
        planned.networkDB.subscribe({'stream_name': last, 'nostr_pubkey': CENTRAL,
                                     'name': last, 'cadence_seconds': 3600}, 'ws://relay-a')
        self._central_lists(planned, *self.COINS, a_day=10)
        self._pass(planned)
        assert last in self._predicted(planned) and len(self._predicted(planned)) == 10

    def test_assigned_streams_do_not_count_against_the_stream_cap(self, planned):
        self._central_lists(planned, *[f'coin{i}' for i in range(12)])
        self._pass(planned)
        assert len(self._subs(planned)) == 12
        assert planned.networkDB.count_active_subscriptions() == 0
        planned.networkDB.subscribe({'stream_name': 'weather', 'nostr_pubkey': 'pub123',
                                     'name': 'weather', 'cadence_seconds': 3600}, 'ws://community')
        assert planned.networkDB.count_active_subscriptions() == 1

    def test_a_changed_cadence_is_taken_over(self, planned):
        self._central_lists(planned, 'gold')
        self._pass(planned)
        self._central_lists(planned, 'gold', cadence=600)
        self._pass(planned)
        gold = next(s for s in planned.networkDB.get_active() if s['stream_name'] == 'gold')
        assert gold['cadence_seconds'] == 600 and gold['assigned'] == 1

    def test_without_a_relay_plan_the_list_is_not_followed(self, planned):
        planned.server.relays = []
        self._central_lists(planned, 'bitcoin')
        self._pass(planned)
        assert self._subs(planned) == []

    def test_the_stored_list_is_followed_when_central_is_down_after_a_restart(self, planned):
        self._central_lists(planned, 'bitcoin', 'gold')
        self._pass(planned)
        planned._networkPlan = {}
        planned.server.down = True
        self._pass(planned)
        assert planned._networkPlan['streams'] == [{'name': 'bitcoin', 'cadence_seconds': 3600},
                                                   {'name': 'gold', 'cadence_seconds': 3600}]
        assert self._subs(planned) == ['bitcoin', 'gold']

    def test_predictions_of_centrals_streams_are_not_announced(self, harness):
        announced = []

        class _Announces:
            async def announce_datastream(self, metadata, **kwargs):
                announced.append(metadata.stream_name)
        harness._networkClients['ws://relay-a'] = _Announces()
        harness._networkPlan = {'publisher': CENTRAL}
        harness.market = None
        harness.networkDB.add_publication('gold_pred', source_stream_name='gold', source_provider_pubkey=CENTRAL)
        harness.networkDB.add_publication('weather_pred', source_stream_name='weather', source_provider_pubkey='pub123')
        harness.networkDB.add_publication('my-stream')
        asyncio.run(harness._networkAnnouncePublications('ws://relay-a'))
        assert sorted(announced) == ['my-stream', 'weather_pred']


class TestOncePerDay:
    """Central scores each peer's first prediction of a stream a UTC day, so a neuron predicts each
    of central's streams once a day, on the first value at or after its own hour (its key's, so the
    network's predictions spread over the day); every other value still feeds the model."""

    def _setup(self, h, publisher='pub123', hour=5):
        h._networkPlan = {'publisher': 'central-pub'}
        h.networkDB.subscribe({'stream_name': 'bitcoin', 'nostr_pubkey': publisher}, 'wss://relay1')
        h.networkDB.add_publication('bitcoin_pred', source_stream_name='bitcoin',
                                    source_provider_pubkey=publisher)
        h._networkPredictSlot = lambda slots: hour % slots
        h.calls = []
        h._relayPredict = lambda *a, **k: h.calls.append(k.get('predict', True))

    def _at(self, h, monkeypatch, day, hour, n, publisher='central-pub'):
        now = datetime(2026, 12, day, hour, 0, 20, tzinfo=timezone.utc)
        monkeypatch.setattr(h, '_utcNow', lambda: now)
        obs = make_observation(stream_name='bitcoin', pubkey=publisher, value=str(60000 + n),
                               seq_num=n, event_id=f'evt{n}', timestamp=int(now.timestamp()))
        asyncio.run(h._networkProcessObservation(obs))
        return len(h.networkDB.get_predictions('bitcoin', publisher))

    def test_centrals_stream_is_predicted_once_a_day_from_the_neurons_hour(self, harness, monkeypatch):
        self._setup(harness, publisher='central-pub')
        assert self._at(harness, monkeypatch, 1, 3, 1) == 0     # before its hour: fed, not predicted
        assert self._at(harness, monkeypatch, 1, 5, 2) == 1     # its hour: predicted
        assert self._at(harness, monkeypatch, 1, 6, 3) == 1     # the rest of the day: fed only
        assert self._at(harness, monkeypatch, 1, 23, 4) == 1
        assert self._at(harness, monkeypatch, 2, 4, 5) == 1     # the next day, before its hour
        assert self._at(harness, monkeypatch, 2, 9, 6) == 2     # the next day's one
        assert harness.calls == [False, True, False, False, False, True]

    DAILY = {'prediction_window_seconds': 3600, 'target_delay_seconds': 86400, 'period_seconds': 86400}

    def _central_tells(self, h, rules, cadence=3600):
        h._networkPlan.update(game_types={'game': rules}, default_game='game',
                              streams=[{'name': 'bitcoin', 'cadence_seconds': cadence, 'games': ['game']}])

    def test_the_daily_games_rules_from_central_give_the_same_once_a_day(self, harness, monkeypatch):
        self._setup(harness, publisher='central-pub')
        self._central_tells(harness, self.DAILY)
        assert self._at(harness, monkeypatch, 1, 3, 1) == 0
        assert self._at(harness, monkeypatch, 1, 5, 2) == 1
        assert self._at(harness, monkeypatch, 1, 6, 3) == 1
        assert self._at(harness, monkeypatch, 1, 23, 4) == 1
        assert self._at(harness, monkeypatch, 2, 4, 5) == 1
        assert self._at(harness, monkeypatch, 2, 9, 6) == 2
        assert harness.calls == [False, True, False, False, False, True]

    def test_a_prediction_names_the_game_it_was_made_by(self, harness, monkeypatch):
        self._setup(harness, publisher='central-pub')
        relay = mock.AsyncMock()
        harness._networkClients['wss://relay1'] = relay
        assert self._at(harness, monkeypatch, 1, 5, 1) == 1     # central tells no games: it names none
        self._central_tells(harness, self.DAILY)
        assert self._at(harness, monkeypatch, 2, 5, 2) == 2     # by the rules of the game central named
        sent = [call[0][0] for call in relay.publish_observation.call_args_list]
        assert [(o.stream_name, o.game) for o in sent] == [('bitcoin_pred', None), ('bitcoin_pred', 'game')]
        assert 'game' not in sent[0].to_dict() and sent[1].to_dict()['game'] == 'game'

    def _ranged(self, h, monkeypatch, range_, forecast='61000.0', publisher='central-pub'):
        """What is sent and what is kept of one prediction whose model gave `range_`."""
        self._setup(h, publisher=publisher)
        self._central_tells(h, self.DAILY)
        h._networkClients['wss://relay1'] = relay = mock.AsyncMock()
        h._relayPredict = lambda *a, **k: forecast
        h._relayRange = lambda *a: range_
        assert self._at(h, monkeypatch, 1, 5, 1, publisher=publisher) == 1
        kept = h.networkDB.get_predictions('bitcoin', publisher)[0]
        return relay.publish_observation.call_args[0][0].to_dict(), (kept['low'], kept['high'])

    def test_a_range_is_sent_and_kept_with_a_prediction_of_centrals_stream(self, harness, monkeypatch):
        sent, kept = self._ranged(harness, monkeypatch, (60000.5, 62000.0))
        assert sent['value'] == '61000.0' and sent['game'] == 'game'
        assert sent['range'] == [60000.5, 62000.0] and kept == (60000.5, 62000.0)

    @pytest.mark.parametrize('range_, forecast, publisher', [
        (None, '1.5', 'central-pub'),               # the model has none
        ((1.0, 2.0), None, 'central-pub'),          # no forecast: the value echoed
        ((1.0, 2.0), '1.5', 'someone-else')])       # not central's stream
    def test_else_the_prediction_is_the_event_it_always_was(
            self, harness, monkeypatch, range_, forecast, publisher):
        sent, kept = self._ranged(harness, monkeypatch, range_, forecast, publisher)
        assert 'range' not in sent and kept == (None, None)

    def test_a_prediction_of_another_providers_stream_names_no_game(self, harness, monkeypatch):
        self._setup(harness, publisher='someone-else')
        self._central_tells(harness, self.DAILY)                # central has a stream of the same name
        relay = mock.AsyncMock()
        harness._networkClients['wss://relay1'] = relay
        assert self._at(harness, monkeypatch, 1, 5, 1, publisher='someone-else') == 1
        assert relay.publish_observation.call_args[0][0].game is None

    def test_a_game_with_a_shorter_period_is_predicted_once_each_period(self, harness, monkeypatch):
        # Every 3 hours, on an hourly stream: 3 places of an hour, this neuron's the third (5 % 3).
        self._setup(harness, publisher='central-pub')
        self._central_tells(harness, {'prediction_window_seconds': 3600, 'target_delay_seconds': 3 * 3600,
                                      'period_seconds': 3 * 3600})
        made = [self._at(harness, monkeypatch, 1, hour, hour + 1) for hour in range(9)]
        assert made == [0, 0, 1, 1, 1, 2, 2, 2, 3]
        assert harness._networkHorizon('bitcoin', 'central-pub') == 3 * 3600
        # Every value, for the next one: a period of an hour is one place, every neuron's.
        self._central_tells(harness, {'prediction_window_seconds': 1800, 'target_delay_seconds': 3600,
                                      'period_seconds': 3600})
        assert [self._at(harness, monkeypatch, 2, hour, 20 + hour) for hour in range(3)] == [4, 5, 6]

    def test_a_stream_slower_than_an_hour_is_predicted_whatever_the_neurons_hour(self, harness, monkeypatch):
        # A daily stream in the daily game: its one value of the day, at any hour, is the one to predict.
        self._setup(harness, publisher='central-pub', hour=20)
        self._central_tells(harness, self.DAILY, cadence=86400)
        assert self._at(harness, monkeypatch, 1, 0, 1) == 1
        assert self._at(harness, monkeypatch, 2, 0, 2) == 2
        # Every 3 hours: 8 places of 3 hours, this neuron's the fifth (20 % 8 = 4): from 12:00.
        self._central_tells(harness, self.DAILY, cadence=3 * 3600)
        assert [self._at(harness, monkeypatch, 3, hour, 10 + hour) for hour in (0, 3, 6, 9, 12, 15)] == [
            2, 2, 2, 2, 3, 3]

    @pytest.mark.parametrize('forecast, value', [('61000.0', '100'), (None, 'calm')])
    @pytest.mark.parametrize('publisher, games, horizon', [
        ('central-pub', True, 48 * 3600),       # the stream's game
        ('central-pub', False, 24 * 3600),      # an older central tells none
        ('someone-else', True, 0)])             # the next value
    def test_a_prediction_keeps_how_far_ahead_it_aimed(
            self, harness, forecast, value, publisher, games, horizon):
        self._setup(harness, publisher=publisher)
        if games:
            self._central_tells(harness, dict(self.DAILY, target_delay_seconds=48 * 3600))
        harness._relayPredict = lambda *a, **k: forecast
        harness._relayRange = lambda *a: None
        asyncio.run(harness._networkRunEngine('bitcoin', publisher, DatastreamObservation(
            stream_name='bitcoin', timestamp=int(time.time()), value=value, seq_num=1)))
        assert harness.networkDB.get_predictions('bitcoin', publisher)[0]['horizon_seconds'] == horizon

    def test_the_games_come_from_central_and_stay_when_it_is_down(self, harness):
        quick = {'prediction_window_seconds': 1800, 'target_delay_seconds': 3600, 'period_seconds': 3600}
        config = {'max_streams': 60, 'stream_publisher_pubkey': 'central-pub', 'keep': 2,
                  'game_types': {'quick': quick}, 'default_game': 'quick',
                  'streams': [{'name': 'bitcoin', 'cadence_seconds': 3600, 'games': ['quick']}]}
        harness.server = _Central([], config=config)
        asyncio.run(harness._networkRefreshPlan())
        assert harness._networkGameRules('bitcoin') == quick
        assert harness._networkHorizon('bitcoin', 'central-pub') == 3600
        harness.server.down = True                                      # the plan it saved stands
        harness._networkPlan = {}
        asyncio.run(harness._networkRefreshPlan())
        assert harness._networkGameRules('bitcoin') == quick
        older = {k: v for k, v in config.items() if k not in ('game_types', 'default_game')}
        harness.server = _Central([], config=older)                     # an older central: no games told
        asyncio.run(harness._networkRefreshPlan())
        assert harness._networkHorizon('bitcoin', 'central-pub') == 24 * 3600

    def test_another_providers_stream_is_predicted_on_every_value(self, harness, monkeypatch):
        self._setup(harness, publisher='someone-else')
        assert self._at(harness, monkeypatch, 1, 3, 1, publisher='someone-else') == 1
        assert self._at(harness, monkeypatch, 1, 4, 2, publisher='someone-else') == 2

    def test_a_neurons_hour_comes_from_its_key_and_spreads(self, harness):
        hours = set()
        for i in range(200):
            harness.nostrPubkey = f'{i:064x}'
            hour = start.StartupDag._networkPredictHour(harness)
            assert 0 <= hour < 24 and hour == start.StartupDag._networkPredictHour(harness)
            hours.add(hour)
        assert len(hours) == 24


# ── Private streams ──────────────────────────────────────────────────
# A private stream is predicted here and its values and predictions are never
# published to a relay, announced, sent to a buyer or to Central. Each test
# below shuts one path out (the paths: own-data.md, the neuron's side).

@pytest.fixture
def quiet(harness):
    """The harness with every way out a mock that records its calls."""
    harness.market = mock.MagicMock()
    harness.market.deliver = mock.AsyncMock()
    harness.market.listing.return_value = None
    harness.server = mock.MagicMock()
    harness.relay = mock.AsyncMock()
    harness._networkClients['wss://r1'] = harness.relay
    return harness


def _nothing_left(h):
    """No relay, buyer or Central was told anything."""
    assert h.relay.method_calls == []
    assert h.market.method_calls == []
    assert h.server.method_calls == []


def _subscribe_and_predict(h, name='gold', provider='pub123', privacy=None):
    h.networkDB.subscribe({
        'stream_name': name, 'nostr_pubkey': provider, 'cadence_seconds': 3600,
        **({'privacy': privacy} if privacy else {})}, 'wss://r1')
    h.networkDB.add_publication(
        name + '_pred', source_stream_name=name, source_provider_pubkey=provider)


def _own_and_predict(h, name='gold', privacy='private', **kw):
    h.networkDB.add_publication(name, privacy=privacy, cadence_seconds=60, **kw)
    h.networkDB.add_publication(
        name + '_pred', source_stream_name=name,
        source_provider_pubkey=h.nostrPubkey, privacy=privacy)


def _pub(h, name):
    return next(p for p in h.networkDB.get_all_publications()
                if p['stream_name'] == name)


class TestPrivateSubscription:

    def test_a_value_is_saved_and_predicted_and_nothing_is_sent(self, quiet):
        _subscribe_and_predict(quiet, privacy='private')
        asyncio.run(quiet._networkProcessObservation(
            make_observation('gold', 'pub123', '41.5')))
        assert len(quiet.networkDB.get_observations('gold', 'pub123')) == 1
        preds = quiet.networkDB.get_predictions('gold', 'pub123')
        assert len(preds) == 1 and preds[0]['published'] == 0
        assert _pub(quiet, 'gold_pred')['last_seq_num'] == 0
        assert quiet._networkUnsent == {}
        _nothing_left(quiet)

    def test_a_public_one_beside_it_still_publishes(self, quiet):
        _subscribe_and_predict(quiet, 'gold', privacy='private')
        _subscribe_and_predict(quiet, 'silver')
        asyncio.run(quiet._networkProcessObservation(
            make_observation('gold', 'pub123', '41.5')))
        asyncio.run(quiet._networkProcessObservation(
            make_observation('silver', 'pub123', '23.5', event_id='e2')))
        sent = [c.args[0].stream_name
                for c in quiet.relay.publish_observation.call_args_list]
        assert sent == ['silver_pred']
        assert quiet.networkDB.get_predictions('silver', 'pub123')[0]['published'] == 1

    def test_the_engine_keeps_its_prediction_and_does_not_publish_it(self, quiet):
        _subscribe_and_predict(quiet, privacy='private')
        asyncio.run(quiet._networkRunEngine('gold', 'pub123', DatastreamObservation(
            stream_name='gold', timestamp=int(time.time()), value='42', seq_num=1)))
        preds = quiet.networkDB.get_predictions('gold', 'pub123')
        assert len(preds) == 1 and preds[0]['published'] == 0
        _nothing_left(quiet)

    def test_it_is_not_asked_for_by_name_on_a_relay(self, harness):
        for name, privacy in (('gold', 'private'), ('bitcoin', 'public')):
            harness.networkDB.subscribe({
                'stream_name': name, 'nostr_pubkey': 'pub123',
                'privacy': privacy}, 'ws://relay-a')
        assert asyncio.run(harness._networkFollowed()) == [('pub123', 'bitcoin')]

    def test_unsubscribing_tells_no_relay(self, quiet):
        _subscribe_and_predict(quiet, privacy='private')
        quiet.networkDB.unsubscribe('gold', 'pub123')   # the route does this first
        asyncio.run(quiet._publishUnsubscribeNow('gold', 'pub123'))
        _nothing_left(quiet)

    def test_unsubscribing_from_a_public_one_still_tells_the_relays(self, quiet):
        _subscribe_and_predict(quiet)
        quiet.networkDB.unsubscribe('gold', 'pub123')
        asyncio.run(quiet._publishUnsubscribeNow('gold', 'pub123'))
        quiet.relay.unsubscribe_datastream.assert_called_once_with('gold', 'pub123')

    def test_another_providers_stream_of_the_name_is_not_held_back(self, quiet):
        _subscribe_and_predict(quiet, privacy='private')
        quiet.networkDB.subscribe({
            'stream_name': 'gold', 'nostr_pubkey': 'other'}, 'wss://r1')
        asyncio.run(quiet._publishUnsubscribeNow('gold', 'other'))
        quiet.relay.unsubscribe_datastream.assert_called_once_with('gold', 'other')


class TestPrivateOwnStream:

    def _publish(self, h, value='1.5', name='gold'):
        return asyncio.run(h._networkPublishObservation(name, value))

    def test_a_value_is_saved_and_predicted_and_sent_to_no_one(self, quiet):
        _own_and_predict(quiet)
        assert self._publish(quiet) == 0
        rows = quiet.networkDB.get_observations('gold', quiet.nostrPubkey)
        assert len(rows) == 1 and json.loads(rows[0]['value'])['value'] == '1.5'
        preds = quiet.networkDB.get_predictions('gold', quiet.nostrPubkey)
        assert len(preds) == 1 and preds[0]['published'] == 0
        assert _pub(quiet, 'gold')['last_seq_num'] == 1
        assert _pub(quiet, 'gold_pred')['last_seq_num'] == 0
        assert quiet._networkUnsent == {}
        _nothing_left(quiet)

    def test_each_value_is_a_new_one(self, quiet):
        _own_and_predict(quiet)
        self._publish(quiet, '1.5')
        self._publish(quiet, '1.6')
        assert len(quiet.networkDB.get_observations('gold', quiet.nostrPubkey)) == 2

    def test_a_buyer_is_never_delivered_to(self, quiet):
        """A private stream has no price (the route refuses one), but a row
        that did would still not reach the market."""
        _own_and_predict(quiet, price_per_obs=5)
        self._publish(quiet)
        quiet.market.deliver.assert_not_called()

    def test_a_public_one_beside_it_is_published_as_before(self, quiet):
        _own_and_predict(quiet)
        quiet.networkDB.add_publication('silver')
        assert self._publish(quiet, '2', 'silver') == 1
        assert _pub(quiet, 'silver')['last_seq_num'] == 1
        quiet.relay.publish_observation.assert_called_once()

    def test_a_data_source_fetch_keeps_it_and_counts_as_done(self, quiet):
        _own_and_predict(quiet)
        quiet.networkDB.add_data_source(
            stream_name='gold', url='https://api.example.com/p',
            cadence_seconds=60, parser_type='json_path', parser_config='price')
        src = quiet.networkDB.get_active_data_sources()[0]
        requests = mock.MagicMock()
        requests.get.return_value = TestFetchDataSources._mock_response('{"price": "99"}')
        with mock.patch.dict(sys.modules, {'requests': requests}):
            assert asyncio.run(quiet._networkFetchOneDataSource(src)) is True
        rows = quiet.networkDB.get_observations('gold', quiet.nostrPubkey)
        assert json.loads(rows[0]['value'])['value'] == '99'
        assert len(quiet.networkDB.get_predictions('gold', quiet.nostrPubkey)) == 1
        _nothing_left(quiet)

    def test_a_public_data_source_with_no_relay_is_still_not_done(self, harness):
        harness.networkDB.add_publication('gold', cadence_seconds=60)
        harness.networkDB.add_data_source(
            stream_name='gold', url='https://api.example.com/p',
            cadence_seconds=60, parser_type='json_path', parser_config='price')
        src = harness.networkDB.get_active_data_sources()[0]
        requests = mock.MagicMock()
        requests.get.return_value = TestFetchDataSources._mock_response('{"price": "99"}')
        with mock.patch.dict(sys.modules, {'requests': requests}):
            assert asyncio.run(harness._networkFetchOneDataSource(src)) is False

    def test_a_value_made_while_it_was_public_is_not_sent_again_after_it_flips(self, quiet):
        quiet.market = None
        quiet.networkDB.add_publication('gold')
        down = quiet._networkClients['wss://r1'] = _Publishes(takes=False)
        self._publish(quiet)
        assert list(quiet._networkUnsent) == ['gold']
        quiet.networkDB.add_publication('gold', privacy='private')
        down.takes = True
        down.sent.clear()
        asyncio.run(quiet._networkResendUnsent())
        assert down.sent == [] and quiet._networkUnsent == {}

    def test_a_public_value_is_still_sent_again(self, quiet):
        quiet.market = None
        quiet.networkDB.add_publication('gold')
        down = quiet._networkClients['wss://r1'] = _Publishes(takes=False)
        self._publish(quiet)
        down.takes = True
        asyncio.run(quiet._networkResendUnsent())
        assert down.sent == [1, 1] and quiet._networkUnsent == {}

    def test_sending_stops_by_name_whatever_asks(self, quiet):
        _own_and_predict(quiet)
        obs = DatastreamObservation(
            stream_name='gold', timestamp=1, value='1', seq_num=1)
        assert asyncio.run(quiet._networkSend(obs, make_metadata('gold'))) == 0
        quiet.networkDB.remove_publication('gold')     # a deleted one too
        assert asyncio.run(quiet._networkSend(obs, make_metadata('gold'))) == 0
        _nothing_left(quiet)

    def test_it_is_not_announced_and_has_no_listing(self, quiet):
        _own_and_predict(quiet)
        quiet.networkDB.add_publication('silver')
        asyncio.run(quiet._networkAnnouncePublications('wss://r1'))
        announced = [c.args[0].stream_name
                     for c in quiet.relay.announce_datastream.call_args_list]
        assert announced == ['silver']
        assert [c.args[0] for c in quiet.market.listing.call_args_list] == ['silver']

    def test_its_prediction_is_not_announced_either(self, quiet):
        _own_and_predict(quiet)
        asyncio.run(quiet._networkAnnouncePublications('wss://r1'))
        _nothing_left(quiet)


class TestPrivateTombstone:

    def _tombstone(self, h, name, **kw):
        client = mock.AsyncMock()
        h._networkConnect = mock.AsyncMock(return_value=client)
        h._networkDisconnect = mock.AsyncMock()
        h._neededRelays = lambda: set()
        h.server = mock.MagicMock()
        h.server.getRelays.return_value = []
        h.networkDB.upsert_relay('wss://relay1')
        asyncio.run(h._tombstoneNow(name, mock.MagicMock(), **kw))
        return h._networkConnect, client

    def test_a_public_stream_is_tombstoned_on_the_relays(self, harness):
        harness.networkDB.add_publication('gold')
        connect, client = self._tombstone(harness, 'gold')
        connect.assert_called_once()
        assert client.announce_datastream.call_args.kwargs == {'deleted': True}

    def test_a_private_one_connects_to_nothing(self, harness):
        harness.networkDB.add_publication('gold', privacy='private')
        connect, client = self._tombstone(harness, 'gold')
        connect.assert_not_called()
        assert client.method_calls == []

    def test_a_deleted_private_one_connects_to_nothing_either(self, harness):
        """The routes soft-delete the row before they tombstone."""
        harness.networkDB.add_publication('gold', privacy='private')
        harness.networkDB.remove_publication('gold')
        connect, client = self._tombstone(harness, 'gold')
        connect.assert_not_called()

    def test_the_flip_to_private_is_tombstoned_once_by_force(self, harness):
        harness.networkDB.add_publication('gold', privacy='private')
        connect, client = self._tombstone(harness, 'gold', force=True)
        connect.assert_called_once()
        assert client.announce_datastream.call_args.kwargs == {'deleted': True}

    def test_the_sync_call_hands_force_on(self, harness):
        import threading
        loop = asyncio.new_event_loop()
        thread = threading.Thread(target=loop.run_forever, daemon=True)
        thread.start()
        got, done = [], threading.Event()

        async def tombstone(stream_name, ConfigClass, force=False):
            got.append(force)
            done.set()
        harness._tombstoneNow = tombstone
        harness._networkSecretHex = 'aa' * 32
        harness._networkLoop = loop
        try:
            harness.tombstonePublicationSync('gold')
            assert done.wait(5)
            done.clear()
            harness.tombstonePublicationSync('gold', force=True)
            assert done.wait(5)
            assert got == [False, True]
        finally:
            loop.call_soon_threadsafe(loop.stop)
            thread.join(5)
            loop.close()


class TestPrivateBasePredict:
    """The daily on-chain direction of a satori-<chain>-<id> stream: a private
    stream's is not sent."""

    def _predict(self, h, monkeypatch, streams):
        """Run submitBasePredictions with the chain stubbed; returns the
        (game, direction, named) requests it submitted."""
        import re
        for stream_id, privacy in streams:
            name = f'satori-8453-{stream_id}'
            h.networkDB.subscribe({
                'stream_name': name, 'nostr_pubkey': 'bridge',
                **({'privacy': privacy} if privacy else {})}, 'wss://r1')
            h.networkDB.add_publication(
                name + '_pred', source_stream_name=name,
                source_provider_pubkey='bridge')
            h.networkDB.save_observation(
                name, 'bridge', DatastreamObservation(
                    stream_name=name, timestamp=int(time.time()),
                    value='10', seq_num=1).to_json(), 'e' + name, 1, int(time.time()))
            h.networkDB.save_prediction(name, 'bridge', value='11')
        submitted = []

        class Predictor:
            def __init__(self, **kw): pass
            def incoming_delegated_power(self, address): return 1
            def already_predicted(self, address): return False
            def game_for_stream(self, stream_id): return f'game{stream_id}'
            def is_named(self, stream_id): return False

        def parse(name):
            m = re.match(r'satori-(\d+)-(\d+)$', name or '')
            return (int(m.group(1)), int(m.group(2))) if m else None
        chain = types.ModuleType('satorineuron.base_predict')
        chain.BasePredictor = Predictor
        chain.parse_base_stream = parse
        chain.chain_direction = lambda *a, **k: 1
        chain.named_allowed = lambda *a: True
        chain.submit_batch = lambda predictor, key, requests, named: (
            submitted.extend(requests) or '0xtx')
        chain.evm_address_from_pubkey = lambda pubkey: '0x1'
        chain.no_power_reason = lambda *a: ''
        config = types.ModuleType('satorineuron.base_config')
        config.base_config = lambda: {
            'chainId': 8453, 'rpcUrl': 'r', 'engine': 'e', 'games': 'g',
            'rewards': 'w'}
        monkeypatch.setitem(sys.modules, 'satorineuron.base_predict', chain)
        monkeypatch.setitem(sys.modules, 'satorineuron.base_config', config)
        h._basePredictEnabled = lambda: True
        h.walletManager = types.SimpleNamespace(
            onchainAlias=types.SimpleNamespace(
                ethAddress='0x1', account=types.SimpleNamespace(
                    key=types.SimpleNamespace(to_0x_hex=lambda: '0xkey'))))
        h.submitBasePredictions()
        return submitted

    def test_a_private_streams_direction_is_not_sent(self, harness, monkeypatch):
        sent = self._predict(harness, monkeypatch, [(1, None), (2, 'private')])
        assert [game for game, _, _ in sent] == ['game1']

    def test_with_only_private_streams_nothing_is_submitted(self, harness, monkeypatch):
        assert self._predict(harness, monkeypatch, [(2, 'private')]) == []


class TestPrivateStreamAndCentral:
    """A private stream's model predicts for here: its sink is 'relay', and
    collectAndSubmitPredictions sends Central only the models whose sink is
    Central."""

    def test_its_prediction_is_never_queued_for_central(self, quiet):
        import threading
        from tests.test_relay_path import FakeStorage
        engine = types.SimpleNamespace(
            streamModels={}, storage=FakeStorage(),
            pause=lambda *a, **k: None, resume=lambda *a, **k: None)
        quiet.aiengine = engine
        quiet._engineLock = threading.RLock()
        quiet.ensureEngine = lambda: engine
        quiet._centralStreamUuids = {}
        quiet.walletManager = types.SimpleNamespace(wallet=None, alias=None)
        _own_and_predict(quiet)
        now = int(time.time())
        for seq in range(1, 9):     # the history the model starts from
            quiet.networkDB.save_observation(
                'gold', quiet.nostrPubkey, DatastreamObservation(
                    stream_name='gold', timestamp=now - 3600 * (9 - seq),
                    value=100.0 + seq, seq_num=seq).to_json(),
                None, seq, now - 3600 * (9 - seq))
        asyncio.run(quiet._networkPublishObservation('gold', '109.0'))
        assert len(engine.streamModels) == 1
        model = next(iter(engine.streamModels.values()))
        assert model.sink == 'relay'
        model._pending_prediction = {
            'stream_uuid': 'u', 'stream_name': 'gold', 'value': '110',
            't1_value': None, 'observed_at': '0', 'hash': 'h'}
        queued, flushed = [], []
        engine.queuePrediction = lambda **kw: queued.append(kw['stream_uuid'])
        engine.flushPredictionQueue = lambda: flushed.append(1)
        quiet.collectAndSubmitPredictions()
        assert queued == [] and flushed == []
        _nothing_left(quiet)


class _Slow:
    """A relay client that takes a moment to start and to stop."""

    made: list = []

    def __init__(self, config):
        self.url = config['relay_urls'][0]
        self.running = False
        _Slow.made.append(self)

    async def start(self):
        self.began = sum(not c.running for c in _Slow.made)
        await asyncio.sleep(0.05)
        self.running = True

    async def stop(self):
        await asyncio.sleep(0.02)
        self.running = False

    async def is_connected(self):
        return self.running

    async def set_followed_streams(self, followed):
        pass


class TestOneClientPerRelay:

    @pytest.fixture
    def relays(self, harness, monkeypatch):
        import satorilib.satori_nostr
        monkeypatch.setattr(satorilib.satori_nostr, 'SatoriNostr', _Slow)
        _Slow.made = []

        async def listen(relay_url):
            pass

        harness._networkSecretHex = 'b' * 64
        harness._direct = None
        harness._networkListen = listen
        harness._networkEnsureMarketListener = lambda relay_url: None
        harness._accessRequestListeners, harness._marketListeners = {}, {}
        return harness

    def test_two_connects_at_once_make_one_client(self, relays):
        async def run():
            return await asyncio.gather(
                relays._networkConnect('ws://r', dict),
                relays._networkConnect('ws://r', dict))
        first, second = asyncio.run(run())
        assert _Slow.made == [first]
        assert second is first and relays._networkClients == {'ws://r': first}

    def test_a_disconnect_waits_for_a_connect_under_way(self, relays):
        async def run():
            connect = asyncio.create_task(relays._networkConnect('ws://r', dict))
            await asyncio.sleep(0.01)
            await relays._networkDisconnect('ws://r')
            await connect
        asyncio.run(run())
        assert [c.running for c in _Slow.made] == [False]
        assert relays._networkClients == {}

    def test_two_disconnects_at_once_raise_nothing(self, relays):
        async def run():
            await relays._networkConnect('ws://r', dict)
            await asyncio.gather(relays._networkDisconnect('ws://r'),
                                 relays._networkDisconnect('ws://r'))
        asyncio.run(run())
        assert relays._networkClients == {}

    def test_two_threads_with_a_loop_each_do_not_wait_for_one_another(self, relays):
        """With no network loop each sync call runs a loop of its own, and a
        lock shared by two loops would hang one of them for good."""
        failed = []

        def call():
            async def both():
                await relays._networkConnect('ws://r', dict)
                await relays._networkDisconnect('ws://r')
            try:
                asyncio.run(asyncio.wait_for(both(), 5))
            except BaseException as e:
                failed.append(repr(e))

        threads = [threading.Thread(target=call, daemon=True) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(8)
        assert failed == [] and not any(t.is_alive() for t in threads)

        async def later():
            relays._networkRelayLock('ws://r')
        asyncio.run(later())
        assert len(relays._networkRelayLocks) == 1  # the closed loops' are gone

    def test_relays_still_connect_side_by_side(self, relays):
        async def run():
            await asyncio.gather(relays._networkConnect('ws://a', dict),
                                 relays._networkConnect('ws://b', dict))
        asyncio.run(run())
        # both had started before either was up
        assert [c.began for c in _Slow.made] == [1, 2]

    def test_a_relay_taken_while_it_is_let_go_is_announced_to_afresh(self, relays):
        announced = []

        async def announce(relay_url):
            announced.append(relay_url)

        relays._networkAnnouncePublications = announce

        async def run():
            await relays._networkConnect('ws://r', dict)
            leaving = asyncio.create_task(relays._networkDisconnect('ws://r'))
            await asyncio.sleep(0.01)
            answered = await relays._networkTake('ws://r', dict)
            await leaving
            return answered
        assert asyncio.run(run())
        assert announced == ['ws://r']
        assert relays._networkClients['ws://r'].running


class TestARelayBeingTaken:
    """A discovery that ends while the plan takes a relay leaves it alone."""

    @staticmethod
    def _discovery_ends_meanwhile(h, relay_url, while_taking):
        """A discovery of `relay_url` ends while `while_taking` is announced to."""
        announce = h._networkAnnouncePublications

        async def discovers(url):
            await announce(url)
            if url == while_taking:
                await h._networkDiscoverRelay(relay_url, None)

        h._networkAnnouncePublications = discovers

    @pytest.mark.parametrize('meanwhile', ['ws://relay-a', 'ws://relay-b'])
    def test_neither_it_nor_one_taken_before_it_is_disconnected(self, planned, meanwhile):
        # 'a' taken while 'a' is (the relay itself), and 'a' while 'b' is (one
        # taken before, not yet among the held)
        self._discovery_ends_meanwhile(planned, 'ws://relay-a', meanwhile)
        _refresh_and_hold(planned)
        assert planned.dropped == []
        assert planned._networkHeld == ['ws://relay-a', 'ws://relay-b']
        assert set(planned._networkClients) == set(planned._networkHeld)
        assert planned._networkTaking == set()

    def test_one_that_does_not_answer_is_let_go_as_before(self, planned):
        planned.unreachable = {'ws://relay-a'}
        _refresh_and_hold(planned)
        assert planned._networkHeld == ['ws://relay-b', 'ws://relay-c']
        assert planned._networkTaking == set()
        asyncio.run(planned._networkPrune())
        assert planned.dropped == ['ws://relay-a']

    def test_a_pass_that_fails_leaves_none_needed(self, planned):
        async def fails(url):
            if url == 'ws://relay-b':
                raise RuntimeError('boom')

        planned._networkAnnouncePublications = fails
        with pytest.raises(RuntimeError):
            _refresh_and_hold(planned)
        assert planned._networkTaking == set()


# ── A bought stream is a subscription ────────────────────────────────

class TestKeepSubscribed:
    """What the market asks for each open buy (_MarketRelays.keep_subscribed):
    a Buy whose receipt was lost saved no subscription of its own."""

    @pytest.fixture
    def relays(self, harness):
        harness.networkStreams = []
        harness.refreshed = 0

        async def refresh():
            harness.refreshed += 1

        harness._networkRefreshFollowed = refresh
        return harness

    def keep(self, h, price=1000, **bought):
        asyncio.run(start._MarketRelays(h).keep_subscribed('p' * 64, 'walk', {'name': 'Walk', **bought}, price))
        return h.networkDB.get_active()

    def test_it_is_saved_as_discovery_lists_it(self, relays):
        relays.networkStreams = [{
            'stream_name': 'walk', 'nostr_pubkey': 'p' * 64, 'name': 'A walk', 'description': 'steps',
            'cadence_seconds': 60, 'price_per_obs': 5, 'encrypted': True, 'tags': ['a', 'b'],
            'relay_url': 'ws://r', 'metadata': None}]
        [row] = self.keep(relays)
        assert (row['name'], row['cadence_seconds'], row['price_per_obs'], row['tags'], row['relay_url'],
                row['privacy']) == ('A walk', 60, 1000, 'a,b', 'ws://r', 'public')
        assert relays.networkDB.is_subscribed('walk', 'p' * 64) and relays.refreshed == 1

    def test_one_not_listed_is_saved_with_what_the_buy_knows(self, relays):
        [row] = self.keep(relays)
        assert (row['name'], row['price_per_obs']) == ('Walk', 1000)

    def test_before_any_discovery_it_is_saved_as_it_was_listed_when_bought(self, relays):
        """After a restart nothing is discovered yet. With no cadence a row is
        never seen as stale again once a value came, so nothing would look for
        the stream on another relay."""
        alias = '02' + 'a' * 64
        [row] = self.keep(relays, description='steps', cadence_seconds=60, encrypted=True, tags=['a', 'b'],
                          relay_url='ws://r', metadata={'alias_pubkey': alias})
        assert (row['name'], row['description'], row['cadence_seconds'], row['encrypted'], row['tags'],
                row['relay_url'], row['provider_alias_pubkey'], row['price_per_obs']) == (
                    'Walk', 'steps', 60, 1, 'a,b', 'ws://r', alias, 1000)
        db = relays.networkDB
        db.save_observation('walk', 'p' * 64, json.dumps({'value': '1'}), 'e1', seq_num=1)
        assert not db.is_locally_stale('walk', 'p' * 64, row['cadence_seconds'])
        later = time.time() + 3600
        with mock.patch('satorineuron.network_db.time.time', return_value=later):
            assert db.is_locally_stale('walk', 'p' * 64, row['cadence_seconds'])

    def test_what_is_listed_now_comes_before_what_was_listed_when_bought(self, relays):
        relays.networkStreams = [{'stream_name': 'walk', 'nostr_pubkey': 'p' * 64, 'cadence_seconds': 30,
                                  'relay_url': 'ws://new'}]
        [row] = self.keep(relays, cadence_seconds=60, relay_url='ws://r', description='steps')
        assert (row['cadence_seconds'], row['relay_url'], row['description']) == (30, 'ws://new', 'steps')

    def test_an_earlier_subscription_gives_what_neither_lists(self, relays):
        relays.networkDB.subscribe({'stream_name': 'walk', 'nostr_pubkey': 'p' * 64, 'name': 'Old',
                                    'cadence_seconds': 30, 'tags': ['x']}, 'ws://old')
        relays.networkDB.unsubscribe('walk', 'p' * 64)
        [row] = self.keep(relays)
        assert (row['name'], row['cadence_seconds'], row['tags'], row['relay_url']) == ('Walk', 30, 'x', 'ws://old')

    def test_one_already_subscribed_is_left_as_it_is(self, relays):
        relays.networkDB.subscribe({'stream_name': 'walk', 'nostr_pubkey': 'p' * 64, 'name': 'Mine'}, 'ws://r')
        before = relays.networkDB.get_active()
        assert self.keep(relays) == before and relays.refreshed == 0
