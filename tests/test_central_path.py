"""The central path through the engine, on real SQLite: the neuron's Engine
from its server, with no stream till one's values come, a StreamModel that
starts from the history stored, each observation stored once, and a new
observation leaving a prediction both in local storage and in
_pending_prediction, which the neuron's collectAndSubmitPredictions batches to
Central. Frames are what start.py passes the engine: date_time (datetime64 UTC),
value, id. Few rows, so the starter adapter predicts and no training thread
starts.
"""

import threading
import types

import pandas as pd
import pytest

from satorilib.concepts.structs import Stream, StreamId
from satoriengine.veda.engine import Engine, StreamModel
from satoriengine.veda.storage import EngineStorageManager
from tests.neuron_start import start

BASE = 1704067200  # 2024-01-01 UTC
HOUR = 3600


def frame(epochs, values):
    return pd.DataFrame({
        'date_time': pd.to_datetime(epochs, unit='s', utc=True),
        'value': values,
        'id': [f'h{e}' for e in epochs],
    })


@pytest.fixture
def streams():
    sub = StreamId(source='central-lite', author='satori', stream='btc', target='')
    pub = StreamId(source='central-lite', author='satori', stream='btc_pred', target='')
    return Stream(streamId=sub), Stream(streamId=pub, predicting=sub)


@pytest.fixture
def storage(tmp_path, monkeypatch):
    s = EngineStorageManager(data_dir=str(tmp_path), dbname='engine.db')
    monkeypatch.setattr(EngineStorageManager, '_instance', s)  # what Engine() takes
    yield s
    s.close()
    s.stream_store.close()


def model(streams, storage):
    sub, pub = streams
    return StreamModel.createFromServer(
        streamUuid=sub.streamId.uuid,
        predictionStreamUuid=pub.streamId.uuid,
        server=object(),
        subscriptionStream=sub,
        storage=storage)


def test_engine_from_neuron_holds_its_server(storage):
    server = object()
    engine = Engine.createFromNeuron(server=server)
    assert engine.server is server and engine.storage is storage


def test_a_neuron_starts_with_no_stream_of_its_own(storage, monkeypatch):
    """Local Predictions lists the engine's models (web/routes.py get_engine_streams),
    and a stream gets its model as its values come, central's (pollObservationsForever)
    or a relay's. A neuron just started holds none: 'observations', a placeholder
    nothing fed, was listed first, with no values. Central is polled all the same."""
    polls = []
    neuron = start.StartupDag.__new__(start.StartupDag)
    neuron.ranOnce, neuron.env, neuron.runMode = False, 'dev', start.RunMode.normal
    neuron.aiengine, neuron._engineLock, neuron.server, neuron.uiPort = None, threading.RLock(), object(), 0
    for outside in ('recordServerConnection', 'createServerConn', 'authWithCentral',
                    'setRewardAddress', 'startNetworkClient'):
        setattr(neuron, outside, lambda *a, **k: None)
    neuron.localRelay = types.SimpleNamespace(ensure_state_async=lambda: None)
    neuron.pollObservationsForever = lambda: polls.append(1)
    monkeypatch.setattr(start, 'Engine', Engine)
    monkeypatch.setattr(start, 'startWebUI', lambda *a, **k: None)
    before = set(threading.enumerate())
    neuron.start()
    for thread in set(threading.enumerate()) - before:
        thread.join(2)  # what start set going, given its time
    assert neuron.aiengine.streamModels == {}
    assert polls == [1]


def test_model_starts_from_the_stored_history(streams, storage):
    storage.storeStreamData(streams[0].streamId.uuid, pd.DataFrame(
        {'epoch': [BASE, BASE + HOUR], 'value': [1.0, 2.0], 'id': ['a', 'b']}))
    m = model(streams, storage)
    assert m.sink == 'central' and m.storage is storage
    assert list(m.data['value']) == [1.0, 2.0]


def test_each_observation_is_stored_once(streams, storage):
    m = model(streams, storage)
    first = frame([BASE, BASE + HOUR, BASE + 2 * HOUR], [100.0, 101.5, 102.3])
    m.onDataReceived(first)
    m.onDataReceived(first)
    m.onDataReceived(frame([BASE + 3 * HOUR], [103.0]))
    stored = storage.getStreamDataForEngine(streams[0].streamId.uuid)
    assert list(stored.columns) == ['date_time', 'value', 'id']
    assert list(stored['date_time']) == list(
        pd.to_datetime([BASE + i * HOUR for i in range(4)], unit='s', utc=True))
    assert list(stored['value']) == [100.0, 101.5, 102.3, 103.0]
    assert list(stored['id']) == [f'h{BASE + i * HOUR}' for i in range(4)]
    assert list(m.data['value']) == [100.0, 101.5, 102.3, 103.0]


def test_a_new_observation_leaves_a_prediction_for_the_batch(streams, storage):
    sub, pub = streams
    m = model(streams, storage)
    observed = frame([BASE, BASE + HOUR, BASE + 2 * HOUR], [100.0, 101.0, 102.0])
    m.onDataReceived(observed)
    pending = m._pending_prediction
    assert pending['stream_uuid'] == sub.streamId.uuid
    assert pending['stream_name'] == 'btc'
    assert pending['t1_value'] is None  # one forecast, at central's horizon
    value = float(pending['value'])
    assert 100.0 <= value <= 102.0  # the starter predicts from the stream's values
    assert list(storage.getPredictions(pub.streamId.uuid)['value']) == [value]

    del m._pending_prediction  # collected, as collectAndSubmitPredictions does
    m.onDataReceived(observed)  # nothing new: no prediction
    assert not hasattr(m, '_pending_prediction')
    assert len(storage.getPredictions(pub.streamId.uuid)) == 1
