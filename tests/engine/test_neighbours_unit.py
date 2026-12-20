"""NeighboursAdapter: other streams this neuron holds as inputs of a stream's forecast.

The search was tested offline before it was written into the engine (tasks/todo.md, 2026-12-06,
forecast-data/results/inputs-search-2). TestTheTestedSearch pins answers that tested file gave.
A neighbour read in its own steps and the screen before the rounds were measured on 2026-12-10
(forecast-data/results/inputs-search-3); the answers pinned for them are that measured file's
(inputs-search-3/same_as_tested3.py). How a daily stream reads hourly ones was measured on 2026-12-19
(forecast-data/results/inputs-cadence-2); same_as_built.py there holds this adapter to that file's answers.

Since 2026-12-20 a neighbour is also read at one lead (tests/engine/test_inputs_lead.py), which was measured in
forecast-data/results/rank-istreams/wider. The forecasts pinned below are this adapter's with that reading: the same
planted streams found as before, each with one more column, so the numbers moved (the earlier ones are in git).
wider/built/lead-alone holds this adapter to the measured search's answers, 40 of 40 weeks.
"""

from types import SimpleNamespace
from unittest import mock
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
LEADS = {2: 0.3, 7: 0.2, 20: 0.1}       # neighbour number: the share of each change that repeats it a day later
DAILY_LEADS = {2: 0.05, 7: 0.03, 20: 0.02}  # neighbour number: the share of each hourly change that drifts with its day
HOUR_NS = 3600 * 10 ** 9


def _times(n):
    return pd.date_range('2026-01-01 00:00:07', periods=n, freq='h', tz='UTC')


def _frame(times, values):
    return pd.DataFrame({'date_time': times, 'value': values, 'id': [str(i) for i in range(len(values))]})


def _lead(seed, n=3000, m=81):
    """(values, each neighbour's values): shares of each change repeat three neighbours' changes of 24 h
    earlier, the others are random walks (the made up streams of the offline test)."""
    rng = lambda *more: np.random.default_rng([seed, *more])
    change = np.sqrt(1 - sum(LEADS.values())) * rng().normal(0, 1, n)
    peers = [100 + np.cumsum(rng(k).normal(0, 1, n)) for k in range(1, m + 1)]
    for index, share in LEADS.items():
        led = rng(1000 + index).normal(0, 1, n)
        change[24:] += np.sqrt(share) * led[:-24]
        peers[index] = 100 + np.cumsum(led)
    return 100 + np.cumsum(change), peers


def _daily(seed, n=5000, m=81):
    """(values, the neighbours' times, each neighbour's values): neighbours with one value a day, stamped at the
    start of the day; each hour of a day drifts with three of them (the made up streams of the offline test)."""
    rng = lambda *more: np.random.default_rng([seed, *more])
    days = n // 24 + 2
    stamps = pd.date_range('2026-01-01 00:00:07', periods=days, freq='D', tz='UTC') - pd.Timedelta(days=1)
    moves = [rng(k).normal(0, 1, days) for k in range(1, m + 1)]
    day = np.arange(n) // 24 + 1
    drift = np.zeros(n)
    for index, share in DAILY_LEADS.items():
        drift += np.sqrt(share) * moves[index][day - 1]
    change = np.sqrt(1 - sum(DAILY_LEADS.values())) * rng().normal(0, 1, n) + drift
    return 100 + np.cumsum(change), stamps, [100 + np.cumsum(move) for move in moves]


def _walks(seed, n=1500, m=9):
    rng = lambda *more: np.random.default_rng([seed, *more])
    walk = lambda r: 100 + np.cumsum(r.normal(0, 1, n))
    return walk(rng()), [walk(rng(k)) for k in range(1, m + 1)]


def _held(peers, upTo):
    """What the engine hands the adapter: {uuid: frame} of the other streams' values so far."""
    t = _times(len(peers[0]))
    return {f'n{k:03d}': _frame(t[:upTo], p[:upTo]) for k, p in enumerate(peers)}


@pytest.fixture
def others(monkeypatch):
    """Sets the streams the adapter may read, for one test."""
    def give(held):
        monkeypatch.setattr(NeighboursAdapter, 'others', staticmethod(lambda uid: held))
    monkeypatch.setattr(module, 'info', lambda *a, **k: None)
    return give


