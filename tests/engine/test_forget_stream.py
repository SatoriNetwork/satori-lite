"""Engine.forget: one stream taken out whole, for a Wipe of the phone's location (satorineuron/places/holding.py):
its model, its files, its stored values and forecasts, and every other model's use of it."""
import os
import threading
from types import SimpleNamespace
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
                         'value': [1.0 + i for i in range(n)], 'id': [str(i) for i in range(n)]})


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


class Fits:
    """An adapter whose every fit gives a model that is kept: it does not check itself."""
    missRange = None
    saved = []

    def __init__(self, uid=None):
        pass

    @staticmethod
    def condition(**k):
        return 1

    @staticmethod
    def readiness():
        return True

    def load(self, path):
        return None

    def fit(self, **k):
        return SimpleNamespace(status=1)

    def compare(self, other):
        return True

    def save(self, path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        open(path, 'a').close()
        self.saved.append(path)
        return True


def trains(engine, name, monkeypatch):
    """A model whose next turn fits, saves, checks and fits the default model."""
    monkeypatch.setattr(Fits, 'saved', [])
    monkeypatch.setattr(engine_module, 'beatsLastValue', lambda *a: True)
    m = model(engine, name)
    m.data, m.cpu = frame(12), 4
    m.preferredAdapters = m.defaultAdapters = [Fits]
    m.adapter, m.pilot, m.stable, m.extra, m._turnDone = Fits, Fits(), Fits(), None, None
    return m


def test_a_wipe_between_a_turns_look_and_its_training_saves_no_model(engine, monkeypatch):
    other, km = trains(engine, 'other', monkeypatch), trains(engine, 'km', monkeypatch)
    other._single_training_iteration()
    assert Fits.saved == [other.modelPath()]                # a turn of this pilot saves
    train = km._train

    def wiped_first():
        engine.forget('km', 'km-pred')                      # after the turn's look, before training takes the lock
        return train()

    km._train = wiped_first
    km._single_training_iteration()
    assert Fits.saved == [other.modelPath()] and not os.path.exists(os.path.dirname(km.modelPath()))


@pytest.mark.parametrize('fails', [False, True])
def test_a_wipe_while_the_default_model_is_fitted_saves_nothing_after(engine, monkeypatch, fails):
    km = trains(engine, 'km', monkeypatch)

    def fit(self, **k):
        engine.forget('km', 'km-pred')
        if fails:
            raise MemoryError('no memory for the default model')
        self.model = 'a fitted model'

    monkeypatch.setattr(XgbAdapter, 'fit', fit)
    km._checkStable()
    assert not os.path.exists(os.path.dirname(km.modelPath()))     # neither the model nor the check's mark


def test_a_forgotten_model_takes_no_turn(engine, monkeypatch):
    km = trains(engine, 'km', monkeypatch)
    engine.forget('km', 'km-pred')
    worked = []
    monkeypatch.setattr(engine_module, 'beatsLastValue', lambda *a: worked.append('checked'))
    monkeypatch.setattr(XgbAdapter, 'fit', lambda *a, **k: worked.append('fitted the default model'))
    km._single_training_iteration()
    assert worked == []


# What Automatic asks first (AUTO_FIRST) keeps files of its own: a verdict with the inputs it took, and the record of
# its past forecasts, which are near the stream's own values.

class First(Fits):
    """Asked first, it fails its check and keeps a record."""
    keepsRecord, weightsId, model, checkError = True, 'w', 'loaded', None


def recorded(engine, name, monkeypatch):
    """A model on Automatic whose Chronos (a stand in) is judged by its record."""
    m = trains(engine, name, monkeypatch)
    m._records, m._searched, m.recordPass, m._recordHorizon = None, None, None, None
    monkeypatch.setattr(engine_module, 'AUTO_FIRST', [First])
    return m


def record_path(m):
    return os.path.join(os.path.dirname(m.modelPath()), 'First.record')


@pytest.mark.parametrize('passes', [True, False])
def test_a_wipe_while_the_record_is_asked_writes_no_record(engine, monkeypatch, passes):
    km, other = recorded(engine, 'km', monkeypatch), recorded(engine, 'other', monkeypatch)
    wiped = []

    def asked(model, data, horizon, record):
        record.forecasts[1] = ('mark', 12.3)                # a forecast of the stream, near what it held
        record.changed = True
        if wiped:
            engine.forget('km', 'km-pred')
        return passes

    monkeypatch.setattr(engine_module, 'recordBeatsLastValue', asked)
    other._byRecord(First(), frame(), 3600)
    assert os.path.isfile(record_path(other))               # a turn of this kind writes one
    wiped.append(True)
    assert km._byRecord(First(), frame(), 3600) is False
    assert not os.path.exists(os.path.dirname(km.modelPath())) and km.recordPass is None


def test_a_records_pass_dropped_after_a_wipe_writes_nothing(engine, monkeypatch):
    km = recorded(engine, 'km', monkeypatch)
    monkeypatch.setattr(engine_module, 'recordBeatsLastValue', lambda *a: True)
    assert km._byRecord(First(), frame(), 3600) is True
    engine.forget('km', 'km-pred')
    km._dropRecordPass()
    assert not os.path.exists(os.path.dirname(km.modelPath()))


def test_a_wipe_while_inputs_are_searched_writes_no_verdict(engine, monkeypatch):
    km = recorded(engine, 'km', monkeypatch)
    km.inputsFrom = 0

    class Search(NeighboursAdapter):
        condition = staticmethod(lambda *a, **k: 1)

        def fit(self, **k):
            engine.forget('km', 'km-pred')
            self.model = None

    monkeypatch.setattr(engine_module, 'NeighboursAdapter', Search)
    monkeypatch.setattr(First, 'others', staticmethod(lambda uuid: {'x': frame()}), raising=False)
    km._withInputs(First(), False, frame(), 3600, None)
    assert not os.path.exists(os.path.dirname(km.modelPath()))


def test_a_chronos_verdict_on_disk_that_took_it_is_deleted_too(engine):
    chronos = pytest.importorskip('satoriengine.veda.adapters.chronos.chronos_adapter').ChronosAdapter
    takes, not_it = model(engine, 'takes'), model(engine, 'not')
    for m, name in ((takes, 'km'), (not_it, 'x')):
        verdict = chronos(uid=m.streamUuid)
        verdict.neighbours, verdict.searched, verdict.horizon = [name], 1.0, 3600
        verdict.save(m._extraPath(chronos))
        open(m._passedPath(chronos), 'w').close()
    engine.streamModels.clear()
    engine.forget('km', 'km-pred')
    assert not os.path.exists(takes._extraPath(chronos)) and not os.path.exists(takes._passedPath(chronos))
    assert os.path.exists(not_it._extraPath(chronos)) and os.path.exists(not_it._passedPath(chronos))


def test_a_search_that_found_a_forgotten_stream_does_not_count(engine):
    takes = model(engine, 'takes')
    takes._searched = {3600: (1.0, ['km', 'x']), 7200: (1.0, ['x'])}
    engine.forget('km', 'km-pred')
    assert takes._searched == {7200: (1.0, ['x'])}
