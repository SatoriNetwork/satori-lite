"""The correlation profile of a stream and the other streams a neuron holds (NeighboursAdapter.profileOf).

Correlation proposes, the check decides: the profile says, for each other stream, how strongly its past changes
go with what the stream's own past leaves unexplained, how far ahead it moves (lead), which way (sign) and whether
that holds over the stream's past (steady). It forecasts nothing and changes no forecast.
"""

import threading
import pytest
import numpy as np
import pandas as pd

from satoriengine.veda import engine as engine_module
from satoriengine.veda.engine import StreamModel
from satoriengine.veda.adapters.starter.starter_model import StarterAdapter
from satoriengine.veda.adapters.xgboost.xgb import XgbAdapter
from satoriengine.veda.adapters.neighbours import NeighboursAdapter
from satoriengine.veda.adapters.neighbours import neighbours as module

DAY = 86400
HOUR_NS = 3600 * 10 ** 9
DAY_NS = 24 * HOUR_NS


def _frame(times, values):
    return pd.DataFrame({'date_time': times, 'value': values, 'id': [str(i) for i in range(len(values))]})


def _hours(n):
    return pd.date_range('2026-01-01 00:00:07', periods=n, freq='h', tz='UTC')


def _days(n):
    return pd.date_range('2026-01-01 00:00:01', periods=n, freq='D', tz='UTC')


def _profiled(monkeypatch, data, held, horizon=DAY):
    monkeypatch.setattr(NeighboursAdapter, 'others', staticmethod(lambda uid: held))
    return NeighboursAdapter(uid='mine').profileOf(data, horizon)


def _daily_pair(seed, n=600, lead=1, share=0.5, sign=1.0, others=20, until=None):
    """A daily stream whose next change follows another's, `lead` days before the newest of its changes that can
    be read (both are stamped the same second, so the newest that can be read is the day before's), until row
    `until`; among `others` random walks."""
    rng = np.random.default_rng(seed)
    led = rng.normal(0, 1, n)
    change = np.sqrt(1 - share) * rng.normal(0, 1, n)
    follows = sign * np.sqrt(share) * np.roll(led, lead + 2)
    follows[:lead + 2] = 0
    if until is not None:
        follows[until:] = 0
    change += follows
    times = _days(n)
    held = {'leader': _frame(times, 100 + np.cumsum(led))}
    held.update({f'walk{k:02d}': _frame(times, 100 + np.cumsum(rng.normal(0, 1, n))) for k in range(others)})
    return _frame(times, 100 + np.cumsum(change)), held


class TestTheChanceLevel:

    def test_the_best_of_many_tries_must_be_stronger(self):
        """The level the strongest of `tries` unrelated streams passes 1 time in 20."""
        assert module.chance(2300, 200) == pytest.approx(0.300, abs=0.002)
        assert module.chance(1, 400) == pytest.approx(1.96 / 20, abs=0.001)
        assert module.chance(100, 200) < module.chance(2300, 200)
        assert module.chance(2300, 5000) < module.chance(2300, 200)

    def test_answers_that_share_their_hours_count_as_fewer(self):
        """A day ahead on hourly values: 24 answers in a row share most of their hours."""
        assert module.chance(920, 4800, overlap=24) == module.chance(920, 200)

    def test_with_too_little_to_go_on_nothing_passes(self):
        assert module.chance(10, 1) == 1.0 and module.chance(10, 0) == 1.0


