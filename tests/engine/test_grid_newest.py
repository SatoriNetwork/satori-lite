"""The grid XgbAdapter and NeighboursAdapter read: its last row holds the newest value."""

import numpy as np
import pandas as pd
import pytest

from satoriengine.veda.adapters.xgboost.preprocess import xgbDataPreprocess
from satoriengine.veda.adapters.xgboost.xgb import XgbAdapter

HOUR = pd.Timedelta(hours=1)


def _frame(times):
    return pd.DataFrame({'date_time': times, 'value': np.arange(float(len(times))), 'id': 'x'})


def _hours(n=100):
    return pd.date_range('2026-11-02', periods=n, freq='h', tz='UTC')


@pytest.mark.parametrize('seconds', [-2, 2, -600, 2400])
def test_the_newest_value_is_the_last_row_early_late_or_shifted(seconds):
    times = _hours()
    times = times.append(pd.DatetimeIndex([times[-1] + HOUR + pd.Timedelta(seconds=seconds)]))
    data = xgbDataPreprocess(_frame(times))
    assert data.dataset['value'].iloc[-1] == 100
    assert data.observed.iloc[-1] == times[-1]
    assert abs(data.dataset.index[-1] - times[-1]) <= HOUR / 2
    # the grid keeps its phase: it starts at the oldest row
    assert ((data.dataset.index - times[0]) % pd.Timedelta(data.sampling_frequency)
            == pd.Timedelta(0)).all()


def test_values_a_few_seconds_off_the_hour():
    for seed in range(20):
        # 500 values: few enough distinct gaps that no time is rounded first
        off = np.random.default_rng(seed).integers(-5, 6, 500)
        times = _hours(500) + pd.to_timedelta(off, unit='s')
        assert xgbDataPreprocess(_frame(times)).dataset['value'].iloc[-1] == 499, seed


@pytest.mark.parametrize('horizon', [None, 86400])
def test_the_adapter_reads_an_early_value_and_the_last_row_has_no_target(horizon):
    times = _hours()
    times = times.append(pd.DatetimeIndex([times[-1] + HOUR - pd.Timedelta(seconds=2)]))
    adapter = XgbAdapter()
    dataset, _ = adapter._manageData(_frame(times), horizon)
    assert adapter._lastObservedValue == 100
    assert dataset['change1'].iloc[-1] == 1
    assert np.isnan(dataset['tomorrow'].iloc[-1])


def test_a_value_on_the_grid_is_read_as_before():
    times = _hours()
    data = xgbDataPreprocess(_frame(times))
    assert list(data.dataset.index) == list(times)
    assert list(data.dataset['value']) == list(np.arange(100.0))
    assert list(data.observed) == list(times)


@pytest.mark.parametrize('cadence', ['1D', '2h', '12h'])
def test_a_long_gap_a_little_short_of_the_hour_keeps_its_cadence(cadence):
    step = pd.Timedelta(cadence)
    for seed in range(30):
        off = np.random.default_rng(seed).integers(-20, 21, 100)
        times = (pd.date_range('2026-05-02', periods=100, freq=step, tz='UTC')
                 + pd.to_timedelta(off, unit='s'))
        data = xgbDataPreprocess(_frame(times))
        assert pd.Timedelta(data.sampling_frequency) == step, seed
        assert list(data.dataset['value']) == list(np.arange(100.0)), seed


def _jittered(n=100):
    # enough distinct gaps that times are rounded into steps
    off = np.random.default_rng(1).integers(-20, 21, n)
    return _hours(n) + pd.to_timedelta(off, unit='s')


@pytest.mark.parametrize('row', [50, 99])
def test_a_step_with_two_values_keeps_the_newer_one(row):
    times = _jittered()
    frame = _frame(times)
    later = pd.DataFrame(
        {'date_time': [times[row] + pd.Timedelta(minutes=10)], 'value': [500.0], 'id': 'x'})
    frame = pd.concat([frame, later]).sort_values('date_time').reset_index(drop=True)
    data = xgbDataPreprocess(frame)
    assert len(data.dataset) == 100
    assert data.dataset['value'].iloc[row] == 500
    assert data.observed.iloc[row] == times[row] + pd.Timedelta(minutes=10)


@pytest.mark.parametrize('row', [50, 99])
def test_of_two_values_at_one_time_the_later_row_is_kept(row):
    times = _hours()
    frame = pd.concat([_frame(times), pd.DataFrame(
        {'date_time': [times[row]], 'value': [500.0], 'id': 'x'})])
    frame = frame.sort_values('date_time', kind='stable').reset_index(drop=True)
    data = xgbDataPreprocess(frame)
    assert len(data.dataset) == 100
    assert data.dataset['value'].iloc[row] == 500
