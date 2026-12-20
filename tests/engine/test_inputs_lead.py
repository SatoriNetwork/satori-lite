"""A lead: one more reading of another stream, measured before it was written here (forecast-data/results/
rank-istreams/wider, 2026-12-20: `lead1` passed every limit fixed before the run).

Beside a stream's newest changes, its change over one span (the horizon, or the forecast stream's step where
that is longer) at the one lead, 1 to 7 spans back, that goes most with what the stream's own past leaves. The
newest changes alone do not find a move that is repeated a week later.
"""

import joblib
import numpy as np
import pandas as pd
import pytest

from satoriengine.veda.adapters.neighbours import NeighboursAdapter
from satoriengine.veda.adapters.neighbours import neighbours as module

DAY = 86400
HOUR_NS = 3600 * 10 ** 9


def _frame(times, values):
    return pd.DataFrame({'date_time': times, 'value': values, 'id': [str(i) for i in range(len(values))]})


def _led(seed, back=7, n=1000, others=12):
    """A daily stream, most of whose move repeats the move of 'leader' `back` days before, among random walks."""
    rng = np.random.default_rng(seed)
    lead = rng.normal(0, 1, n)
    plant = np.zeros(n)
    plant[back:] = np.sqrt(0.8) * lead[:-back]
    times = pd.date_range('2024-03-01 00:00:01', periods=n, freq='D', tz='UTC')
    held = {'leader': _frame(times, 100 + np.cumsum(lead))}
    held.update({f'walk{k:02d}': _frame(times, 100 + np.cumsum(rng.normal(0, 1, n))) for k in range(others)})
    return _frame(times, 100 + np.cumsum(np.sqrt(0.2) * rng.normal(0, 1, n) + plant)), held


def _fitted(monkeypatch, data, held, horizon=2 * DAY):
    monkeypatch.setattr(NeighboursAdapter, 'others', staticmethod(lambda uid: held))
    monkeypatch.setattr(module, 'info', lambda *a, **k: None)
    model = NeighboursAdapter(uid='mine')
    model.fit(data=data, horizonSeconds=horizon)
    return model


def _forecast(model, data, horizon=2 * DAY):
    return float(model.predict(data=data, horizonSeconds=horizon)['pred'].iloc[0])


class TestALead:

    def test_a_move_repeated_a_week_later_is_found(self, monkeypatch):
        data, held = _led(5)
        model = _fitted(monkeypatch, data, held)
        assert not model.belowFloor and model.neighbours[0] == 'leader'
        assert model.modelError < 0.75 and model.adds() > 0.25
        # Two days ahead from day t, the moves of t+1 and t+2 repeat the leader's of t-6 and t-5: its change over
        # the two days that end 2 spans (4 days) back of the newest value that can be read (the day before's).
        assert model.leads[0] == 2
        assert len(model.model) == len(module._OWN) + len(model.neighbours) * (len(module._LAGS) + 1)

    def test_it_is_that_lead_that_finds_it(self, monkeypatch):
        data, held = _led(5)
        monkeypatch.setattr(module, 'LEAD_SPANS', (1,))        # one span back alone: the days before the move
        model = _fitted(monkeypatch, data, held)
        assert model.belowFloor

    def test_what_the_other_stream_does_later_changes_nothing(self, monkeypatch):
        data, held = _led(5)
        model = _fitted(monkeypatch, data.iloc[:900], {u: f.iloc[:900] for u, f in held.items()})
        said = _forecast(model, data.iloc[:900])
        later = {u: f.assign(value=np.where(np.arange(len(f)) >= 900, 3 * f['value'] + 50, f['value'])) for u, f in held.items()}
        again = _fitted(monkeypatch, data.iloc[:900], later)
        assert again.neighbours == model.neighbours and again.leads == model.leads
        assert _forecast(again, data.iloc[:900]) == said

    def test_a_forecast_reads_the_lead_it_was_fitted_with(self, monkeypatch):
        data, held = _led(5)
        model = _fitted(monkeypatch, data, held)
        said = _forecast(model, data)
        # The leader's value 5 days before the newest row is an end of the lead's two days, and no part of its
        # newest changes (the 3 days before the newest row).
        moved = dict(held, leader=held['leader'].assign(
            value=np.where(np.arange(len(data)) == len(data) - 6, held['leader']['value'] + 5.0, held['leader']['value'])))
        monkeypatch.setattr(NeighboursAdapter, 'others', staticmethod(lambda uid: moved))
        assert _forecast(model, data) != said

    def test_the_search_steps_aside_for_predictions_at_each_stream(self, monkeypatch):
        data, held = _led(5)
        stepped = []
        monkeypatch.setattr(module, 'stepAside', lambda: stepped.append(1))
        _fitted(monkeypatch, data, held)
        assert len(stepped) >= 6 * len(held)            # the check's five searches and the one on all of it


class TestAModelSavedBefore:

    def test_one_with_a_lead_is_saved_and_loaded(self, monkeypatch, tmp_path):
        data, held = _led(5)
        model = _fitted(monkeypatch, data, held)
        path = str(tmp_path / 'NeighboursAdapter.joblib')
        assert model.save(path)
        loaded = NeighboursAdapter(uid='mine')
        assert loaded.load(path) is not None and loaded.leads == model.leads
        assert _forecast(loaded, data) == _forecast(model, data)

    def test_a_file_from_before_the_lead_forecasts_as_it_did(self, monkeypatch, tmp_path):
        """Its weights are for the 4 newest changes of each input alone: it is read that way until it is fitted again."""
        data, held = _led(5, back=2)
        monkeypatch.setattr(NeighboursAdapter, 'others', staticmethod(lambda uid: held))
        own, per = len(module._OWN), len(module._LAGS)
        weights = np.r_[np.zeros(own), 0.5, np.zeros(per - 1)]         # half of the leader's newest change
        path = str(tmp_path / 'NeighboursAdapter.joblib')
        joblib.dump({'schema_version': 3, 'step': 24 * HOUR_NS, 'inputs': (module._OWN, module._LAGS), 'weights': weights,
                     'modelError': 0.7, 'neighbours': ['leader'], 'horizonSeconds': 2 * DAY, 'belowFloor': False, 'wins': 5}, path)
        before = NeighboursAdapter(uid='mine')
        assert before.load(path) is not None and before.leads is None
        # Both are stamped the same second: the leader's newest value that can be read is the day before's.
        leader = held['leader']['value'].to_numpy()
        assert _forecast(before, data) == pytest.approx(float(data['value'].iloc[-1]) + 0.5 * (leader[-2] - leader[-3]))

    def test_an_engine_from_before_does_not_take_a_file_with_a_lead_for_one_of_its_own(self, monkeypatch, tmp_path):
        data, held = _led(5)
        model = _fitted(monkeypatch, data, held)
        path = str(tmp_path / 'NeighboursAdapter.joblib')
        model.save(path)
        assert joblib.load(path)['inputs'] != (module._OWN, module._LAGS)     # what an older engine asks for