def _fitted(values, peers, upTo, others):
    others(_held(peers, upTo))
    data = _frame(_times(len(values))[:upTo], values[:upTo])
    adapter = NeighboursAdapter(uid='mine')
    adapter.fit(data=data, horizonSeconds=DAY)
    return adapter, data


def _forecast(adapter, data):
    return float(adapter.predict(data=data, horizonSeconds=DAY)['pred'].iloc[0])


class TestTheTestedSearch:
    """The streams the frozen offline search found on the same values (inputs-search-2/same_as_tested.py), and
    this adapter's forecast with them (see the note above: it was 4.997463392 and 1.089060707 before the lead)."""

    @pytest.mark.parametrize('seed, neighbours, change', [
        (48000, ['n002', 'n007', 'n020'], 4.735798039),
        (48001, ['n002', 'n007', 'n020'], 1.151928602)])
    def test_it_finds_the_planted_streams_and_gives_the_tested_forecast(self, others, seed, neighbours, change):
        values, peers = _lead(seed)
        adapter, data = _fitted(values, peers, 2501, others)
        assert adapter.neighbours == neighbours and set(neighbours) == {f'n{k:03d}' for k in LEADS}
        assert not adapter.belowFloor and adapter.wins >= 4 and adapter.modelError <= 0.90
        assert _forecast(adapter, data) - values[2500] == pytest.approx(change, abs=1e-6)


class TestWhenItGivesTheLastValue:

    def test_with_nothing_to_find(self, others):
        values, peers = _walks(5)
        adapter, data = _fitted(values, peers, 1500, others)
        assert adapter.model is None or adapter.belowFloor
        assert _forecast(adapter, data) == values[1499]

    def test_without_a_horizon(self, others):
        values, peers = _lead(48000, n=1500, m=21)
        others(_held(peers, 1500))
        data = _frame(_times(1500), values)
        adapter = NeighboursAdapter(uid='mine')
        adapter.fit(data=data, horizonSeconds=None)
        assert adapter.model is None
        assert float(adapter.predict(data=data, horizonSeconds=None)['pred'].iloc[0]) == values[-1]

    def test_with_no_other_stream(self, others):
        values, _ = _walks(5)
        others({})
        data = _frame(_times(1500), values)
        adapter = NeighboursAdapter(uid='mine')
        adapter.fit(data=data, horizonSeconds=DAY)
        assert adapter.model is None and _forecast(adapter, data) == values[-1]

    def test_with_too_few_values(self, others):
        values, peers = _lead(48000, n=300, m=21)
        adapter, data = _fitted(values, peers, 300, others)
        assert adapter.model is None and _forecast(adapter, data) == values[-1]

    def test_at_another_horizon_than_it_was_fitted_at(self, others):
        values, peers = _lead(48000, n=2000, m=21)
        adapter, data = _fitted(values, peers, 2000, others)
        assert not adapter.belowFloor
        assert float(adapter.predict(data=data, horizonSeconds=3600)['pred'].iloc[0]) == values[1999]

    def test_it_is_passed_over_while_no_engine_gives_it_streams(self, monkeypatch):
        monkeypatch.setattr(NeighboursAdapter, 'others', None)
        assert NeighboursAdapter.condition(data=None, cpu=4) == 0
        monkeypatch.setattr(NeighboursAdapter, 'others', staticmethod(lambda uid: {}))
        assert NeighboursAdapter.condition(data=None, cpu=4) == 1


class TestWhatItReadsOfANeighbour:

    def test_a_value_under_30_minutes_old_is_not_read(self):
        rows = _times(100).asi8
        marks = np.arange(100.0) ** 2            # value number k is k squared: a change tells which one was read
        for minutes, newest in ((20, 49), (40, 50)):
            neighbour = rows - minutes * 60 * 10 ** 9
            assert module._changes(neighbour, marks, rows[[50]])[0, 0] == newest ** 2 - (newest - 1) ** 2

    def test_a_value_over_three_hours_old_is_no_value(self):
        rows = _times(100).asi8
        assert np.isnan(module._changes(rows[:40], np.arange(40.0), rows[[50]])).all()

    def test_what_a_neighbour_does_later_changes_nothing(self, others):
        values, peers = _lead(48000, n=2600, m=21)
        adapter, data = _fitted(values, peers, 2501, others)
        first = (list(adapter.neighbours), adapter.model.copy(), _forecast(adapter, data))
        later = [np.concatenate([p[:2501], p[2501:] * 3 + 50]) for p in peers]
        again, _ = _fitted(values, later, 2600, others)     # the same own values, the neighbours' later ones on hand
        again.fit(data=data, horizonSeconds=DAY)
        assert again.neighbours == first[0] and np.array_equal(again.model, first[1])
        assert _forecast(again, data) == first[2]

    def test_a_neighbour_that_is_gone_adds_nothing(self, others):
        values, peers = _lead(48000, n=2000, m=21)
        adapter, data = _fitted(values, peers, 2000, others)
        whole = _forecast(adapter, data)
        own = float(np.nan_to_num(adapter._table(data, DAY, {})[0]['own'][-1]) @ adapter.model[:len(module._OWN)])
        others({})
        assert _forecast(adapter, data) == pytest.approx(values[1999] + own)
        assert _forecast(adapter, data) != whole


