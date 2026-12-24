"""Engine.forget: one stream taken out whole, for a Wipe of the phone's location (satorineuron/places/holding.py):
its model, its files, its stored values and forecasts, and every other model's use of it."""
import os
import threading
from unittest import mock

import joblib
import pandas as pd
import pytest

from satoriengine.veda import engine as engine_module
from satoriengine.veda.engine import Engine, StreamModel
from satoriengine.veda.adapters.neighbours import NeighboursAdapter
from satoriengine.veda.adapters.starter.starter_model import StarterAdapter
from satoriengine.veda.adapters.xgboost.xgb import XgbAdapter
from satoriengine.veda.storage import EngineStorageManager
from satoriengine.veda.training.queue_manager import TrainingQueueManager


def frame(n=3):
    return pd.DataFrame({'date_time': pd.date_range('2026-01-01', periods=n, freq='h', tz='UTC'),
                         'value': [1.0, 2.0, 3.0][:n], 'id': ['a', 'b', 'c'][:n]})


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_module, 'MODELS', str(tmp_path / 'veda'))
    monkeypatch.setattr(NeighboursAdapter, 'others', None)
    storage = EngineStorageManager(str(tmp_path / 'db'))
    with mock.patch.object(engine_module.EngineStorageManager, 'getInstance', return_value=storage):
        yield Engine()


def model(engine, name, takes=()):
    m = StreamModel.__new__(StreamModel)
    m._modelLock = threading.RLock()
    m.streamUuid, m.predictionStreamUuid = name, name + '-pred'
    m.storage, m.data, m.horizonSeconds, m.failedAdapters = engine.storage, frame(), 3600, []
    m.preferredAdapters = m.defaultAdapters = [XgbAdapter, StarterAdapter]
    m.adapter, m.pilot, m.stable = XgbAdapter, XgbAdapter(uid=name), XgbAdapter(uid=name)
    m.extra = NeighboursAdapter(uid=name)
    m.extra.neighbours, m.extra.horizonSeconds = list(takes), 3600
    m.inputsProfile = tuple({'uuid': u} for u in takes)
    m._turnDone = ('done',)
    engine.streamModels[name] = m
    engine.storage.storeStreamData(name, pd.DataFrame({'epoch': [1e9, 2e9], 'value': [4.5, 5.0], 'id': ['a', 'b']}))
    engine.storage.storePrediction(name + '-pred', 1e9, 4.0, 'h')
    m.extra.save(m._extraPath(NeighboursAdapter))
    for path in (m.modelPath(), m._passedPath(NeighboursAdapter)):
        open(path, 'a').close()
    return m


def test_the_stream_is_gone_from_memory_disk_and_store(engine):
    km = model(engine, 'km')
    engine.inputs['km'] = frame()
    model(engine, 'other')
    folder = os.path.dirname(km.modelPath())
    engine.forget('km', 'km-pred')
    assert 'km' not in engine.streamModels and 'km' not in engine.inputs and not os.path.exists(folder)
    assert engine.storage.getStreamRowCount('km') == 0 and engine.storage.getStreamRowCount('other') == 2
    assert 'km-pred' not in engine.storage.listAllStreams() and 'other-pred' in engine.storage.listAllStreams()
    assert list(engine.otherStreams('other')) == []
    engine.forget('km', 'km-pred')                          # again, and one that never was
    engine.forget('never', 'never-pred')


def test_a_model_that_took_it_as_input_loses_that_model_and_trains_again(engine):
    model(engine, 'km')
    takes, not_it = model(engine, 'takes', ['km', 'x']), model(engine, 'not', ['x'])
    in_use = takes.extra
    takes.stable = takes.pilot = in_use                     # chosen in Settings: the stream's own adapter
    engine.forget('km', 'km-pred')
    assert takes.extra is None and takes.stable.neighbours == [] and takes.pilot.neighbours == []
    assert takes._turnDone is None and takes.inputsProfile == ({'uuid': 'x'},)
    assert not os.path.exists(takes._extraPath(NeighboursAdapter))
    assert not os.path.exists(takes._passedPath(NeighboursAdapter))
    assert not_it.extra is not None and not_it._turnDone == ('done',)
    assert joblib.load(not_it._extraPath(NeighboursAdapter))['neighbours'] == ['x']


def test_a_model_only_on_disk_that_took_it_is_deleted_too(engine):
    takes = model(engine, 'takes', ['km'])
    path = takes._extraPath(NeighboursAdapter)
    engine.streamModels.clear()                             # after a restart, its stream not heard from yet
    engine.forget('km', 'km-pred')
    assert not os.path.exists(path)


def test_work_under_way_on_a_forgotten_stream_writes_nothing(engine):
    km = model(engine, 'km')
    engine.forget('km', 'km-pred')
    assert km.predictForRelay(frame()) is None
    km.ingestForRelay(frame())
    km._keepExtra(km.extra, 3600)
    km._single_training_iteration()
    assert engine.storage.getStreamRowCount('km') == 0 and 'km-pred' not in engine.storage.listAllStreams()
    assert not os.path.exists(os.path.dirname(km.modelPath()))
    queue = TrainingQueueManager()
    with mock.patch('time.sleep'):
        queue._train_stream(mock.Mock(streamUuid='km', trainingDelay=0, retired=True))
    assert queue.queue.qsize() == 0


def test_a_search_under_way_while_a_stream_is_forgotten_keeps_nothing(engine, monkeypatch):
    takes = model(engine, 'takes')
    takes.extra, takes.cpu = None, 4

    class Found(NeighboursAdapter):
        @staticmethod
        def condition(*a, **k):
            return 1

        @staticmethod
        def readiness():
            return True

        def fit(self, **k):
            engine.forget('km', 'km-pred')                  # the Wipe, while the search reads it
            self.model, self.belowFloor, self.neighbours = [1.0], False, ['km']

    monkeypatch.setattr(engine_module, 'AUTO_EXTRAS', [Found])
    assert takes._tryExtras(frame(), 3600) is False and takes.extra is None