class TestOneWayToReadAStream:
    """uniform: any stream on another stream's clock, as its change over a span, as known a while before."""

    def test_it_is_what_the_search_reads(self):
        rng = np.random.default_rng(3)
        pt = np.arange(500) * HOUR_NS
        pv = 100 + np.cumsum(rng.normal(0, 1, 500))
        rows = pt[100:400] + 7 * 10 ** 9
        read = module._changes(pt, pv, rows)
        at = rows - module._DELAY
        for column, over in enumerate((1 * HOUR_NS, 2 * HOUR_NS, 3 * HOUR_NS, 24 * HOUR_NS)):
            assert np.array_equal(read[:, column], module.uniform(pt, pv, at, 0, over), equal_nan=True)

    def test_a_daily_stream_on_an_hourly_clock_and_an_hourly_one_on_a_daily_clock(self):
        hours = np.arange(24 * 40) * HOUR_NS
        hourly = np.arange(24 * 40, dtype=float)            # one more each hour
        days = np.arange(40) * DAY_NS
        daily = np.arange(40, dtype=float) * 10             # ten more each day
        at = np.array([20 * DAY_NS + 5 * HOUR_NS])
        assert module.uniform(days, daily, at, 0, DAY_NS)[0] == 10.0             # the last day's change, held
        assert module.uniform(days, daily, at, DAY_NS, DAY_NS)[0] == 10.0        # and the day before's
        assert module.uniform(hours, hourly, at, 0, DAY_NS)[0] == 24.0           # an hourly one over a day
        assert module.uniform(hours, hourly, at, 2 * DAY_NS, DAY_NS)[0] == 24.0

    def test_no_value_from_after_the_time_asked_is_read(self):
        pt = np.arange(100) * HOUR_NS
        pv = np.arange(100, dtype=float)
        later = pv.copy()
        later[61:] = 1e9
        at = np.array([60 * HOUR_NS])
        assert module.uniform(pt, pv, at, 0, HOUR_NS)[0] == module.uniform(pt, later, at, 0, HOUR_NS)[0] == 1.0

    def test_a_stream_that_went_quiet_gives_no_value(self):
        pt = np.arange(50) * HOUR_NS
        pv = np.arange(50, dtype=float)
        assert np.isnan(module.uniform(pt, pv, np.array([60 * HOUR_NS]), 0, HOUR_NS)[0])