class TestANeighbourInItsOwnSteps:
    """A stream slower than hourly is read in its own steps; an hourly or faster one in hours, as before."""

    def test_the_unit_is_an_hour_or_the_streams_own_step_where_that_is_longer(self):
        hourly = _times(2400).asi8
        assert module._unit(hourly) == HOUR_NS and module._unit(hourly[::24]) == 24 * HOUR_NS
        assert module._unit(pd.date_range('2026-01-01', periods=100, freq='10min', tz='UTC').asi8) == HOUR_NS
        assert module._unit(hourly[:2]) == HOUR_NS                              # too few values to tell: an hour
        assert module._unit(np.delete(hourly[::24], [3, 4, 9])) == 24 * HOUR_NS   # missed values do not change it
        assert module._unit(hourly[::24] + np.arange(100) % 7 * 10 ** 9) == 24 * HOUR_NS    # nor seconds of delay

    def test_a_ten_minute_neighbour_is_read_in_hours(self):
        rows = _times(100).asi8
        fine = pd.date_range('2026-01-01 00:00:07', periods=600, freq='10min', tz='UTC').asi8
        marks = np.arange(600.0) ** 2            # value number k is k squared
        # Row 50 is the neighbour's value 300; the newest one 30 minutes old is 297.
        assert list(module._changes(fine, marks, rows[[50]])[0]) == [
            297 ** 2 - 291 ** 2, 297 ** 2 - 285 ** 2, 297 ** 2 - 279 ** 2, 297 ** 2 - 153 ** 2]

    def test_a_daily_neighbour_gives_its_changes_over_days(self):
        rows = _times(40 * 24).asi8
        days, marks = rows[::24], np.arange(40.0) ** 2
        # Noon of day 20: its changes over 1, 2 and 3 days, and over 24 hours.
        assert list(module._changes(days, marks, rows[[20 * 24 + 12]])[0]) == [
            20 ** 2 - 19 ** 2, 20 ** 2 - 18 ** 2, 20 ** 2 - 17 ** 2, 20 ** 2 - 19 ** 2]
        # At the day's own stamp its value is under 30 minutes old: the day before's is read.
        assert module._changes(days, marks, rows[[20 * 24]])[0, 0] == 19 ** 2 - 18 ** 2

    def test_a_daily_neighbour_is_fresh_for_three_days(self):
        rows = _times(40 * 24).asi8
        days, marks = rows[::24][:21], np.arange(21.0) ** 2         # its last value is day 20's
        assert module._changes(days, marks, rows[[22 * 24 + 12]])[0, 0] == 0.0      # two and a half days old: read
        assert np.isnan(module._changes(days, marks, rows[[23 * 24 + 12]])).all()   # three and a half: no value

    def test_a_lead_from_daily_streams_is_found_and_gives_the_measured_forecast(self, others):
        values, stamps, peers = _daily(63000)
        times = _times(len(values))
        known = stamps <= times[4900]
        others({f'n{k:03d}': _frame(stamps[known], p[known]) for k, p in enumerate(peers)})
        data = _frame(times[:4901], values[:4901])
        adapter = NeighboursAdapter(uid='mine')
        adapter.fit(data=data, horizonSeconds=DAY)
        assert adapter.neighbours == ['n007', 'n002', 'n020']
        assert not adapter.belowFloor and adapter.wins >= 4 and adapter.modelError <= 0.90
        assert _forecast(adapter, data) - values[4900] == pytest.approx(6.745834819, abs=1e-6)     # 7.02365019 before the lead


