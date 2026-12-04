"""The relay path: _backfillRelayHistory (the JSON-envelope parsing),
_relayPredict (get-or-create + predict via the real StreamModel), the sink tag,
and the collectAndSubmitPredictions sink guard, by calling the real StartupDag
methods against a fake self (no full StartupDag construction).
"""

import types
import threading

import pandas as pd

from satorilib.satori_nostr.models import DatastreamObservation
from tests.neuron_start import start

StartupDag = start.StartupDag


class FakeStorage:
    def __init__(self):
        self.rows = {}  # uuid -> list[(epoch, value, id)]

    def getStreamRowCount(self, uuid):
        return len(self.rows.get(uuid, []))

    def storeStreamData(self, uuid, df, provider='central'):
        existing = self.rows.setdefault(uuid, [])
        before = len(existing)
        for _, r in df.iterrows():
            existing.append((float(r['epoch']), float(r['value']), str(r['id'])))
        return len(existing) - before

    def getStreamDataForEngine(self, uuid):
        rows = sorted(self.rows.get(uuid, []), key=lambda x: x[0])
        if not rows:
            return pd.DataFrame(columns=['date_time', 'value', 'id'])
        return pd.DataFrame({
            'date_time': pd.to_datetime([r[0] for r in rows], unit='s', utc=True),
            'value': [r[1] for r in rows],
            'id': [r[2] for r in rows],
        })

    def storePrediction(self, **kw):
        return True


class FakeNetworkDB:
    def __init__(self, rows):
        self._rows = rows  # newest-first list of dict rows

    def get_observations(self, stream_name, provider_pubkey, limit=50):
        return list(self._rows[:limit])


def envelope_row(seq, ts, val):
    obs = DatastreamObservation(
        stream_name='s', timestamp=ts, value=val, seq_num=seq)
    return {'value': obs.to_json(), 'observed_at': ts,
            'received_at': ts, 'seq_num': seq}


def make_fake(rows):
    engine = types.SimpleNamespace(
        streamModels={},
        storage=FakeStorage(),
        pause=lambda *a, **k: None,
        resume=lambda *a, **k: None)
    fake = types.SimpleNamespace()
    fake._engineLock = threading.RLock()
    fake.aiengine = engine
    fake.server = None
    fake.wallet = None
    fake.alias = None
    fake.networkDB = FakeNetworkDB(rows)
    fake.ensureEngine = lambda: engine
    # Bind the real (unbound) methods to the fake self.
    fake._safeEpoch = StartupDag._safeEpoch
    fake._numericObservationValue = StartupDag._numericObservationValue
    fake._backfillRelayHistory = lambda *a, **k: StartupDag._backfillRelayHistory(fake, *a, **k)
    fake._networkPlan = {'publisher': 'central-pub'}
    fake._networkIsCentrals = lambda p: StartupDag._networkIsCentrals(fake, p)
    fake._networkEveryValue = lambda: StartupDag._networkEveryValue(fake)
    fake._networkHorizon = lambda p: StartupDag._networkHorizon(fake, p)
    fake.BACKFILL_BELOW = StartupDag.BACKFILL_BELOW
    fake._centralStreamUuids = {}
    fake._backfillCentralHistory = lambda *a: StartupDag._backfillCentralHistory(fake, *a)
    fake._createRelayModel = lambda *a, **k: StartupDag._createRelayModel(fake, *a, **k)
    return fake, engine


# Base epoch ~ 2024-01-01
BASE = 1704067200


def test_backfill_parses_json_envelope_and_sorts():
    # networkDB returns newest-first; values are full observation JSON envelopes.
    rows = [envelope_row(seq=i, ts=BASE + i * 3600, val=10.0 + i)
            for i in range(6)][::-1]
    fake, engine = make_fake(rows)
    fake._backfillRelayHistory('btc', 'provider', 'uuid-1')
    stored = engine.storage.rows['uuid-1']
    # Parsed to numeric values, sorted ascending by epoch.
    assert [v for _, v, _ in stored] == [10.0, 11.0, 12.0, 13.0, 14.0, 15.0]
    assert [e for e, _, _ in stored] == sorted(e for e, _, _ in stored)


def test_backfill_skips_non_numeric_rows():
    rows = [
        envelope_row(0, BASE, 10.0),
        envelope_row(1, BASE + 3600, 'not-a-number'),
        envelope_row(2, BASE + 7200, 12.0),
    ][::-1]
    fake, engine = make_fake(rows)
    fake._backfillRelayHistory('btc', 'provider', 'uuid-2')
    stored = engine.storage.rows['uuid-2']
    assert [v for _, v, _ in stored] == [10.0, 12.0]