class TestTheProfile:

    def test_a_stream_that_leads_is_found_with_its_lead_and_sign(self, monkeypatch):
        data, held = _daily_pair(11, lead=1)
        profile = _profiled(monkeypatch, data, held)
        best = profile[0]
        assert best['uuid'] == 'leader' and best['lead'] == 1 and best['sign'] == 1
        assert best['steady'] == 5 and best['score'] > 0
        assert best['strength'] > module.chance(best['tries'], best['rows'])

    def test_a_lead_of_three_days_and_the_other_way(self, monkeypatch):
        data, held = _daily_pair(12, lead=3, sign=-1.0)
        best = _profiled(monkeypatch, data, held)[0]
        assert (best['uuid'], best['lead'], best['sign']) == ('leader', 3, -1)

    def test_among_walks_the_chance_level_is_seldom_passed(self, monkeypatch):
        """20 streams with nothing to find, 31 others each: the level is made to be passed by 1 in 20."""
        passed = 0
        for seed in range(20):
            data, held = _daily_pair(100 + seed, share=0.0, others=30)
            passed += any(entry['score'] > 0 for entry in _profiled(monkeypatch, data, held))
        assert passed <= 3

    def test_a_relation_that_ended_is_not_steady(self, monkeypatch):
        data, held = _daily_pair(13, lead=1, share=0.6, until=250)
        entry = next(e for e in _profiled(monkeypatch, data, held) if e['uuid'] == 'leader')
        whole = _profiled(monkeypatch, *_daily_pair(13, lead=1, share=0.6))[0]
        assert entry['steady'] < 5 and entry['score'] < whole['score']

    def test_the_tries_are_every_stream_at_every_lead(self, monkeypatch):
        data, held = _daily_pair(14, others=20)
        profile = _profiled(monkeypatch, data, held)
        assert {entry['tries'] for entry in profile} == {21 * len(module.LEADS)}

    def test_only_the_best_ten_are_kept_the_strongest_first(self, monkeypatch):
        data, held = _daily_pair(15, others=40)
        profile = _profiled(monkeypatch, data, held)
        assert len(profile) == module.PROFILED == 10
        keys = [(entry['score'], entry['strength']) for entry in profile]
        assert keys == sorted(keys, reverse=True)

    def test_an_hourly_stream_a_day_ahead_follows_a_daily_one(self, monkeypatch):
        """Cadences that differ: the hours of a day drift with what a daily stream did the day before."""
        rng = np.random.default_rng(16)
        days, n = 220, 220 * 24
        moves = rng.normal(0, 1, days)
        day = np.arange(n) // 24
        change = 0.6 * rng.normal(0, 1, n) + 0.25 * np.where(day > 0, moves[day - 1], 0)
        held = {'daily': _frame(_days(days), 100 + np.cumsum(moves))}
        held.update({f'walk{k}': _frame(_hours(n), 100 + np.cumsum(rng.normal(0, 1, n))) for k in range(10)})
        best = _profiled(monkeypatch, _frame(_hours(n), 100 + np.cumsum(change)), held)[0]
        assert best['uuid'] == 'daily' and best['sign'] == 1 and best['score'] > 0

    def test_a_daily_stream_follows_an_hourly_one(self, monkeypatch):
        rng = np.random.default_rng(17)
        days = 400
        hourly = rng.normal(0, 1, days * 24)
        of_day = hourly.reshape(days, 24).sum(axis=1)       # the hourly stream's change over each day
        change = 0.7 * rng.normal(0, 1, days)
        change[2:] += 0.15 * of_day[:-2]
        held = {'hourly': _frame(_hours(days * 24), 100 + np.cumsum(hourly))}
        held.update({f'walk{k}': _frame(_days(days), 100 + np.cumsum(rng.normal(0, 1, days))) for k in range(10)})
        best = _profiled(monkeypatch, _frame(_days(days), 100 + np.cumsum(change)), held)[0]
        assert best['uuid'] == 'hourly' and best['sign'] == 1 and best['score'] > 0

    def test_what_a_stream_does_later_changes_nothing(self, monkeypatch):
        data, held = _daily_pair(18)
        before = _profiled(monkeypatch, data.iloc[:500], {u: f.iloc[:500] for u, f in held.items()})
        after = _profiled(monkeypatch, data.iloc[:500], held)       # the others go on for 100 more days
        assert before == after

    def test_with_no_other_stream_or_no_horizon_or_too_few_values_there_is_none(self, monkeypatch):
        data, held = _daily_pair(19)
        assert _profiled(monkeypatch, data, {}) == []
        assert _profiled(monkeypatch, data, held, horizon=None) == []
        assert _profiled(monkeypatch, data.iloc[:50], held) == []

    def test_it_changes_no_forecast(self, monkeypatch):
        data, held = _daily_pair(20, lead=0, share=0.6)       # the day before's change: the search reads it
        monkeypatch.setattr(NeighboursAdapter, 'others', staticmethod(lambda uid: held))
        monkeypatch.setattr(module, 'info', lambda *a, **k: None)
        plain = NeighboursAdapter(uid='mine')
        plain.fit(data=data, horizonSeconds=DAY)
        profiled = NeighboursAdapter(uid='mine')
        profiled.profileOf(data, DAY)
        profiled.fit(data=data, horizonSeconds=DAY)
        assert plain.neighbours == profiled.neighbours
        assert np.array_equal(plain.model, profiled.model)
        assert plain.predict(data=data, horizonSeconds=DAY).equals(profiled.predict(data=data, horizonSeconds=DAY))