class TestTheScreen:
    """With more than a hundred other streams, the hundred a screen ranks first go through the rounds."""

    def test_with_no_more_than_a_hundred_others_all_go_through(self):
        assert module._KEEP == 100
        assert module._screen(None, None, list(range(100))) == list(range(100))    # nothing is even looked at

    def test_among_a_thousand_others_the_planted_streams_are_found(self, others):
        values, peers = _lead(63200, m=1000)
        adapter, data = _fitted(values, peers, 2901, others)
        assert adapter.neighbours == ['n002', 'n007', 'n020']
        assert not adapter.belowFloor and adapter.wins >= 4
        # The search without the lead has the lower error in its check here and is the one kept (the lead is a
        # try): the forecast is the one from before the lead. With the lead it was 2.402820462.
        assert adapter.leads is None
        assert _forecast(adapter, data) - values[2900] == pytest.approx(1.871674508, abs=1e-6)

    def test_the_screen_keeps_the_planted_streams_and_a_hundred_in_all(self, others):
        values, peers = _lead(63200, n=1500, m=300)
        others(_held(peers, 1500))
        adapter = NeighboursAdapter(uid='mine')
        table, uuids, _ = adapter._table(_frame(_times(1500), values), DAY, adapter._held())
        fit = np.flatnonzero(np.isfinite(table['y']))
        module._withLeads(table, fit, list(range(300)))         # as a search does first: each stream's lead
        kept = module._screen(table, fit, list(range(300)))
        assert len(kept) == 100 and kept == sorted(kept) and {2, 7, 20} <= set(kept)


class TestTheSameValuesGiveTheSameModel:

    def test_two_fits(self, others):
        values, peers = _lead(48001, n=2000, m=21)
        one, data = _fitted(values, peers, 2000, others)
        two, _ = _fitted(values, peers, 2000, others)
        assert one.neighbours == two.neighbours and np.array_equal(one.model, two.model)

    def test_saved_and_loaded(self, others, tmp_path):
        values, peers = _lead(48001, n=2000, m=21)
        adapter, data = _fitted(values, peers, 2000, others)
        path = str(tmp_path / 'NeighboursAdapter.joblib')
        assert adapter.save(path)
        loaded = NeighboursAdapter(uid='mine')
        assert loaded.load(path) is not None
        assert loaded.neighbours == adapter.neighbours and loaded.horizonSeconds == DAY
        assert _forecast(loaded, data) == _forecast(adapter, data)

    def test_a_file_of_other_inputs_is_not_loaded(self, tmp_path):
        import joblib
        path = str(tmp_path / 'NeighboursAdapter.joblib')
        joblib.dump({'schema_version': 0, 'weights': np.zeros(3)}, path)
        assert NeighboursAdapter(uid='mine').load(path) is None
        joblib.dump({'schema_version': 1, 'inputs': (module._OWN, module._LAGS), 'weights': np.zeros(24),
                     'modelError': 0.7, 'neighbours': ['n002', 'n007', 'n020'], 'horizonSeconds': DAY,
                     'belowFloor': False, 'wins': 5}, path)       # one saved before neighbours were read in their own steps
        assert NeighboursAdapter(uid='mine').load(path) is None
        assert NeighboursAdapter(uid='mine').load(str(tmp_path / 'none.joblib')) is None


