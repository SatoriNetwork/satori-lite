"""The 80% range around a forecast: where the value is expected 8 times in 10.

It is made of misses: how far forecasts like this one were from the truth on
the stream's own past, each made from only the values before it. The range is
the forecast plus the 10% and the 90% point of them. A model's misses are
those of its check against the last value (beatsLastValue,
recordBeatsLastValue, XgbAdapter._check, NeighboursAdapter's _checked). The last value's are the stream's changes over
the horizon, so a stream no model forecasts has an honest range too.
"""
from typing import Optional
import numpy as np
import pandas as pd

RANGE_POINTS = (0.10, 0.90)
# Under this many misses there is no range: its ends would be the two or three
# widest of them.
RANGE_MIN_MISSES = 20
# The newest changes the last value's range is made of: as many values as a
# neuron reads of a stream that is new to it.
RANGE_HISTORY = 1000


def missRange(misses) -> Optional[tuple]:
    """(the 10% point, the 90% point) of these misses (the truth less the
    forecast), None with too few. 'weibull' is the rule by which the next
    miss falls between the two 80% of the time however few there are; the
    usual one (linear) gives 76% at 40 misses."""
    misses = np.asarray(misses, dtype=float)
    misses = misses[np.isfinite(misses)]
    if len(misses) < RANGE_MIN_MISSES:
        return None
    low, high = np.quantile(misses, RANGE_POINTS, method='weibull')
    return float(low), float(high)


def answersOf(times: pd.Series, horizonSeconds: Optional[int]) -> np.ndarray:
    """For each row, the row its forecast is judged against: the next one or,
    with a horizon, the first at or after the top of the clock hour plus the
    horizon. len(times) where it has not come yet."""
    if horizonSeconds is None:
        return np.arange(1, len(times) + 1)
    return np.asarray(times.searchsorted(
        times.dt.floor('H') + pd.Timedelta(seconds=horizonSeconds)))


def changeRange(data: pd.DataFrame, horizonSeconds: Optional[int]) -> Optional[tuple]:
    """missRange of the last value on this stream's past."""
    values = pd.to_numeric(data['value'], errors='coerce').to_numpy(dtype=float)
    answer = answersOf(pd.to_datetime(data['date_time']), horizonSeconds)
    answered = np.flatnonzero(answer < len(data))[-RANGE_HISTORY:]
    return missRange(values[answer[answered]] - values[answered])


def rangeAround(forecast: float, misses: Optional[tuple]) -> Optional[tuple]:
    """(low, high) around the forecast, which is never outside it. None
    without misses, or where an end is not a number."""
    if misses is None:
        return None
    low, high = forecast + min(misses[0], 0.0), forecast + max(misses[1], 0.0)
    return (low, high) if np.isfinite(low) and np.isfinite(high) else None
