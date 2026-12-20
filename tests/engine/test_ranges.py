"""The 80% range around a forecast (adapters/ranges.py) and where the engine gets its misses."""
import joblib
import numpy as np
import pandas as pd
import pytest

from satoriengine.veda import engine as engine_module
from satoriengine.veda.adapters import ETSAdapter, StarterAdapter, XgbAdapter
from satoriengine.veda.adapters.interface import ModelAdapter, beatsLastValue
from satoriengine.veda.adapters.ranges import (
    RANGE_HISTORY, RANGE_MIN_MISSES, changeRange, missRange, rangeAround)
from tests.test_predict_for_relay import _row, make_model

DAY = 24 * 3600


def _frame(values, freq='h'):
    return pd.DataFrame({
        'date_time': pd.date_range('2026-01-01 00:00:01', periods=len(values), freq=freq, tz='UTC'),
        'value': np.asarray(values, dtype=float),
        'id': [str(i) for i in range(len(values))]})


def _walk(seed, n):
    return 100 + np.cumsum(np.random.default_rng(seed).normal(0, 1, n))


def _cycle(seed, n):
    """A daily cycle and a swing about it that fades: the default model beats the last value."""
    rng, swing = np.random.default_rng(seed), np.zeros(n)
    for i in range(1, n):
        swing[i] = 0.9 * swing[i - 1] + rng.normal(0, 1)
    return 10 + 5 * np.sin(np.arange(n) * 2 * np.pi / 24) + swing


class TestRecipe:

    def test_too_few_misses_give_no_range(self):
        assert missRange(range(RANGE_MIN_MISSES - 1)) is None
        assert missRange(range(RANGE_MIN_MISSES)) is not None
        assert missRange([np.nan] * 100 + [1.0] * (RANGE_MIN_MISSES - 1)) is None

    @pytest.mark.parametrize('count', [20, 40, 200])
    def test_the_next_miss_is_inside_eight_times_in_ten(self, count):
        rng, inside = np.random.default_rng(1), 0
        for _ in range(4000):
            low, high = missRange(rng.normal(0, 1, count))
            inside += low <= rng.normal(0, 1) <= high
        assert 0.78 <= inside / 4000 <= 0.82

    def test_the_forecast_is_never_outside_its_range(self):
        assert rangeAround(10.0, (1.0, 3.0)) == (10.0, 13.0)
        assert rangeAround(10.0, (-3.0, -1.0)) == (7.0, 10.0)
        assert rangeAround(10.0, None) is None
        assert rangeAround(10.0, (-np.inf, 1.0)) is None

    def test_a_stream_that_never_changes_has_a_range_of_no_width(self):
        assert rangeAround(5.0, changeRange(_frame([5.0] * 100), DAY)) == (5.0, 5.0)

    def test_the_changes_are_those_over_the_horizon(self):
        climbs = _frame(np.arange(200.0))                   # 1 an hour
        assert changeRange(climbs, None) == (1.0, 1.0)
        assert changeRange(climbs, DAY) == (24.0, 24.0)
        assert changeRange(_frame(np.arange(200.0), 'D'), 2 * DAY) == (2.0, 2.0)

    def test_only_the_newest_changes_count(self):
        old, new = np.arange(5000.0) * 100, 499900 + np.arange(1, RANGE_HISTORY + 26)
        assert changeRange(_frame(np.concatenate([old, new])), DAY) == (24.0, 24.0)

    def test_the_last_values_range_holds_on_a_walk(self):
        inside = []
        for seed in range(400):
            values = _walk(seed, 260)
            low, high = rangeAround(values[-2], changeRange(_frame(values[:-1], 'D'), DAY))
            inside.append(low <= values[-1] <= high)
        assert 0.74 <= np.mean(inside) <= 0.86


class TestChecksKeepTheirMisses:

    def test_the_default_model(self):
        data, model = _frame(_cycle(1, 1500)), XgbAdapter()
        model.fit(data=data, horizonSeconds=DAY)
        low, high = model.missRange
        assert not model.belowFloor and low < 0 < high
        changes = changeRange(data, DAY)
        assert high - low < changes[1] - changes[0]         # a better forecast, a narrower range

    def test_a_model_that_does_not_check_itself(self):
        class Level(ModelAdapter):
            fitsAnew = False

            def predict(self, data, horizonSeconds=None, **kwargs):
                return pd.DataFrame({'pred': [100.0]})

        model = Level()
        assert beatsLastValue(model, _frame(100 + np.random.default_rng(3).normal(0, 1, 1000)), None) is True
        assert -2.5 < model.missRange[0] < -0.6 and 0.6 < model.missRange[1] < 2.5


