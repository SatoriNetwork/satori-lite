"""Other streams as inputs: for a stream with a horizon, a ridge on the stream's
own changes and on the recent changes of up to MAX_INPUTS other streams this
neuron holds, the ones a search finds to lower the error on the stream's past.

Tested offline before it was written here (forecast-data/results/
inputs-search-2, tasks/todo.md 2026-12-06): on streams with nothing to find it
is used in under 0.5% of the weeks, and where other streams lead it finds them.
The search below is that one. It gave the tested file's answers on the
same values (inputs-search-2/same_as_tested.py), and tests/engine/
test_neighbours_unit.py pins some of them.

Two changes measured on 2026-12-10 (forecast-data/results/inputs-search-3,
its search3.py is this search with both on): a stream slower than hourly is
read in its own steps, so a stream with a value a day can be an input (an
hourly or faster one is read as before), and with more than _KEEP other
streams a screen picks the _KEEP that go through the rounds, which holds
the search's quality and time at 1,000 of them.

Two more measured on 2026-12-19 (forecast-data/results/inputs-cadence-2, its
changes.py: 'BC at'), both for a stream slower than hourly alone, as the pulse
streams are: it reads a faster input once a step of its own (_changes), and
where the search finds nothing on its whole past it runs again on the days the
faster inputs cover (fit), as a neuron holds about 208 days of an hourly one.

The correlation profile (profileOf, 2026-12-20) forecasts nothing: for each other
stream it says how strongly its changes go with what the stream's own past
leaves, how far ahead it moves, which way, and whether that holds over the
stream's past. Correlation proposes, the search's check decides. Every reading
of another stream, the search's and the profile's, goes through `uniform`.

What the inputs add (adds, 2026-12-20): the model is a ridge on the stream's own
changes too, so on a stream whose own past is predictable it beats the last
value with an unrelated stream beside it (forecast-data/results/rank-istreams/
wider: on such streams with nothing planted its inputs added under 1%). The
check's error against the same ridge with no input says what the inputs give.

A lead, measured on 2026-12-20 (forecast-data/results/rank-istreams/wider, its
wider.py: 'lead1', which passed every limit fixed before the run): beside a
stream's newest changes, its change over one span at the one lead, 1 to 7
spans back, that goes most with what the stream's own past leaves on the rows
a search may read (_withLeads), so a move repeated a week later is found.
Measured there and not built: all 7 leads as columns (no better on real
streams), a slower stream's age (it passed alone, and missed a limit beside
the lead: wider/built), proportional changes, no screen and 6 inputs, and
inputs on a stream whose default model passes (each missed a limit or gained
too little).
"""
from statistics import NormalDist
from typing import Callable, Union
import os
import joblib
import numpy as np
import pandas as pd
from satorilib.logging import info, debug, warning, error
from satoriengine.veda.adapters.interface import (
    ModelAdapter, TrainingResult,
    CHECK_MIN_ROWS as _MIN_FIT, CHECK_PERIODS as _PERIODS,
    CHECK_MAX_ERROR as _MAX_ERROR, CHECK_MIN_WINS as _MIN_WINS, CHECK_HISTORY as _HISTORY)
from satoriengine.veda.adapters.ranges import missRange
from satoriengine.veda.priority import stepAside
from satoriengine.veda.adapters.xgboost.xgb import XgbAdapter

# Bumped when the saved model's meaning changes. A model of a stream slower than
# hourly has its own, so that an hourly stream's saved before it still loads.
_SCHEMA_VERSION = 2
_SLOW_SCHEMA_VERSION = 3

