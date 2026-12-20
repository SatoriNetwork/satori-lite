"""Prediction first: a new value is predicted with the model there is, and a search for a better one steps aside.

A search (the inputs search of NeighboursAdapter) runs outside every model's lock, so it never holds a prediction
up by a lock. It can still hold the processor. So the engine says when a prediction is being made
(priority.predicting), and a search asks between its candidates whether to wait (priority.stepAside).
"""

from types import SimpleNamespace
import threading
import time
import pytest
import numpy as np
import pandas as pd

from satoriengine.veda import priority
from satoriengine.veda.engine import StreamModel
from satoriengine.veda.adapters.neighbours import NeighboursAdapter
from satoriengine.veda.adapters.neighbours import neighbours as module

DAY = 86400


def _aside(limit=5.0):
    """A search's thread that steps aside: (the thread, a list that gets how long it waited)."""
    waited = []

    def search():
        start = time.perf_counter()
        priority.stepAside(limit)
        waited.append(time.perf_counter() - start)
    thread = threading.Thread(target=search)
    thread.start()
    return thread, waited


class TestASearchStepsAside:

    def test_with_no_prediction_it_goes_on_at_once(self):
        assert not priority.waiting()
        thread, waited = _aside()
        thread.join(1)
        assert waited and waited[0] < 0.05

    def test_it_waits_while_a_prediction_is_being_made(self):
        with priority.predicting():
            assert priority.waiting()
            thread, waited = _aside()
            thread.join(0.2)
            assert thread.is_alive() and not waited          # still waiting
        thread.join(1)
        assert waited and not priority.waiting()

    def test_it_waits_for_the_last_of_two_predictions(self):
        first, second = priority.predicting(), priority.predicting()
        first.__enter__(), second.__enter__()
        thread, waited = _aside()
        first.__exit__(None, None, None)
        thread.join(0.2)
        assert thread.is_alive()                              # one prediction is still being made
        second.__exit__(None, None, None)
        thread.join(1)
        assert waited and not priority.waiting()

    def test_a_prediction_that_never_ends_holds_a_search_only_so_long(self):
        with priority.predicting():
            thread, waited = _aside(limit=0.1)
            thread.join(1)
            assert waited and 0.1 <= waited[0] < 0.5

    def test_a_prediction_that_raises_is_no_longer_waited_for(self):
        with pytest.raises(RuntimeError):
            with priority.predicting():
                raise RuntimeError('the forecast failed')
        assert not priority.waiting()


class TestTheEngineSaysWhenItPredicts:

    def _model(self):
        m = StreamModel.__new__(StreamModel)
        m._modelLock = threading.RLock()
        m.streamUuid = 'first-uuid'
        m.stable, m.relayRange = object(), None
        m._ingestData = lambda data: 1
        return m

    def test_a_relay_prediction_is_being_made_from_its_first_step_to_its_last(self):
        m, seen = self._model(), []
        m._ingestData = lambda data: seen.append(priority.waiting())
        m._runForecast = lambda model: seen.append(priority.waiting())
        assert m.predictForRelay(pd.DataFrame()) is None
        assert seen == [True, True] and not priority.waiting()

    def test_a_relay_prediction_that_fails_is_no_longer_waited_for(self):
        m = self._model()

        def fails(model):
            raise RuntimeError('no forecast')
        m._runForecast = fails
        assert m.predictForRelay(pd.DataFrame()) is None
        assert not priority.waiting()

    def test_a_prediction_from_centrals_values_is_being_made_too(self):
        m, seen = self._model(), []
        m.producePrediction = lambda: seen.append(priority.waiting())
        m.onDataReceived(pd.DataFrame())
        assert seen == [True] and not priority.waiting()


class TestTheInputsSearchAsks:

    def test_it_asks_before_every_candidate_it_tries(self, monkeypatch):
        """81 other streams, three of them leading: each round tries every stream not yet taken."""
        rng = lambda *more: np.random.default_rng([48000, *more])
        n, m = 2501, 81
        change = np.sqrt(0.4) * rng().normal(0, 1, n)
        peers = [100 + np.cumsum(rng(k).normal(0, 1, n)) for k in range(1, m + 1)]
        for index, share in {2: 0.3, 7: 0.2, 20: 0.1}.items():
            led = rng(1000 + index).normal(0, 1, n)
            change[24:] += np.sqrt(share) * led[:-24]
            peers[index] = 100 + np.cumsum(led)
        times = pd.date_range('2026-01-01 00:00:07', periods=n, freq='h', tz='UTC')
        frame = lambda values: pd.DataFrame({'date_time': times, 'value': values, 'id': [str(i) for i in range(n)]})
        held = {f'n{k:03d}': frame(p) for k, p in enumerate(peers)}
        monkeypatch.setattr(NeighboursAdapter, 'others', staticmethod(lambda uid: held))
        monkeypatch.setattr(module, 'info', lambda *a, **k: None)
        asked = []
        monkeypatch.setattr(module, 'stepAside', lambda *a, **k: asked.append(1))
        adapter = NeighboursAdapter(uid='mine')
        adapter.fit(data=frame(100 + np.cumsum(change)), horizonSeconds=DAY)
        assert sorted(adapter.neighbours) == ['n002', 'n007', 'n020']
        # The last search alone, on all the values: 81 + 80 + 79 candidates over its three rounds.
        assert len(asked) >= 81 + 80 + 79

    def test_a_search_gives_the_same_model_whether_or_not_it_waited(self, monkeypatch):
        rng = np.random.default_rng(7)
        n = 1500
        times = pd.date_range('2026-01-01 00:00:07', periods=n, freq='h', tz='UTC')
        frame = lambda values: pd.DataFrame({'date_time': times, 'value': values, 'id': [str(i) for i in range(n)]})
        led = rng.normal(0, 1, n)
        change = 0.6 * rng.normal(0, 1, n)
        change[24:] += 0.8 * led[:-24]
        held = {'n000': frame(100 + np.cumsum(led)), 'n001': frame(100 + np.cumsum(rng.normal(0, 1, n)))}
        monkeypatch.setattr(NeighboursAdapter, 'others', staticmethod(lambda uid: held))
        monkeypatch.setattr(module, 'info', lambda *a, **k: None)
        data = frame(100 + np.cumsum(change))
        plain = NeighboursAdapter(uid='mine')
        plain.fit(data=data, horizonSeconds=DAY)
        monkeypatch.setattr(module, 'stepAside', lambda *a, **k: time.sleep(0.0005))
        waited = NeighboursAdapter(uid='mine')
        waited.fit(data=data, horizonSeconds=DAY)
        assert plain.neighbours == waited.neighbours == ['n000']
        assert np.array_equal(plain.model, waited.model)
