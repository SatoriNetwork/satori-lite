"""Comprehensive tests for the heavy engine adapters.

Tests StarterAdapter, XgbAdapter, condition-based model switching,
and the full training pipeline with various data shapes and edge cases.
"""

import os
from types import SimpleNamespace
from unittest import mock
import pytest
import numpy as np
import pandas as pd

from satoriengine.veda import engine as engine_module
from satoriengine.veda.engine import StreamModel
from satoriengine.veda.adapters.starter.starter_model import StarterAdapter
from satoriengine.veda.adapters.xgboost import xgb as xgb_module
from satoriengine.veda.adapters.xgboost.xgb import XgbAdapter, XgbTreesAdapter
from satoriengine.veda.adapters.ets.ets_model import ETSAdapter
from satoriengine.veda.adapters.interface import ModelAdapter, TrainingResult, stepsAhead, beatsLastValue
from satoriengine.veda.adapters import interface as interface_module


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_df(values, freq='1h', start='2024-01-01', stream_id='test-stream'):
    """Build a DataFrame matching the heavy engine's expected format."""
    dates = pd.date_range(start=start, periods=len(values), freq=freq)
    return pd.DataFrame({
        'date_time': dates.astype(str),
        'value': values,
        'id': stream_id,
    })


def _linear_data(n, slope=1.0, intercept=0.0, noise=0.0, freq='1h'):
    """Generate linear trend data: y = slope*x + intercept + noise."""
    rng = np.random.default_rng(42)
    x = np.arange(n, dtype=float)
    values = slope * x + intercept + rng.normal(0, noise, n)
    return _make_df(values.tolist(), freq=freq)


def _sinusoidal_data(n, amplitude=10.0, period=24, offset=50.0, freq='1h'):
    """Generate sinusoidal data with known period."""
    x = np.arange(n, dtype=float)
    values = amplitude * np.sin(2 * np.pi * x / period) + offset
    return _make_df(values.tolist(), freq=freq)


def _constant_data(n, value=42.0, freq='1h'):
    return _make_df([value] * n, freq=freq)


def _spike_data(n, spike_idx, spike_val=1000.0, base=10.0, freq='1h'):
    """Mostly constant with a spike at spike_idx."""
    values = [base] * n
    values[spike_idx] = spike_val
    return _make_df(values, freq=freq)


# ===================================================================
# StarterAdapter tests
# ===================================================================

class TestStarterCondition:
    def test_small_data_returns_1(self):
        assert StarterAdapter.condition(data=[1, 2, 3]) == 1.0

    def test_exactly_10_returns_1(self):
        assert StarterAdapter.condition(data=list(range(10))) == 1.0

    def test_11_points_returns_0(self):
        assert StarterAdapter.condition(data=list(range(11))) == 0.0

    def test_low_ram_returns_1(self):
        assert StarterAdapter.condition(data=list(range(100)), availableRamGigs=0.01) == 1.0

    def test_enough_ram_big_data_returns_0(self):
        assert StarterAdapter.condition(data=list(range(50)), availableRamGigs=2.0) == 0.0

    def test_empty_data_returns_1(self):
        assert StarterAdapter.condition(data=[]) == 1.0


class TestStarterPrediction:
    def test_empty_data(self):
        adapter = StarterAdapter()
        result = adapter.predict(data=pd.DataFrame())
        assert result is not None
        assert result['pred'].iloc[0] == 0

    def test_none_data(self):
        adapter = StarterAdapter()
        result = adapter.predict(data=None)
        assert result['pred'].iloc[0] == 0

    def test_single_row(self):
        df = _make_df([99.5])
        adapter = StarterAdapter()
        result = adapter.predict(data=df)
        assert result['pred'].iloc[0] == pytest.approx(99.5)

    @pytest.mark.parametrize('values', [
        [10.0, 20.0], [10.0, 20.0, 30.0, 40.0], [0.0, 1.0, 2.0, 3.0, 4.0], [50.0, 40.0, 30.0, 20.0, -10.0],
        [7.0] * 8, list(np.arange(300.0))])
    @pytest.mark.parametrize('horizon', [None, 24 * 3600])
    def test_the_last_value_at_any_horizon(self, values, horizon):
        result = StarterAdapter().predict(data=_make_df(values), horizonSeconds=horizon)
        assert result['pred'].iloc[0] == values[-1]


class TestStarterFitAndCompare:
    def test_fit_returns_negative_status(self):
        adapter = StarterAdapter()
        result = adapter.fit(data=pd.DataFrame())
        assert result.status == -1
        assert result.model is adapter

    def test_compare_always_true(self):
        adapter = StarterAdapter()
        assert adapter.compare(None) is True
        assert adapter.compare(StarterAdapter()) is True

    def test_score_always_zero(self):
        adapter = StarterAdapter()
        assert adapter.score() == 0.0

    def test_save_returns_true(self):
        adapter = StarterAdapter()
        assert adapter.save('/tmp/fake') is True

    def test_load_returns_none(self):
        adapter = StarterAdapter()
        assert adapter.load('/tmp/nonexistent') is None


# ===================================================================
# XgbAdapter tests
# ===================================================================

class TestXgbCondition:
    def test_low_ram_returns_0(self):
        assert XgbAdapter.condition(data=list(range(50)), availableRamGigs=0.01) == 0

    def test_big_data_returns_1(self):
        assert XgbAdapter.condition(data=list(range(20)), availableRamGigs=2.0) == 1.0

    @pytest.mark.parametrize('n', [0, 2, 10])
    def test_enough_ram_returns_1_at_any_length(self, n):
        # the data floor is chooseAdapter's (TestAdapterSwitching)
        assert XgbAdapter.condition(data=list(range(n)), availableRamGigs=2.0, cpu=4) == 1.0


class TestXgbFitAndPredict:
    """Test XgbAdapter with real training on synthetic data."""

    def test_fit_linear_trend(self):
        data = _linear_data(500, slope=2.0, intercept=10.0)
        adapter = XgbAdapter()
        result = adapter.fit(data=data)
        assert result.status == 1
        assert adapter.model is not None

    def test_predict_after_fit(self):
        data = _linear_data(500, slope=2.0, intercept=10.0)
        adapter = XgbAdapter()
        adapter.fit(data=data)
        prediction = adapter.predict(data=data)
        assert prediction is not None
        assert 'pred' in prediction.columns
        assert len(prediction) == 1

    def test_predict_without_a_model_is_the_last_value(self):
        adapter = XgbAdapter()
        data = _linear_data(500)
        assert adapter.predict(data=data)['pred'].iloc[0] == data['value'].iloc[-1]
        assert adapter.predict(data=data.iloc[:0]) is None      # nothing to go on

    def test_fit_constant_data(self):
        data = _constant_data(500, value=100.0)
        adapter = XgbAdapter()
        adapter.fit(data=data)
        prediction = adapter.predict(data=data)
        assert prediction is not None
        # Constant data → prediction should be close to 100
        assert prediction['pred'].iloc[0] == pytest.approx(100.0, abs=5.0)

    def test_fit_sinusoidal_data(self):
        data = _sinusoidal_data(500, amplitude=10, period=24, offset=50)
        adapter = XgbAdapter()
        adapter.fit(data=data)
        prediction = adapter.predict(data=data)
        assert prediction is not None
        # Should be in a reasonable range around the offset
        assert 30.0 < prediction['pred'].iloc[0] < 70.0

    def test_fit_noisy_linear(self):
        data = _linear_data(500, slope=1.5, intercept=5.0, noise=2.0)
        adapter = XgbAdapter()
        adapter.fit(data=data)
        prediction = adapter.predict(data=data)
        assert prediction is not None
        # Last value is ~1.5*499+5=753.5, prediction should be in the ballpark
        pred_val = prediction['pred'].iloc[0]
        assert 740.0 < pred_val < 770.0

    def test_fit_negative_values(self):
        data = _linear_data(500, slope=-1.0, intercept=100.0)
        adapter = XgbAdapter()
        adapter.fit(data=data)
        prediction = adapter.predict(data=data)
        assert prediction is not None
        # Trend is downward; last value -399, prediction should be reasonable
        pred_val = prediction['pred'].iloc[0]
        assert pred_val < -390.0

    def test_fit_very_small_values(self):
        values = [1e-8 * i for i in range(500)]
        data = _make_df(values)
        adapter = XgbAdapter()
        adapter.fit(data=data)
        prediction = adapter.predict(data=data)
        assert prediction is not None

    def test_fit_very_large_values(self):
        values = [1e8 + i * 1e6 for i in range(500)]
        data = _make_df(values)
        adapter = XgbAdapter()
        adapter.fit(data=data)
        prediction = adapter.predict(data=data)
        assert prediction is not None

    def test_fit_with_spike(self):
        data = _spike_data(500, spike_idx=250, spike_val=1000.0, base=10.0)
        adapter = XgbAdapter()
        adapter.fit(data=data)
        prediction = adapter.predict(data=data)
        assert prediction is not None
        # Model should produce a finite prediction (spike is an outlier)
        assert prediction['pred'].iloc[0] < 1100.0


DAY = 24 * 3600


def _observed(times, values):
    """Observations at these times, as the engine holds them."""
    return pd.DataFrame({
        'date_time': pd.to_datetime(times, utc=True),
        'value': [float(v) for v in values],
        'id': [str(i) for i in range(len(values))]})


class TestXgbTarget:
    """With a horizon the target is what central judges a prediction against: the first value
    observed at or after the top of the value's clock hour plus the horizon."""

    def _targets(self, data, horizon=DAY):
        """{when a value was observed: the value its target is}, of the rows trained on."""
        adapter = XgbAdapter()
        adapter._manageData(data, horizon)
        rows = adapter._targetTimes.notna()
        levels = (adapter.dataset['tomorrow'] + adapter.dataset['value'])[rows]
        return dict(zip(adapter._rowTimes[rows], levels.round(6)))

    def test_hourly_is_the_value_24_rows_later(self):
        times = pd.date_range('2026-11-02 00:00:01', periods=60, freq='h', tz='UTC')
        got = self._targets(_observed(times, range(60)))
        assert got == {times[i]: i + 24 for i in range(36)}

    def test_hourly_off_the_grid_still_goes_by_the_time_observed(self):
        # Seconds that vary round the rows to a grid; the first one late in its hour shifts it.
        times = [pd.Timestamp('2026-11-02', tz='UTC') + pd.Timedelta(hours=i, seconds=(i * 7) % 40)
                 for i in range(60)]
        times[0] += pd.Timedelta(minutes=20)
        got = self._targets(_observed(times, range(60)))
        assert got == {times[i]: i + 24 for i in range(36)}

    def test_ten_minutes_is_the_first_value_of_the_same_hour_next_day(self):
        times = pd.date_range('2026-11-02 00:00:01', periods=6 * 40, freq='10min', tz='UTC')
        got = self._targets(_observed(times, range(len(times))))
        assert got[times[6 * 14]] == got[times[6 * 14 + 3]] == got[times[6 * 14 + 5]] == 6 * 38

    def test_daily_is_the_next_value(self):
        times = pd.date_range('2026-11-02 00:00:01', periods=12, freq='D', tz='UTC')
        assert self._targets(_observed(times, range(12))) == {times[i]: i + 1 for i in range(11)}

    def test_a_weekend_that_repeats_fridays_value_has_no_change(self):
        times = pd.date_range('2026-11-02 00:00:01', periods=14, freq='D', tz='UTC')    # a Monday
        values = [1, 2, 3, 4, 5, 5, 5, 6, 7, 8, 9, 9, 9, 10]
        got = self._targets(_observed(times, values))
        assert got[times[4]] == got[times[5]] == 5      # Friday and Saturday: no change
        assert got[times[6]] == 6                       # Sunday: Monday's

    def test_a_weekend_without_values_is_judged_by_mondays(self):
        days = pd.date_range('2026-11-02 00:00:01', periods=26, freq='D', tz='UTC')
        times = days[days.dayofweek < 5]
        got = self._targets(_observed(times, range(len(times))))
        assert got == {times[i]: i + 1 for i in range(len(times) - 1)}  # Friday: Monday's, no filled row

    def test_without_a_horizon_it_is_the_next_value(self):
        times = pd.date_range('2026-11-02 00:00:01', periods=30, freq='h', tz='UTC')
        assert self._targets(_observed(times, range(30)), None) == {times[i]: i + 1 for i in range(29)}


class TestXgbHorizon:

    def _data(self, n=500):
        times = pd.date_range('2026-11-02 00:00:01', periods=n, freq='h', tz='UTC')
        return _observed(times, [100 + 0.5 * i for i in range(n)])

    def test_each_period_is_forecast_from_answers_known_at_its_start(self):
        adapter, trained, real = XgbAdapter(), [], XgbAdapter._train

        def train(x, y, seed, kind):
            trained.append((kind, x.index))
            return real(x, y, seed, kind)
        with mock.patch.object(XgbAdapter, '_train', staticmethod(train)), \
                mock.patch.object(XgbAdapter, 'kinds', BOTH):
            assert adapter.fit(data=self._data(), horizonSeconds=DAY).status == 1
        # 476 values have an answer: the newest 238 in 5 periods for each model, then a fit
        # of the one used on them all.
        starts = [238, 286, 334, 382, 429]
        assert [(kind, len(rows)) for kind, rows in trained] == (
            [('xgboost', start - 23) for start in starts]
            + [('same time', start - 23) for start in starts] + [(adapter.kind, 476)])
        for start, (_, rows) in zip(starts + starts, trained):
            assert adapter._targetTimes[rows].max() <= adapter._rowTimes.iloc[start]

    def test_predicts_the_change_to_the_horizon(self):
        data = self._data()
        adapter = XgbAdapter()
        adapter.fit(data=data, horizonSeconds=DAY)
        forecast = adapter.predict(data=data, horizonSeconds=DAY)
        assert adapter.belowFloor is False              # a line: the last value is always 12 behind
        assert forecast['pred'].iloc[0] == pytest.approx(data['value'].iloc[-1] + 12, abs=1.5)
        assert forecast['date_time'].iloc[0] == data['date_time'].iloc[-1] + pd.Timedelta(days=1)

    def test_a_model_of_another_horizon_gives_the_last_value(self):
        data = self._data()
        adapter = XgbAdapter()
        adapter.fit(data=data, horizonSeconds=DAY)
        assert adapter.predict(data=data)['pred'].iloc[0] == data['value'].iloc[-1]
        adapter.fit(data=data)
        assert adapter.predict(data=data, horizonSeconds=DAY)['pred'].iloc[0] == data['value'].iloc[-1]

    @pytest.mark.parametrize('version', [None, 2, 3])
    def test_the_horizon_is_saved_and_an_older_file_refused(self, tmp_path, version):
        import joblib
        adapter = XgbAdapter()
        adapter.fit(data=self._data(), horizonSeconds=DAY)
        path = str(tmp_path / 'XgbAdapter.joblib')
        assert adapter.save(path)
        loaded = XgbAdapter()
        assert loaded.load(path) is not None and loaded.horizonSeconds == DAY
        joblib.dump({**joblib.load(path), 'schema_version': version}, path)
        old = XgbAdapter()
        assert old.load(path) is None and old.model is None

    def test_each_prediction_starts_from_the_value_observed(self):
        # A row kept from an earlier call stood in for the value observed since.
        data = self._data()
        adapter = XgbAdapter()
        adapter.fit(data=data)
        guessed = data.copy()
        guessed.loc[len(data) - 1, 'value'] = 999.0
        adapter.predict(data=guessed)
        adapter.predict(data=data)
        assert adapter._lastObservedValue == data['value'].iloc[-1]

    def test_too_little_to_train_on_is_no_model(self):
        # 423 values: 399 have an answer. Not a failure, which would be warned of at every turn.
        data, adapter = self._data(423), XgbAdapter()
        assert adapter.fit(data=data, horizonSeconds=DAY).status == 1
        assert adapter.model is None and adapter.compare(None) is False
        assert adapter.predict(data=data, horizonSeconds=DAY)['pred'].iloc[0] == data['value'].iloc[-1]
        adapter.fit(data=self._data(424), horizonSeconds=DAY)
        assert adapter.model is not None and adapter.compare(None) is True


class TestOtherAdaptersHorizon:

    def test_starter_gives_the_last_value(self):
        data = _linear_data(40, slope=3.0)
        assert StarterAdapter().predict(data=data, horizonSeconds=DAY)['pred'].iloc[0] == data['value'].iloc[-1]

    @pytest.mark.parametrize('freq, steps', [('10min', 144), ('1h', 24), ('6h', 4), ('1D', 1), ('3D', 1)])
    def test_steps_by_the_time_between_values(self, freq, steps):
        assert stepsAhead(_make_df([1.0] * 10, freq=freq), DAY) == steps
        assert stepsAhead(_make_df([1.0] * 10, freq=freq), None) == 1

    def test_ets_forecasts_every_step(self):
        cache = {'trend_kind': 'add', 'level': 10.0, 'trend': 2.0, 'phi': 0.5}
        assert ETSAdapter._forecastFromCache(cache) == 11.0
        assert ETSAdapter._forecastFromCache(cache, 3) == 10 + 2 * (0.5 + 0.25 + 0.125)

    def test_ets_gives_the_same_forecast_fresh_and_from_its_state(self):
        data = _linear_data(60, slope=2.0, noise=0.5)
        adapter = ETSAdapter()
        adapter._fitParams = {'trend': 'add', 'damped_trend': True, 'initialization_method': 'estimated'}
        fresh = adapter.predict(data=data, horizonSeconds=DAY)['pred'].iloc[0]
        assert adapter._cache is not None
        assert adapter.predict(data=data, horizonSeconds=DAY)['pred'].iloc[0] == pytest.approx(fresh, rel=1e-6)