_HOUR = 3600 * 10 ** 9
_MINUTE = 60 * 10 ** 9
# What another stream gives: its change over the last 1, 2, 3 of its units and
# over the last 24 hours. Its unit is an hour, or its own step where that is
# longer (_unit).
_LAGS = (1, 2, 3, 24)
# A neighbour's value counts only if it is this much older than the row it is
# used on. The values of an hour arrive in any order, so a model trained on
# same hour values would be given older ones when it forecasts.
_DELAY = 30 * 60 * 10 ** 9
# And no older than this many of its units past that: an older one is no value.
_FRESH = 3
# The stream's own inputs: the default model's changes and "over" columns.
_OWN = [f'change{lag}' for lag in (1, 2, 3, 5, 8, 13, 21, 34, 55)] + ['over_day', 'over_week', 'over_same_time']
_ALPHA = 100.0
_MAX_INPUTS = 3         # neighbours in one model
_MIN_GAIN = 0.01        # a round must lower the error over the stretches by this share
_BLOCKS = 5             # stretches a candidate is judged on
_MIN_ROWS = 200         # fewer full rows to fit on: not tried
_SHARED_MIN_ROWS = 60   # the same, and the rows in all, for the search on the
_SHARED_MIN_FIT = 150   # days a slow stream shares with its faster inputs
_KEEP = 100             # with more other streams than this, the ones a screen ranks first go through the rounds
# Beside its newest changes a neighbour gives its change at one lead
# (_withLeads): over one span, this many spans back.
LEAD_SPANS = (1, 2, 3, 4, 5, 6, 7)
_MORE = ('lead',)
# The profile: a stream's change over one span (the horizon, or the forecast
# stream's step where that is longer) is tried this many spans back; 0 is the
# newest change that can be read.
LEADS = tuple(range(8))
PROFILED = 10           # entries a profile keeps, the strongest first
_CHANCE = 0.05          # how seldom the strongest of unrelated streams passes the chance level
_PROFILE_MIN_ROWS = 60  # fewer rows with a value at a lead: no correlation there
_BLOCK_MIN_ROWS = 10    # the same, for one stretch of the past


def _ns(times) -> np.ndarray:
    """Times as UTC nanoseconds."""
    return pd.DatetimeIndex(pd.to_datetime(times, utc=True)).asi8


def _unit(pt: np.ndarray) -> int:
    """The length a stream's changes and freshness are counted in, in ns: an
    hour, or its own step where that is longer (the middle gap between its
    values, to the whole minute)."""
    if len(pt) < 3:
        return _HOUR
    return max(_HOUR, int(round(float(np.median(np.diff(pt))) / _MINUTE)) * _MINUTE)


def _asOf(pt: np.ndarray, pv: np.ndarray, at: np.ndarray, fresh: int) -> np.ndarray:
    """The stream's newest value at or before each time `at`, NaN where it
    has none within `fresh`."""
    i = np.searchsorted(pt, at, side='right') - 1
    has = i >= 0
    j = np.where(has, i, 0)
    return np.where(has & (at - pt[j] <= fresh), pv[j], np.nan)


def uniform(pt: np.ndarray, pv: np.ndarray, at: np.ndarray, back: int, over: int) -> np.ndarray:
    """The one way a stream is read on another stream's clock, whatever the two
    cadences: its change over `over` ns as it was known at each time `at`
    less `back` ns. Each end is the stream's newest value by then, and NaN
    where that is older than _FRESH of the stream's own units: a slower stream
    is held, a faster one is read at the two ends, one that went quiet gives
    nothing. No value from after `at` is read."""
    fresh = _FRESH * _unit(pt)
    return _asOf(pt, pv, at - back, fresh) - _asOf(pt, pv, at - back - over, fresh)


def _changes(pt: np.ndarray, pv: np.ndarray, rowNs: np.ndarray, step: int = _HOUR) -> np.ndarray:
    """(rows, len(_LAGS)): the stream's change over its last 1, 2, 3 units
    and over the last 24 hours, as known _DELAY before each row's time.
    `step` is the unit of the stream that is forecast: where it is longer, the
    changes are over 1, 2, 3 of those."""
    at = rowNs - _DELAY
    unit = max(_unit(pt), step)
    spans = [lag * unit for lag in _LAGS[:3]] + [_LAGS[3] * _HOUR]
    return np.stack([uniform(pt, pv, at, 0, span) for span in spans], axis=1)


def _ranks(x: np.ndarray) -> np.ndarray:
    ranks = pd.Series(x).rank().to_numpy()
    return ranks - ranks.mean()


def _atLeads(pt: np.ndarray, pv: np.ndarray, at: np.ndarray, span: int) -> np.ndarray:
    """(rows, len(LEAD_SPANS)): the stream's change over one span at each
    lead, what `uniform` gives for it (back: the lead's spans, over: one
    span), with each end read once."""
    fresh = _FRESH * _unit(pt)
    ends = {k: _asOf(pt, pv, at - k * span, fresh) for k in {*LEAD_SPANS, *(k + 1 for k in LEAD_SPANS)}}
    return np.stack([ends[k] - ends[k + 1] for k in LEAD_SPANS], axis=1)