def test_relay_predict_creates_model_with_relay_sink_and_predicts():
    rows = [envelope_row(seq=i, ts=BASE + i * 3600, val=100.0 + i)
            for i in range(8)][::-1]
    fake, engine = make_fake(rows)
    obs = types.SimpleNamespace(timestamp=BASE + 8 * 3600, value=108.0, seq_num=8)

    out = StartupDag._relayPredict(fake, 'btc', 'provider', obs, 108.0)
    assert out is not None, "expected a forecast string"
    float(out)
    # Exactly one relay model created, tagged sink='relay'.
    assert len(engine.streamModels) == 1
    model = next(iter(engine.streamModels.values()))
    assert model.sink == 'relay'


def test_relay_predict_reuses_existing_model():
    rows = [envelope_row(seq=i, ts=BASE + i * 3600, val=100.0 + i)
            for i in range(8)][::-1]
    fake, engine = make_fake(rows)
    obs1 = types.SimpleNamespace(timestamp=BASE + 8 * 3600, value=108.0, seq_num=8)
    obs2 = types.SimpleNamespace(timestamp=BASE + 9 * 3600, value=109.0, seq_num=9)
    StartupDag._relayPredict(fake, 'btc', 'provider', obs1, 108.0)
    StartupDag._relayPredict(fake, 'btc', 'provider', obs2, 109.0)
    assert len(engine.streamModels) == 1  # reused, not recreated


def test_safe_epoch_bounds():
    assert StartupDag._safeEpoch(BASE) == float(BASE)
    assert StartupDag._safeEpoch(BASE * 1000) is None  # milliseconds -> rejected
    assert StartupDag._safeEpoch('not-a-time') is None
    assert StartupDag._safeEpoch(None) is None


def test_collect_skips_relay_models():
    # collectAndSubmitPredictions must NOT submit relay-sink predictions.
    queued = []
    central = types.SimpleNamespace(sink='central', _pending_prediction={
        'stream_uuid': 'c', 'stream_name': 'c', 'value': '1',
        't1_value': None, 'observed_at': '0', 'hash': 'h'})
    relay = types.SimpleNamespace(sink='relay', _pending_prediction={
        'stream_uuid': 'r', 'stream_name': 'r', 'value': '2',
        't1_value': None, 'observed_at': '0', 'hash': 'h'})
    engine = types.SimpleNamespace(
        streamModels={'c': central, 'r': relay},
        queuePrediction=lambda **kw: queued.append(kw['stream_uuid']),
        flushPredictionQueue=lambda: {'successful': 1, 'total_submitted': 1})
    fake = types.SimpleNamespace(aiengine=engine)
    StartupDag.collectAndSubmitPredictions(fake)
    assert queued == ['c'], f"only central should be queued, got {queued}"
    assert relay._pending_prediction is not None  # relay left untouched


def test_centrals_streams_aim_at_its_horizon_and_others_at_the_next_value():
    fake, engine = make_fake([])
    obs = types.SimpleNamespace(timestamp=BASE, value=1.0, seq_num=1)
    StartupDag._relayPredict(fake, 'btc', 'central-pub', obs, 1.0)
    StartupDag._relayPredict(fake, 'btc', 'provider', obs, 1.0)
    assert [m.horizonSeconds for m in engine.streamModels.values()] == [24 * 3600, None]
    # Central's key not known yet: no provider is central's.
    fake._networkPlan = {}
    assert fake._networkHorizon(None) is None
    # It came after the model was made.
    fake._networkPlan = {'publisher': 'provider'}
    StartupDag._relayPredict(fake, 'btc', 'provider', obs, 1.0)
    assert [m.horizonSeconds for m in engine.streamModels.values()] == [24 * 3600] * 2


def test_centrals_streams_aim_at_the_next_value_while_central_has_every_value_predicted():
    fake, engine = make_fake([])
    obs = types.SimpleNamespace(timestamp=BASE, value=1.0, seq_num=1)
    StartupDag._relayPredict(fake, 'btc', 'central-pub', obs, 1.0)
    assert [m.horizonSeconds for m in engine.streamModels.values()] == [24 * 3600]
    # Central turns it on: the same model, now for the next value.
    fake._networkPlan = {'publisher': 'central-pub', 'predict_every_value': True}
    StartupDag._relayPredict(fake, 'btc', 'central-pub', obs, 1.0)
    assert [m.horizonSeconds for m in engine.streamModels.values()] == [None]
    # And off again. Only True turns it on.
    for off in (False, None, 'true', 1):
        fake._networkPlan = {'publisher': 'central-pub', 'predict_every_value': off}
        StartupDag._relayPredict(fake, 'btc', 'central-pub', obs, 1.0)
        assert [m.horizonSeconds for m in engine.streamModels.values()] == [24 * 3600]