class TestTheEngineKeepsTheProfile:
    """StreamModel: each training turn of a stream on Automatic makes its profile anew."""

    @pytest.fixture(autouse=True)
    def _a_temporary_folder(self, tmp_path, monkeypatch):
        monkeypatch.setattr(StreamModel, 'modelPath', lambda m: str(tmp_path / f'{m.adapter.__name__}.joblib'))
        monkeypatch.setattr(engine_module, 'AUTO_EXTRAS', [NeighboursAdapter])
        monkeypatch.setattr(module, 'info', lambda *a, **k: None)

    def _model(self, data, held, monkeypatch, preferred=None):
        monkeypatch.setattr(NeighboursAdapter, 'others', staticmethod(lambda uid: held))
        m = StreamModel.__new__(StreamModel)
        m._modelLock = threading.RLock()
        m.streamUuid = m.predictionStreamUuid = 'mine'
        m.horizonSeconds, m.cpu, m.failedAdapters = DAY, 4, []
        m.preferredAdapters = m.defaultAdapters = preferred or [XgbAdapter, StarterAdapter]
        m.data = data
        m.adapter, m.pilot, m.stable = XgbAdapter, XgbAdapter(uid='mine'), None
        return m

    def test_a_training_turn_keeps_the_profile(self, monkeypatch):
        data, held = _daily_pair(31, lead=1)
        m = self._model(data, held, monkeypatch)
        assert m.inputsProfile == ()
        m._single_training_iteration()
        assert m.inputsProfile[0]['uuid'] == 'leader' and m.inputsProfile[0]['lead'] == 1
        assert list(m.inputsProfile) == NeighboursAdapter(uid='mine').profileOf(data, DAY)

    def test_it_is_made_once_for_the_same_values(self, monkeypatch):
        data, held = _daily_pair(32)
        m = self._model(data, held, monkeypatch)
        made = []
        real = NeighboursAdapter.profileOf
        monkeypatch.setattr(NeighboursAdapter, 'profileOf',
                            lambda self, data, horizon=None: made.append(1) or real(self, data, horizon))
        m._single_training_iteration()
        m._single_training_iteration()
        assert made == [1]

    def test_it_is_made_with_the_lock_free(self, monkeypatch):
        data, held = _daily_pair(33)
        m, free = self._model(data, held, monkeypatch), []

        def profileOf(adapter, data, horizon=None):
            def tryIt():
                got = m._modelLock.acquire(blocking=False)
                free.append(got)
                if got:
                    m._modelLock.release()
            other = threading.Thread(target=tryIt)      # as a prediction's thread would
            other.start(); other.join()
            return []
        monkeypatch.setattr(NeighboursAdapter, 'profileOf', profileOf)
        m._single_training_iteration()
        assert free == [True]

    def test_one_that_cannot_be_made_leaves_the_last_and_the_turn_goes_on(self, monkeypatch):
        data, held = _daily_pair(34)
        m = self._model(data, held, monkeypatch)
        m._single_training_iteration()
        before, forecast = m.inputsProfile, m._runForecast(m.stable)

        def fails(adapter, data, horizon=None):
            raise RuntimeError('no profile')
        monkeypatch.setattr(NeighboursAdapter, 'profileOf', fails)
        m.data = pd.concat([data, data.iloc[-1:].assign(
            date_time=data['date_time'].iloc[-1] + pd.Timedelta(days=1))], ignore_index=True)
        m._single_training_iteration()
        assert m.inputsProfile == before and m._turnDone[0] == len(m.data)
        assert m._runForecast(m.stable) is not None and forecast is not None

    def test_a_stream_with_a_chosen_adapter_has_none(self, monkeypatch):
        from satoriengine.veda.adapters.ets.ets_model import ETSAdapter
        data, held = _daily_pair(35)
        m = self._model(data, held, monkeypatch, preferred=[ETSAdapter, XgbAdapter, StarterAdapter])
        m._profileInputs()
        assert m.inputsProfile == ()

    def test_with_no_engine_to_give_it_streams_there_is_none(self, monkeypatch):
        data, held = _daily_pair(36)
        m = self._model(data, held, monkeypatch)
        monkeypatch.setattr(NeighboursAdapter, 'others', None)
        m._profileInputs()
        assert m.inputsProfile == ()
