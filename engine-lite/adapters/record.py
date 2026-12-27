"""A second check against the last value for a pretrained model, by a record of its own past forecasts.

Such a model is not fitted on the stream, so a forecast it made of the past never changes. Each one is kept (Record), one
more comes with each value, and the check (recordBeatsLastValue) rests on up to 400 of them where beatsLastValue makes
40 anew each time. More forecasts allow a softer bar: by chance alone a model gets under it less often. The engine asks
it only where a stream would else be given the last value (StreamModel._byRecord),
and a pass speaks only while the stream moves (moves, on the same rows).
"""
from typing import Optional
import hashlib
import json
import os
import threading
import numpy as np
import pandas as pd
from satoriengine.veda.adapters.interface import CHECK_HISTORY
from satoriengine.veda.adapters.ranges import answersOf, missRange

# The record's rows: every row where the horizon is at most this many median
# gaps of the stream's newest RECORD_NEWEST values (how often it comes now), else the first row of each such part of the horizon. So
# there are 1 to this many rows a horizon (k).
RECORD_ROWS_A_HORIZON = 4
# Judged: the newest max(RECORD_NEWEST, RECORD_NEWEST_A_ROW * k) answered rows.
RECORD_NEWEST = 200
RECORD_NEWEST_A_ROW = 100
# A row is in the record only with this many values up to and with it: a
# forecast from a handful says nothing of the live one, made from 450 or more
# (CHRONOS_MIN_POINTS).
RECORD_MIN_VALUES = 200
# (forecasts, horizons they cover, the most the error may be of the last
# value's): the first line that has enough of both. Under the last one, no.
# Horizons count because answers that overlap let many forecasts through by luck:
# they are n / k, and no more than the time the judged rows cover.
RECORD_BARS = ((200, 100, 0.97), (100, 50, 0.95), (40, 20, 0.90))
# Raise it when what a kept model is given, or how its answer is read, changes
# (ChronosAdapter._grid, _offset): the forecasts held would be of the old way.
# A new file of weights needs no raise (ModelAdapter.weightsId).
RECORD_VERSION = 1
# The stream moves while the mean change of the judged rows' newest so many
# horizons is at least this share of the mean change of them all (moves): the
# record says nothing of a stream that has come to stand still.
STILL_HORIZONS = 3
STILL_SHARE = 0.5


class Record:
    """A stream's forecasts at one horizon by one set of weights: by the row's
    time, what the forecast was made from (a mark) and the forecast. And
    whether it passed (StreamModel._byRecord): None, or the range of its misses
    then ([] without one)."""

    def __init__(self, horizon: Optional[int] = None, weights: str = ''):
        self.horizon, self.weights = horizon, weights
        self.forecasts = {}         # {time of the row, whole seconds: (mark, forecast)}
        self.passed: Optional[list] = None
        self.changed = False        # since it was loaded or saved

    @classmethod
    def load(cls, path: str, horizon: Optional[int], weights: str) -> "Record":
        """The record in the file. An empty one where there is no file, it
        cannot be read, it is an older one or it is of another horizon or
        other weights."""
        record = cls(horizon, weights)
        try:
            with open(path) as kept:
                state = json.load(kept)
            if (state['version'], state['horizon'], state['weights']) == (RECORD_VERSION, horizon, weights):
                record.forecasts = {
                    int(at): (str(mark), float(forecast))
                    for at, mark, forecast in state['forecasts']}
                if state.get('passed') is not None:
                    record.passed = [float(v) for v in state['passed']]
        except (OSError, KeyError, OverflowError, TypeError, ValueError):
            pass
        return record

    def save(self, path: str) -> bool:
        """Written beside and then put in its place, so the file is never half
        of one."""
        part = f'{path}.{os.getpid()}.{threading.get_ident()}.part'
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(part, 'w') as kept:
                json.dump({
                    'version': RECORD_VERSION, 'horizon': self.horizon, 'weights': self.weights, 'passed': self.passed,
                    'forecasts': [[at, mark, forecast] for at, (mark, forecast) in self.forecasts.items()]}, kept)
            os.replace(part, path)
        except OSError:
            if os.path.isfile(part):
                os.remove(part)
            return False
        self.changed = False
        return True


def _recordRows(times: pd.Series, horizonSeconds: Optional[int]) -> tuple:
    """(the rows a record holds a forecast from, answered or not, and k: how
    many of them a horizon). The parts of a horizon are fixed ones of the
    clock, so the rows stay the same ones as values come."""
    every = np.arange(len(times))
    if horizonSeconds is None:
        return every, 1
    newest = times.iloc[-RECORD_NEWEST:]
    gap = newest.diff().median().total_seconds() if len(newest) > 1 else 0.0
    if gap > 0 and horizonSeconds <= RECORD_ROWS_A_HORIZON * gap:
        return every, max(1, round(horizonSeconds / gap))
    part = times.astype('int64').to_numpy() // int(horizonSeconds * 1e9 / RECORD_ROWS_A_HORIZON)
    return np.flatnonzero(np.r_[True, part[1:] != part[:-1]][:len(times)]), RECORD_ROWS_A_HORIZON