def test_a_relay_model_that_starts_with_history_is_trained(monkeypatch):
    queued = []
    monkeypatch.setattr(
        'satoriengine.veda.training.queue_manager.get_training_manager',
        lambda: types.SimpleNamespace(queue_training=queued.append))
    rows = [envelope_row(seq=i, ts=BASE + i * 3600, val=100.0 + i)
            for i in range(100)][::-1]
    fake, engine = make_fake(rows)
    obs = types.SimpleNamespace(timestamp=BASE + 100 * 3600, value=200.0, seq_num=100)
    StartupDag._relayPredict(fake, 'btc', 'central-pub', obs, 200.0)
    assert queued == list(engine.streamModels.values())


class FakeCentral:
    """Central's batch (every stream's latest value) and its history of one."""

    def __init__(self, hours, seconds=31.5):
        self.batches, self.asked = 0, []
        self.rows = [{'id': h, 'stream_uuid': 'central-btc', 'observed_at': str(BASE + h * 3600 + seconds),
                      'value': str(10.0 + h), 'ts': '2024-01-01T00:00:00'} for h in hours]

    def getObservationsBatch(self, storage=None, limit=100):
        self.batches += 1
        return [{'stream': {'name': 'btc', 'uuid': 'central-btc'}}, {'stream': None}]

    def getObservationsHistory(self, streamUuid, limit=1000):
        self.asked.append(streamUuid)
        return self.rows


def _values(engine):
    (uuid,) = engine.streamModels
    return [v for _, v, _ in sorted(engine.storage.rows[uuid])]


def test_one_of_centrals_streams_starts_with_centrals_history():
    fake, engine = make_fake([])
    fake.server = FakeCentral(range(100))
    obs = types.SimpleNamespace(timestamp=BASE + 100 * 3600 + 1, value=110.0, seq_num=1)
    assert StartupDag._relayPredict(fake, 'btc', 'central-pub', obs, 110.0) == '110.0'
    assert _values(engine) == [10.0 + h for h in range(101)]
    (model,) = engine.streamModels.values()
    assert list(model.data['value']) == _values(engine)
    StartupDag._relayPredict(fake, 'btc', 'central-pub', obs, 110.0)
    assert fake.server.asked == ['central-btc']         # once, as the model is made


def test_centrals_history_stops_where_the_neurons_own_values_begin():
    # Hours 90 to 99 came over the relays, stamped a second past the hour; central's
    # rows of them are stamped half a minute past it.
    rows = [envelope_row(seq=h, ts=BASE + h * 3600 + 1, val=500.0 + h) for h in range(90, 100)][::-1]
    fake, engine = make_fake(rows)
    fake.server = FakeCentral(range(100))
    obs = types.SimpleNamespace(timestamp=BASE + 100 * 3600 + 1, value=600.0, seq_num=100)
    StartupDag._relayPredict(fake, 'btc', 'central-pub', obs, 600.0)
    assert _values(engine) == [10.0 + h for h in range(90)] + [500.0 + h for h in range(90, 101)]


def test_only_centrals_streams_with_little_history_ask_central():
    obs = types.SimpleNamespace(timestamp=BASE + 300 * 3600, value=1.0, seq_num=300)
    fake, engine = make_fake([])
    fake.server = FakeCentral(range(5))
    StartupDag._relayPredict(fake, 'btc', 'provider', obs, 1.0)         # another provider's
    StartupDag._relayPredict(fake, 'unlisted', 'central-pub', obs, 1.0)  # central does not list it
    assert fake.server.asked == []
    rows = [envelope_row(seq=h, ts=BASE + h * 3600, val=1.0) for h in range(200)][::-1]
    fake, engine = make_fake(rows)
    fake.server = FakeCentral(range(5))
    StartupDag._relayPredict(fake, 'btc', 'central-pub', obs, 1.0)      # 200 of its own
    assert fake.server.batches == 0


def test_a_model_without_centrals_history_still_predicts():
    class Down:
        def getObservationsBatch(self, storage=None, limit=100):
            raise ConnectionError('central is down')

    class Empty(FakeCentral):
        def getObservationsHistory(self, streamUuid, limit=1000):
            return []

    for server in (Down(), Empty([])):
        fake, engine = make_fake([])
        fake.server = server
        obs = types.SimpleNamespace(timestamp=BASE, value=7.0, seq_num=1)
        assert StartupDag._relayPredict(fake, 'btc', 'central-pub', obs, 7.0) == '7.0'
        assert _values(engine) == [7.0]