class TestADailyStreamAndHourlyInputs:
    """A stream slower than hourly reads a faster one once a step of its own, and is searched again on the days
    the two share. Nothing here touches an hourly stream."""

    HORIZON = 2 * DAY
    NAMES = [f'n{k:03d}' for k in range(6)]

    def _made(self, share=0.8, days=1000, hours=5000):
        """A daily stream, 80% of whose change repeats the move n003 made over the day before it, and 6 hourly
        walks as a neuron holds them (5,000 values)."""
        rng = np.random.default_rng(5)
        end = pd.Timestamp('2026-12-18 00:00:01', tz='UTC')
        t, h = pd.date_range(end=end, periods=days, freq='D'), pd.date_range(end=end, periods=hours, freq='h')
        moves = [rng.normal(0, np.sqrt(1 / 24), hours) for _ in self.NAMES]
        walk = np.cumsum(moves[3])
        at = walk[hours - 2::-24][::-1]                 # 23:00 of each day: the newest a row of 00:00 may read
        lead = np.diff(at, prepend=at[0])
        change = np.sqrt(1 - share) * rng.normal(0, 1, days)
        change[-len(lead) + 1:] += np.sqrt(share) * lead[:-1]
        held = {n: _frame(h, 100 + np.cumsum(m)) for n, m in zip(self.NAMES, moves)}
        return _frame(t, 100 + np.cumsum(change)), held

    def _fit(self, data, held, others):
        others(held)
        adapter = NeighboursAdapter(uid='mine')
        adapter.fit(data=data, horizonSeconds=self.HORIZON)
        return adapter

    def _said(self, adapter, data):
        return float(adapter.predict(data=data, horizonSeconds=self.HORIZON)['pred'].iloc[0])

    def test_it_finds_the_hourly_stream_that_leads_and_has_a_range_of_its_own(self, others):
        data, held = self._made()
        adapter = self._fit(data, held, others)
        assert not adapter.belowFloor and adapter.neighbours[0] == 'n003' and adapter.modelError <= 0.9
        assert adapter.missRange[0] < 0 < adapter.missRange[1]
        assert self._said(adapter, data) != float(data['value'].iloc[-1])

    def test_with_nothing_to_find_it_gives_the_last_value(self, others):
        data, held = self._made(share=0.0)
        adapter = self._fit(data, held, others)
        assert adapter.belowFloor and self._said(adapter, data) == float(data['value'].iloc[-1])

    def test_with_too_few_shared_days_it_is_not_searched_on_them(self, others):
        data, held = self._made(hours=24 * 140)
        assert self._fit(data, held, others).belowFloor

    def test_what_the_input_does_later_changes_nothing(self, others):
        data, held = self._made()
        one = self._fit(data, held, others)
        first = self._said(one, data)
        after = data['date_time'].iloc[-1] - pd.Timedelta(minutes=30)
        for frame in held.values():
            frame.loc[frame['date_time'] > after, 'value'] += 50.0
        two = self._fit(data, held, others)
        assert two.neighbours == one.neighbours and self._said(two, data) == first

    def test_an_hourly_input_is_read_once_a_day_for_a_daily_stream(self):
        hours = pd.date_range('2026-01-01 00:00:01', periods=24 * 10, freq='h', tz='UTC').asi8
        marks, row = np.arange(240.0) ** 2, hours[[24 * 8]]
        newest = 24 * 8 - 1                              # 23:00, the newest over 30 minutes old
        day = [newest ** 2 - (newest - 24 * k) ** 2 for k in (1, 2, 3)]
        assert module._changes(hours, marks, row, 24 * HOUR_NS)[0].tolist() == [*day, day[0]]
        hour = [newest ** 2 - (newest - k) ** 2 for k in (1, 2, 3, 24)]
        assert module._changes(hours, marks, row)[0].tolist() == hour       # for an hourly stream, as before

    def test_saved_and_loaded(self, others, tmp_path):
        import joblib
        data, held = self._made()
        adapter, path = self._fit(data, held, others), str(tmp_path / 'NeighboursAdapter.joblib')
        assert adapter.save(path) and joblib.load(path)['schema_version'] == 3
        loaded = NeighboursAdapter(uid='mine')
        assert loaded.load(path) is not None and self._said(loaded, data) == self._said(adapter, data)

    def test_one_saved_before_gives_the_last_value_until_it_is_fitted_again(self, others, tmp_path):
        import joblib
        data, held = self._made()
        adapter, path = self._fit(data, held, others), str(tmp_path / 'NeighboursAdapter.joblib')
        adapter.save(path)
        saved = joblib.load(path)
        del saved['step']
        joblib.dump({**saved, 'schema_version': 2}, path)       # its weights are for changes over hours
        loaded = NeighboursAdapter(uid='mine')
        assert loaded.load(path) is not None and self._said(loaded, data) == float(data['value'].iloc[-1])

    def test_an_hourly_streams_file_is_as_before(self, others, tmp_path):
        import joblib
        values, peers = _lead(48001, n=2000, m=21)
        adapter, _ = _fitted(values, peers, 2000, others)
        path = str(tmp_path / 'NeighboursAdapter.joblib')
        adapter.save(path)
        saved = joblib.load(path)
        assert saved['schema_version'] == 2 and 'step' not in saved