def _judgedRows(data: pd.DataFrame, horizonSeconds: Optional[int]) -> tuple:
    """(the values, their times as whole seconds, the row that answers each,
    the rows judged and k). Judged are the newest max(RECORD_NEWEST,
    RECORD_NEWEST_A_ROW * k) answered rows of _recordRows that have
    RECORD_MIN_VALUES values."""
    values = pd.to_numeric(data['value'], errors='coerce').to_numpy(dtype=np.float64)
    # whole seconds, as the store keeps them: central's times have fractions,
    # and an entry must still fit after a restart
    times = pd.to_datetime(data['date_time']).dt.floor('S')
    at = times.astype('int64').to_numpy() // 10 ** 9
    answer = answersOf(times, horizonSeconds)
    rows, k = _recordRows(times, horizonSeconds)
    # of two rows at one time the later one: the record is by time
    rows = rows[np.r_[at[rows[1:]] != at[rows[:-1]], True][:len(rows)]]
    rows = rows[(answer[rows] < len(data)) & (rows + 1 >= RECORD_MIN_VALUES)][-max(RECORD_NEWEST, RECORD_NEWEST_A_ROW * k):]
    return values, at, answer, rows, k


def moves(data: pd.DataFrame, horizonSeconds: Optional[int]) -> bool:
    """Whether the stream moves: of the rows the record judges, the change from
    a row to its answer is on the newest STILL_HORIZONS * k at least
    STILL_SHARE of what it is on them all. Not with no such rows, where nothing
    ever changed or where a value is no number."""
    values, _, answer, rows, k = _judgedRows(data, horizonSeconds)
    if not len(rows):
        return False
    changes = np.abs(values[answer[rows]] - values[rows])
    usual = changes.mean()
    return bool(0 < usual < np.inf and changes[-STILL_HORIZONS * k:].mean() >= STILL_SHARE * usual)


def recordBeatsLastValue(model, data: pd.DataFrame, horizonSeconds: Optional[int], record: Record) -> bool:
    """
    The check of a model trained beforehand (ModelAdapter.keepsRecord) that
    failed beatsLastValue. It
    makes all the forecasts the record lacks or has to make again, the newest
    first, in one predictMany (which steps aside for predictions between its
    batches), each as beatsLastValue makes one: from only the values up to its
    row, the last CHECK_HISTORY of them. One whose values have changed since (a
    late value, a correction, older history) is made again. Judged are the newest
    max(RECORD_NEWEST, RECORD_NEWEST_A_ROW * k) answered rows that have
    RECORD_MIN_VALUES values: its error is at
    most the bar (RECORD_BARS) of the last value's, by how many forecasts and
    horizons it covers. The model is left with missRange and checkError of the
    judged forecasts. While it is not loaded nothing is made and the answer is
    False. Where predictMany raises, the record is as it was.
    """
    model.missRange, model.checkError = None, float('inf')
    if model.model is None:
        return False
    values, at, answer, rows, k = _judgedRows(data, horizonSeconds)

    marks = {}
    for row in rows:
        first = max(0, row + 1 - CHECK_HISTORY)
        mark = hashlib.sha1(at[first:row + 1].tobytes())
        mark.update(values[first:row + 1].tobytes())
        marks[row] = mark.hexdigest()[:16]

    held = {
        int(at[row]): record.forecasts[int(at[row])] for row in rows
        if record.forecasts.get(int(at[row]), (None,))[0] == marks[row]}
    making = [row for row in rows[::-1] if int(at[row]) not in held]
    if making:
        frames = [data.iloc[max(0, row + 1 - CHECK_HISTORY):row + 1] for row in making]
        for row, forecast in zip(making, model.predictMany(frames, horizonSeconds)):
            held[int(at[row])] = marks[row], float(forecast)
    judged = rows
    forecasts = np.array([held[int(at[row])][1] for row in judged], dtype=np.float64)
    record.changed = record.changed or bool(making) or len(held) != len(record.forecasts)
    record.forecasts = held
    misses = values[answer[judged]] - forecasts
    error = np.abs(misses).sum()
    lastValueError = np.abs(values[answer[judged]] - values[judged]).sum()
    model.missRange = missRange(misses)
    if not (lastValueError > 0 and np.isfinite(error)):
        return False
    model.checkError = float(error / lastValueError)
    covered = len(judged) / k
    if horizonSeconds is not None and len(judged):
        covered = min(covered, (at[judged[-1]] - at[judged[0]] + horizonSeconds) / horizonSeconds)
    for count, horizons, most in RECORD_BARS:
        if len(judged) >= count and covered >= horizons:
            return bool(error <= most * lastValueError)
    return False