def _withLeads(T: dict, fit: np.ndarray, candidates: list) -> None:
    """Fills, for each candidate, its last column of the table and which it
    is (T['leads']): the stream's change over one span at the lead of
    LEAD_SPANS that goes most with what the stream's own inputs leave, on
    the fit's rows alone (the correlation of ranks, the profile's way). In
    place: every search picks its candidates' leads anew before it reads
    them. Nothing where the table holds no streams to read (T['streams'])."""
    streams = T.get('streams')
    if not streams:
        return
    own = _ridge(T, [], fit)
    left = T['y'][fit] - (_say(T, [], own, fit) if own is not None else 0.0)
    at, span = T['rowNs'] - _DELAY, T['span']
    ranked = {}     # the ranks of what is left, on the rows a lead has values for: streams held alike share them
    for c in candidates:
        stepAside()     # prediction first: a new value's forecast is made before the next stream
        columns = _atLeads(*streams[c], at, span)
        most, best = 0.0, 0
        for i in range(len(LEAD_SPANS)):
            x = columns[fit, i]
            has = np.isfinite(x)
            if has.sum() < _PROFILE_MIN_ROWS:
                continue
            key = has.tobytes()
            if key not in ranked:
                ranked[key] = _ranks(left[has])
            a, b = ranked[key], _ranks(x[has])
            spread = float(np.sqrt((a @ a) * (b @ b)))
            together = abs(float(a @ b)) / spread if spread > 0 else 0.0
            if together > most:
                most, best = together, i
        T['nb'][:, c, -1], T['leads'][c] = columns[:, best], LEAD_SPANS[best]


def chance(tries: int, rows: int, overlap: int = 1) -> float:
    """How strong a correlation must be to count: the level the strongest of
    `tries` unrelated streams passes _CHANCE of the time, on `rows` rows.
    `overlap`: how many rows in a row share their answer's hours (a day ahead
    on hourly values: 24), which count as one. 1.0, never passed, with too
    little to go on."""
    rows = rows // max(1, overlap)
    if rows < 2 or tries < 1:
        return 1.0
    return min(1.0, NormalDist().inv_cdf(1 - _CHANCE / (2 * tries)) / float(np.sqrt(rows)))


def _together(a: np.ndarray, b: np.ndarray) -> float:
    """How far two columns go together, from -1 to 1: the correlation of
    their ranks, so that one large move does not speak for all. 0 where one
    of them does not move."""
    a, b = pd.Series(a).rank().to_numpy(), pd.Series(b).rank().to_numpy()
    a, b = a - a.mean(), b - b.mean()
    spread = float(np.sqrt((a @ a) * (b @ b)))
    return float(a @ b) / spread if spread > 0 else 0.0