class TestInTheEngine:
    """On Automatic, where the default model gives the last value, the engine tries it as an extra."""

    REAL_EXTRAS = list(engine_module.AUTO_EXTRAS)

    @pytest.fixture(autouse=True)
    def _a_temporary_folder(self, tmp_path, monkeypatch):
        monkeypatch.setattr(StreamModel, 'modelPath', lambda m: str(tmp_path / f'{m.adapter.__name__}.joblib'))
        monkeypatch.setattr(engine_module, 'AUTO_EXTRAS', [NeighboursAdapter])

    def _model(self, data):
        m = StreamModel.__new__(StreamModel)
        m._modelLock = threading.RLock()
        m.streamUuid = m.predictionStreamUuid = 'mine'
        m.horizonSeconds, m.cpu, m.failedAdapters = DAY, 4, []
        m.preferredAdapters = m.defaultAdapters = [XgbAdapter, StarterAdapter]
        m.data = data
        m.adapter, m.pilot, m.stable = XgbAdapter, XgbAdapter(uid='mine'), None
        return m

    def test_it_comes_after_ets_and_before_timesfm(self):
        from satoriengine.veda.adapters.ets.ets_model import ETSAdapter
        assert self.REAL_EXTRAS[:2] == [ETSAdapter, NeighboursAdapter]
        assert [a.__name__ for a in self.REAL_EXTRAS[2:]] in ([], ['TimesFmAdapter'])

    def test_the_stream_forecasts_with_it_and_again_after_a_restart(self, others):
        values, peers = _lead(48000, n=2000, m=21)
        others(_held(peers, 2000))
        m = self._model(_frame(_times(2000), values))
        m._single_training_iteration()
        assert m.forecastsWith() == 'NeighboursAdapter'
        forecast = m._runForecast(m.stable)['pred'].iloc[0]
        assert forecast != values[-1]
        again = self._model(m.data)
        del again.adapter, again.pilot
        again.storage = SimpleNamespace(getStreamDataForEngine=lambda uuid: m.data)
        again.initializeFromServer()
        assert again.forecastsWith() == 'NeighboursAdapter'
        assert again._runForecast(again.stable)['pred'].iloc[0] == forecast

    def test_with_nothing_to_find_the_stream_gives_the_last_value(self, others):
        values, peers = _walks(5)
        others(_held(peers, 1500))
        m = self._model(_frame(_times(1500), values))
        m._single_training_iteration()
        assert m.extra is None and m.forecastsWith() is None
        assert m._runForecast(m.stable)['pred'].iloc[0] == values[-1]

    def test_the_engine_hands_it_the_other_streams_it_holds(self, monkeypatch):
        monkeypatch.setattr(NeighboursAdapter, 'others', None)
        with mock.patch.object(engine_module.EngineStorageManager, 'getInstance', return_value=None):
            engine = engine_module.Engine()
        assert NeighboursAdapter.others == engine.otherStreams
        frame = _frame(_times(3), [1.0, 2.0, 3.0])
        engine.streamModels = {
            'mine': SimpleNamespace(data=frame), 'other': SimpleNamespace(data=frame),
            'empty': SimpleNamespace(data=frame[:0])}
        assert list(engine.otherStreams('mine')) == ['other']

    def test_a_stream_held_as_an_input_alone_is_handed_over_too(self, monkeypatch):
        monkeypatch.setattr(NeighboursAdapter, 'others', None)
        stored = {'input': _frame(_times(6000), np.arange(6000.0)), 'mine': _frame(_times(3), [1.0, 2.0, 3.0])}
        storage = SimpleNamespace(getStreamDataForEngine=lambda uuid: stored.get(uuid, _frame(_times(0), [])))
        with mock.patch.object(engine_module.EngineStorageManager, 'getInstance', return_value=storage):
            engine = engine_module.Engine()
        engine.streamModels = {'mine': SimpleNamespace(data=stored['mine'])}
        assert engine.holdInput('input') == engine_module.INPUT_VALUES == 5000
        assert engine.holdInput('nothing stored') == 0
        held = engine.otherStreams('mine')
        assert list(held) == ['input']                      # one with no values is not handed over
        assert held['input']['value'].tolist() == list(np.arange(1000.0, 6000.0))    # its newest
        assert list(engine.otherStreams('input')) == ['mine']
        stored['input'] = _frame(_times(6001), np.arange(6001.0))
        engine.holdInput('input')                           # read again after a value was stored
        assert engine.otherStreams('mine')['input']['value'].iloc[-1] == 6000.0
        engine.dropInput('input')
        assert engine.otherStreams('mine') == {}