class TestTimesFmHorizon:

    @pytest.mark.parametrize('freq, steps, stride', [('1h', 24, 1), ('10min', 72, 2), ('1min', 120, 12)])
    def test_a_fast_stream_is_thinned_to_the_steps_the_model_can_forecast(self, freq, steps, stride, monkeypatch):
        timesfm_adapter = pytest.importorskip('satoriengine.veda.adapters.timesfm.timesfm_adapter')
        asked = {}

        class Model:
            def forecast(self, horizon, inputs):
                asked.update(horizon=horizon, context=inputs[0])
                return np.arange(horizon, dtype=float).reshape(1, -1), None

        monkeypatch.setattr(timesfm_adapter.TimesFmAdapter, '_shared_model', Model())
        adapter = timesfm_adapter.TimesFmAdapter()
        adapter.contextLen = 100
        forecast = adapter.predict(data=_make_df(list(range(2000)), freq=freq), horizonSeconds=DAY)
        assert asked['horizon'] == steps <= timesfm_adapter.TIMESFM_MAX_HORIZON
        # From the last value, in steps: the values kept are stride apart.
        assert list(asked['context'][-2:]) == [-1, 0] and len(asked['context']) == 100
        assert forecast['pred'].iloc[0] == 1999 + (steps - 1) * stride     # the last step's

    @pytest.mark.parametrize('times, plus', [(1.0, 0.0), (1e-6, 0.0), (8e4, 0.0), (1.0, -500.0), (3.0, 7.0)])
    def test_moving_or_scaling_a_stream_does_the_same_to_its_forecast(self, times, plus, monkeypatch):
        timesfm_adapter = pytest.importorskip('satoriengine.veda.adapters.timesfm.timesfm_adapter')

        class Model:        # not linear: the mean of the squares, signed
            def forecast(self, horizon, inputs):
                x = inputs[0].astype(float)
                return np.full((1, horizon), np.mean(np.sign(x) * x * x) / 10), None

        monkeypatch.setattr(timesfm_adapter.TimesFmAdapter, '_shared_model', Model())
        adapter = timesfm_adapter.TimesFmAdapter()
        values = _temperature(4, 600)
        pred = adapter.predict(data=_hourly(values), horizonSeconds=DAY)['pred'].iloc[0]
        moved = adapter.predict(data=_hourly(values * times + plus), horizonSeconds=DAY)['pred'].iloc[0]
        assert pred != pytest.approx(values[-1])
        assert moved == pytest.approx(pred * times + plus, rel=1e-6, abs=1e-6 * abs(times))

    def test_a_copy_shares_the_model(self, monkeypatch):
        # The engine copies its adapter for every stream, and a copy of the model is about 1 GB.
        import copy
        timesfm_adapter = pytest.importorskip('satoriengine.veda.adapters.timesfm.timesfm_adapter')
        monkeypatch.setattr(timesfm_adapter.TimesFmAdapter, '_shared_model', [object()])
        adapter = timesfm_adapter.TimesFmAdapter()
        again = copy.deepcopy(adapter)
        assert again is not adapter and again.model is adapter.model and again.contextLen == 512

    def test_a_flat_stream_is_its_last_value(self, monkeypatch):
        timesfm_adapter = pytest.importorskip('satoriengine.veda.adapters.timesfm.timesfm_adapter')
        monkeypatch.setattr(
            timesfm_adapter.TimesFmAdapter, '_shared_model', SimpleNamespace(forecast=lambda **k: 1 / 0))  # never asked
        adapter = timesfm_adapter.TimesFmAdapter()
        assert adapter.predict(data=_hourly(np.full(400, -3.5)), horizonSeconds=DAY)['pred'].iloc[0] == -3.5


def _walk(seed, n=1000):
    """Random steps: nothing beats the last value."""
    return 100 + np.cumsum(np.random.default_rng(seed).normal(0, 1, n))


def _level(seed, n=1000):
    """Noise around a level: a forecast of the level beats the last value."""
    return 100 + np.random.default_rng(seed).normal(0, 1, n)


def _temperature(seed, n=1000):
    """A daily cycle, and a swing about it that returns to normal over a day or so. Below 0 too."""
    rng = np.random.default_rng(seed)
    swing = np.zeros(n)
    for i in range(1, n):
        swing[i] = 0.95 * swing[i - 1] + rng.normal(0, 1)
    return 2 + 6 * np.sin(2 * np.pi * np.arange(n) / 24) + swing


BOTH = ('xgboost', 'same time')


def _hourly(values):
    return _observed(
        pd.date_range('2026-01-01 00:00:01', periods=len(values), freq='h', tz='UTC'), values)


def _daily(values):
    return _observed(
        pd.date_range('2026-01-01 00:00:01', periods=len(values), freq='D', tz='UTC'), values)


class TestXgbVerdict:
    """The model is used only where it beat the last value on the stream's own past."""

    @pytest.mark.parametrize('error, wins, used', [
        (0.90, 4, True), (0.901, 5, False), (0.5, 3, False), (np.inf, 0, False)])
    def test_the_rule(self, error, wins, used):
        data, adapter = _hourly(_walk(1, 500)), XgbAdapter()
        with mock.patch.object(XgbAdapter, '_check', staticmethod(lambda *a, **k: (error, wins))):
            adapter.fit(data=data, horizonSeconds=DAY)
        assert adapter.belowFloor is not used
        pred = adapter.predict(data=data, horizonSeconds=DAY)['pred'].iloc[0]
        assert bool(pred != data['value'].iloc[-1]) == used

    def test_the_error_is_a_share_of_the_last_values(self):
        rows = pd.RangeIndex(500)
        x = pd.DataFrame({name: 0.0 for name in xgb_module._FEATURES}, index=rows)
        y = pd.Series(2.0, index=rows)
        times = pd.Series(pd.date_range('2026-01-01', periods=500, freq='h'), index=rows)
        half = SimpleNamespace(predict=lambda x: np.full(len(x), 0.25))
        with mock.patch.object(XgbAdapter, '_train', staticmethod(lambda x, y, seed, kind: (half, 4.0))):
            assert XgbAdapter._check(x, y, times, times, 0, 'same time') == (pytest.approx(0.5), 5)

    def test_only_the_same_time_model_is_on(self):
        adapter = XgbAdapter()
        with mock.patch.object(XgbAdapter, '_train', side_effect=XgbAdapter._train) as train:
            adapter.fit(data=_hourly(_temperature(1, 500)), horizonSeconds=DAY)
        assert XgbAdapter.kinds == ('same time',)
        assert {call.args[3] for call in train.call_args_list} == {'same time'} and train.call_count == 6
        assert adapter.kind == 'same time' and isinstance(adapter.model, xgb_module._SameTime)

    def test_the_same_time_model_goes_part_of_the_way_back(self):
        # The value is 4 over the same time on the days before, and a quarter of that goes in a day.
        x = pd.DataFrame({'over_same_time': [4.0, -8.0, 2.0, np.nan]})
        model, scale = XgbAdapter._train(x, pd.Series([-1.0, 2.0, -0.5, 9.0]), 0, 'same time')
        assert model.weight == pytest.approx(-0.25)
        assert list(model.predict(pd.DataFrame({'over_same_time': [8.0, np.nan]})) * scale) == pytest.approx([-2.0, 0.0])

    def test_of_the_two_that_pass_the_lower_error_is_used(self):
        data = _hourly(_walk(1, 500))
        for errors, kind, used in (({'xgboost': 0.9, 'same time': 0.8}, 'same time', True),
                                   ({'xgboost': 0.8, 'same time': 0.9}, 'xgboost', True),
                                   ({'xgboost': 0.8, 'same time': 0.97}, 'xgboost', True),
                                   ({'xgboost': 0.99, 'same time': 0.97}, 'same time', False)):
            adapter = XgbAdapter()
            with mock.patch.object(XgbAdapter, '_check', staticmethod(
                    lambda x, y, times, targets, seed, kind, misses: (errors[kind], 5))), \
                    mock.patch.object(XgbAdapter, 'kinds', BOTH):
                adapter.fit(data=data, horizonSeconds=DAY)
            assert (adapter.kind, adapter.belowFloor, adapter.modelError) == (kind, not used, errors[kind])

    def test_score_is_its_error_over_the_last_values(self):
        adapter = XgbAdapter()
        assert adapter.score() == np.inf                # untrained
        adapter.fit(data=_linear_data(500))
        assert adapter.score() == adapter.modelError < 0.2      # a line: the last value is always wrong

    @pytest.mark.parametrize('horizon', [DAY, None])
    def test_random_walks_keep_the_last_value(self, horizon):
        """Limits set before the run: at least 90% of 200 streams, an error on later values at most
        1% above the last value's, and none worse than 1.5 times it."""
        kept, ratios, ahead = 0, [], 24 if horizon else 1
        for seed in range(11000, 11200):   # new seeds (2026-12-02): the earlier sets were seen
            values = _walk(seed, 1300)
            adapter = XgbAdapter()
            adapter.fit(data=_hourly(values[:1000]), horizonSeconds=horizon)
            kept += adapter.belowFloor
            ratios.append(1.0 if adapter.belowFloor else _laterError(adapter, values, horizon, ahead))
        print(f'random walks, horizon {horizon}: {kept} of 200 keep the last value, '
              f'mean later error {np.mean(ratios):.4f}, worst {max(ratios):.4f}')
        assert kept >= 180
        assert np.mean(ratios) <= 1.01
        assert max(ratios) <= 1.5

    def test_a_clear_pattern_beats_the_last_value(self):
        """Limit set before the run: at most 0.93 of the last value's error on later values (0.90
        was at the edge of these models across three seed sets, tasks/todo.md 2026-12-02)."""
        ratios, used = [], 0
        for seed in range(12000, 12020):   # new seeds (2026-12-02): the earlier sets were seen
            values = _temperature(seed, 1300)
            adapter = XgbAdapter()
            adapter.fit(data=_hourly(values[:1000]), horizonSeconds=DAY)
            used += not adapter.belowFloor
            ratios.append(1.0 if adapter.belowFloor else _laterError(adapter, values, DAY, 24))
        print(f'clear pattern: {used} of 20 use the model, mean later error {np.mean(ratios):.4f}, '
              f'worst {max(ratios):.4f}')
        assert np.mean(ratios) <= 0.93


def _laterError(adapter, values, horizon, ahead):
    """The error over the last value's of forecasts every 7 hours of the values after the 1000
    it trained on."""
    error = last = 0.0
    for i in range(1000, len(values) - ahead, 7):
        pred = adapter.predict(
            data=_hourly(values[:i + 1]), horizonSeconds=horizon)['pred'].iloc[0]
        error += abs(pred - values[i + ahead])
        last += abs(values[i] - values[i + ahead])
    return error / last