def _profile(left: np.ndarray, at: np.ndarray, held: dict, span: int, overlap: int) -> list:
    """The profile of the other streams (`held`: {uuid: (times, values)})
    against `left`, what the stream's own past leaves of each answer, read at
    the times `at`. For each stream, its lead with the strongest correlation:
    {uuid, score, strength, lead, sign, steady, tries, rows}.

    strength: that correlation's size. lead: how many spans back the change
    is (LEADS). sign: 1 where the two move the same way, -1 the other way.
    steady: in how many of the _BLOCKS stretches of the past the correlation
    has that sign and at least half that size. tries: every stream at every
    lead, what the chance level is set for. rows: the rows it stands on, an
    answer's shared hours counted once. score: the strength above the
    chance level, times the share of stretches it is steady in; 0 for what
    chance alone gives. The PROFILED strongest, the highest score first."""
    tries = len(held) * len(LEADS)
    entries = []
    for uuid in sorted(held):
        stepAside()     # prediction first: a new value's forecast is made before the next stream
        pt, pv = held[uuid]
        best = None
        for lead in LEADS:
            x = uniform(pt, pv, at, lead * span, span)
            has = np.isfinite(x)
            if has.sum() < _PROFILE_MIN_ROWS:
                continue
            together = _together(left[has], x[has])
            if best is None or abs(together) > abs(best[0]):
                best = (together, lead, x, has)
        if best is None or best[0] == 0:
            continue
        together, lead, x, has = best
        steady = 0
        for block in np.array_split(np.arange(len(left)), _BLOCKS):
            rows = block[has[block]]
            if len(rows) >= _BLOCK_MIN_ROWS:
                there = _together(left[rows], x[rows])
                steady += there * together > 0 and abs(there) >= abs(together) / 2
        rows = int(has.sum())
        strength = abs(together)
        entries.append(dict(
            uuid=uuid,
            score=max(0.0, strength - chance(tries, rows, overlap)) * steady / _BLOCKS,
            strength=strength, lead=lead, sign=1 if together > 0 else -1, steady=int(steady),
            tries=tries, rows=rows // max(1, overlap)))
    entries.sort(key=lambda entry: (-entry['score'], -entry['strength'], entry['uuid']))
    return entries[:PROFILED]


def _x(T: dict, chosen: list, rows: np.ndarray) -> np.ndarray:
    return np.hstack([T['own'][rows]] + [T['nb'][rows, c] for c in chosen]) if chosen else T['own'][rows]


def _ridge(T: dict, chosen: list, train: np.ndarray) -> Union[np.ndarray, None]:
    """The weights of a ridge with no constant (with nothing to go on it says
    the last value), each column in units of its own spread on the rows of
    the fit. None with too few full rows."""
    x = _x(T, chosen, train)
    full = np.isfinite(x).all(axis=1)
    if full.sum() < T.get('minRows', _MIN_ROWS):
        return None
    x, y = x[full], T['y'][train][full]
    spread = x.std(axis=0)
    spread[~(spread > 0)] = 1.0
    a = x / spread
    return np.linalg.solve(a.T @ a + _ALPHA * np.eye(a.shape[1]), a.T @ y) / spread


def _say(T: dict, chosen: list, weights: np.ndarray, rows: np.ndarray) -> np.ndarray:
    return np.nan_to_num(_x(T, chosen, rows)) @ weights


def _stretches(T: dict, fit: np.ndarray) -> list:
    """[(the rows a stretch is forecast from, the stretch)]: the fit's rows in
    _BLOCKS stretches. A stretch is forecast from the rows answered before it
    starts and the rows that start after its last answer, so no row of the
    fit shares an answer's hours with it."""
    out = []
    for block in np.array_split(fit, _BLOCKS):
        before = T['targetNs'][fit] <= T['rowNs'][block[0]]
        after = T['rowNs'][fit] >= T['targetNs'][block].max()
        out.append((fit[before | after], block))
    return out


def _error(T: dict, chosen: list, stretches: list) -> Union[float, None]:
    """The error of a ridge on these neighbours over all the stretches. None
    where it cannot be fitted."""
    error_ = 0.0
    for train, block in stretches:
        weights = _ridge(T, chosen, train)
        if weights is None:
            return None
        error_ += float(np.abs(T['y'][block] - _say(T, chosen, weights, block)).sum())
    return error_


def _screen(T: dict, fit: np.ndarray, candidates: list) -> list:
    """The _KEEP candidates that explain most of what the own inputs leave on
    the fit's rows, each alone, by a ridge on its columns (the share of the
    left over squares it takes away). All of them when there are no more
    than _KEEP. One that cannot be fitted is left out, as the rounds would
    leave it out."""
    if len(candidates) <= _KEEP:
        return list(candidates)
    own = _ridge(T, [], fit)
    left = T['y'][fit] - (_say(T, [], own, fit) if own is not None else 0.0)
    scored = []
    for c in candidates:
        stepAside()     # prediction first: a new value's forecast is made before the next candidate
        x = T['nb'][fit, c]
        full = np.isfinite(x).all(axis=1)
        if full.sum() < T.get('minRows', _MIN_ROWS):
            continue
        x, r = x[full], left[full]
        spread = x.std(axis=0)
        spread[~(spread > 0)] = 1.0
        a = x / spread
        weights = np.linalg.solve(a.T @ a + _ALPHA * np.eye(a.shape[1]), a.T @ r)
        total = float(r @ r)
        scored.append((-(1.0 - float(((r - a @ weights) ** 2).sum()) / total) if total > 0 else 0.0, c))
    return sorted(c for _, c in sorted(scored)[:_KEEP])


def _select(T: dict, fit: np.ndarray, candidates: list) -> list:
    """The neighbours to use, in the order found: each round tries every
    candidate (of the screened ones) as one more input and keeps the one
    with the lowest error over the stretches, while that is at least
    _MIN_GAIN lower than the best so far (the last value or the ridge on the
    own inputs alone, whichever is better)."""
    candidates, chosen = sorted(candidates), []
    if len(fit) < T.get('minRows', _MIN_ROWS) + _BLOCKS:
        return chosen
    candidates = _screen(T, fit, candidates)
    stretches = _stretches(T, fit)
    best = float(np.abs(T['y'][fit]).sum())
    own = _error(T, [], stretches)
    if own is not None:
        best = min(best, own)
    while len(chosen) < _MAX_INPUTS:
        tried = []
        for c in candidates:
            if c in chosen:
                continue
            stepAside()     # prediction first: a new value's forecast is made before the next candidate
            error_ = _error(T, chosen + [c], stretches)
            if error_ is not None:
                tried.append((error_, c))
        if not tried:
            break
        error_, c = min(tried)
        if not error_ <= best * (1 - _MIN_GAIN):
            break
        chosen, best = chosen + [c], error_
    return chosen


def _searched(T: dict, fit: np.ndarray, candidates: list, rows: np.ndarray) -> tuple:
    """(the changes expected for `rows`, the neighbours used, the weights, the
    lead each of them is read at: None where the table holds no streams to
    read). Zeros with no neighbour worth using. Each candidate's lead is
    picked first, on the fit's rows alone."""
    _withLeads(T, fit, candidates)
    chosen = _select(T, fit, candidates)
    weights = _ridge(T, chosen, fit) if chosen else None
    if weights is None:
        return np.zeros(len(rows)), [], None, None
    leads = [int(T['leads'][c]) for c in chosen] if T.get('streams') else None
    return _say(T, chosen, weights, rows), chosen, weights, leads


def _search(T: dict, fit: np.ndarray, candidates: list, rows: np.ndarray) -> tuple:
    """(the changes expected for `rows`, the neighbours used, the weights)."""
    return _searched(T, fit, candidates, rows)[:3]


def _checked(T: dict, fit: np.ndarray, candidates: list, misses: Union[list, None] = None) -> tuple:
    """The engine's check (XgbAdapter._check's way), on the whole procedure,
    the screen included: the newest half of the rows in _PERIODS periods, each forecast by a search
    of only the rows answered by its start. (Whether it passed: the error at
    most _MAX_ERROR of the last value's and lower in _MIN_WINS of the
    periods; the error as a share of the last value's over the periods it
    looked at; the periods won.) It stops once it can no longer pass.
    `misses` gets how far each forecast was off."""
    error_, last, wins = 0.0, 0.0, 0
    for done, period in enumerate(np.array_split(fit[len(fit) // 2:], _PERIODS), 1):
        known = fit[T['targetNs'][fit] <= T['rowNs'][period[0]]]
        said = _search(T, known, candidates, period)[0]
        y = T['y'][period]
        if misses is not None:
            misses.extend(y - said)
        periodError, periodLast = float(np.abs(y - said).sum()), float(np.abs(y).sum())
        error_, last, wins = error_ + periodError, last + periodLast, wins + (periodError < periodLast)
        if done - wins > _PERIODS - _MIN_WINS:
            break
    share = error_ / last if last > 0 else np.inf
    return bool(done == _PERIODS and share <= _MAX_ERROR and wins >= _MIN_WINS), share, wins


def _ownChecked(T: dict, fit: np.ndarray) -> float:
    """The error, as a share of the last value's, of the ridge on the stream's
    own inputs alone, over the periods _checked forecasts and from the same
    rows. Where it cannot be fitted it says the last value."""
    error_, last = 0.0, 0.0
    for period in np.array_split(fit[len(fit) // 2:], _PERIODS):
        known = fit[T['targetNs'][fit] <= T['rowNs'][period[0]]]
        weights = _ridge(T, [], known) if len(known) else None
        y = T['y'][period]
        error_ += float(np.abs(y - (_say(T, [], weights, period) if weights is not None else 0.0)).sum())
        last += float(np.abs(y).sum())
    return error_ / last if last > 0 else np.inf


class NeighboursAdapter(ModelAdapter):

    checksItself = True     # _checked, inside fit

    # Set by the Engine: given a stream's uuid, the values of the other
    # streams this neuron holds, as {uuid: DataFrame with date_time and value}.
    others: Union[Callable[[str], dict], None] = None

    @staticmethod
    def condition(*args, **kwargs) -> float:
        return 1.0 if NeighboursAdapter.others is not None else 0

    def __init__(self, **kwargs):
        super().__init__()
        self.uid: str = str(kwargs.get('uid') or '')
        # The ridge's weights: the own inputs, then for each neighbour its
        # len(_LAGS) changes and its change at its lead (in a model from
        # before the lead, `leads` None: the changes alone).
        self.model: Union[np.ndarray, None] = None
        self.modelError: float = None
        # The uuids of the streams it takes as inputs, in the weights' order.
        self.neighbours: list = []
        # The lead each of them is read at, in spans back (LEAD_SPANS).
        self.leads: Union[list, None] = None
        self.horizonSeconds: Union[int, None] = None
        # It did not beat the last value (_checked): it gives the last value.
        self.belowFloor: bool = False
        self.wins: int = 0
        # The check's error of the same ridge with no input (_ownChecked);
        # None where it did not pass, or in a file from before it was kept.
        self.ownError: Union[float, None] = None
        # The unit of the stream it was fitted on (_unit): an hour, or longer.
        self.step: int = _HOUR

    # What is saved beside the weights.
    _SAVED = ('modelError', 'neighbours', 'horizonSeconds', 'belowFloor', 'wins')

    def load(self, modelPath: str, **kwargs) -> Union[None, np.ndarray]:
        try:
            saved = joblib.load(modelPath)
            step = saved.get('step', _HOUR)
            version = _SLOW_SCHEMA_VERSION if step > _HOUR else _SCHEMA_VERSION
            # One saved before a neighbour was read at a lead has none: it
            # forecasts as it did until it is fitted again.
            before = saved.get('inputs') == (_OWN, _LAGS)
            if saved.get('schema_version') != version or not (before or saved.get('inputs') == (_OWN, _LAGS, _MORE)):
                warning(f"Refusing to load a model of other inputs. Will retrain. Path: {modelPath}")
                return None
            state = {name: saved[name] for name in self._SAVED}
            state['leads'] = None if before else saved['leads']
            state['missRange'] = saved.get('missRange')     # none in a file from before it was saved
            state['ownError'] = saved.get('ownError')       # the same
            self.model, self.step = saved['weights'], step
            for name, value in state.items():
                setattr(self, name, value)
            return self.model
        except Exception as e:
            debug(f"No model loaded from {modelPath}: {e}")
            return None

    def save(self, modelpath: str, **kwargs) -> bool:
        try:
            os.makedirs(os.path.dirname(modelpath), exist_ok=True)
            state = {name: getattr(self, name) for name in (*self._SAVED, 'missRange', 'ownError')}
            # An engine from before the lead asks for (_OWN, _LAGS): it does
            # not take this file for one of its own, and fits anew.
            state.update(weights=self.model, schema_version=_SCHEMA_VERSION, leads=self.leads,
                         inputs=(_OWN, _LAGS) if self.leads is None else (_OWN, _LAGS, _MORE))
            if self.step > _HOUR:
                state.update(step=self.step, schema_version=_SLOW_SCHEMA_VERSION)
            joblib.dump(state, modelpath)
            return True
        except Exception as e:
            error(f"Failed to save model to {modelpath}: {e}")
            return False

    def compare(self, other: Union[ModelAdapter, None] = None, **kwargs) -> bool:
        return self.model is not None

    def score(self, **kwargs) -> float:
        """ The error of its check over the last value's: below 1 is better. """
        return np.inf if self.modelError is None else self.modelError

    def adds(self) -> Union[float, None]:
        """What the inputs add, as a share: how far the check's error is
        under the better of the last value's and that of the same ridge with
        no input, over the same periods. 0.2: a fifth less error with the
        inputs than without. None where it is not known: no model in use, or
        one from a file saved before this was kept."""
        if self.model is None or self.belowFloor or self.modelError is None or self.ownError is None:
            return None
        return 1.0 - self.modelError / min(1.0, self.ownError)

    def _held(self, only: Union[list, None] = None) -> dict:
        """{uuid: (times in ns, values)} of the other streams this neuron
        holds (`only`: of these), oldest first, finite values only."""
        held = {}
        source = type(self).others
        for uuid, frame in (source(self.uid) if source is not None else {}).items():
            if uuid == self.uid or (only is not None and uuid not in only):
                continue
            try:
                values = pd.to_numeric(frame['value'], errors='coerce').to_numpy(dtype=float)
                times = _ns(frame['date_time'])
            except Exception:
                continue
            keep = np.isfinite(values)
            times, values = times[keep], values[keep]
            if len(values) == 0:
                continue
            order = np.argsort(times, kind='stable')
            held[uuid] = (times[order], values[order])
        return held

    def _table(self, data: pd.DataFrame, horizonSeconds: int, held: dict) -> tuple:
        """(what the search reads, the uuids of its neighbours by column,
        the last observed value): the default model's own rows and target,
        and each held stream's changes as known _DELAY before each row, with
        one more column a stream, empty, for its change at the lead a search
        picks (_withLeads); the streams themselves go with it for that."""
        own = XgbAdapter()
        dataset, _ = own._manageData(data, horizonSeconds)
        rowNs = _ns(own._rowTimes)
        y = dataset['tomorrow'].to_numpy(dtype=float)
        targetNs = np.where(np.isfinite(y), _ns(own._targetTimes), np.iinfo('int64').max)
        uuids, step = sorted(held), _unit(rowNs)
        nb = np.full((len(y), len(uuids), len(_LAGS) + len(_MORE)), np.nan)
        for c, u in enumerate(uuids):
            nb[:, c, :len(_LAGS)] = _changes(*held[u], rowNs, step)
        return dict(
            step=step, span=max(int(horizonSeconds) * 10 ** 9, step), streams=[held[u] for u in uuids],
            leads=np.full(len(uuids), LEAD_SPANS[0], dtype=int), nb=nb,
            own=dataset[_OWN].to_numpy(dtype=float), y=y, rowNs=rowNs, targetNs=targetNs), uuids, own._lastObservedValue

    def fit(self, data: pd.DataFrame, horizonSeconds: Union[int, None] = None, **kwargs) -> TrainingResult:
        """
        Search the other streams on the stream's past, check the whole search
        there, then fit on all of it. No model without a horizon, with no
        other stream, or with too few answered values. A stream slower than
        hourly that finds nothing that way is searched and checked once more
        on the days its faster inputs cover.

        The lead is a try and takes nothing away: the search is made without
        it (each stream's newest changes alone) and with it, and of those
        that passed the check with a model, the one with the lower error in
        it is kept (the default adapter's rule for its kinds). One more
        column a stream makes a model near the check's limit fail it.
        """
        self.model, self.neighbours, self.belowFloor, self.ownError = None, [], False, None
        self.leads = None
        self.horizonSeconds = horizonSeconds
        held = self._held() if horizonSeconds is not None else {}
        if not held:
            return TrainingResult(1, self)
        T, uuids, _ = self._table(data, horizonSeconds, held)
        self.step = T['step']
        fit = np.flatnonzero(np.isfinite(T['y']))[-_HISTORY:]
        shared = self._sharedRows(T, fit, [held[u][0] for u in uuids])
        if len(fit) < _MIN_FIT and shared is None:
            return TrainingResult(1, self)
        candidates = list(range(len(uuids)))
        without = self._tried(dict(T, nb=T['nb'][:, :, :len(_LAGS)], streams=None), fit, shared, candidates)
        found = self._tried(T, fit, shared, candidates)
        if without['inUse'] and not (found['inUse'] and found['modelError'] < without['modelError']):
            found = without
        chosen, weights, fit = found.pop('chosen'), found.pop('weights'), found.pop('rows')
        passed, self.belowFloor, leads = found.pop('passed'), not found.pop('inUse'), found.pop('leads')
        for name, value in found.items():
            setattr(self, name, value)
        if weights is not None:
            self.model, self.neighbours, self.leads = weights, [uuids[c] for c in chosen], leads
        info(
            f"Stream {self.uid[:8]} searched {len(uuids)} other streams on {len(fit)} values: "
            + (f"error {self.modelError:.3f} of the last value's, better in {self.wins} of {_PERIODS}"
               if passed else "did not beat the last value on the stream's past")
            + (f"; uses {', '.join(u[:8] for u in self.neighbours)}" if not self.belowFloor else ''),
            color='green')
        return TrainingResult(1, self)

    def profileOf(self, data: pd.DataFrame, horizonSeconds: Union[int, None] = None) -> list:
        """The correlation profile of this stream and the other streams the
        neuron holds (_profile), on the values the search would read. It fits
        nothing and changes nothing here. [] without a horizon, with no other
        stream or with too few answered values."""
        held = self._held() if horizonSeconds is not None else {}
        if not held:
            return []
        T, _, _ = self._table(data, horizonSeconds, {})
        fit = np.flatnonzero(np.isfinite(T['y']))[-_HISTORY:]
        if len(fit) < _SHARED_MIN_FIT:
            return []
        own = _ridge(T, [], fit)
        left = T['y'][fit] - (_say(T, [], own, fit) if own is not None else 0.0)
        horizon = int(horizonSeconds) * 10 ** 9
        gap = float(np.median(np.diff(T['rowNs'][fit])))
        overlap = max(1, int(round(horizon / gap))) if gap > 0 else 1
        return _profile(left, T['rowNs'][fit] - _DELAY, held, max(horizon, T['step']), overlap)

    def _tried(self, T: dict, fit: np.ndarray, shared: Union[np.ndarray, None], candidates: list) -> dict:
        """One search and its check (_searchAndCheck) on the stream's rows,
        and where that gives no model in use, on the days a slow stream
        shares with its faster inputs."""
        found = self._searchAndCheck(T, fit, candidates) if len(fit) >= _MIN_FIT else None
        if shared is not None and (found is None or not found['inUse']):
            found = self._searchAndCheck(dict(T, minRows=_SHARED_MIN_ROWS), shared, candidates)
        return found

    @staticmethod
    def _searchAndCheck(T: dict, fit: np.ndarray, candidates: list) -> dict:
        """What a search on these rows gives: whether it passed its check,
        whether it is in use (it passed and found a neighbour), the
        neighbours it uses, the weights, the lead each neighbour is read at
        (None where the table holds no streams to read one from), the rows,
        and the check's numbers as the model keeps them."""
        misses = []
        passed, error_, wins = _checked(T, fit, candidates, misses)
        _, chosen, weights, leads = _searched(T, fit, candidates, fit[:0])
        inUse = bool(passed and weights is not None)
        return dict(passed=passed, inUse=inUse, chosen=chosen, weights=weights, leads=leads, rows=fit,
                    modelError=error_, wins=wins, missRange=missRange(misses),
                    ownError=_ownChecked(T, fit) if inUse else None)

    @staticmethod
    def _reads(stream: Union[tuple, None], lead: Union[int, None], rowNs: np.ndarray, step: int, horizonSeconds: int) -> np.ndarray:
        """What a neighbour gives for the newest row: its changes, and with a
        lead (None: a model from before it) its change at that lead. NaN,
        which adds nothing, for one that is gone."""
        if stream is None:
            return np.full(len(_LAGS) + (0 if lead is None else len(_MORE)), np.nan)
        changes = _changes(*stream, rowNs, step)[0]
        if lead is None:
            return changes
        span = max(int(horizonSeconds) * 10 ** 9, step)
        return np.r_[changes, uniform(*stream, rowNs - _DELAY, lead * span, span)[0]]

    @staticmethod
    def _sharedRows(T: dict, fit: np.ndarray, times: list) -> Union[np.ndarray, None]:
        """For a stream slower than hourly, the rows since its faster inputs
        begin (the middle of their first values, as they are held about as
        long). None for any other stream, with no faster input, or with too
        few rows."""
        begins = [pt[0] for pt in times if _unit(pt) < T['step']] if T['step'] > _HOUR else []
        if not begins:
            return None
        rows = fit[T['rowNs'][fit] >= np.median(begins)]
        return rows if len(rows) >= _SHARED_MIN_FIT else None

    def predict(self, data: pd.DataFrame, horizonSeconds: Union[int, None] = None, **kwargs) -> Union[pd.DataFrame, None]:
        """The last value plus the change the ridge expects, from the stream's
        own newest row and its neighbours' values as known _DELAY before it.
        A neighbour with no fresh value adds nothing. With no model that beat
        the last value, the last value."""
        if len(data) == 0:
            return None
        usable = self.model is not None and not self.belowFloor and self.horizonSeconds == horizonSeconds
        if not usable:
            return pd.DataFrame({
                'date_time': [pd.Timestamp.now(tz='UTC') + pd.Timedelta(seconds=horizonSeconds or 0)],
                'pred': [float(data['value'].iloc[-1])]})
        held = self._held(only=self.neighbours)
        own = XgbAdapter()
        dataset, _ = own._manageData(data, horizonSeconds)
        if dataset is None or own._lastObservedValue is None:
            return None
        rowNs = _ns(own._rowTimes)
        step, rowNs = _unit(rowNs), rowNs[-1:]
        if step != self.step:
            # Its weights are for changes over other steps: the last value
            # until the next turn fits it again.
            return pd.DataFrame({
                'date_time': [pd.Timestamp(dataset.index[-1]) + pd.Timedelta(seconds=horizonSeconds)],
                'pred': [own._lastObservedValue]})
        x = np.concatenate([dataset[_OWN].to_numpy(dtype=float)[-1]] + [
            self._reads(held.get(u), lead, rowNs, step, horizonSeconds)
            for u, lead in zip(self.neighbours, self.leads or [None] * len(self.neighbours))])
        change = float(np.nan_to_num(x) @ self.model)
        return pd.DataFrame({
            'date_time': [pd.Timestamp(dataset.index[-1]) + pd.Timedelta(seconds=horizonSeconds)],
            'pred': [own._lastObservedValue + change]})
