"""What a model's inputs add (NeighboursAdapter.adds).

The inputs model is a ridge on the stream's own changes and on its inputs' changes, so on a stream whose own
past is predictable it beats the last value with any input beside it. What its inputs add is its check's error
against the better of the last value and the same ridge with no input, over the same periods. It is what a
neuron reports of an input in use, and it changes no forecast.
"""

import joblib
import numpy as np
import pandas as pd
import pytest

from satoriengine.veda.adapters.neighbours import NeighboursAdapter
from satoriengine.veda.adapters.neighbours import neighbours as module

DAY = 86400


def _frame(times, values):
    return pd.DataFrame({'date_time': times, 'value': values, 'id': [str(i) for i in range(len(values))]})


def _reverting(seed, n=900, keep=0.3, others=40, led=False):
    """A daily stream that comes back to its level (it keeps `keep` of its distance a day), among `others`
    random walks. `led`: most of each day's move repeats the move of the stream 'leader' 3 days before."""
    rng = np.random.default_rng(seed)
    moves, lead = rng.normal(0, 1, n), rng.normal(0, 1, n)
    if led:
        follows = np.roll(lead, 3)
        follows[:3] = 0
        moves = np.sqrt(0.2) * moves + np.sqrt(0.8) * follows
    x = np.zeros(n)
    for i in range(1, n):
        x[i] = keep * x[i - 1] + moves[i]
    times = pd.date_range('2024-06-01 00:00:01', periods=n, freq='D', tz='UTC')
    held = {'leader': _frame(times, 100 + np.cumsum(lead))}
    held.update({f'walk{k:02d}': _frame(times, 100 + np.cumsum(rng.normal(0, 1, n))) for k in range(others)})
    return _frame(times, 100 + x), held


def _fitted(monkeypatch, data, held):
    monkeypatch.setattr(NeighboursAdapter, 'others', staticmethod(lambda uid: held))
    model = NeighboursAdapter(uid='mine')
    model.fit(data=data, horizonSeconds=2 * DAY)
    return model


class TestWhatTheInputsAdd:

    def test_an_input_beside_a_predictable_stream_adds_nothing(self):
        """A model that beats the last value by 30% on a stream whose own past alone does the same: its inputs
        give nothing, though the engine's check against the last value passes."""
        model = NeighboursAdapter(uid='mine')
        model.model, model.neighbours, model.belowFloor = np.zeros(3), ['walk07'], False
        model.modelError, model.ownError = 0.70, 0.70
        assert model.adds() == pytest.approx(0.0)
        model.ownError = 0.704
        assert 0 < model.adds() < module._MIN_GAIN
        model.ownError = 0.60                           # the own past alone does better: the inputs cost
        assert model.adds() < 0

    def test_a_stream_that_leads_adds(self, monkeypatch):
        model = _fitted(monkeypatch, *_reverting(7, led=True))
        assert not model.belowFloor and 'leader' in model.neighbours
        assert model.adds() > 0.3
        assert model.adds() == pytest.approx(1 - model.modelError / min(1.0, model.ownError))

    def test_it_is_held_against_the_last_value_where_the_own_past_does_worse(self, monkeypatch):
        """A random walk's own past says nothing: what a leader adds is counted from the last value."""
        rng = np.random.default_rng(11)
        n = 900
        lead = rng.normal(0, 1, n)
        follows = np.roll(lead, 3)
        follows[:3] = 0
        times = pd.date_range('2024-06-01 00:00:01', periods=n, freq='D', tz='UTC')
        held = {'leader': _frame(times, 100 + np.cumsum(lead))}
        held.update({f'walk{k:02d}': _frame(times, 100 + np.cumsum(rng.normal(0, 1, n))) for k in range(10)})
        data = _frame(times, 100 + np.cumsum(np.sqrt(0.2) * rng.normal(0, 1, n) + np.sqrt(0.8) * follows))
        model = _fitted(monkeypatch, data, held)
        assert 'leader' in model.neighbours and model.ownError > 0.99
        assert model.adds() == pytest.approx(1 - model.modelError / min(1.0, model.ownError))

    def test_with_no_model_in_use_it_is_not_known(self, monkeypatch):
        rng = np.random.default_rng(3)
        n = 900
        times = pd.date_range('2024-06-01 00:00:01', periods=n, freq='D', tz='UTC')
        held = {f'walk{k:02d}': _frame(times, 100 + np.cumsum(rng.normal(0, 1, n))) for k in range(10)}
        model = _fitted(monkeypatch, _frame(times, 100 + np.cumsum(rng.normal(0, 1, n))), held)
        assert model.belowFloor and model.adds() is None

    def test_it_is_kept_with_the_model_and_a_file_from_before_still_loads(self, monkeypatch, tmp_path):
        model = _fitted(monkeypatch, *_reverting(7, led=True))
        path = str(tmp_path / 'NeighboursAdapter.joblib')
        assert model.save(path)
        again = NeighboursAdapter(uid='mine')
        assert again.load(path) is not None and again.ownError == model.ownError and again.adds() == model.adds()
        saved = joblib.load(path)
        del saved['ownError']                           # as a file saved before this was
        joblib.dump(saved, path)
        before = NeighboursAdapter(uid='mine')
        assert before.load(path) is not None and np.array_equal(before.model, model.model)
        assert before.ownError is None and before.adds() is None

