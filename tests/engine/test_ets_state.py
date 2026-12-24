"""ETSAdapter forecasts from its fitted state only for the series that state has seen."""

from unittest import mock

import numpy as np
import pandas as pd

from satoriengine.veda.adapters.ets.ets_model import ETSAdapter

DAY = 86400


def _frame(values):
    return pd.DataFrame({
        'date_time': pd.date_range('2026-01-01', periods=len(values), freq='h', tz='UTC'),
        'value': values, 'id': 'x'})


def _walk(n=600):
    return np.cumsum(np.random.default_rng(1).normal(0, 1, n))


def _say(adapter, values):
    return adapter.predict(data=_frame(values), horizonSeconds=DAY)['pred'].iloc[0]


def _fitted(values):
    adapter = ETSAdapter()
    adapter.fit(data=_frame(values))
    return adapter


def test_a_window_that_moved_on_is_fitted_anew():
    walk = _walk()
    adapter = _fitted(walk[:300])
    for window in (walk[100:400], walk[108:408]):       # the same length, and a little longer
        assert abs(_say(adapter, window) - _say(_fitted(window), window)) < 0.05
    assert abs(_say(adapter, walk[300:600]) - walk[599]) < 3


def test_appended_values_still_come_from_the_state():
    walk = _walk()
    adapter = _fitted(walk[:300])
    with mock.patch.object(ETSAdapter, '_fitFresh', side_effect=AssertionError('fitted anew')):
        for upTo in (300, 303, 310):
            _say(adapter, walk[:upTo])


def test_a_saved_state_without_a_digest_is_not_reused(tmp_path):
    walk, path = _walk(), str(tmp_path / 'ETSAdapter.joblib')
    adapter = _fitted(walk[:300])
    del adapter._cache['digest']                        # a file from before it was kept
    assert adapter.save(path)
    loaded = ETSAdapter()
    assert loaded.load(path) is loaded and loaded._cache is not None
    assert abs(_say(loaded, walk[300:600]) - walk[599]) < 3