class TestStreamModel:

    def _model(self, data, stable=None):
        m = make_model(data)
        m.horizonSeconds = DAY
        m.stable = stable or m.stable
        return m

    def test_the_last_value_gets_the_range_of_the_streams_changes(self):
        values = _walk(5, 300)
        m = self._model(_frame(values))
        assert m.relayRange is None
        out = float(m.predictForRelay(_row('2026-01-13 12:00:01', values[-1] + 1)))
        assert m.relayRange == rangeAround(out, changeRange(m.data, DAY))

    def test_a_short_stream_has_a_forecast_and_no_range(self):
        m = self._model(_frame(_walk(5, 20)))
        assert m.predictForRelay(_row('2026-01-01 20:00:01', 1.0)) == '1.0'
        assert m.relayRange is None

    def test_the_default_model_gives_its_own_after_a_restart_too(self, tmp_path):
        data = _frame(_cycle(1, 1500))
        model = XgbAdapter()
        model.fit(data=data, horizonSeconds=DAY)
        m = self._model(data, model)
        own, changes = rangeAround(10.0, model.missRange), rangeAround(10.0, changeRange(data, DAY))
        assert m._rangeAround(10.0) == own != changes
        path = str(tmp_path / 'XgbAdapter.joblib')
        model.save(path)
        m.stable = XgbAdapter()
        m.stable.load(path)
        assert m.forecastsWith() == 'XgbAdapter' and m._rangeAround(10.0) == own
        # Its misses are those of its own horizon.
        m.horizonSeconds = 2 * DAY
        assert m._rangeAround(10.0) == rangeAround(10.0, changeRange(data, 2 * DAY))
        # A file from before the range was saved: the changes.
        m.horizonSeconds = DAY
        saved = joblib.load(path)
        saved.pop('missRange')
        joblib.dump(saved, path)
        m.stable = XgbAdapter()
        m.stable.load(path)
        assert m.forecastsWith() == 'XgbAdapter' and m._rangeAround(10.0) == changes

    @pytest.mark.parametrize('name', ['ETSAdapter', 'NeighboursAdapter', 'TimesFmAdapter'])
    def test_every_extra_keeps_its_range_over_a_restart(self, name, tmp_path):
        adapter = getattr(engine_module, name)
        if adapter is None:
            pytest.skip(f'{name} is not in this image')
        path = str(tmp_path / f'{name}.joblib')
        for kept in (None, (-1.5, 2.5)):
            model = adapter(uid='a')
            model.missRange = kept
            assert model.save(path)
            again = adapter(uid='a')
            assert again.load(path) is not None or name == 'NeighboursAdapter'      # it has no weights here
            assert again.missRange == kept

    def test_a_chosen_adapter_that_passed_gives_the_range_of_its_check(self, monkeypatch, tmp_path):
        def check(model, data, horizon):
            model.missRange = (-1.0, 2.0)
            return True
        monkeypatch.setattr(engine_module, 'beatsLastValue', check)
        m = self._model(_frame(_walk(5, 100)), ETSAdapter(uid='a'))
        m.modelPath = lambda: str(tmp_path / 'ETSAdapter.joblib')
        m._checkStable()
        m.stable = ETSAdapter(uid='a')                      # each training makes it a new one
        assert m._rangeAround(10.0) == (9.0, 12.0)
        monkeypatch.setattr(engine_module, 'beatsLastValue', lambda *a: False)
        m._checkStable()
        assert m._checkedRange is None

    def test_an_extra_gives_the_range_of_its_check(self, monkeypatch, tmp_path):
        def check(model, data, horizon):
            model.missRange = (-1.0, 2.0)
            return True
        monkeypatch.setattr(engine_module, 'beatsLastValue', check)
        monkeypatch.setattr(engine_module, 'AUTO_EXTRAS', (ETSAdapter,))
        m = self._model(_frame(_walk(5, 100)), XgbAdapter())
        m.preferredAdapters = [XgbAdapter]
        m.modelPath = lambda: str(tmp_path / 'XgbAdapter.joblib')
        m._checkStable()
        assert m.forecastsWith() == 'ETSAdapter'
        assert m._rangeAround(10.0) == (9.0, 12.0)

    def test_a_range_that_fails_never_costs_the_forecast(self, monkeypatch):
        monkeypatch.setattr(engine_module, 'changeRange', lambda *a: 1 / 0)
        m = self._model(_frame(_walk(5, 100)))
        assert m.predictForRelay(_row('2026-01-05 04:00:01', 7.0)) == '7.0'
        assert m.relayRange is None and isinstance(m.stable, StarterAdapter)

    def test_a_stream_never_under_zero_has_no_range_there(self):
        values = np.abs(np.random.default_rng(4).normal(0, 10, 300))
        m = self._model(_frame(values))
        low, high = changeRange(m.data, DAY)
        assert m._rangeAround(1.0) == (0.0, 1.0 + high) and 1.0 + low < 0
        assert m._rangeAround(500.0) == (500.0 + low, 500.0 + high)
        assert m._rangeAround(-1.0) == (-1.0 + low, -1.0 + high)        # the forecast is never outside it
        values[7] = -0.5
        m = self._model(_frame(values))
        assert m._rangeAround(1.0) == rangeAround(1.0, changeRange(m.data, DAY)) and m._rangeAround(1.0)[0] < 0


class TestNoChoiceOfAdapter:

    def test_a_choice_once_saved_is_not_read(self, monkeypatch):
        from satorineuron import config
        monkeypatch.delenv('SATORI_ADAPTER', raising=False)
        monkeypatch.setattr(config, 'get', lambda *a, **k: {'engine': {'preferred_adapter': 'ets'}})
        assert engine_module._getPreferredAdapterSetting() == 'auto'
        assert engine_module.buildPreferredAdapters()[0] is XgbAdapter

    def test_development_names_one_in_the_environment(self, monkeypatch):
        monkeypatch.setenv('SATORI_ADAPTER', 'ets')
        assert engine_module.buildPreferredAdapters()[0] is ETSAdapter
        monkeypatch.setenv('SATORI_ADAPTER', 'no such')
        assert engine_module.buildPreferredAdapters()[0] is XgbAdapter
