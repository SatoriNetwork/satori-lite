"""Tests for the StreamModel relay entry point (`predictForRelay`).

Builds a minimal StreamModel backed by a StarterAdapter and a fake storage, and
verifies the relay entry point plus that the central producePrediction path is
unchanged by the _ingestData/_runForecast extraction.
"""

import threading
import types

import pandas as pd

from satoriengine.veda.engine import StreamModel
from satoriengine.veda.adapters import StarterAdapter, XgbAdapter


class FakeStorage:
    def __init__(self):
        self.calls = []
        self.predictions = []

    def storeStreamData(self, uuid, df):
        self.calls.append((uuid, len(df)))
        return len(df)

    def storePrediction(self, predictionStreamUuid, timestamp, value, hash_val, provider='engine'):
        self.predictions.append((predictionStreamUuid, value, provider))
        return True


def make_model(data, stable=True):
    m = StreamModel.__new__(StreamModel)
    m._modelLock = threading.RLock()
    m.sink = 'relay'
    m.streamUuid = 'test-relay-uuid'
    m.predictionStreamUuid = 'test-relay-pred-uuid'
    m.storage = FakeStorage()
    m.cpu = 1
    m.preferredAdapters = [StarterAdapter]
    m.defaultAdapters = [StarterAdapter]
    m.failedAdapters = []
    m.data = data
    m.adapter = StarterAdapter
    m.pilot = StarterAdapter(uid=m.streamUuid)
    m.stable = StarterAdapter(uid=m.streamUuid) if stable else None
    return m


def _frame(start_val, n, start='2024-01-01'):
    return pd.DataFrame({
        'date_time': pd.date_range(start=start, periods=n, freq='h', tz='UTC'),
        'value': [float(start_val + i) for i in range(n)],
        'id': [str(start_val + i) for i in range(n)],
    })


def test_predict_for_relay_returns_numeric_string():
    m = make_model(_frame(10, 8))
    new = pd.DataFrame({
        'date_time': [pd.Timestamp('2024-01-01 08:00', tz='UTC')],
        'value': [18.0],
        'id': ['18'],
    })
    out = m.predictForRelay(new)
    assert out is not None
    float(out)  # must parse as a number
    assert m.storage.calls  # ingest wrote to storage


def test_predict_for_relay_predicts_even_with_no_new_rows():
    # An empty incoming frame stores nothing, but the relay must still emit a
    # prediction from existing history (predict-on-every-observation).
    m = make_model(_frame(10, 8))
    empty = pd.DataFrame(columns=['date_time', 'value', 'id'])
    out = m.predictForRelay(empty)
    assert out is not None
    float(out)


def test_a_relay_prediction_is_kept_where_local_predictions_reads_it():
    # The Local Predictions page reads the engine's prediction table of the
    # model's predictionStreamUuid (web/routes.py get_engine_streams), as the
    # central path keeps it (passPredictionData); a relay one was kept only in
    # network.db, so the page showed none.
    m = make_model(_frame(10, 8))
    out = m.predictForRelay(_row('2024-01-01 08:00', 18.0))
    assert m.storage.predictions == [('test-relay-pred-uuid', float(out), 'engine')]
    assert not hasattr(m, '_pending_prediction')    # never the central batch's


def test_predict_for_relay_returns_none_when_no_model():
    m = make_model(pd.DataFrame(columns=['date_time', 'value', 'id']), stable=False)
    out = m.predictForRelay(pd.DataFrame(columns=['date_time', 'value', 'id']))
    assert out is None


def test_central_producePrediction_still_routes_to_sink():
    # The refactor must keep the central path calling passPredictionData with the
    # autoregressed forecast. Capture the call instead of hitting a server.
    m = make_model(_frame(10, 8))
    captured = {}

    def fake_pass(df):
        captured['value'] = float(df['value'].iloc[0])

    m.passPredictionData = fake_pass
    m.producePrediction()  # updatedModel=None -> central live path
    assert 'value' in captured


def test_a_forecast_is_one_prediction_at_the_models_horizon():
    calls = []

    class Model:
        checksItself = True

        def predict(self, data, horizonSeconds=None):
            calls.append((len(data), horizonSeconds))
            return pd.DataFrame({'pred': [42.0]})

    m = make_model(_frame(10, 8))
    m.stable = Model()
    m.horizonSeconds = 24 * 3600
    assert m.predictForRelay(_frame(18, 1, start='2024-01-01 08:00')) == '42.0'
    assert calls == [(9, 24 * 3600)]    # once, on the values observed alone


def test_a_model_with_a_horizon_trains_once_its_history_spans_three():
    m = make_model(_frame(10, 72))      # 71 hours
    m.preferredAdapters = [XgbAdapter]
    assert m.chooseAdapter() is XgbAdapter          # the next value: ten are enough
    m.horizonSeconds = 24 * 3600
    assert m.chooseAdapter() is StarterAdapter
    m.data = _frame(10, 73)
    assert m.chooseAdapter() is XgbAdapter


def test_a_model_joins_the_training_queue_once(monkeypatch):
    queued = []
    monkeypatch.setattr(
        'satoriengine.veda.training.queue_manager.get_training_manager',
        lambda: types.SimpleNamespace(queue_training=queued.append))
    m = make_model(_frame(10, 8))
    m.run_forever()
    assert queued == []                 # the starter does not train
    m.adapter = XgbAdapter
    m.run_forever()
    m.run_forever()
    assert queued == [m]


def test_timesfm_joins_the_training_queue_for_its_check(monkeypatch):
    queued = []
    monkeypatch.setattr(
        'satoriengine.veda.training.queue_manager.get_training_manager',
        lambda: types.SimpleNamespace(queue_training=queued.append))
    m = make_model(_frame(10, 8))
    m.adapter = type('TimesFmAdapter', (), {})
    m.run_forever()
    assert queued == [m]


def _row(when, value):
    return pd.DataFrame({'date_time': [pd.Timestamp(when, tz='UTC')], 'value': [value], 'id': [when]})


def test_a_value_that_is_not_finite_never_enters_the_history():
    m = make_model(_frame(10, 8))
    for value in (float('nan'), float('inf'), float('-inf')):
        assert m.predictForRelay(_row('2024-01-01 08:00', value)) == '17.0'    # the last value still
    assert len(m.data) == 8 and m.storage.calls == []
    assert m.predictForRelay(_row('2024-01-01 08:00', 18.0)) == '18.0'


def test_a_value_that_arrives_late_is_not_the_newest():
    m = make_model(_frame(10, 8))                   # hourly to 07:00, the last value 17
    assert m.predictForRelay(_row('2024-01-01 09:00', 19.0)) == '19.0'
    assert m.predictForRelay(_row('2024-01-01 08:00', 18.0)) == '19.0'     # 09:00 is still the newest
    assert list(m.data['value'].tail(3)) == [17.0, 18.0, 19.0]


def test_history_from_the_store_drops_what_is_not_finite():
    m = make_model(_frame(10, 3))
    stored = _frame(10, 4)
    stored.loc[1, 'value'] = float('inf')
    m.storage = types.SimpleNamespace(getStreamDataForEngine=lambda uuid: stored)
    assert list(m.loadDataFromServer()['value']) == [10.0, 12.0, 13.0]