class TestXgbAnyNumbers:
    """One engine for every numeric stream: no rules per kind of data."""

    SHAPES = {
        'walk': lambda n: _walk(5, n),
        'temperature': lambda n: _temperature(5, n),
        'zeros': lambda n: np.zeros(n),
        'flat': lambda n: np.full(n, -42.0),
        'mostly zero': lambda n: np.where(np.arange(n) % 17 == 0, 3.5, 0.0),
        'negative': lambda n: -500 + _walk(6, n) / 100,
        'tiny': lambda n: 1e-5 * np.exp(_walk(7, n) / 1000),
        'huge': lambda n: 8e4 + 500 * _walk(8, n),
        'jump': lambda n: np.where(np.arange(n) < n * 0.8, 1.0, 1000.0),
        'spike': lambda n: np.where(np.arange(n) == n // 2, 1e9, 1.0)}
    TIMES = {
        '10 minutes': lambda: pd.date_range('2026-01-01', periods=700, freq='10min', tz='UTC'),
        'hourly': lambda: pd.date_range('2026-01-01', periods=700, freq='h', tz='UTC'),
        'daily': lambda: pd.date_range('2024-01-01', periods=700, freq='D', tz='UTC'),
        'gaps': lambda: pd.date_range('2026-01-01', periods=900, freq='h', tz='UTC')[
            np.r_[0:200, 260:500, 505:560, 600:800]],
        'no weekends': lambda: (lambda days: days[days.dayofweek < 5])(
            pd.date_range('2024-01-01', periods=700, freq='D', tz='UTC'))}

    @pytest.mark.parametrize('kinds', [('same time',), ('xgboost',)])
    @pytest.mark.parametrize('horizon', [DAY, None])
    @pytest.mark.parametrize('times', TIMES)
    @pytest.mark.parametrize('shape', SHAPES)
    def test_always_a_finite_forecast(self, shape, times, horizon, kinds, monkeypatch):
        monkeypatch.setattr(XgbAdapter, 'kinds', kinds)    # the one that is on, and the one kept
        when = self.TIMES[times]() + pd.Timedelta(seconds=40)
        values = self.SHAPES[shape](len(when))
        data, adapter = _observed(when, values), XgbAdapter()
        assert adapter.fit(data=data, horizonSeconds=horizon).status == 1
        assert adapter.model is not None
        for belowFloor in (adapter.belowFloor, False):  # its verdict, then the model itself
            adapter.belowFloor = belowFloor
            pred = adapter.predict(data=data, horizonSeconds=horizon)['pred'].iloc[0]
            assert np.isfinite(pred)
        if np.ptp(values) == 0:
            assert pred == pytest.approx(values[-1], abs=1e-9)

    @pytest.mark.parametrize('kinds', [('same time',), ('xgboost',)])
    @pytest.mark.parametrize('times, plus', [
        (1.0, 1000.0), (1.0, -500.0), (1e-5, 0.0), (8e4, 0.0), (3.0, -20.0)])
    def test_moving_or_scaling_a_stream_does_the_same_to_its_forecast(self, times, plus, kinds, monkeypatch):
        """Limit set before the first run: within 1% of the average change."""
        monkeypatch.setattr(XgbAdapter, 'kinds', kinds)

        def forecast(values):
            data, adapter = _hourly(values), XgbAdapter()
            adapter.fit(data=data, horizonSeconds=DAY)
            verdict, adapter.belowFloor = adapter.belowFloor, False
            return (adapter.predict(data=data, horizonSeconds=DAY)['pred'].iloc[0],
                    verdict, adapter.scale)
        values = _temperature(9)
        pred, verdict, scale = forecast(values)
        moved, movedVerdict, _ = forecast(values * times + plus)
        assert movedVerdict == verdict
        assert abs(moved - (pred * times + plus)) <= 0.01 * scale * times
        assert abs(pred - values[-1]) > 0.01 * scale    # the model does say something

    def test_later_values_change_nothing_before_them(self):
        values = _temperature(11, 700)
        changed = values.copy()
        changed[600:] += 1000
        frames = []
        for v in (values, changed):
            adapter = XgbAdapter()
            adapter._manageData(_hourly(v), DAY)
            frames.append((adapter.dataset, adapter._targetTimes))
        (a, at), (b, bt) = frames
        pd.testing.assert_frame_equal(
            a[xgb_module._FEATURES].iloc[:600], b[xgb_module._FEATURES].iloc[:600])
        pd.testing.assert_series_equal(a['tomorrow'].iloc[:576], b['tomorrow'].iloc[:576])
        pd.testing.assert_series_equal(at, bt)


class TestXgbTrainsEachTurn:
    """A training turn checks and trains anew, with no rule to wait for enough new values
    (tasks/todo.md, 2026-12-02). A stream has a turn for each new value (TestATurnForEachNewValue)."""

    def test_the_newest_fit_replaces_the_one_before(self):
        data, pilot = _hourly(_walk(2, 600)), XgbAdapter()
        assert pilot.compare(XgbAdapter()) is False     # untrained
        pilot.fit(data=data[:500], horizonSeconds=DAY)
        for other in (None, StarterAdapter(), XgbAdapter(), pilot):
            assert pilot.compare(other) is True
        pilot.fit(data=data[:300], horizonSeconds=DAY)  # too few values now: no model
        assert pilot.model is None and pilot.compare(None) is False

    def test_a_fit_for_another_horizon_replaces_the_model(self):
        data, adapter = _hourly(_walk(2, 500)), XgbAdapter()
        adapter.fit(data=data, horizonSeconds=DAY)
        adapter.fit(data=data)
        assert adapter.horizonSeconds is None

    @pytest.mark.parametrize('freq, horizon', [('1h', 3600), ('1h', 3 * 3600), ('3h', 3 * 3600), ('10min', 3600)])
    def test_a_games_own_horizon_is_what_the_model_aims_at(self, freq, horizon):
        # A game says how far ahead a prediction is judged (central's games.py); the daily game: DAY.
        data, adapter = _make_df(_temperature(3, 500), freq=freq), XgbAdapter()
        adapter.fit(data=data, horizonSeconds=DAY)
        last = float(data['value'].iloc[-1])
        # Trained for the daily game: not used for another horizon, the last value stands in.
        assert adapter.predict(data=data, horizonSeconds=horizon)['pred'].iloc[0] == last
        adapter.fit(data=data, horizonSeconds=horizon)
        assert adapter.horizonSeconds == horizon and adapter.model is not None
        adapter.belowFloor = False      # whatever the check said: the forecast is the model's
        forecast = adapter.predict(data=data, horizonSeconds=horizon)
        ahead = forecast['date_time'].iloc[0] - pd.Timestamp(adapter.dataset.index[-1])
        assert ahead == pd.Timedelta(seconds=horizon)
        assert np.isfinite(forecast['pred'].iloc[0]) and forecast['pred'].iloc[0] != last
        # And back: this horizon's model is not used for the daily game's.
        assert adapter.predict(data=data, horizonSeconds=DAY)['pred'].iloc[0] == last

    @pytest.mark.parametrize('belowFloor', [True, False])
    def test_a_restart_keeps_the_verdict_and_the_forecast(self, tmp_path, belowFloor):
        data, adapter = _hourly(_temperature(3, 500)), XgbAdapter()
        adapter.fit(data=data, horizonSeconds=DAY)
        adapter.belowFloor = belowFloor
        path = str(tmp_path / 'XgbAdapter.joblib')
        assert adapter.save(path)
        loaded = XgbAdapter()
        assert loaded.load(path) is not None
        for name in XgbAdapter._SAVED:
            assert getattr(loaded, name) == getattr(adapter, name), name
        assert (loaded.predict(data=data, horizonSeconds=DAY)['pred'].iloc[0]
                == pytest.approx(adapter.predict(data=data, horizonSeconds=DAY)['pred'].iloc[0]))


class TestXgbSaveLoad:
    def test_save_and_load_roundtrip(self, tmp_path):
        data = _linear_data(500)
        adapter = XgbAdapter()
        adapter.fit(data=data)
        prediction_before = adapter.predict(data=data)

        model_path = str(tmp_path / 'model.joblib')
        assert adapter.save(model_path) is True

        loaded = XgbAdapter()
        loaded.load(model_path)
        assert loaded.model is not None

    def test_load_nonexistent_returns_none(self):
        adapter = XgbAdapter()
        result = adapter.load('/tmp/does_not_exist_12345.joblib')
        assert result is None

    def test_save_creates_directory(self, tmp_path):
        data = _linear_data(500)
        adapter = XgbAdapter()
        adapter.fit(data=data)
        model_path = str(tmp_path / 'subdir' / 'model.joblib')
        assert adapter.save(model_path) is True
        assert os.path.isfile(model_path)

    def test_loaded_model_predicts_same(self, tmp_path):
        data = _linear_data(500)
        adapter = XgbAdapter()
        adapter.fit(data=data)
        pred_before = adapter.predict(data=data)['pred'].iloc[0]

        model_path = str(tmp_path / 'model.joblib')
        adapter.save(model_path)

        loaded = XgbAdapter()
        loaded.load(model_path)
        pred_after = loaded.predict(data=data)['pred'].iloc[0]

        assert pred_before == pytest.approx(pred_after, rel=1e-5)


# ===================================================================
# Adapter switching (condition-based model selection)
# ===================================================================

class _Told(ModelAdapter):
    """Forecasts what it is told: the answer to the value it is given, less `off` of the way back to it."""

    def __init__(self, answers, off=0.0):
        super().__init__()
        self.answers, self.off, self.seen = answers, off, []

    def predict(self, data, horizonSeconds=None, **kwargs):
        last = data['value'].iloc[-1]
        self.seen.append(len(data))
        answer = self.answers[data['date_time'].iloc[-1]]
        return pd.DataFrame({'pred': [answer + self.off * (last - answer)]})


class _Cached(_Told):
    """Forecasts the answer only from a fit on exactly the values it is asked about, as an ETS whose cached state
    ends where its fit did; after any other fit (or none) it is 50 off, as a cache extended over the values that
    came after it would be. Keeps its fits."""

    def __init__(self, answers):
        super().__init__(answers)
        self.fitted, self.fits = None, []

    def fit(self, data, horizonSeconds=None, **kwargs):
        self.fitted = len(data)
        self.fits.append((len(data), horizonSeconds))
        return TrainingResult(1, self)

    def predict(self, data, horizonSeconds=None, **kwargs):
        out = super().predict(data, horizonSeconds)
        return out if self.fitted == len(data) else out + 50


class TestCheckAgainstTheLastValue:
    """interface.beatsLastValue: for an adapter that does not check itself (ETS, TimesFM)."""

    @staticmethod
    def _answers(data, horizon):
        """What each value's forecast is judged against, by the time of the value."""
        times, values = data['date_time'], data['value'].to_numpy()
        at = (np.arange(1, len(data) + 1) if horizon is None
              else times.searchsorted(times.dt.floor('h') + pd.Timedelta(seconds=horizon)))
        return {times.iloc[i]: values[at[i]] for i in range(len(data)) if at[i] < len(data)}

    @pytest.mark.parametrize('horizon', [DAY, None])
    def test_forty_forecasts_each_from_the_past_alone_over_the_newest_half(self, horizon):
        data = _hourly(_walk(3, 1000))
        model = _Told(self._answers(data, horizon))
        assert beatsLastValue(model, data, horizon) is True
        answered = 1000 - (24 if horizon else 1)
        assert len(model.seen) == 40 and len(set(model.seen)) == 40
        assert min(model.seen) == answered // 2 + 1 and max(model.seen) == answered    # rows, not indexes

    @pytest.mark.parametrize('off, passes', [(0.0, True), (0.85, True), (0.95, False), (1.0, False), (1.5, False)])
    def test_the_rule_is_the_defaults(self, off, passes):
        # off 0.85: 85% of the last value's error in every period. 0.95: better, but not by enough.
        data = _hourly(_walk(4, 1000))
        assert beatsLastValue(_Told(self._answers(data, DAY), off), data, DAY) is passes

    def test_better_in_too_few_periods_is_not_enough(self):
        data = _hourly(_walk(5, 1000))
        answers = self._answers(data, DAY)
        picked = sorted(answers)[len(answers) // 2:]

        class TwoPeriods(_Told):        # exact in the first 2 of the 5 periods, the last value after
            def predict(self, data, horizonSeconds=None, **kwargs):
                self.off = 0.0 if data['date_time'].iloc[-1] < picked[int(len(picked) * 0.4)] else 1.0
                return super().predict(data, horizonSeconds)
        assert beatsLastValue(TwoPeriods(answers), data, DAY) is False

    def test_from_400_answered_values_the_forecasts_are_spread_over_the_newest_half(self):
        data = _hourly(_walk(6, 423))           # 399 have an answer a day on: the check of a short stream
        model = _Told(self._answers(data, DAY))
        assert beatsLastValue(model, data, DAY) is True and model.seen == list(range(360, 400))
        data = _hourly(_walk(6, 424))           # 400
        model = _Told(self._answers(data, DAY))
        assert beatsLastValue(model, data, DAY) is True and len(model.seen) == 40
        assert model.seen[0] == 201 and model.seen[-1] == 400       # over the newest half: 201 to 400

    def test_from_400_answered_values_no_forecast_is_refitted(self):
        data = _daily(_walk(6, 401))            # 400 have an answer: the long check keeps the model's own state
        model = _Cached(self._answers(data, None))
        assert beatsLastValue(model, data, None) is False       # (a forecast not from its own fit is 50 off)
        assert model.fits == [] and len(model.seen) == 40

    def test_a_forecast_is_made_from_at_most_the_last_5000_values(self):
        data = _hourly(_walk(9, 12000))
        model = _Told(self._answers(data, DAY))
        assert beatsLastValue(model, data, DAY) is True
        assert max(model.seen) == 5000 and len(model.seen) == 40

    def test_a_forecast_that_is_not_a_number_fails_it(self):
        data = _hourly(_walk(7, 1000))
        answers = self._answers(data, DAY)

        class OnceNan(_Told):
            def predict(self, data, horizonSeconds=None, **kwargs):
                out = super().predict(data, horizonSeconds)
                return out if len(self.seen) != 7 else pd.DataFrame({'pred': [float('nan')]})
        assert beatsLastValue(OnceNan(answers), data, DAY) is False

    def test_the_real_ets_fails_it_on_a_random_walk(self):
        data = _hourly(_walk(8, 1000))
        adapter = ETSAdapter()
        adapter.fit(data=data)
        assert beatsLastValue(adapter, data, DAY) is False


class _WinsOn(_Told):
    """The answer at the times in `exact` (a win there) and the last value at every other (a tie, no win)."""

    def __init__(self, answers, exact):
        super().__init__(answers)
        self.exact = exact

    def predict(self, data, horizonSeconds=None, **kwargs):
        self.seen.append(len(data))
        now = data['date_time'].iloc[-1]
        return pd.DataFrame({'pred': [self.answers[now] if now in self.exact else data['value'].iloc[-1]]})


class TestCheckOnAShortStream:
    """interface.beatsLastValue under 400 answered values (design /tmp/owner-satori/short-series-design.md, section 2):
    from 30 values (SHORT_MIN_VALUES), each forecast from at least 5 values, the newest 40 of them at most, and a
    forecast is used where its error is at most 0.90 of the last value's and lower on at least 60 percent of them."""

    @staticmethod
    def _answers(data):
        return TestCheckAgainstTheLastValue._answers(data, None)

    @pytest.mark.parametrize('values, passes', [(5, False), (28, False), (29, False), (30, True), (31, True)])
    def test_under_30_values_the_last_value_stays_and_no_forecast_is_asked(self, values, passes):
        data = _daily(_walk(4, values))
        model = _Told(self._answers(data))      # exact: it would pass
        assert beatsLastValue(model, data, None) is passes
        assert bool(model.seen) is passes

    @pytest.mark.parametrize('values, passes', [(52, False), (53, True)])
    def test_with_a_horizon_the_floor_is_the_same_count_of_answered_values(self, values, passes):
        data = _hourly(_walk(4, values))        # 24 of them have no answer a day on: 28 and 29 do
        model = _Told(TestCheckAgainstTheLastValue._answers(data, DAY))
        assert beatsLastValue(model, data, DAY) is passes

    @pytest.mark.parametrize('values, forecasts', [(30, 25), (44, 39), (45, 40), (100, 40), (399, 40)])
    def test_each_forecast_is_from_at_least_5_values_the_newest_40_at_most_and_from_the_past_alone(self, values, forecasts):
        data = _daily(_walk(4, values))
        model = _Told(self._answers(data))
        assert beatsLastValue(model, data, None) is True
        assert model.seen == list(range(values - forecasts, values))    # from 5 values up to the last but one's answer

    @pytest.mark.parametrize('values, forecasts', [(30, 25), (100, 40), (399, 40)])
    @pytest.mark.parametrize('fitted_first', [True, False])
    def test_each_forecast_is_what_a_live_turn_makes_from_its_values_a_fit_on_them_and_then_its_forecast(
            self, values, forecasts, fitted_first):
        # Not the cache of an earlier forecast: ETS extends one by up to 16 values, so one origin's forecast would
        # depend on the one before it, and a live turn fits anew on every new value.
        data = _daily(_walk(4, values))
        model = _Cached(self._answers(data))
        if fitted_first:
            model.fit(data)                     # the check is given a model fitted on all the values
        assert beatsLastValue(model, data, None) is True
        assert model.fits[fitted_first:] == [(n, None) for n in range(values - forecasts, values)]

    def test_each_is_fitted_at_the_horizon_a_live_turn_fits_at(self):
        data = _hourly(_walk(4, 124))           # 100 have an answer a day on; the newest 40 are checked
        model = _Cached(TestCheckAgainstTheLastValue._answers(data, DAY))
        assert beatsLastValue(model, data, DAY) is True
        assert model.fits == [(n, DAY) for n in range(61, 101)]

    @pytest.mark.parametrize('values', [30, 100])
    @pytest.mark.parametrize('fitted_first', [True, False])
    def test_the_real_ets_forecasts_each_origin_as_a_fresh_fit_on_its_values_would(self, values, fitted_first):
        made = []

        class Spy(ETSAdapter):
            def predict(self, data, horizonSeconds=None, **kwargs):
                out = super().predict(data, horizonSeconds, **kwargs)
                made.append((len(data), float(out['pred'].iloc[0])))
                return out
        data = _daily(_level(3, values) + np.arange(values) % 7)
        spy = Spy()
        if fitted_first:
            spy.fit(data=data)
        beatsLastValue(spy, data, None)
        assert [n for n, _ in made] == list(range(values - min(40, values - 5), values))
        for n, forecast in made:
            fresh = ETSAdapter()
            fresh.fit(data=data.iloc[:n])
            assert forecast == fresh.predict(data=data.iloc[:n])['pred'].iloc[0], n

    @pytest.mark.parametrize('values, wins, passes', [
        (30, 14, False), (30, 15, True), (30, 25, True), (45, 23, False), (45, 24, True), (100, 23, False), (100, 24, True),
        # 60 percent is not a whole number: of 26 forecasts 15.6 (16 wins needed), of 39 forecasts 23.4 (24)
        (31, 15, False), (31, 16, True), (44, 23, False), (44, 24, True)])
    def test_it_must_win_on_60_percent_of_them_in_whole_numbers_and_a_tie_is_no_win(self, values, wins, passes):
        data = _daily(_walk(5, values))
        forecasts = min(40, values - 5)
        origins = data['date_time'].iloc[values - 1 - forecasts:values - 1]
        exact = set(origins.sample(wins, random_state=1))
        model = _WinsOn(self._answers(data), exact)
        assert len(model.exact) == wins
        # (the error is far under 0.90 of the last value's: only the share decides)
        assert beatsLastValue(model, data, None) is passes

    @pytest.mark.parametrize('off, passes', [(0.0, True), (0.85, True), (0.95, False), (1.0, False), (1.5, False)])
    def test_the_error_must_be_at_most_90_percent_of_the_last_values(self, off, passes):
        data = _daily(_walk(6, 45))             # it wins everywhere at off < 1: only the error decides
        assert beatsLastValue(_Told(self._answers(data), off), data, None) is passes

    def test_a_forecast_that_is_not_a_number_fails_it(self):
        data = _daily(_walk(7, 60))
        answers = self._answers(data)

        class OnceNan(_Told):
            def predict(self, data, horizonSeconds=None, **kwargs):
                out = super().predict(data, horizonSeconds)
                return out if len(self.seen) != 7 else pd.DataFrame({'pred': [float('nan')]})
        assert beatsLastValue(OnceNan(answers), data, None) is False

    @pytest.mark.parametrize('values', [30, 100])
    def test_the_real_ets_beats_the_last_value_on_noise_around_a_level_and_not_on_a_random_walk(self, values):
        for data, passes in ((_daily(_level(3, values)), True), (_daily(_walk(3, values)), False)):
            adapter = ETSAdapter()
            adapter.fit(data=data)
            assert beatsLastValue(adapter, data, None) is passes


class TestAShortStreamTriesEts:
    """StreamModel on Automatic, under 400 values, as a neuron that restarts finds it (the stable model is a copy of
    the default model, which has none under 400 values): the real ETS forecasts once it has beaten the last value
    on the stream's own past, and the last value otherwise."""

    @pytest.fixture(autouse=True)
    def _ets_alone_in_a_temporary_folder(self, tmp_path, monkeypatch):
        monkeypatch.setattr(StreamModel, 'modelPath', lambda m: str(tmp_path / f'{m.adapter.__name__}.joblib'))
        monkeypatch.setattr(engine_module, 'AUTO_EXTRAS', [ETSAdapter])

    @staticmethod
    def _stream(values, turn=True):
        import threading
        m = StreamModel.__new__(StreamModel)
        m._modelLock = threading.RLock()
        m.streamUuid = m.predictionStreamUuid = 'short-uuid'
        m.horizonSeconds, m.cpu, m.failedAdapters = None, 4, []
        m.preferredAdapters = m.defaultAdapters = [XgbAdapter, StarterAdapter]
        data = _daily(values)
        m.storage = SimpleNamespace(getStreamDataForEngine=lambda uuid: data)
        m.initializeFromServer()
        if turn:
            m._single_training_iteration()
        return m

    @staticmethod
    def _forecast(m):
        return m._runForecast(m.stable)['pred'].iloc[0]

    @pytest.mark.parametrize('values', [30, 45, 100])
    def test_noise_around_a_level_is_forecast_by_ets_and_over_a_restart(self, values):
        m = self._stream(_level(3, values))
        assert isinstance(m.stable, XgbAdapter) and m.stable.model is None
        assert type(m.extra) is ETSAdapter and m.forecastsWith() == 'ETSAdapter'
        forecast = self._forecast(m)
        assert forecast != m.data['value'].iloc[-1] and forecast == m.extra.predict(data=m.data)['pred'].iloc[0]
        again = self._stream(_level(3, values), turn=False)         # the neuron restarts
        assert again.forecastsWith() == 'ETSAdapter' and self._forecast(again) == forecast

    @pytest.mark.parametrize('values', [29, 20, 10])
    def test_under_30_values_the_forecast_is_the_last_value(self, values):
        m = self._stream(_level(3, values))
        assert m.extra is None and m.forecastsWith() is None
        assert self._forecast(m) == m.data['value'].iloc[-1]

    @pytest.mark.parametrize('values', [30, 100])
    def test_a_random_walk_keeps_the_last_value(self, values):
        m = self._stream(_walk(3, values))
        assert m.extra is None and m.forecastsWith() is None
        assert self._forecast(m) == m.data['value'].iloc[-1]


class TestAShortStreamThatGrowsLive:
    """A stream that starts under MIN_OBSERVATIONS_FOR_TRAINED_MODEL is on a StarterAdapter, and grows by ingestion with
    no restart: the live path must give what a restart gives (a stable model that is the default model with none under
    400 values), so the extras are tried at each turn and ETS forecasts from the 30th value."""

    @pytest.fixture(autouse=True)
    def _ets_alone_in_a_temporary_folder(self, tmp_path, monkeypatch):
        monkeypatch.setattr(StreamModel, 'modelPath', lambda m: str(tmp_path / f'{m.adapter.__name__}.joblib'))
        monkeypatch.setattr(engine_module, 'AUTO_EXTRAS', [ETSAdapter])
        monkeypatch.setattr(StreamModel, 'run_forever', lambda m: setattr(m, '_queued', True))   # no real queue

    @staticmethod
    def _stream(values, start):
        """A stream that has `start` of its values when the neuron starts. Returns it and a function that ingests the
        next value and runs the turn the queue worker would run (once it is queued)."""
        import threading
        m = StreamModel.__new__(StreamModel)
        m._modelLock = threading.RLock()
        m.streamUuid = m.predictionStreamUuid = 'live-uuid'
        m.horizonSeconds, m.cpu, m.failedAdapters = None, 4, []
        m.preferredAdapters = m.defaultAdapters = [XgbAdapter, StarterAdapter]
        everything = _daily(values)
        stored = {'rows': everything.iloc[:start]}
        m.storage = SimpleNamespace(
            getStreamDataForEngine=lambda uuid: stored['rows'],
            storeStreamData=lambda uuid, frame: len(frame))
        m.initializeFromServer()

        def ingestNext():
            m._ingestData(everything.iloc[len(m.data):len(m.data) + 1])
            if m._queued:
                m._single_training_iteration()
        return m, ingestNext

    @staticmethod
    def _forecast(m):
        return m._runForecast(m.stable)['pred'].iloc[0]

    def test_a_stream_that_starts_with_5_values_gets_ets_at_30_with_no_restart(self):
        values = _level(3, 40)
        m, ingestNext = self._stream(values, start=5)
        assert type(m.stable) is StarterAdapter and m.adapter is StarterAdapter and not m._queued
        while len(m.data) < 29:
            ingestNext()
            # no forecast changes at the switch (10 values), nor before the 30th value
            assert m.extra is None and m.forecastsWith() is None
            assert self._forecast(m) == m.data['value'].iloc[-1]
        assert m._queued and m.adapter is XgbAdapter
        assert type(m.stable) is XgbAdapter and m.stable.model is None
        ingestNext()
        assert len(m.data) == 30
        assert type(m.extra) is ETSAdapter and m.forecastsWith() == 'ETSAdapter'
        forecast = self._forecast(m)
        assert forecast != m.data['value'].iloc[-1] and forecast == m.extra.predict(data=m.data)['pred'].iloc[0]
        while len(m.data) < 40:
            ingestNext()
            assert type(m.extra) is ETSAdapter and m.forecastsWith() == 'ETSAdapter'

    def test_the_live_path_gives_what_a_restart_gives(self):
        values = _level(3, 40)
        m, ingestNext = self._stream(values, start=5)
        while len(m.data) < 40:
            ingestNext()
        again, _ = self._stream(values, start=40)                    # the neuron restarts
        assert again.forecastsWith() == m.forecastsWith() == 'ETSAdapter'
        assert self._forecast(again) == self._forecast(m)

    def test_a_random_walk_grown_live_keeps_the_last_value(self):
        m, ingestNext = self._stream(_walk(3, 40), start=5)
        while len(m.data) < 40:
            ingestNext()
        assert type(m.stable) is XgbAdapter and m.extra is None and m.forecastsWith() is None
        assert self._forecast(m) == m.data['value'].iloc[-1]


class TestTheEngineChecksAChosenAdapter:
    """StreamModel: an adapter that does not check itself is used only once it has passed."""

    @pytest.fixture(autouse=True)
    def _models_in_a_temporary_folder(self, tmp_path, monkeypatch):
        self.folder = tmp_path
        monkeypatch.setattr(StreamModel, 'modelPath', lambda m: str(tmp_path / f'{m.adapter.__name__}.joblib'))

    def _model(self, stable, values=None):
        import threading
        m = StreamModel.__new__(StreamModel)
        m._modelLock = threading.RLock()
        m.streamUuid, m.horizonSeconds, m.adapter = 'check-uuid', DAY, _Told
        m.preferredAdapters = [_Told, XgbAdapter, StarterAdapter]      # _Told chosen in Settings
        m.data = _hourly(_walk(9, 1000) if values is None else values)
        m.stable = stable
        return m

    def _told(self, m, off=0.0):
        return _Told(TestCheckAgainstTheLastValue._answers(m.data, DAY), off)

    def test_until_it_has_passed_the_stream_gives_the_last_value(self):
        m = self._model(None)
        m.stable = _Told({m.data['date_time'].iloc[-1]: 42.0})
        last = m.data['value'].iloc[-1]
        assert m._runForecast(m.stable)['pred'].iloc[0] == last
        m._passedCheck = StarterAdapter                 # another adapter passed, not this one
        assert m._runForecast(m.stable)['pred'].iloc[0] == last
        m._passedCheck = _Told
        assert m._runForecast(m.stable)['pred'].iloc[0] == 42.0

    def test_a_chosen_adapter_that_is_still_loading_keeps_its_verdict_and_is_checked_at_the_next_turn(self, monkeypatch):
        m = self._model(None)
        m.stable = self._told(m, off=1.2)               # it would fail the check
        m._passedCheck = _Told                          # the verdict from before the restart
        monkeypatch.setattr(_Told, 'readiness', classmethod(lambda cls: None))
        assert m._checkStable() is False and m._passedCheck is _Told and m.stable.seen == []
        monkeypatch.setattr(_Told, 'readiness', classmethod(lambda cls: True))
        assert m._checkStable() is not False and m._passedCheck is None

    def test_adapters_that_check_themselves_are_not_checked_again(self):
        assert XgbAdapter.checksItself and XgbTreesAdapter.checksItself and StarterAdapter.checksItself
        assert not ETSAdapter.checksItself and not ModelAdapter.checksItself
        m = self._model(XgbAdapter())
        with mock.patch('satoriengine.veda.engine.beatsLastValue', side_effect=AssertionError):
            m._checkStable()
        assert m._passedCheck is None

    @pytest.mark.parametrize('off, passed', [(0.0, True), (1.2, False)])
    def test_the_check_sets_the_verdict_and_leaves_the_stable_model_alone(self, off, passed):
        m = self._model(None)
        m.stable = self._told(m, off)
        m._passedCheck = None if passed else _Told      # a verdict is replaced either way
        m._checkStable()
        assert m._passedCheck is (_Told if passed else None)
        assert m.stable.seen == []                      # the forecasts were a copy's

    def test_the_verdict_is_kept_over_a_restart(self):
        m = self._model(None)
        m.stable = self._told(m)
        m._checkStable()
        assert (self.folder / '_Told.passed').is_file()
        again = StreamModel.__new__(StreamModel)        # the neuron restarts
        again.streamUuid, again.storage = 'check-uuid', SimpleNamespace(
            getStreamDataForEngine=lambda uuid: m.data)
        again.chooseAdapter = lambda inplace=False: _Told
        with mock.patch.object(_Told, '__init__', lambda self, **kwargs: ModelAdapter.__init__(self)), \
                mock.patch.object(_Told, 'load', lambda self, path: None, create=True):
            again.initializeFromServer()
        assert again._passedCheck is _Told
        m.stable.off = 1.2                              # it stops beating the last value
        m._checkStable()
        assert m._passedCheck is None and not (self.folder / '_Told.passed').exists()

    def test_a_check_that_raises_gives_the_last_value(self):
        m = self._model(None)
        m.stable, m._passedCheck = _Told({}), _Told     # no answers: a KeyError in every forecast
        m._checkStable()
        assert m._passedCheck is None

    def test_the_page_is_told_what_forecasts_a_stream(self):
        m = self._model(None)
        assert m.forecastsWith() is None                # no model
        m.stable = StarterAdapter()
        assert m.forecastsWith() is None                # the last value
        m.stable = self._told(m)
        assert m.forecastsWith() is None                # not checked yet, no default model yet
        m._passedCheck = _Told
        assert m.forecastsWith() == '_Told'
        m.stable = XgbAdapter()
        assert m.forecastsWith() is None                # not trained
        m.stable.model, m.stable.belowFloor = object(), True
        assert m.forecastsWith() is None                # trained, and did not beat the last value
        m.stable.belowFloor = False
        assert m.forecastsWith() == 'XgbAdapter'

    def test_where_it_has_not_passed_the_default_model_forecasts(self):
        m = self._model(None, _temperature(2, 1000))    # a daily pattern: the default model passes its own check
        m.stable = self._told(m, off=1.2)               # the chosen one does not
        last = m.data['value'].iloc[-1]
        assert m._runForecast(m.stable)['pred'].iloc[0] == last     # before the first turn
        m._checkStable()
        assert m._passedCheck is None and isinstance(m.fallback, XgbAdapter) and not m.fallback.belowFloor
        forecast = m._runForecast(m.stable)['pred'].iloc[0]
        assert forecast != last and forecast == m.fallback.predict(data=m.data, horizonSeconds=DAY)['pred'].iloc[0]
        assert m.forecastsWith() == 'XgbAdapter'
        m.stable.off = 0.0                              # the chosen one passes: it forecasts
        m.stable.answers[m.data['date_time'].iloc[-1]] = 42.0
        m._checkStable()
        assert m._runForecast(m.stable)['pred'].iloc[0] == 42.0 and m.forecastsWith() == '_Told'

    def test_on_a_random_walk_the_default_model_gives_the_last_value_too(self):
        m = self._model(None, _walk(3, 1000))           # not seed 9: one of the 2 walks in 200 it passes by luck
        m.stable = self._told(m, off=1.2)
        m._checkStable()
        assert m.fallback.belowFloor and m.forecastsWith() is None
        assert m._runForecast(m.stable)['pred'].iloc[0] == m.data['value'].iloc[-1]

    def test_the_default_model_is_kept_over_a_restart(self):
        m = self._model(None, _temperature(2, 1000))
        m.stable = self._told(m, off=1.2)
        m._checkStable()
        before = m._runForecast(m.stable)['pred'].iloc[0]
        assert (self.folder / 'XgbAdapter.joblib').is_file()
        again = StreamModel.__new__(StreamModel)        # the neuron restarts
        again.streamUuid, again.horizonSeconds = 'check-uuid', DAY
        again.storage = SimpleNamespace(getStreamDataForEngine=lambda uuid: m.data)
        again.chooseAdapter = lambda inplace=False: _Told
        with mock.patch.object(_Told, '__init__', lambda self, **kwargs: ModelAdapter.__init__(self)), \
                mock.patch.object(_Told, 'load', lambda self, path: None, create=True):
            again.initializeFromServer()
        assert again._runForecast(again.stable)['pred'].iloc[0] == before != m.data['value'].iloc[-1]

    def test_a_default_model_that_does_not_train_leaves_the_one_before(self):
        m = self._model(None)
        m.stable, m.fallback = self._told(m), 'the one before'
        with mock.patch.object(XgbAdapter, 'fit', side_effect=ValueError('no')):
            m._checkStable()
        assert m.fallback == 'the one before' and m._passedCheck is _Told

    def test_the_check_holds_no_lock_while_it_forecasts(self):
        m = self._model(None)
        m.stable = self._told(m)
        free = []

        def check(model, data, horizon):
            free.append(m._modelLock.acquire(blocking=False))
            m._modelLock.release()
            return True
        import threading
        with mock.patch('satoriengine.veda.engine.beatsLastValue', check):
            worker = threading.Thread(target=m._checkStable)    # the queue's worker, another thread
            with m._modelLock:
                pass
            worker.start(); worker.join()
        assert free == [True] and m._passedCheck is _Told


class TestTheXgboostChoice:

    def test_choosing_xgboost_turns_the_xgboost_model_on(self):
        from satoriengine.veda import engine
        assert engine.ADAPTER_REGISTRY['xgboost'] is XgbTreesAdapter
        assert engine.AUTO_ADAPTERS == [XgbAdapter, StarterAdapter]
        assert XgbTreesAdapter.kinds == ('same time', 'xgboost') and XgbAdapter.kinds == ('same time',)
        adapter = XgbTreesAdapter()
        with mock.patch.object(XgbAdapter, '_train', side_effect=XgbAdapter._train) as train:
            adapter.fit(data=_hourly(_temperature(1, 500)), horizonSeconds=DAY)
        assert {call.args[3] for call in train.call_args_list} == {'same time', 'xgboost'}

    def test_going_back_to_the_default_replaces_the_pilot(self):
        m = StreamModel.__new__(StreamModel)
        m.data, m.cpu, m.failedAdapters = _linear_data(50), 4, []
        m.streamUuid = m.predictionStreamUuid = 'choice-uuid'
        m.adapter, m.pilot = XgbTreesAdapter, XgbTreesAdapter()
        m.preferredAdapters = m.defaultAdapters = [XgbAdapter, StarterAdapter]
        with mock.patch('psutil.virtual_memory', return_value=SimpleNamespace(available=2e9)), \
                mock.patch('psutil.swap_memory', return_value=SimpleNamespace(free=0)):
            m.chooseAdapter(inplace=True)
        assert type(m.pilot) is XgbAdapter and m.adapter is XgbAdapter


class TestAdapterSwitching:
    """The engine's own choice: StreamModel.chooseAdapter on the auto order."""

    def _select_adapter(self, data_len, ram_gigs=2.0, cpu=4):
        m = StreamModel.__new__(StreamModel)
        m.data = _linear_data(data_len)
        m.cpu = cpu
        m.preferredAdapters = [XgbAdapter, StarterAdapter]
        m.defaultAdapters = [XgbAdapter, StarterAdapter]
        m.failedAdapters = []
        with mock.patch('psutil.virtual_memory', return_value=SimpleNamespace(available=ram_gigs * 1e9)), \
                mock.patch('psutil.swap_memory', return_value=SimpleNamespace(free=0)):
            return m.chooseAdapter()

    def test_small_data_selects_starter(self):
        assert self._select_adapter(5) == StarterAdapter

    def test_9_points_selects_starter(self):
        assert self._select_adapter(9) == StarterAdapter

    def test_10_points_selects_xgb(self):
        # MIN_OBSERVATIONS_FOR_TRAINED_MODEL
        assert self._select_adapter(10) == XgbAdapter

    def test_11_points_selects_xgb(self):
        assert self._select_adapter(11) == XgbAdapter

    def test_50_points_selects_xgb(self):
        assert self._select_adapter(50) == XgbAdapter

    def test_low_ram_selects_starter(self):
        # XgbAdapter returns 0 for low RAM, StarterAdapter returns 1
        assert self._select_adapter(50, ram_gigs=0.01) == StarterAdapter

    def test_growing_dataset_switches_adapter(self):
        """Simulate data growing from small to large — adapter should switch."""
        selections = []
        for n in [1, 5, 9, 10, 20, 50, 100]:
            selections.append((n, self._select_adapter(n)))

        # First few should be Starter, then switch to Xgb
        assert selections[0][1] == StarterAdapter  # n=1
        assert selections[1][1] == StarterAdapter  # n=5
        assert selections[2][1] == StarterAdapter  # n=9
        assert selections[3][1] == XgbAdapter      # n=10
        assert selections[4][1] == XgbAdapter      # n=20
        assert selections[5][1] == XgbAdapter      # n=50
        assert selections[6][1] == XgbAdapter      # n=100


# ===================================================================
# End-to-end: Starter → XgbAdapter transition with growing data
# ===================================================================

class TestStarterToXgbTransition:
    """Simulate the real scenario: data grows, model switches from Starter to Xgb."""

    def test_transition_with_linear_data(self):
        """Start with few points (Starter), grow to many (Xgb), verify both predict."""
        all_values = [float(i) for i in range(500)]

        # Phase 1: small data → StarterAdapter
        small_df = _make_df(all_values[:5])
        starter = StarterAdapter()
        starter_pred = starter.predict(data=small_df)
        assert starter_pred is not None
        assert starter_pred['pred'].iloc[0] == 4.0      # the last value

        # Phase 2: enough values for XgbAdapter to train a model
        big_df = _make_df(all_values)
        xgb = XgbAdapter()
        xgb.fit(data=big_df)
        xgb_pred = xgb.predict(data=big_df)
        assert xgb_pred is not None
        # Linear data [0..499], prediction should be near 500
        assert 499.0 < xgb_pred['pred'].iloc[0] < 501.0

    def test_transition_with_constant_data(self):
        all_values = [42.0] * 500

        starter = StarterAdapter()
        starter_pred = starter.predict(data=_make_df(all_values[:3]))
        assert starter_pred['pred'].iloc[0] == pytest.approx(42.0)

        xgb = XgbAdapter()
        xgb.fit(data=_make_df(all_values))
        xgb_pred = xgb.predict(data=_make_df(all_values))
        assert xgb_pred is not None
        assert xgb_pred['pred'].iloc[0] == pytest.approx(42.0, abs=3.0)

    def test_transition_with_noisy_data(self):
        rng = np.random.default_rng(42)
        all_values = [10.0 + 0.5 * i + rng.normal(0, 1) for i in range(500)]

        # Starter with 4 points
        starter = StarterAdapter()
        starter_pred = starter.predict(data=_make_df(all_values[:4]))
        assert starter_pred is not None

        # Xgb with 500 points
        xgb = XgbAdapter()
        xgb.fit(data=_make_df(all_values))
        xgb_pred = xgb.predict(data=_make_df(all_values))
        assert xgb_pred is not None
        # Should be in the general trend range
        pred_val = xgb_pred['pred'].iloc[0]
        assert 250.0 < pred_val < 270.0

    def test_incremental_data_growth(self):
        """Simulate data arriving incrementally — Xgb should handle growing dataset."""
        xgb = XgbAdapter()

        # First fit with 420 points
        data_420 = _linear_data(420, slope=1.0)
        xgb.fit(data=data_420)
        pred_420 = xgb.predict(data=data_420)['pred'].iloc[0]

        # Grow to 460 points, then fit again
        data_460 = _linear_data(460, slope=1.0)
        xgb.fit(data=data_460)
        pred_460 = xgb.predict(data=data_460)['pred'].iloc[0]

        # Predictions should grow as data extends
        assert pred_460 > pred_420


# ===================================================================
# Data edge cases for XgbAdapter
# ===================================================================

class TestXgbDataEdgeCases:
    def test_minimum_viable_data(self):
        """Just enough values with an answer (400) for a trained model."""
        data = _linear_data(401)
        adapter = XgbAdapter()
        adapter.fit(data=data)
        pred = adapter.predict(data=data)
        assert pred is not None

    def test_large_dataset(self):
        """500 points — should handle without issues."""
        data = _linear_data(500, slope=0.1)
        adapter = XgbAdapter()
        adapter.fit(data=data)
        pred = adapter.predict(data=data)
        assert pred is not None
        assert pred['pred'].iloc[0] > 0

    def test_minute_frequency_data(self):
        data = _linear_data(500, freq='1min')
        adapter = XgbAdapter()
        adapter.fit(data=data)
        pred = adapter.predict(data=data)
        assert pred is not None

    def test_daily_frequency_data(self):
        data = _linear_data(500, freq='1D')
        adapter = XgbAdapter()
        adapter.fit(data=data)
        pred = adapter.predict(data=data)
        assert pred is not None

    def test_data_with_zeros(self):
        values = [0.0] * 250 + [1.0] * 250
        data = _make_df(values)
        adapter = XgbAdapter()
        adapter.fit(data=data)
        pred = adapter.predict(data=data)
        assert pred is not None

    def test_step_function(self):
        """Abrupt change in value — step from 10 to 100 at midpoint."""
        values = [10.0] * 250 + [100.0] * 250
        data = _make_df(values)
        adapter = XgbAdapter()
        adapter.fit(data=data)
        pred = adapter.predict(data=data)
        assert pred is not None
        # Should predict near 100 (recent values)
        assert pred['pred'].iloc[0] > 50.0

    def test_alternating_values(self):
        """Alternating high/low pattern."""
        values = [10.0 if i % 2 == 0 else 20.0 for i in range(500)]
        data = _make_df(values)
        adapter = XgbAdapter()
        adapter.fit(data=data)
        pred = adapter.predict(data=data)
        assert pred is not None
        assert 5.0 < pred['pred'].iloc[0] < 25.0

    def test_exponential_growth(self):
        values = [2.0 ** (i / 100) for i in range(500)]
        data = _make_df(values)
        adapter = XgbAdapter()
        adapter.fit(data=data)
        pred = adapter.predict(data=data)
        assert pred is not None
        assert pred['pred'].iloc[0] > 0

    def test_negative_values_throughout(self):
        values = [-300.0 + i * 0.5 for i in range(500)]
        data = _make_df(values)
        adapter = XgbAdapter()
        adapter.fit(data=data)
        pred = adapter.predict(data=data)
        assert pred is not None

    def test_crossing_zero(self):
        """Values go from negative to positive."""
        values = [-250.0 + i for i in range(500)]
        data = _make_df(values)
        adapter = XgbAdapter()
        adapter.fit(data=data)
        pred = adapter.predict(data=data)
        assert pred is not None
        # XGBoost is tree-based so may not extrapolate perfectly; just check reasonable range
        assert pred['pred'].iloc[0] > -30.0


# ===================================================================
# Preprocessing tests
# ===================================================================

class TestXgbPreprocessing:
    def test_the_inputs_are_differences_and_the_time_of_day_and_week(self):
        values = [float(i * i) for i in range(500)]
        adapter = XgbAdapter()
        adapter.fit(data=_make_df(values))
        assert list(xgb_module.XgbAdapter._train(
            adapter.dataset[xgb_module._FEATURES].iloc[:400], adapter.dataset['value'].iloc[:400], 0, 'xgboost'
        )[0].feature_names_in_) == xgb_module._FEATURES
        row = adapter.dataset.iloc[-1]
        for lag in xgb_module._LAGS:
            assert row[f'change{lag}'] == values[-1] - values[-1 - lag]
        assert row['over_day'] == pytest.approx(values[-1] - np.mean(values[-24:]))
        assert row['over_week'] == pytest.approx(values[-1] - np.mean(values[-168:]))
        assert row['over_same_time'] == pytest.approx(
            values[-1] - np.mean([values[-1 - 24 * day] for day in range(1, 8)]))

        assert (row['hour'], row['day_of_week']) == (499 % 24, 499 // 24 % 7)   # from a Monday

    @pytest.mark.parametrize('freq, perDay', [('10min', 144), ('h', 24), ('D', 1)])
    def test_the_same_time_goes_by_the_clock(self, freq, perDay):
        values = [float(i % 97) * 1.5 for i in range(1200)]
        adapter = XgbAdapter()
        adapter._manageData(_make_df(values, freq=freq), DAY)
        got = adapter.dataset['over_same_time']
        assert got.iloc[-1] == pytest.approx(
            values[-1] - np.mean([values[-1 - perDay * day] for day in range(1, 8)]))
        # With fewer days before it, the ones there are.
        assert got.iloc[2 * perDay] == pytest.approx(
            values[2 * perDay] - np.mean([values[perDay], values[0]]))
        assert np.isnan(got.iloc[perDay - 1]) if perDay > 1 else np.isnan(got.iloc[0])

    def test_tomorrow_target_created(self):
        data = _linear_data(60)
        adapter = XgbAdapter()
        adapter.fit(data=data)
        assert 'tomorrow' in adapter.dataset.columns

    def test_no_infinities_in_dataset(self):
        data = _linear_data(60)
        adapter = XgbAdapter()
        adapter.fit(data=data)
        numeric_cols = adapter.dataset.select_dtypes(include=[np.number]).columns
        for col in numeric_cols:
            assert not np.isinf(adapter.dataset[col]).any(), f"Inf found in {col}"


class _Fits(ModelAdapter):
    """An adapter that does what a test says: fit raises, fails or works, compare and save say yes or no."""

    raises, status, better, saves = False, 1, True, True

    def __init__(self, **kwargs):
        super().__init__()
        self.fits = 0

    def fit(self, **kwargs):
        if self.raises:
            raise ValueError('no')
        self.fits += 1
        return TrainingResult(self.status, self)

    def compare(self, other=None, **kwargs):
        return self.better

    def save(self, modelpath, **kwargs):
        return self.saves

    def load(self, modelPath, **kwargs):
        return None


class TestATurnForEachNewValue:
    """StreamModel._single_training_iteration: a stream trains once for each new value, as the same
    values at the same horizon give the same model (limits in tasks/todo.md, 2026-12-05)."""

    def _model(self, values=None):
        import threading
        m = StreamModel.__new__(StreamModel)
        m._modelLock = threading.RLock()
        m.streamUuid = m.predictionStreamUuid = 'turn-uuid'
        m.horizonSeconds, m.cpu, m.failedAdapters = DAY, 4, []
        m.data = _hourly(_walk(9, 50) if values is None else values)
        m.adapter, m.pilot, m.stable = _Fits, _Fits(), None
        m.preferredAdapters = [_Fits, XgbAdapter, StarterAdapter]      # _Fits chosen in Settings
        m.chooseAdapter = lambda inplace=False: _Fits
        m.modelPath = lambda: 'nowhere'
        return m

    def _watched(self, values=None):
        """A model whose turns are counted, not run."""
        m, done = self._model(values), []
        m._train = lambda: done.append('train') or True
        m._checkStable = lambda: done.append('check')
        return m, done

    def test_the_first_turn_trains_then_checks(self):
        m, done = self._watched()
        m._single_training_iteration()
        assert done == ['train', 'check']

    def test_a_turn_with_nothing_new_does_nothing(self):
        m, done = self._watched()
        for _ in range(5):
            m._single_training_iteration()
        assert done == ['train', 'check']

    def test_a_stream_with_no_values_has_no_turn(self):
        m, done = self._watched()
        m.data = m.data.iloc[:0]
        m._single_training_iteration()
        assert done == []

    def test_a_new_value_gives_one_turn(self):
        values = _walk(9, 53)
        m, done = self._watched(values[:50])
        m._single_training_iteration()
        for upTo in (51, 52, 53):
            m.data = _hourly(values[:upTo])
            m._single_training_iteration()
            m._single_training_iteration()
        assert done == ['train', 'check'] * 4

    def test_a_late_value_gives_a_turn(self):
        whole = _hourly(_walk(9, 50))
        m, done = self._watched()
        m.data = whole.drop(index=20).reset_index(drop=True)
        m._single_training_iteration()
        m.data = whole                                  # the same newest value, one more before it
        m._single_training_iteration()
        assert done == ['train', 'check'] * 2

    def test_another_horizon_gives_a_turn(self):
        m, done = self._watched()
        m._single_training_iteration()
        m.horizonSeconds = 3600                         # the stream's game changed (start.py)
        m._single_training_iteration()
        m._single_training_iteration()
        assert done == ['train', 'check'] * 2

    def test_a_choice_in_settings_gives_a_turn(self):
        m, done = self._watched(_walk(9, 100))          # over 3 days: a trained model is chosen
        del m.chooseAdapter                             # the engine's own
        m.adapter, m.pilot = XgbAdapter, XgbAdapter()
        m.preferredAdapters = m.defaultAdapters = [XgbAdapter, StarterAdapter]
        with mock.patch('psutil.virtual_memory', return_value=SimpleNamespace(available=2e9)), \
                mock.patch('psutil.swap_memory', return_value=SimpleNamespace(free=0)):
            m._single_training_iteration()
            m._single_training_iteration()
            assert done == ['train', 'check']
            m.preferredAdapters = m.defaultAdapters = [XgbTreesAdapter, XgbAdapter, StarterAdapter]
            m._single_training_iteration()              # what the page's save leaves to the next turn
            m._single_training_iteration()
        assert done == ['train', 'check'] * 2 and type(m.pilot) is XgbTreesAdapter

    def test_a_turn_that_did_not_finish_is_tried_again(self):
        m, done = self._watched()
        finished = [False, False, True]
        m._train = lambda: done.append('train') or finished.pop(0)
        for _ in range(5):
            m._single_training_iteration()
        assert done == ['train', 'check'] * 3

    def test_a_value_that_comes_during_a_turn_gives_the_next_one(self):
        values = _walk(9, 51)
        m, done = self._watched(values[:50])

        def train():
            done.append('train')
            m.data = _hourly(values)                    # a value arrives while it trains
            return True
        m._train = train
        m._single_training_iteration()
        m._train = lambda: done.append('train') or True
        m._single_training_iteration()
        m._single_training_iteration()
        assert done == ['train', 'check'] * 2

    @pytest.mark.parametrize('change, finished', [
        ({}, True),
        ({'better': False}, True),                      # trained, the one before is kept
        ({'saves': False}, False),
        ({'status': 0}, False),
        ({'raises': True}, False)])
    def test_training_says_whether_it_finished(self, change, finished, monkeypatch):
        monkeypatch.setattr('satoriengine.veda.engine.time.sleep', lambda seconds: None)
        for name, value in change.items():
            monkeypatch.setattr(_Fits, name, value)
        m = self._model()
        pilot = m.pilot
        assert m._train() is finished
        assert (m.pilot is pilot) is not change.get('raises', False)   # one that raised is replaced
        assert (m.stable is not None) is (change == {})

    def test_a_stream_of_last_values_has_nothing_to_finish(self):
        m = self._model()
        m.adapter = StarterAdapter
        assert m._train() is True and m.pilot.fits == 0

    def test_the_default_model_trains_once_for_each_value(self, tmp_path):
        values = _temperature(2, 602)
        m = self._model(values[:600])
        m.adapter, m.pilot = XgbAdapter, XgbAdapter()
        m.chooseAdapter = lambda inplace=False: XgbAdapter
        m.modelPath = lambda: str(tmp_path / 'XgbAdapter.joblib')
        with mock.patch.object(XgbAdapter, 'fit', autospec=True, side_effect=XgbAdapter.fit) as fit:
            for upTo in (600, 600, 600, 601, 601, 602):
                m.data = _hourly(values[:upTo])
                m._single_training_iteration()
        assert fit.call_count == 3 and m.stable.model is not None


class TestTheSameValuesGiveTheSameModel:
    """A fit has no draw in it, so a turn with no new value would only repeat the last one."""

    @pytest.mark.parametrize('kinds', [('same time',), ('xgboost',), BOTH])
    def test_xgboost_fits_the_same_twice(self, kinds, monkeypatch):
        monkeypatch.setattr(XgbAdapter, 'kinds', kinds)
        data, got = _hourly(_temperature(4, 600)), []
        for _ in range(2):
            adapter = XgbAdapter()
            adapter.fit(data=data, horizonSeconds=DAY)
            verdict, adapter.belowFloor = adapter.belowFloor, False     # the model's own forecast
            got.append((adapter.kind, adapter.modelError, adapter.wins, verdict,
                        adapter.predict(data=data, horizonSeconds=DAY)['pred'].iloc[0]))
        assert got[0] == got[1] and got[0][-1] != data['value'].iloc[-1]

    def test_ets_fits_the_same_twice_with_its_one_setting(self):
        from satoriengine.veda.adapters.ets import ets_model
        data, got = _hourly(_temperature(4, 300)), []
        for _ in range(2):
            adapter = ETSAdapter()
            adapter.fit(data=data)
            assert adapter._fitParams == ets_model._FIT_PARAMS and adapter._fitParams['trend'] is None
            got.append((adapter.modelError, adapter.predict(data=data, horizonSeconds=DAY)['pred'].iloc[0]))
        assert got[0] == got[1] and np.isfinite(got[0][1])

    def test_the_newest_ets_fit_replaces_the_one_before(self):
        # It was kept only with a lower error, which a fit of the same setting never has.
        assert ETSAdapter().compare(ETSAdapter()) is True and ETSAdapter().compare(None) is True

    @pytest.mark.parametrize('adapter', [XgbAdapter, XgbTreesAdapter, ETSAdapter])
    def test_a_fit_leaves_the_values_it_was_given_alone(self, adapter):
        # The engine fits a model beside the stream's own on the same frame, outside the lock.
        data = _hourly(_temperature(4, 500))
        before = data.copy(deep=True)
        model = adapter()
        model.fit(data=data, horizonSeconds=DAY)
        model.predict(data=data, horizonSeconds=DAY)
        pd.testing.assert_frame_equal(data, before)


class TestEtsOverARestart:
    """ETSAdapter.save and load keep the fitted state: a restart gives the forecast it gave before."""

    def test_a_restart_gives_the_same_forecast(self, tmp_path):
        data, path = _hourly(_temperature(5, 320)), str(tmp_path / 'ETSAdapter.joblib')
        adapter = ETSAdapter()
        adapter.fit(data=data[:300])
        assert adapter.save(path)
        loaded = ETSAdapter()
        assert loaded.load(path) is loaded and loaded.modelError == adapter.modelError
        assert loaded._cache is not None
        assert (loaded.predict(data=data[:300], horizonSeconds=DAY)['pred'].iloc[0]
                == adapter.predict(data=data[:300], horizonSeconds=DAY)['pred'].iloc[0])

    def test_and_with_values_that_came_after_the_last_fit(self, tmp_path):
        data, path = _hourly(_temperature(5, 320)), str(tmp_path / 'ETSAdapter.joblib')
        adapter = ETSAdapter()
        adapter.fit(data=data[:300])
        assert adapter.save(path)
        for upTo in (301, 304, 310):                    # it forecasts each as it comes
            before = adapter.predict(data=data[:upTo], horizonSeconds=DAY)['pred'].iloc[0]
        loaded = ETSAdapter()
        loaded.load(path)
        with mock.patch.object(ETSAdapter, '_fitFresh', side_effect=AssertionError('fitted anew')):
            after = loaded.predict(data=data[:310], horizonSeconds=DAY)['pred'].iloc[0]
        assert after == pytest.approx(before, rel=1e-12) and after != data['value'].iloc[309]

    def test_a_file_from_before_the_state_was_saved_still_loads(self, tmp_path):
        import joblib
        data, path = _hourly(_temperature(5, 300)), str(tmp_path / 'ETSAdapter.joblib')
        joblib.dump({'modelError': 1.5}, path)
        loaded = ETSAdapter()
        assert loaded.load(path) is loaded and loaded.modelError == 1.5 and loaded._cache is None
        assert np.isfinite(loaded.predict(data=data, horizonSeconds=DAY)['pred'].iloc[0])

    def test_the_state_of_another_setting_is_not_used(self, tmp_path):
        import joblib
        path = str(tmp_path / 'ETSAdapter.joblib')
        joblib.dump({'modelError': 1.5, 'cache': {'level': 1.0}, 'fittedStructural': ('add', True, 'estimated')}, path)
        loaded = ETSAdapter()
        assert loaded.load(path) is loaded and loaded._cache is None and loaded._fittedStructural is None


class _Extra(ModelAdapter):
    """An extra for a test: `beats` says whether it beats the last value, and it forecasts `gives`."""

    beats, raises, gives = True, False, 7.0

    def __init__(self, **kwargs):
        super().__init__()
        self.fitted = None
        type(self).made.append(self)

    def fit(self, data, horizonSeconds=None, **kwargs):
        if self.raises:
            raise ValueError('no')
        self.fitted = (len(data), horizonSeconds)
        return TrainingResult(1, self)

    def predict(self, data, horizonSeconds=None, **kwargs):
        return pd.DataFrame({'pred': [self.gives]})

    def save(self, path, **kwargs):
        import joblib
        joblib.dump({'gives': self.gives}, path)
        return True

    def load(self, path, **kwargs):
        import joblib
        self.gives = joblib.load(path)['gives']
        return self


class TestAutomaticTriesTheExtras:
    """StreamModel on Automatic: where the default model gives the last value, the first of AUTO_EXTRAS
    that beats the last value on the stream's past forecasts (limits in tasks/todo.md, 2026-12-05)."""

    REAL_EXTRAS = list(engine_module.AUTO_EXTRAS)

    @pytest.fixture(autouse=True)
    def _two_extras_in_a_temporary_folder(self, tmp_path, monkeypatch):
        self.folder = tmp_path
        self.First = type('First', (_Extra,), {'made': []})
        self.Second = type('Second', (_Extra,), {'made': [], 'gives': 8.0})
        monkeypatch.setattr(StreamModel, 'modelPath', lambda m: str(tmp_path / f'{m.adapter.__name__}.joblib'))
        monkeypatch.setattr(engine_module, 'AUTO_EXTRAS', [self.First, self.Second])
        monkeypatch.setattr(engine_module, 'beatsLastValue', lambda model, data, horizon: type(model).beats)

    WALK = _walk(3, 1001)           # the default model gives the last value on it
    PATTERN = _temperature(2, 1001)  # and passes its own check on this one

    def _model(self, values, preferred=None):
        import threading
        m = StreamModel.__new__(StreamModel)
        m._modelLock = threading.RLock()
        m.streamUuid = m.predictionStreamUuid = 'extra-uuid'
        m.horizonSeconds, m.cpu, m.failedAdapters = DAY, 4, []
        m.preferredAdapters = m.defaultAdapters = preferred or [XgbAdapter, StarterAdapter]
        m.data = _hourly(values)
        m.adapter, m.pilot, m.stable = XgbAdapter, XgbAdapter(uid='extra-uuid'), None
        return m

    def _turned(self, values=None, preferred=None):
        m = self._model(self.WALK[:1000] if values is None else values, preferred)
        m._single_training_iteration()
        return m

    def _restarted(self, m):
        again = self._model(m.data['value'].to_numpy(), m.preferredAdapters)
        del again.adapter, again.pilot
        again.storage = SimpleNamespace(getStreamDataForEngine=lambda uuid: m.data)
        again.initializeFromServer()
        return again

    @staticmethod
    def _forecast(m):
        return m._runForecast(m.stable)['pred'].iloc[0]

    @staticmethod
    def _last(m):
        return m.data['value'].iloc[-1]

    def test_automatic_tries_ets_then_other_streams_then_timesfm(self):
        timesfm_adapter = pytest.importorskip('satoriengine.veda.adapters.timesfm.timesfm_adapter')
        from satoriengine.veda.adapters.neighbours import NeighboursAdapter
        assert self.REAL_EXTRAS == [ETSAdapter, NeighboursAdapter, timesfm_adapter.TimesFmAdapter]

    def test_an_extra_whose_condition_is_not_met_is_passed_over(self):
        self.First.condition = staticmethod(lambda **kwargs: 0.0)     # too few values, or not on this machine
        m = self._turned()
        assert self.First.made == [] and self._forecast(m) == 8.0 and m.forecastsWith() == 'Second'

    def test_while_an_extra_is_loading_nothing_changes_and_the_turn_is_tried_again(self):
        m = self._turned()
        assert self._forecast(m) == 7.0 and len(self.First.made) == 1
        self.First.beats = False
        self.Second.readiness = classmethod(lambda cls: None)          # a large model, still loading
        m.data = _hourly(self.WALK)
        m._single_training_iteration()
        # First no longer passes and Second cannot be asked yet: what was decided before stands.
        assert self._forecast(m) == 7.0 and self.Second.made == []
        assert (self.folder / 'First.passed').read_text() == str(DAY) and m._turnDone[0] == 1000
        m._single_training_iteration()                  # the same values: the turn is tried again
        assert len(self.First.made) == 3 and self.Second.made == []
        self.Second.readiness = classmethod(lambda cls: True)          # it is loaded
        m._single_training_iteration()
        assert self._forecast(m) == 8.0 and m.forecastsWith() == 'Second' and m._turnDone[0] == 1001
        m._single_training_iteration()                  # and then the turn is done
        assert len(self.Second.made) == 1

    def test_a_restart_asks_the_kept_extra_to_load(self):
        asked = []
        self.First.readiness = classmethod(lambda cls: asked.append(cls) or True)
        m = self._turned()
        asked.clear()
        again = self._restarted(m)
        assert asked == [self.First] and self._forecast(again) == 7.0

    def test_where_the_default_model_passed_no_extra_is_fitted_or_used(self):
        m = self._turned(self.PATTERN[:1000])
        assert not m.stable.belowFloor and self.First.made == [] and self.Second.made == []
        assert m.extra is None and m.forecastsWith() == 'XgbAdapter'
        assert self._forecast(m) == m.stable.predict(data=m.data, horizonSeconds=DAY)['pred'].iloc[0]

    def test_where_it_gives_the_last_value_the_first_extra_that_beats_it_forecasts(self):
        m = self._turned()
        assert m.stable.belowFloor
        assert [extra.fitted for extra in self.First.made] == [(1000, DAY)] and self.Second.made == []
        assert self._forecast(m) == 7.0 and m.forecastsWith() == 'First'
        assert (self.folder / 'First.passed').read_text() == str(DAY)
        assert (self.folder / 'First.joblib').is_file()

    def test_with_none_that_beats_it_the_forecast_is_the_last_value(self):
        self.First.beats = self.Second.beats = False
        m = self._turned()
        assert len(self.First.made) == len(self.Second.made) == 1 and m.extra is None
        assert self._forecast(m) == self._last(m) and m.forecastsWith() is None
        assert not list(self.folder.glob('*.passed'))

    def test_the_order_is_kept(self):
        self.First.beats = False
        m = self._turned()
        assert self._forecast(m) == 8.0 and m.forecastsWith() == 'Second'
        assert (self.folder / 'Second.passed').is_file() and not (self.folder / 'First.passed').exists()
        self.First.beats = True                         # with the next value the first one beats it too
        m.data = _hourly(self.WALK)
        m._single_training_iteration()
        assert self._forecast(m) == 7.0 and len(self.Second.made) == 1
        assert (self.folder / 'First.passed').is_file() and not (self.folder / 'Second.passed').exists()

    def test_an_extra_that_raises_is_passed_over(self):
        self.First.raises = True
        m = self._turned()
        assert self._forecast(m) == 8.0 and m.forecastsWith() == 'Second'

    def test_an_extra_that_checks_itself_gives_its_own_verdict(self, monkeypatch):
        class Own(_Extra):
            checksItself, made, beats, below = True, [], False, True

            def fit(self, data, horizonSeconds=None, **kwargs):
                self.model, self.belowFloor = object(), self.below
                return TrainingResult(1, self)
        monkeypatch.setattr(engine_module, 'AUTO_EXTRAS', [Own, self.Second])
        m = self._turned()
        assert self._forecast(m) == 8.0                 # it gave the last value: the next one is tried
        Own.below = False
        m.data = _hourly(self.WALK)
        m._single_training_iteration()
        assert self._forecast(m) == 7.0 and type(m.extra) is Own

    def test_at_another_horizon_the_forecast_is_the_last_value(self):
        m = self._turned()
        assert self._forecast(m) == 7.0
        m.horizonSeconds = None                         # the stream's game changed, no turn since
        assert self._forecast(m) == self._last(m) and m.forecastsWith() is None

    def test_a_restart_gives_the_same_forecast(self):
        self.First.gives = 9.0
        m = self._turned()
        assert self._forecast(m) == 9.0
        self.First.gives = 7.0                          # so 9.0 can only come from its file
        again = self._restarted(m)
        assert type(again.extra) is self.First and again.forecastsWith() == 'First'
        assert self._forecast(again) == 9.0

    @pytest.mark.parametrize('verdict', ['', '3600', 'None'])
    def test_a_verdict_without_this_horizon_is_not_used_after_a_restart(self, verdict):
        m = self._turned()
        (self.folder / 'First.passed').write_text(verdict)      # '': how a chosen adapter's verdict is kept
        again = self._restarted(m)
        assert again.extra is None and self._forecast(again) == self._last(again)

    def test_a_verdict_without_its_model_is_not_used_after_a_restart(self):
        m = self._turned()
        (self.folder / 'First.joblib').unlink()
        assert self._restarted(m).extra is None

    def test_the_real_ets_as_the_extra_and_over_a_restart(self, monkeypatch):
        monkeypatch.setattr(engine_module, 'AUTO_EXTRAS', [ETSAdapter])
        monkeypatch.setattr(engine_module, 'beatsLastValue', lambda model, data, horizon: True)
        m = self._turned(_temperature(6, 1000) + self.WALK[:1000])
        assert m.stable.belowFloor and m.forecastsWith() == 'ETSAdapter'
        before = self._forecast(m)
        assert before != self._last(m) and before == m.extra.predict(data=m.data, horizonSeconds=DAY)['pred'].iloc[0]
        again = self._restarted(m)
        assert again.forecastsWith() == 'ETSAdapter' and self._forecast(again) == before

    def test_when_the_default_model_passes_again_the_extra_is_dropped(self):
        m = self._turned()
        assert m.extra is not None
        m.data = _hourly(self.PATTERN)                  # one value more, so a turn
        m._single_training_iteration()
        assert m.extra is None and m.forecastsWith() == 'XgbAdapter'
        assert not list(self.folder.glob('*.passed'))

    def test_a_turn_with_nothing_new_tries_none_again(self):
        m = self._turned()
        m._single_training_iteration()
        assert len(self.First.made) == 1
        m.data = _hourly(self.WALK)
        m._single_training_iteration()
        assert len(self.First.made) == 2

    def test_with_xgboost_chosen_in_settings_none_is_tried(self):
        m = self._turned(preferred=[XgbTreesAdapter, XgbAdapter, StarterAdapter])
        assert type(m.stable) is XgbTreesAdapter and self.First.made == [] and m.extra is None

    def test_a_stream_that_fell_to_the_default_model_under_a_choice_tries_none(self):
        m = self._turned()                              # on Automatic: the extra forecasts
        assert self._forecast(m) == 7.0
        m.preferredAdapters = [ETSAdapter, XgbAdapter, StarterAdapter]      # then ETS is chosen in Settings
        assert self._forecast(m) == self._last(m)       # the extra of Automatic is not used
        m._checkStable()
        assert len(self.First.made) == 1

    def test_the_extras_are_tried_with_the_lock_free(self):
        import threading
        m, free = self._model(self.WALK[:1000]), []

        def lockIsFree():
            def tryIt():
                got = m._modelLock.acquire(blocking=False)
                free.append(got)
                if got:
                    m._modelLock.release()
            other = threading.Thread(target=tryIt)      # as a prediction's thread would
            other.start(); other.join()

        def fit(extra, data, horizonSeconds=None, **kwargs):
            lockIsFree()
            return TrainingResult(1, extra)

        def check(model, data, horizon):
            lockIsFree()
            return True
        with mock.patch.object(self.First, 'fit', fit), \
                mock.patch('satoriengine.veda.engine.beatsLastValue', check):
            m._single_training_iteration()
        assert free == [True, True] and type(m.extra) is self.First


class TestAModelInForceIsKept:
    """Where a turn would end with the last value (the default model gives it, and no adapter passed the check), the
    model in force stays while its error is at most CHECK_KEEP_ERROR of the last value's."""

    WALK = TestAutomaticTriesTheExtras.WALK
    PATTERN = TestAutomaticTriesTheExtras.PATTERN
    _model = TestAutomaticTriesTheExtras._model
    _turned = TestAutomaticTriesTheExtras._turned
    _restarted = TestAutomaticTriesTheExtras._restarted
    _forecast = staticmethod(TestAutomaticTriesTheExtras._forecast)
    _last = staticmethod(TestAutomaticTriesTheExtras._last)
    MID = (interface_module.CHECK_MAX_ERROR + interface_module.CHECK_KEEP_ERROR) / 2
    ABOVE = interface_module.CHECK_KEEP_ERROR + 0.02

    @pytest.fixture(autouse=True)
    def _two_extras(self, tmp_path, monkeypatch):
        self.folder = tmp_path
        self.First = type('First', (_Extra,), {'made': [], 'error': 0.5})
        self.Second = type('Second', (_Extra,), {'made': [], 'gives': 8.0, 'error': self.ABOVE})
        monkeypatch.setattr(StreamModel, 'modelPath', lambda m: str(tmp_path / f'{m.adapter.__name__}.joblib'))
        monkeypatch.setattr(engine_module, 'AUTO_FIRST', [])
        monkeypatch.setattr(engine_module, 'AUTO_EXTRAS', [self.First, self.Second])

        def check(model, data, horizon):
            model.checkError = type(model).error
            return model.checkError <= interface_module.CHECK_MAX_ERROR
        monkeypatch.setattr(engine_module, 'beatsLastValue', check)

    @staticmethod
    def _again(m):
        m._turnDone = None
        m._single_training_iteration()

    @pytest.mark.parametrize('error', [MID, interface_module.CHECK_KEEP_ERROR - 0.001])
    def test_it_is_kept_newly_fitted_and_the_log_says_so(self, monkeypatch, error):
        m = self._turned()
        first, said = m.extra, []
        self.First.error = error
        monkeypatch.setattr(engine_module, 'info', lambda text, **kwargs: said.append(text))
        self._again(m)
        assert m.extra is not first and m.extra.checkError == error
        assert self._forecast(m) == 7.0 and len(self.Second.made) == 1
        assert (self.folder / 'First.passed').read_text() == str(DAY)
        line, = [text for text in said if 'the default model gives the last value' in text]
        assert 'First did not beat it clearly this time and is kept' in line

    @pytest.mark.parametrize('error', [interface_module.CHECK_KEEP_ERROR, ABOVE, float('nan'), None])
    def test_above_the_limit_or_without_an_error_it_is_dropped(self, monkeypatch, error):
        m = self._turned()
        self.First.error = error
        if error is None:           # no error to go by: the check could not be made
            monkeypatch.setattr(engine_module, 'beatsLastValue', lambda model, data, horizon: False)
        self._again(m)
        assert m.extra is None and self._forecast(m) == self._last(m) and not list(self.folder.glob('*.passed'))

    def test_one_that_was_not_in_force_is_not_taken(self):
        self.First.error = self.MID
        m = self._turned()
        assert m.extra is None and self._forecast(m) == self._last(m)

    def test_a_later_one_that_passes_takes_the_place(self):
        m = self._turned()
        self.First.error, self.Second.error = self.MID, 0.5
        self._again(m)
        assert self._forecast(m) == 8.0 and m.forecastsWith() == 'Second'
        assert not (self.folder / 'First.passed').exists()

    @pytest.mark.parametrize('error', [0.5, MID])
    def test_an_earlier_one_takes_the_place_only_where_it_passes(self, error):
        self.First.error, self.Second.error = self.ABOVE, 0.5
        m = self._turned()
        self.First.error, self.Second.error = error, self.MID
        self._again(m)
        assert m.forecastsWith() == ('First' if error == 0.5 else 'Second')

    def test_at_another_horizon_it_is_not_kept(self):
        m = self._turned()
        self.First.error = self.MID
        m.horizonSeconds = DAY // 2
        self._again(m)
        assert m.extra is None

    def test_where_the_default_model_passed_it_is_dropped_as_before(self):
        m = self._turned()
        self.First.error = self.MID
        m.data = _hourly(self.PATTERN)
        self._again(m)
        assert m.extra is None and m.forecastsWith() == 'XgbAdapter'

    def test_after_a_restart_the_one_on_disk_is_kept(self):
        m = self._turned()
        self.First.error = self.MID
        again = self._restarted(m)
        self._again(again)
        assert again.forecastsWith() == 'First' and self._forecast(again) == 7.0
        assert (self.folder / 'First.passed').is_file()

    def test_one_that_checks_itself_is_not_kept(self):
        def fit(extra, data, horizonSeconds=None, **kwargs):
            extra.model, extra.belowFloor, extra.checkError = object(), extra.below, extra.error
            return TrainingResult(1, extra)
        self.First.checksItself, self.First.below, self.First.fit = True, False, fit
        m = self._turned()
        assert m.forecastsWith() == 'First'
        self.First.below, self.First.error = True, self.MID
        self._again(m)
        assert m.extra is None

    def test_chronos_in_force_is_not_dropped_while_a_later_one_loads(self, monkeypatch):
        monkeypatch.setattr(engine_module, 'AUTO_FIRST', [self.First])
        monkeypatch.setattr(engine_module, 'AUTO_EXTRAS', [self.Second])
        self.First.model = property(lambda extra: True, lambda extra, value: None)     # loaded
        m = self._turned()
        first = m.extra
        self.First.error = self.MID
        self.Second.readiness = classmethod(lambda cls: None)
        self._again(m)
        waits = m.extra
        assert waits is not first and waits.checkError == self.MID and (self.folder / 'First.passed').is_file() and m._turnDone is None
        self.Second.readiness = classmethod(lambda cls: True)
        m._single_training_iteration()
        assert m.extra is not waits and m.forecastsWith() == 'First' and m._turnDone is not None


class TestChronosIsAskedFirst:
    """StreamModel on Automatic (chronos-first, 2026-12-26): the adapters of AUTO_FIRST are tried whatever the default
    model says, and one that beat the last value on the stream's past forecasts, over a default that passed too."""

    WALK = TestAutomaticTriesTheExtras.WALK
    PATTERN = TestAutomaticTriesTheExtras.PATTERN
    _model = TestAutomaticTriesTheExtras._model
    _turned = TestAutomaticTriesTheExtras._turned
    _restarted = TestAutomaticTriesTheExtras._restarted
    _forecast = staticmethod(TestAutomaticTriesTheExtras._forecast)
    _last = staticmethod(TestAutomaticTriesTheExtras._last)

    @pytest.fixture(autouse=True)
    def _one_first_and_one_extra(self, tmp_path, monkeypatch):
        self.folder = tmp_path

        def readiness(cls):
            return cls.ready

        def init(extra, **kwargs):
            _Extra.__init__(extra)
            type(extra).madeHere = extra

        # As a pretrained adapter: `model` is there once it is loaded, whatever the instance.
        self.First = type('First', (_Extra,), {
            'made': [], 'ready': True, 'gives': 9.0, 'readiness': classmethod(readiness),
            'model': property(lambda extra: True if type(extra).ready else None, lambda extra, value: None)})
        self.Other = type('Other', (_Extra,), {'made': []})
        monkeypatch.setattr(StreamModel, 'modelPath', lambda m: str(tmp_path / f'{m.adapter.__name__}.joblib'))
        monkeypatch.setattr(engine_module, 'AUTO_FIRST', [self.First])
        monkeypatch.setattr(engine_module, 'AUTO_EXTRAS', [self.Other])
        monkeypatch.setattr(engine_module, 'beatsLastValue', lambda model, data, horizon: type(model).beats)

    def test_it_speaks_over_a_default_model_that_passed_too(self):
        m = self._turned(self.PATTERN[:1000])
        assert not m.stable.belowFloor
        assert self._forecast(m) == 9.0 and m.forecastsWith() == 'First' and self.Other.made == []
        assert (self.folder / 'First.passed').read_text() == str(DAY)

    def test_where_it_does_not_beat_the_last_value_a_default_that_passed_forecasts_and_no_other_is_tried(self):
        self.First.beats = False
        m = self._turned(self.PATTERN[:1000])
        assert len(self.First.made) == 1 and self.Other.made == [] and m.extra is None
        assert m.forecastsWith() == 'XgbAdapter'
        assert not list(self.folder.glob('*.passed'))

    def test_where_neither_beats_it_the_others_are_tried_as_before(self):
        self.First.beats = False
        m = self._turned()
        assert m.stable.belowFloor and self._forecast(m) == 7.0 and m.forecastsWith() == 'Other'

    def test_where_it_beats_it_the_others_are_not_tried(self):
        m = self._turned()
        assert self._forecast(m) == 9.0 and self.Other.made == []

    def test_while_it_loads_a_stream_has_its_check_of_the_others_and_one_more_turn_once_it_is_in(self):
        self.First.ready = None
        m = self._turned()
        assert self._forecast(m) == 7.0 and m.forecastsWith() == 'Other'
        assert self.First.made == [] and m._turnDone[0] == 1000
        for _ in range(3):
            m._single_training_iteration()              # nothing new: no turn while it loads
        assert len(self.Other.made) == 1
        self.First.ready = True
        m._single_training_iteration()
        assert self._forecast(m) == 9.0 and m.forecastsWith() == 'First' and len(self.First.made) == 1
        m._single_training_iteration()
        assert len(self.First.made) == 1

    def test_while_it_loads_a_default_that_passed_forecasts(self):
        self.First.ready = None
        m = self._turned(self.PATTERN[:1000])
        assert m.forecastsWith() == 'XgbAdapter' and m._turnDone is not None

    def test_a_load_that_ends_in_no_model_gives_one_more_turn_and_no_more(self):
        self.First.ready = None
        m = self._turned()
        self.First.ready = False
        self.First.condition = classmethod(lambda cls, **kwargs: 0.0)
        made = len(self.Other.made)
        for _ in range(3):
            m._single_training_iteration()
        assert len(self.Other.made) == made + 1 and self._forecast(m) == 7.0

    def test_on_a_machine_without_room_the_engine_is_as_before(self):
        self.First.condition = classmethod(lambda cls, **kwargs: 0.0)
        m = self._turned()
        assert self.First.made == [] and self._forecast(m) == 7.0

    def test_it_is_asked_with_the_horizon(self):
        asked = []
        self.First.condition = classmethod(lambda cls, **kwargs: asked.append(kwargs['horizonSeconds']) or 1.0)
        self._turned()
        assert asked == [DAY]

    def test_after_a_restart_its_verdict_is_kept_and_it_speaks_once_it_is_loaded(self):
        m = self._turned(self.PATTERN[:1000])
        self.First.ready = None
        again = self._restarted(m)
        assert type(again.extra) is self.First and again.forecastsWith() == 'XgbAdapter'
        again._single_training_iteration()              # a turn while it loads keeps the verdict
        assert type(again.extra) is self.First and (self.folder / 'First.passed').is_file()
        assert again.forecastsWith() == 'XgbAdapter'
        self.First.ready = True
        assert again.forecastsWith() == 'First' and self._forecast(again) == 9.0

    def _raising(self, extra):
        def predict(one, data, horizonSeconds=None, **kwargs):
            raise RuntimeError('the model broke')
        return mock.patch.object(extra, 'predict', predict)

    def _asForRelay(self, m):
        m._ingestData = lambda data: 0
        m._keepPrediction = lambda value, at: ''
        return m.predictForRelay(m.data.iloc[-1:])

    def test_one_that_raises_while_it_forecasts_gives_way_to_the_default_model(self, monkeypatch):
        def check(model, data, horizon):
            model.missRange = (-500.0, 500.0)
            return True
        monkeypatch.setattr(engine_module, 'beatsLastValue', check)
        m = self._turned(self.PATTERN[:1000])
        default = m.stable.predict(data=m.data, horizonSeconds=DAY)['pred'].iloc[0]
        with self._raising(self.First):
            assert float(self._asForRelay(m)) == pytest.approx(default)
            assert m.forecastsWith() == 'XgbAdapter'
            low, high = m.relayRange                    # around what was given, not from the extra's misses
            assert low <= default <= high and high - low < 500
        assert float(self._asForRelay(m)) == 9.0 and m.forecastsWith() == 'First'
        assert m.relayRange == (-491.0, 509.0) or m.relayRange == (0.0, 509.0)

    def test_an_older_extra_that_raises_gives_way_too(self):
        self.First.beats = False
        m = self._turned()
        with self._raising(self.Other):
            assert float(self._asForRelay(m)) == pytest.approx(self._last(m))
            assert m.forecastsWith() is None and m.relayRange is not None

    def test_a_verdict_that_just_failed_does_not_speak_while_a_later_extra_loads(self):
        m = self._turned()
        assert self._forecast(m) == 9.0
        self.First.beats = False
        self.Other.readiness = classmethod(lambda cls: None)
        m.data = _hourly(self.WALK)
        m._single_training_iteration()
        assert m.extra is None and m.forecastsWith() is None and self._forecast(m) == self._last(m)
        assert not (self.folder / 'First.passed').exists()
        assert m._turnDone[0] == 1000                   # the turn is tried again for the one that loads
        self.Other.readiness = classmethod(lambda cls: True)
        m._single_training_iteration()
        assert self._forecast(m) == 7.0 and m._turnDone[0] == 1001

    def _shortOfMemory(self):
        self.First.ready = False
        self.First.condition = classmethod(lambda cls, **kwargs: 1.0 if cls.ready else 0.0)

    def test_a_restart_on_a_machine_short_of_memory_keeps_the_verdict(self):
        m = self._turned(self.PATTERN[:1000])
        self._shortOfMemory()
        again = self._restarted(m)
        again._single_training_iteration()
        assert type(again.extra) is self.First and (self.folder / 'First.passed').is_file()
        assert again.forecastsWith() == 'XgbAdapter'    # it does not speak while its model is not loaded
        self.First.ready = True
        assert again.forecastsWith() == 'First' and self._forecast(again) == 9.0

    def test_a_kept_verdict_that_cannot_be_asked_holds_no_older_extra_back(self):
        m = self._turned()
        self._shortOfMemory()
        again = self._restarted(m)
        self.Other.beats = False
        again._single_training_iteration()              # the others are tried: none passes
        assert len(self.Other.made) == 1 and type(again.extra) is self.First
        assert again.forecastsWith() is None and self._forecast(again) == self._last(again)
        self.Other.beats = True
        again.data = _hourly(self.WALK)
        again._single_training_iteration()              # one passes: it is kept and speaks
        assert type(again.extra) is self.Other and self._forecast(again) == 7.0
        assert (self.folder / 'Other.passed').is_file() and not (self.folder / 'First.passed').exists()

    def test_a_verdict_is_dropped_where_the_stream_no_longer_meets_the_condition(self):
        m = self._turned(self.PATTERN[:1000])
        assert m.forecastsWith() == 'First'
        self.First.condition = classmethod(lambda cls, **kwargs: 0.0)      # its model stays loaded
        m._turnDone = None
        m._single_training_iteration()
        assert m.extra is None and not (self.folder / 'First.passed').exists()
        assert m.forecastsWith() == 'XgbAdapter'

    def test_a_kept_verdict_for_another_horizon_is_dropped(self):
        m = self._turned(self.PATTERN[:1000])
        self._shortOfMemory()
        again = self._restarted(m)
        self.Other.beats = False
        again.horizonSeconds = DAY // 2
        again._turnDone = None
        again._single_training_iteration()
        assert again.extra is None and not (self.folder / 'First.passed').exists()

    def test_the_range_is_that_of_its_own_check(self, monkeypatch):
        def check(model, data, horizon):
            model.missRange = (-1.0, 2.0)
            return True
        monkeypatch.setattr(engine_module, 'beatsLastValue', check)
        m = self._turned(self.PATTERN[:1000])
        assert m._rangeAround(9.0) == (8.0, 11.0)

    def test_with_an_adapter_chosen_it_is_not_tried(self):
        m = self._turned(preferred=[XgbTreesAdapter, XgbAdapter, StarterAdapter])
        assert self.First.made == [] and m.extra is None

    def test_chronos_is_the_one_asked_first_and_can_be_named_for_development(self, monkeypatch):
        chronos = pytest.importorskip('satoriengine.veda.adapters.chronos.chronos_adapter')
        monkeypatch.undo()
        assert engine_module.AUTO_FIRST == [chronos.ChronosAdapter]
        assert chronos.ChronosAdapter not in engine_module.AUTO_EXTRAS
        monkeypatch.setenv('SATORI_ADAPTER', 'chronos')
        assert engine_module.buildPreferredAdapters()[0] is chronos.ChronosAdapter

    def test_the_real_adapter_through_the_engine_and_over_a_restart(self, monkeypatch):
        chronos = pytest.importorskip('satoriengine.veda.adapters.chronos.chronos_adapter')

        class Session:
            def get_inputs(self):
                return [SimpleNamespace(name='context', type='tensor(float)')]

            def run(self, outputs, feed):
                out = np.zeros((len(feed['context']), 103, 48))
                out[:, 51, :] = feed['context'][:, -1:] + 0.5
                return [out]
        monkeypatch.setattr(chronos.ChronosAdapter, '_off', False)
        monkeypatch.setattr(chronos.ChronosAdapter, '_shared_model', Session())
        monkeypatch.setattr(engine_module, 'AUTO_FIRST', [chronos.ChronosAdapter])
        monkeypatch.setattr(engine_module, 'beatsLastValue', beatsLastValue)
        walk = np.arange(1000) * 0.5            # each value half a step above the one before
        m = self._turned(walk)
        m.horizonSeconds = 3600
        m._turnDone = None
        m._single_training_iteration()
        assert m.forecastsWith() == 'ChronosAdapter' and self._forecast(m) == walk[-1] + 0.5
        again = self._restarted(m)
        again.horizonSeconds = 3600
        again._loadExtra()
        assert again.forecastsWith() == 'ChronosAdapter' and again.extra.missRange == m.extra.missRange


class _Joint(_Extra):
    """As ChronosAdapter for the engine: it takes other streams as inputs. `errors`: the check's error by inputs."""

    others = staticmethod(lambda uid: {'b': None})
    errors = {(): 0.8, ('b',): 0.6}
    ready = True
    model = property(lambda self: True if type(self).ready else None, lambda self, value: None)

    def __init__(self, **kwargs):
        super().__init__()
        self.neighbours, self.alone, self.searched, self.horizon, self.aloneError = [], True, None, None, None
        self.stayed = False

    @classmethod
    def readiness(cls):
        return cls.ready

    _KEPT = ('neighbours', 'alone', 'searched', 'horizon', 'aloneError', 'checkError', 'stayed')

    def save(self, path, **kwargs):
        import joblib
        joblib.dump({name: getattr(self, name) for name in self._KEPT}, path)
        return True

    def load(self, path, inputs=False, **kwargs):
        import joblib
        if inputs:
            self.__dict__.update(joblib.load(path))
        return self


class _Search:
    """As NeighboursAdapter for the engine: `found` are the streams its search gives."""

    found, made, raises = ['b'], [], False
    others = staticmethod(lambda uid: {})

    @staticmethod
    def condition():
        return 1.0

    def __init__(self, **kwargs):
        self.model, self.neighbours, self.belowFloor = None, [], False

    def fit(self, data, horizonSeconds=None, **kwargs):
        type(self).made.append((len(data), horizonSeconds))
        if self.raises:
            raise ValueError('no')
        if self.found:
            self.model, self.neighbours = object(), list(self.found)

    def profileOf(self, data, horizonSeconds=None):
        return []


class TestChronosWithInputs:
    """StreamModel on Automatic (chronos-with-inputs, 2026-12-26): once a day the streams a NeighboursAdapter search
    finds are tried as Chronos' inputs, and used where that passes the check with a lower error than Chronos alone."""

    WALK = TestAutomaticTriesTheExtras.WALK
    _model = TestAutomaticTriesTheExtras._model
    _turned = TestAutomaticTriesTheExtras._turned
    _restarted = TestAutomaticTriesTheExtras._restarted
    _forecast = staticmethod(TestAutomaticTriesTheExtras._forecast)

    @pytest.fixture(autouse=True)
    def _chronos_and_a_search(self, tmp_path, monkeypatch):
        self.folder = tmp_path
        self.checked = []
        self.Chronos = type('Joint', (_Joint,), {'made': []})
        self.Search = type('Search', (_Search,), {'made': []})
        self.now = [1_000_000.0]
        monkeypatch.setattr(StreamModel, 'inputsFrom', 0.0)
        monkeypatch.setattr(StreamModel, 'modelPath', lambda m: str(tmp_path / f'{m.adapter.__name__}.joblib'))
        monkeypatch.setattr(engine_module, 'AUTO_FIRST', [self.Chronos])
        monkeypatch.setattr(engine_module, 'AUTO_EXTRAS', [])
        monkeypatch.setattr(engine_module, 'NeighboursAdapter', self.Search)
        monkeypatch.setattr(engine_module, 'time', SimpleNamespace(time=lambda: self.now[0], sleep=lambda s: None))

        def check(model, data, horizon):
            self.checked.append(tuple(model.neighbours))
            model.checkError = type(model).errors[tuple(model.neighbours)]
            return model.checkError <= 0.9
        monkeypatch.setattr(engine_module, 'beatsLastValue', check)

    def _again(self, m, seconds=3600):
        """A later turn, `seconds` on."""
        self.now[0] += seconds
        self.checked.clear()
        m._turnDone = None
        m._single_training_iteration()

    def test_the_found_streams_are_used_where_they_lower_the_checks_error(self):
        m = self._turned()
        assert self.Search.made == [(1000, DAY)] and self.checked == [(), ('b',)]
        assert m.extra.neighbours == ['b'] and m.forecastsWith() == 'Joint'
        assert (m.extra.alone, m.extra.aloneError, m.extra.checkError) == (True, 0.8, 0.6)
        assert (m.extra.searched, m.extra.horizon) == (self.now[0], DAY)
        assert (self.folder / 'Joint.passed').read_text() == str(DAY)

    @pytest.mark.parametrize('joint', [0.8, 0.85, 0.95])
    def test_where_they_do_not_chronos_alone_is_used_and_checked_each_turn(self, joint):
        self.Chronos.errors = {(): 0.8, ('b',): joint}
        m = self._turned()
        assert m.extra.neighbours == [] and m.forecastsWith() == 'Joint'
        self._again(m)
        assert self.checked == [()] and len(self.Search.made) == 1 and m.extra.searched == self.now[0] - 3600

    def test_they_are_used_where_chronos_alone_did_not_pass(self):
        self.Chronos.errors = {(): 0.95, ('b',): 0.9}
        m = self._turned()
        assert m.extra.neighbours == ['b'] and m.extra.alone is False and m.forecastsWith() == 'Joint'

    def test_while_the_verdict_is_fresh_chronos_is_not_checked_again_and_after_a_day_both_are(self):
        m = self._turned()
        kept = m.extra
        self._again(m, 24 * 3600 - 1)
        assert self.checked == [] and m.extra is kept and len(self.Search.made) == 1
        self._again(m, 1)
        assert self.checked == [(), ('b',)] and len(self.Search.made) == 2 and m.extra is not kept

    @pytest.mark.parametrize('errors', [{(): 0.95, ('b',): 0.95}, {(): 0.8, ('b',): 0.8}])
    def test_it_searches_once_a_day_whatever_it_gave_over_a_restart_too(self, errors):
        self.Chronos.errors = errors
        m = self._turned()
        self._again(m)
        again = self._restarted(m)
        self._again(again)
        assert len(self.Search.made) == 1
        self._again(again, 24 * 3600)
        assert len(self.Search.made) == 2

    @pytest.mark.parametrize('found', [[], None])
    def test_a_search_that_finds_none_or_raises_leaves_chronos_alone_for_a_day(self, found):
        self.Search.found, self.Search.raises = found, found is None
        m = self._turned()
        self._again(m)
        assert m.extra.neighbours == [] and m.forecastsWith() == 'Joint' and len(self.Search.made) == 1

    def test_a_joint_check_that_raises_leaves_chronos_alone(self, monkeypatch):
        def check(model, data, horizon):
            if model.neighbours:
                raise ValueError('no')
            model.checkError = 0.8
            return True
        monkeypatch.setattr(engine_module, 'beatsLastValue', check)
        m = self._turned()
        assert m.extra.neighbours == [] and m.forecastsWith() == 'Joint'

    def test_a_restart_keeps_the_inputs_and_does_not_check_again(self):
        m = self._turned()
        again = self._restarted(m)
        assert again.extra.neighbours == ['b'] and again.forecastsWith() == 'Joint'
        self._again(again)
        assert self.checked == [] and len(self.Search.made) == 1

    def test_without_other_streams_nothing_is_searched_and_the_day_does_not_start(self):
        self.Chronos.others = staticmethod(lambda uid: {})
        m = self._turned()
        assert self.Search.made == [] and m.extra.searched is None
        self.Chronos.others = staticmethod(lambda uid: {'b': None})
        self._again(m)
        assert m.extra.neighbours == ['b']

    @pytest.mark.parametrize('what', ['no search', 'no horizon', 'a chosen adapter'])
    def test_where_it_cannot_or_may_not_search_chronos_is_alone(self, monkeypatch, what):
        if what == 'no search':
            monkeypatch.setattr(engine_module, 'NeighboursAdapter', None)
        if what == 'no horizon':
            m = self._model(self.WALK[:1000])
            m.horizonSeconds = None
            m._single_training_iteration()
        else:
            preferred = [XgbTreesAdapter, XgbAdapter, StarterAdapter] if what == 'a chosen adapter' else None
            m = self._turned(preferred=preferred)
        assert self.Search.made == [] and getattr(m.extra, 'neighbours', []) == []

    def test_a_fresh_verdict_is_dropped_where_the_condition_is_no_longer_met(self):
        m = self._turned()
        self.Chronos.condition = classmethod(lambda cls, **kwargs: 0.0)
        self._again(m)
        assert m.extra is None and not (self.folder / 'Joint.passed').exists()

    def test_a_fresh_verdict_that_cannot_be_asked_is_kept(self):
        m = self._turned()
        self.Chronos.ready = False
        self.Chronos.condition = classmethod(lambda cls, **kwargs: 1.0 if cls.ready else 0.0)
        self._again(m)
        assert m.extra.neighbours == ['b'] and (self.folder / 'Joint.passed').is_file()
        assert m.forecastsWith() != 'Joint'
        self.Chronos.ready = True
        assert m.forecastsWith() == 'Joint'

    def test_at_another_horizon_the_verdict_is_not_fresh(self):
        m = self._turned()
        m.horizonSeconds = DAY // 2
        self._again(m)
        assert self.checked == [(), ('b',)] and self.Search.made[-1] == (1000, DAY // 2)
        assert m.extra.horizon == DAY // 2 and (self.folder / 'Joint.passed').read_text() == str(DAY // 2)

    def test_the_neighbours_adapter_as_the_extra_is_tried_anew_each_turn_as_before(self, monkeypatch):
        # It has inputs too, but no search time: it was dropped at every other turn.
        self.Chronos.errors = {(): 0.95, ('b',): 0.95}
        Neighbours = type('Neighbours', (_Extra,), {'made': [], 'checksItself': True})
        fit = Neighbours.fit

        def withOne(self, *args, **kwargs):
            self.model, self.neighbours, self.belowFloor = object(), ['b'], False
            return fit(self, *args, **kwargs)
        Neighbours.fit = withOne
        monkeypatch.setattr(engine_module, 'AUTO_EXTRAS', [Neighbours])
        m = self._turned()
        for _ in range(3):
            assert m.forecastsWith() == 'Neighbours' and (self.folder / 'Neighbours.passed').is_file()
            self._again(m)

    def test_after_a_start_no_search_is_made_till_the_inputs_had_time_to_come(self, monkeypatch):
        m = self._turned()
        self.now[0] += 2 * 24 * 3600
        monkeypatch.setattr(StreamModel, 'inputsFrom', self.now[0] + 1800)
        self.Chronos.others = staticmethod(lambda uid: {'other': None})       # b is not on hand yet
        again = self._restarted(m)
        self._again(again, 60)
        assert self.checked == [] and again.extra.neighbours == ['b'] and len(self.Search.made) == 1
        self.Chronos.others = staticmethod(lambda uid: {'b': None})
        self.now[0] += 1800
        again._single_training_iteration()          # no new value: the search that waited gives the turn
        assert len(self.Search.made) == 2 and again.extra.neighbours == ['b'] and again.extra.searched == self.now[0]
        self.checked.clear()
        again._single_training_iteration()
        assert self.checked == []

    def test_a_stream_with_no_verdict_waits_for_its_search_too(self, monkeypatch):
        monkeypatch.setattr(StreamModel, 'inputsFrom', self.now[0] + 1800)
        m = self._turned()
        assert self.Search.made == [] and m.extra.neighbours == []
        self.now[0] += 1800
        m._single_training_iteration()
        assert len(self.Search.made) == 1 and m.extra.neighbours == ['b']

    @pytest.mark.parametrize('restart', [False, True])
    def test_inputs_that_did_better_come_back_the_same_day_after_another_took_its_place(self, monkeypatch, restart):
        m = self._turned()
        Other = type('Other', (_Extra,), {'made': []})
        self.Chronos.ready = None
        m = self._restarted(m) if restart else m
        monkeypatch.setattr(engine_module, 'AUTO_EXTRAS', [Other])
        monkeypatch.setattr(engine_module, 'beatsLastValue', self._checkOr(Other))
        self._again(m)
        assert m.forecastsWith() == 'Other'
        self.Chronos.ready = True
        self._again(m)
        assert m.extra.neighbours == ['b'] and m.forecastsWith() == 'Joint' and len(self.Search.made) == 1

    @staticmethod
    def _checkOr(other):
        check = engine_module.beatsLastValue

        def either(model, data, horizon):
            if type(model) is other:
                model.checkError = 0.5
                return True
            return check(model, data, horizon)
        return either

    def test_inputs_come_back_after_a_turn_whose_check_raised(self):
        m = self._turned()
        m._keepExtra(None, DAY)                     # as a turn leaves it where chronos could not be tried
        self._again(m)
        assert self.checked == [(), ('b',)] and m.extra.neighbours == ['b'] and len(self.Search.made) == 1

    # Where the turn would end with the last value, the model in force is kept while its error is at most the keep limit.
    MID = property(lambda self: (interface_module.CHECK_MAX_ERROR + interface_module.CHECK_KEEP_ERROR) / 2)
    ABOVE = property(lambda self: interface_module.CHECK_KEEP_ERROR + 0.02)

    def test_the_same_inputs_are_kept_on_the_days_search(self):
        m = self._turned()
        first = m.extra
        self.Chronos.errors = {(): self.ABOVE, ('b',): self.MID}
        self._again(m, 24 * 3600)
        assert self.checked == [(), ('b',)] and m.extra is not first and m.extra.neighbours == ['b']
        assert m.forecastsWith() == 'Joint' and (self.folder / 'Joint.passed').is_file()
        assert m.extra.checkError == self.MID and m.extra.searched == self.now[0]

    def test_another_set_of_inputs_is_not_kept(self):
        m = self._turned()
        self.Chronos.others = staticmethod(lambda uid: {'b': None, 'c': None})
        self.Chronos.errors = {(): self.ABOVE, ('c',): self.MID}
        self.Search.found = ['c']
        self._again(m, 24 * 3600)
        assert self.checked == [(), ('c',)] and m.extra is None and not (self.folder / 'Joint.passed').exists()

    @pytest.mark.parametrize('passedAlone', [True, False])
    def test_alone_is_kept_in_place_of_inputs_only_where_it_had_passed_alone(self, passedAlone):
        if not passedAlone:
            self.Chronos.errors = {(): self.ABOVE, ('b',): 0.6}
        m = self._turned()
        assert m.extra.neighbours == ['b'] and m.extra.alone is passedAlone
        self.Search.found = []
        self.Chronos.errors = {(): self.MID}
        self._again(m, 24 * 3600)
        if passedAlone:
            assert m.extra.neighbours == [] and m.forecastsWith() == 'Joint'
        else:
            assert m.extra is None

    @pytest.mark.parametrize('lower', ['alone', 'inputs'])
    def test_where_both_could_be_kept_the_lower_error_is(self, lower):
        m = self._turned()
        low, high = self.MID - 0.01, self.MID
        self.Chronos.errors = {(): low, ('b',): high} if lower == 'alone' else {(): high, ('b',): low}
        self._again(m, 24 * 3600)
        assert m.extra.neighbours == ([] if lower == 'alone' else ['b']) and m.extra.checkError == low

    def test_kept_inputs_are_checked_at_each_turn_that_day_over_a_restart_too(self):
        m = self._turned()
        self.Chronos.errors = {(): self.ABOVE, ('b',): self.MID}
        self._again(m, 24 * 3600)
        self._again(m)
        assert self.checked == [(), ('b',)] and m.extra.neighbours == ['b']
        again = self._restarted(m)
        assert again.extra.neighbours == ['b'] and again.forecastsWith() == 'Joint'
        self.Chronos.errors = {(): self.ABOVE, ('b',): self.ABOVE}
        self._again(again)
        assert self.checked == [(), ('b',)] and again.extra is None and len(self.Search.made) == 2

    @pytest.mark.parametrize('passedAlone', [True, False])
    def test_kept_inputs_wait_for_the_other_streams_after_a_restart(self, passedAlone):
        """Just after a start its streams are not on hand yet: it stays, and has its turn when the wait is over."""
        if not passedAlone:
            self.Chronos.errors = {(): self.ABOVE, ('b',): 0.6}
        m = self._turned()
        self.Chronos.errors = {(): self.ABOVE, ('b',): self.MID}
        self._again(m, 24 * 3600)
        again = self._restarted(m)
        others, self.Chronos.others = self.Chronos.others, staticmethod(lambda uid: {})
        again.inputsFrom = self.now[0] + 1800
        self._again(again, 60)
        assert self.checked == [] and again.extra.neighbours == ['b'] and (self.folder / 'Joint.passed').is_file()
        self.Chronos.others = others
        self._again(again, 1800)
        assert self.checked == [(), ('b',)] and again.extra.neighbours == ['b']

    def test_kept_inputs_do_not_wait_over_a_default_model_that_passed(self):
        m = self._turned()
        self.Chronos.errors = {(): self.ABOVE, ('b',): self.MID}
        self._again(m, 24 * 3600)
        m.inputsFrom = self.now[0] + 1800
        m._tryExtras(m.data, m.horizonSeconds, lastValue=False)
        assert m.extra is None

    def test_inputs_that_failed_do_not_forecast_while_a_later_one_loads(self, monkeypatch):
        m = self._turned()
        monkeypatch.setattr(engine_module, 'AUTO_EXTRAS', [type('Late', (_Extra,), {'readiness': classmethod(lambda cls: None)})])
        self.Chronos.errors = {(): self.MID, ('b',): self.ABOVE}
        self._again(m, 24 * 3600)
        assert m._turnDone is None and m.extra.neighbours == [] and m.extra.checkError == self.MID

    def test_one_bad_turn_alone_does_not_end_the_right_to_forecast_alone(self):
        m = self._turned()
        self.Chronos.errors = {(): self.ABOVE, ('b',): self.MID}
        self._again(m, 24 * 3600)
        assert m.extra.neighbours == ['b'] and m.extra.alone is True
        self.Chronos.errors = {(): self.MID, ('b',): self.ABOVE}
        self._again(m)
        assert m.extra.neighbours == [] and m.forecastsWith() == 'Joint'

    def test_kept_inputs_that_pass_again_stand_unchecked(self):
        m = self._turned()
        self.Chronos.errors = {(): self.ABOVE, ('b',): self.MID}
        self._again(m, 24 * 3600)
        self.Chronos.errors = {(): self.ABOVE, ('b',): 0.6}
        self._again(m)
        self._again(m)
        assert self.checked == [] and m.extra.neighbours == ['b']

    def test_the_engine_hands_chronos_the_other_streams(self):
        chronos = pytest.importorskip('satoriengine.veda.adapters.chronos.chronos_adapter')
        with mock.patch.object(chronos.ChronosAdapter, 'others', None):
            engine = engine_module.Engine.__new__(engine_module.Engine)
            with mock.patch.object(engine_module.EngineStorageManager, 'getInstance', lambda: None):
                engine.__init__()
            assert chronos.ChronosAdapter.others == engine.otherStreams
            assert StreamModel.inputsFrom == self.now[0] + engine_module.CHRONOS_INPUTS_WAIT


class TestTimesFmLoadsOnlyWhereTheMachineCan:
    """TimesFmAdapter.readiness: the model loads in a thread of its own, on a machine with the free memory
    for it, and stays off where a check is too slow (numbers in tasks/todo.md, 2026-12-05)."""

    @pytest.fixture(autouse=True)
    def _a_machine(self, monkeypatch):
        self.module = pytest.importorskip('satoriengine.veda.adapters.timesfm.timesfm_adapter')
        self.Adapter = self.module.TimesFmAdapter
        self.built, self.free = [], [8.0]
        test = self

        class Model:
            def __init__(self, name):
                self.name, self.calls = name, []

            def forecast(self, horizon, inputs):
                self.calls.append((horizon, len(inputs)))
                return np.array([[float(i + 1)] * horizon for i in range(len(inputs))]), None

        def build():
            test.built.append((Model('one'), Model('batch')))
            return test.built[-1]
        monkeypatch.setattr(self.Adapter, '_off', False)
        monkeypatch.setattr(self.Adapter, '_build', staticmethod(build))
        monkeypatch.setattr(self.module, 'TIMESFM_LOAD_WAIT_SECONDS', 0)
        monkeypatch.setattr(self.module, 'freeMemoryGigs', lambda: self.free.pop(0) if len(self.free) > 1 else self.free[0])

    def _loaded(self):
        asked = self.Adapter.readiness()
        if self.Adapter._loader is not None:
            self.Adapter._loader.join(10)
        return asked

    def test_building_the_adapter_loads_nothing_and_its_forecast_is_the_last_value(self):
        adapter = self.Adapter(uid='a')
        data = _hourly(_walk(1, 400))
        assert adapter.predict(data=data, horizonSeconds=DAY)['pred'].iloc[0] == data['value'].iloc[-1]
        assert adapter.fit(data=data).status == 1 and adapter.load('nowhere') is adapter
        assert self.built == [] and self.Adapter._loader is None and adapter.model is None

    def test_asking_starts_the_load_and_does_not_wait_for_it(self, monkeypatch):
        import threading
        go = threading.Event()
        build = self.Adapter._build
        monkeypatch.setattr(self.Adapter, '_build', staticmethod(lambda: go.wait(10) and build()))
        assert self.Adapter.readiness() is None and self.Adapter.readiness() is None     # loading: ask again
        assert self.Adapter.condition(data=range(400)) == 1.0
        go.set()
        self.Adapter._loader.join(10)
        assert self.Adapter.readiness() is True and len(self.built) == 1
        one, batch = self.built[0]
        assert self.Adapter(uid='a').model is one and batch.calls == [(24, 40)]         # the trial check

    def test_swap_does_not_count_and_too_little_free_memory_loads_nothing(self):
        self.free = [3.9]
        assert self.Adapter.condition(data=range(400), availableRamGigs=64.0) == 0.0
        assert self._loaded() is False and self.built == [] and self.Adapter._loader is None
        self.free = [4.0]
        assert self.Adapter.condition(data=range(400), availableRamGigs=0.5) == 1.0

    def test_free_memory_is_the_less_of_the_machine_and_the_container(self, tmp_path, monkeypatch):
        import builtins
        import psutil
        monkeypatch.undo()
        files = {'/sys/fs/cgroup/memory.max': str(3 * 2 ** 30), '/sys/fs/cgroup/memory.current': str(2 ** 30)}
        opened = builtins.open

        def fake(path, *args, **kwargs):
            if str(path).startswith('/sys/fs/cgroup/'):
                if path not in files:
                    raise FileNotFoundError(path)
                target = tmp_path / 'cgroup'
                target.write_text(files[path])
                return opened(target)
            return opened(path, *args, **kwargs)
        with mock.patch.object(psutil, 'virtual_memory', lambda: SimpleNamespace(available=8e9)), \
                mock.patch('builtins.open', fake):
            assert self.module.freeMemoryGigs() == pytest.approx(2 * 2 ** 30 / 1e9)
            files['/sys/fs/cgroup/memory.max'] = 'max'              # no limit on the container
            assert self.module.freeMemoryGigs() == 8.0
            files.clear()                                           # not in a container
            assert self.module.freeMemoryGigs() == 8.0
            files.update({'/sys/fs/cgroup/memory/memory.limit_in_bytes': str(2 ** 31),
                          '/sys/fs/cgroup/memory/memory.usage_in_bytes': str(2 ** 30)})
            assert self.module.freeMemoryGigs() == pytest.approx(2 ** 30 / 1e9)

    @pytest.mark.parametrize('files, cores', [
        ({}, 12),                                                                   # not in a container
        ({'/sys/fs/cgroup/cpu.max': 'max 100000'}, 12),                             # no limit
        ({'/sys/fs/cgroup/cpu.max': '200000 100000'}, 2),
        ({'/sys/fs/cgroup/cpu.max': '50000 100000'}, 1),                            # half a core is one
        ({'/sys/fs/cgroup/cpu/cpu.cfs_quota_us': '300000', '/sys/fs/cgroup/cpu/cpu.cfs_period_us': '100000'}, 3),
        ({'/sys/fs/cgroup/cpu/cpu.cfs_quota_us': '-1', '/sys/fs/cgroup/cpu/cpu.cfs_period_us': '100000'}, 12),
    ])
    def test_the_cores_are_those_the_container_may_use(self, files, cores, tmp_path):
        import builtins
        opened = builtins.open

        def fake(path, *args, **kwargs):
            if str(path).startswith('/sys/fs/cgroup/'):
                if path not in files:
                    raise FileNotFoundError(path)
                target = tmp_path / 'cgroup'
                target.write_text(files[path])
                return opened(target)
            return opened(path, *args, **kwargs)
        with mock.patch.object(os, 'sched_getaffinity', lambda pid: set(range(12)), create=True), \
                mock.patch('builtins.open', fake):
            assert self.module.usableCores() == cores

    def test_too_few_values_does_not_start_the_load(self):
        assert self.Adapter.condition(data=range(349)) == 0.0
        assert self.Adapter._loader is None and self.built == []

    def test_memory_gone_at_the_second_look_loads_nothing(self):
        self.free = [8.0, 3.0]              # another neuron on the machine took it during the wait
        assert self._loaded() is None
        assert self.built == [] and self.Adapter._shared_model is None and self.Adapter.readiness() is False

    def test_a_slow_trial_check_turns_it_off_until_the_next_start(self, monkeypatch):
        monkeypatch.setattr(self.module, 'TIMESFM_MAX_CHECK_SECONDS', -1)
        assert self._loaded() is None
        assert len(self.built) == 1 and self.Adapter._off and self.Adapter._shared_model is None
        assert self._loaded() is False and len(self.built) == 1
        assert self.Adapter.condition(data=range(400)) == 0.0
        self.Adapter._retryAt = 0.0         # and no later time brings it back
        assert self._loaded() is False and len(self.built) == 1

    def test_a_model_that_is_not_kept_leaves_the_memory_at_once(self, monkeypatch):
        import gc, weakref

        class Circle:                       # as the real model: it holds itself
            def __init__(self):
                self.me = self

            def forecast(self, horizon, inputs):
                return None, None
        seen = []

        def build():
            one, batch = Circle(), Circle()
            seen.extend([weakref.ref(one), weakref.ref(batch)])
            return one, batch
        monkeypatch.setattr(self.Adapter, '_build', staticmethod(build))
        monkeypatch.setattr(self.module, 'TIMESFM_MAX_CHECK_SECONDS', -1)
        gc.disable()
        try:
            assert self._loaded() is None and self.Adapter._off
            assert len(seen) == 2 and all(ref() is None for ref in seen)
        finally:
            gc.enable()

    def test_a_failed_load_is_not_tried_again_at_once(self, monkeypatch):
        import time
        calls = []
        build = self.Adapter._build
        monkeypatch.setattr(self.Adapter, '_build', staticmethod(lambda: calls.append(1) or 1 / 0))
        assert self._loaded() is None
        assert calls == [1] and self.Adapter._shared_model is None
        assert self.Adapter._retryAt > time.monotonic() + 3000        # an hour
        assert self._loaded() is False and self._loaded() is False and calls == [1]
        monkeypatch.setattr(self.Adapter, '_build', staticmethod(build))
        self.Adapter._retryAt = time.monotonic() - 1                    # the hour is over
        assert self._loaded() is None and self.Adapter.readiness() is True

    def test_a_check_asks_the_model_once_and_gets_what_one_by_one_gives(self):
        self._loaded()
        one, batch = self.built[0]
        batch.calls.clear()
        adapter, data = self.Adapter(uid='a'), _hourly(_walk(5, 1000))
        frames = [data.iloc[:n] for n in (600, 700, 800)] + [_hourly(np.full(400, 2.0))]     # the last is flat
        many = adapter.predictMany(frames, DAY)
        assert batch.calls == [(24, 3)] and one.calls == []
        steps = [float(np.mean(np.abs(np.diff(f['value'].to_numpy()[-512:])))) for f in frames[:3]]
        assert many == pytest.approx([f['value'].iloc[-1] + (i + 1) * step
                                      for i, (f, step) in enumerate(zip(frames[:3], steps))] + [2.0])
        assert adapter.predict(data=frames[0], horizonSeconds=DAY)['pred'].iloc[0] == pytest.approx(many[0])
        assert one.calls == [(24, 1)]

    def test_the_check_against_the_last_value_goes_through_one_call(self):
        self._loaded()
        _, batch = self.built[0]
        batch.calls.clear()
        beatsLastValue(self.Adapter(uid='a'), _hourly(_walk(6, 1000)), DAY)
        assert batch.calls == [(24, 40)]

    def test_it_leaves_a_model_file_so_the_engine_finds_it_kept(self, tmp_path):
        path = tmp_path / 'deep' / 'TimesFmAdapter.joblib'
        assert self.Adapter(uid='a').save(str(path)) is True and path.is_file()
        assert self.Adapter(uid='a').load(str(path)) is not None
