"""The record of a pretrained model's own past forecasts, and the check it makes (adapters/record.py).

The stand in knows the truth: it forecasts the last value plus `share` of the move to come, so its error is exactly
1 - share of the last value's. No weights, nothing downloaded.
"""
import json
import threading
import time
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from satoriengine.veda import adapters
from satoriengine.veda import engine as engine_module
from satoriengine.veda.adapters import record as records
from satoriengine.veda.adapters.interface import ModelAdapter
from satoriengine.veda.adapters.pretrained import PretrainedAdapter
from satoriengine.veda.adapters.ranges import answersOf, missRange
from satoriengine.veda.adapters.record import Record, moves, recordBeatsLastValue
from satoriengine.veda.adapters.starter.starter_model import StarterAdapter
from satoriengine.veda.adapters.xgboost.xgb import XgbAdapter
from satoriengine.veda.engine import StreamModel

HOUR, DAY = 3600, 24 * 3600
MIN_VALUES = getattr(records, 'RECORD_MIN_VALUES', None)


@pytest.fixture(autouse=True)
def _short_histories(monkeypatch):
    """The tests here are of short streams, so a row needs one value; the tests of the minimum set it back."""
    monkeypatch.setattr(records, 'RECORD_MIN_VALUES', 1, raising=False)


def frame(values, step=DAY, seconds=None):
    """The engine's frame; `seconds` are the values' times from the first."""
    values = np.asarray(values, dtype=float)
    seconds = np.arange(len(values)) * step if seconds is None else np.asarray(seconds)
    return pd.DataFrame({
        'date_time': pd.Timestamp('2026-01-01') + pd.to_timedelta(seconds, unit='s'),
        'value': values, 'id': 'x'})


def walk(n, seed=1):
    return np.cumsum(np.random.default_rng(seed).normal(size=n)) + 1000


class Stand(ModelAdapter):
    """`share` may be a number or a function of the row forecast from."""

    def __init__(self, data, horizon, share=0.5, loaded=True):
        super().__init__()
        self.model = object() if loaded else None
        self.share = share
        times = pd.to_datetime(data['date_time'])
        self.values = data['value'].to_numpy(dtype=float)
        self.answer = answersOf(times, horizon)
        self.row = {t: i for i, t in enumerate(times)}
        self.calls = []             # the rows of each predictMany

    def predictMany(self, frames, horizonSeconds=None):
        rows = [self.row[f['date_time'].iloc[-1]] for f in frames]
        self.calls.append(rows)
        out = []
        for i in rows:
            share = self.share(i) if callable(self.share) else self.share
            out.append(self.values[i] + share * (self.values[self.answer[i]] - self.values[i]))
        return out


def fill(model, data, horizon, record=None):
    """One check: (the record, its answer)."""
    record = record or Record(horizon, '')
    return record, recordBeatsLastValue(model, data, horizon, record)


def made(model):
    return [row for call in model.calls for row in call]


# ── which rows ──────────────────────────────────────────────────────

def test_every_answered_row_where_the_horizon_is_at_most_4_gaps():
    data = frame(walk(61))                                  # daily, a day ahead
    model = Stand(data, DAY)
    fill(model, data, DAY)
    assert sorted(made(model)) == list(range(60))
    data = frame(walk(100), step=HOUR)
    model = Stand(data, 4 * HOUR)
    fill(model, data, 4 * HOUR)
    assert sorted(made(model)) == list(range(96))
    model = Stand(data, None)                               # no horizon: the next value
    fill(model, data, None)
    assert sorted(made(model)) == list(range(99))


def test_past_4_gaps_it_is_the_first_row_of_each_quarter_of_the_horizon_by_the_clock():
    data = frame(walk(240), seconds=np.arange(240) * HOUR + 2 * HOUR)       # from 02:00
    model = Stand(data, DAY)
    fill(model, data, DAY)
    hours = pd.to_datetime(data['date_time'].iloc[sorted(made(model))]).dt.hour.tolist()
    assert hours[:5] == [2, 6, 12, 18, 0] and set(hours[1:]) == {0, 6, 12, 18}
    # as values come, the rows stay the same ones
    longer = frame(walk(300), seconds=np.arange(300) * HOUR + 2 * HOUR)
    again = Stand(longer, DAY)
    fill(again, longer, DAY)
    assert set(made(model)) <= set(made(again))


def test_a_row_needs_200_values_up_to_and_with_it(monkeypatch):
    assert MIN_VALUES == 200
    monkeypatch.setattr(records, 'RECORD_MIN_VALUES', MIN_VALUES)
    data = frame(walk(251))
    model = Stand(data, DAY)
    record, _ = fill(model, data, DAY)
    assert sorted(made(model)) == list(range(199, 250)) and len(record.forecasts) == 51
    data = frame(walk(200))                                 # the 200th row has no answer yet
    model = Stand(data, DAY)
    assert fill(model, data, DAY)[1] is False and model.calls == []


@pytest.mark.parametrize('values, step, horizon, judged, error, passes', [
    (450, DAY, 2 * DAY, 200, 0.969, True), (450, DAY, 2 * DAY, 200, 0.971, False),      # 100 horizons: 0.97
    (1000, HOUR, DAY, 129, 0.899, True), (1000, HOUR, DAY, 129, 0.901, False)])         # 32 horizons: 0.90
def test_the_bar_a_stream_reaches_with_the_minimum(monkeypatch, values, step, horizon, judged, error, passes):
    monkeypatch.setattr(records, 'RECORD_MIN_VALUES', MIN_VALUES)
    data = frame(walk(values), step=step)
    model = Stand(data, horizon, share=1 - error)
    record, passed = fill(model, data, horizon)
    assert len(record.forecasts) == judged and passed is passes


# ── how many are made ───────────────────────────────────────────────

def test_all_that_is_missing_is_made_in_one_predictmany_the_newest_first():
    data = frame(walk(251))
    model = Stand(data, DAY)
    record, _ = fill(model, data, DAY)
    assert model.calls == [list(range(249, 49, -1))]        # the 200 that are judged
    fill(model, data, DAY, record)
    assert len(model.calls) == 1
    longer = frame(walk(253))
    again = Stand(longer, DAY)
    fill(again, longer, DAY, record)
    assert again.calls == [[251, 250]] and len(record.forecasts) == 200


def test_a_full_record_of_400_is_made_in_the_first_check():
    data = frame(walk(3000), step=HOUR)
    model = Stand(data, DAY)
    fill(model, data, DAY)
    assert [len(call) for call in model.calls] == [400]


def test_where_predictmany_raises_the_record_is_as_it_was():
    data = frame(walk(101))
    record, _ = fill(Stand(data, DAY), data, DAY)
    record.changed = False
    held = dict(record.forecasts)
    longer = frame(walk(103))
    model = Stand(longer, DAY)

    def raising(frames, horizonSeconds=None):
        raise RuntimeError('broke')
    model.predictMany = raising
    with pytest.raises(RuntimeError):
        recordBeatsLastValue(model, longer, DAY, record)
    assert record.forecasts == held and not record.changed


def test_each_forecast_is_from_the_values_up_to_its_row_the_last_5000_of_them(monkeypatch):
    monkeypatch.setattr(records, 'CHECK_HISTORY', 30)
    data = frame(walk(61))
    model = Stand(data, DAY)
    seen = []
    ask = model.predictMany
    model.predictMany = lambda frames, h: seen.extend((len(f), f.index[-1]) for f in frames) or ask(frames, h)
    fill(model, data, DAY)
    assert seen == [(min(30, i + 1), i) for i in range(59, -1, -1)]


def test_a_late_value_or_a_correction_makes_the_forecast_again():
    values = walk(101)
    seconds = np.arange(101) * DAY
    data = frame(values, seconds=seconds)
    record, _ = fill(Stand(data, DAY), data, DAY)
    changed = values.copy()
    changed[90] += 1
    data = frame(changed, seconds=seconds)
    model = Stand(data, DAY)
    fill(model, data, DAY, record)
    assert sorted(made(model)) == list(range(90, 100))      # those made from it, and no other
    late = frame(np.insert(changed, 96, 5.0), seconds=np.insert(seconds, 96, 95 * DAY + HOUR))
    model = Stand(late, DAY)
    fill(model, late, DAY, record)
    assert sorted(made(model)) == list(range(96, 101))


def test_nothing_is_recorded_while_the_model_is_not_loaded():
    data = frame(walk(101))
    model = Stand(data, DAY, loaded=False)
    record = Record(DAY, '')
    assert recordBeatsLastValue(model, data, DAY, record) is False
    assert model.calls == [] and record.forecasts == {}


# ── the bar ─────────────────────────────────────────────────────────

@pytest.mark.parametrize('answered, error, passes', [
    (200, 0.969, True), (200, 0.971, False),
    (199, 0.949, True), (199, 0.951, False),
    (100, 0.949, True), (100, 0.951, False),
    (99, 0.899, True), (99, 0.901, False),
    (40, 0.899, True), (40, 0.901, False),
    (39, 0.1, False)])
def test_the_bar_is_by_how_many_forecasts_there_are(answered, error, passes):
    data = frame(walk(answered + 1))
    model = Stand(data, DAY, share=1 - error)
    assert fill(model, data, DAY)[1] is passes
    assert model.checkError == pytest.approx(error)


@pytest.mark.parametrize('rows, error, passes', [
    (400, 0.969, True), (400, 0.971, False),        # 100 horizons
    (399, 0.969, False), (200, 0.949, True),        # 99 horizons, 50
    (199, 0.949, False), (199, 0.899, True),        # under 50 horizons
    (80, 0.899, True), (79, 0.1, False)])           # 20 horizons, under
def test_and_by_how_many_horizons_they_cover(rows, error, passes):
    data = frame(walk(rows * 6 + 24), step=HOUR)           # hourly, a day ahead: 4 rows a day
    model = Stand(data, DAY, share=1 - error)
    record, passed = fill(model, data, DAY)
    assert len(record.forecasts) == min(rows, 400)
    assert passed is passes


def test_only_the_newest_200_or_100_a_row_of_a_horizon_are_judged():
    data = frame(walk(301))
    model = Stand(data, DAY, share=lambda i: 0.5 if i >= 100 else -5.0)
    assert fill(model, data, DAY)[1] is True and model.checkError == pytest.approx(0.5)
    assert min(made(model)) == 100
    data = frame(walk(3000), step=HOUR)
    model = Stand(data, DAY)
    fill(model, data, DAY)
    assert len(made(model)) == 400


def test_the_range_and_the_error_are_of_the_judged_forecasts():
    data = frame(walk(301))
    model = Stand(data, DAY, share=0.5)
    fill(model, data, DAY)
    moves = np.diff(data['value'].to_numpy())[100:]
    assert model.missRange == pytest.approx(missRange(0.5 * moves))
    assert model.checkError == pytest.approx(0.5)


def test_a_flat_stream_or_a_forecast_that_is_no_number_does_not_pass():
    data = frame(np.full(101, 3.0))
    model = Stand(data, DAY)
    assert fill(model, data, DAY)[1] is False and model.checkError == float('inf')
    for bad in (np.nan, np.inf):
        data = frame(walk(101))
        model = Stand(data, DAY, share=lambda i: bad if i == 50 else 0.9)
        assert fill(model, data, DAY)[1] is False


def test_with_nothing_answered_there_is_no_verdict():
    data = frame(walk(1))
    model = Stand(data, DAY)
    record = Record(DAY, '')
    assert recordBeatsLastValue(model, data, DAY, record) is False
    assert model.calls == [] and model.missRange is None


# ── whether the stream moves ────────────────────────────────────────

def ramp(flat=0, then=0):
    """50 daily values a step of 1 apart, `flat` more that stand, `then` more that step on."""
    return frame(np.r_[np.arange(50), np.full(flat, 49), 49 + np.arange(1, then + 1)])


def test_a_stream_that_stops_stands_still_and_one_that_starts_again_moves():
    """A day ahead the newest 3 changes are the recent ones."""
    assert moves(ramp(), DAY) is True
    assert moves(ramp(flat=1), DAY) is True                 # 2 of the 3 still a step
    assert moves(ramp(flat=2), DAY) is False                # 1 of them
    assert moves(ramp(flat=10, then=1), DAY) is False
    assert moves(ramp(flat=10, then=2), DAY) is True
    assert moves(ramp(), None) is True and moves(ramp(flat=2), None) is False


@pytest.mark.parametrize('last, expected', [(1.0, True), (0.99, False)])
def test_it_moves_at_half_of_the_usual_change(last, expected):
    data = frame(np.cumsum([0, 3, 3, 3, 1, 1, last]))
    assert moves(data, DAY) is expected


def test_a_flat_stream_and_one_with_too_few_rows_do_not_move(monkeypatch):
    assert moves(frame(np.full(60, 3.0)), DAY) is False
    assert moves(frame([1.0]), DAY) is False
    assert moves(frame(np.empty(0)), DAY) is False
    monkeypatch.setattr(records, 'RECORD_MIN_VALUES', MIN_VALUES)
    assert moves(frame(np.arange(200)), DAY) is False       # the 200th row has no answer yet
    assert moves(frame(np.arange(201)), DAY) is True


def test_the_usual_change_is_of_the_judged_rows_alone():
    values = np.cumsum(np.r_[np.full(100, 100.0), np.ones(201)])
    assert moves(frame(values), DAY) is True                # 0.5 of the newest 200, not of all


@pytest.mark.parametrize('flat, expected', [(24, True), (42, True), (48, False), (96, False)])
def test_over_more_rows_a_horizon_the_recent_ones_are_those_of_3_horizons(flat, expected):
    """Hourly, a day ahead: 4 rows a day, so the newest 12 changes."""
    data = frame(np.r_[np.arange(601), np.full(flat, 600)], step=HOUR)
    assert moves(data, DAY) is expected


def test_no_row_whose_answer_is_not_in_yet_is_used():
    """3 days ahead: the newest 3 rows, measured to the newest value, would read as standing still."""
    assert moves(ramp(), 3 * DAY) is True


def test_a_value_that_is_no_number_is_no_movement_and_no_error():
    for bad in (np.nan, np.inf, 'x'):
        data = ramp()
        data['value'] = data['value'].astype(object)
        data.loc[48, 'value'] = bad
        assert moves(data, DAY) is False


# ── the file ────────────────────────────────────────────────────────

def test_a_saved_record_is_loaded_and_nothing_is_made_again(tmp_path):
    path = tmp_path / 'deep' / 'Stand.record'
    data = frame(walk(101))
    record, _ = fill(Stand(data, DAY), data, DAY)
    assert record.changed and record.save(str(path)) is True and not record.changed
    assert [p.name for p in path.parent.iterdir()] == ['Stand.record']
    again = Record.load(str(path), DAY, '')
    assert again.forecasts == record.forecasts
    model = Stand(data, DAY)
    assert recordBeatsLastValue(model, data, DAY, again) is True
    assert model.calls == [] and not again.changed


def test_another_horizon_or_other_weights_empty_it(tmp_path):
    path = str(tmp_path / 'Stand.record')
    record = Record(DAY, 'these')
    record.forecasts = {5: ('mark', 1.5)}
    record.save(path)
    assert Record.load(path, DAY, 'these').forecasts == {5: ('mark', 1.5)}
    assert Record.load(path, 2 * DAY, 'these').forecasts == {}
    assert Record.load(path, None, 'these').forecasts == {}
    assert Record.load(path, DAY, 'others').forecasts == {}
    record.horizon = None
    record.save(path)
    assert Record.load(path, None, 'these').forecasts == {5: ('mark', 1.5)}


@pytest.mark.parametrize('text', [
    '', '{', '[1, 2]', '"x"', 'null', '{}',
    json.dumps({'version': 0, 'horizon': DAY, 'weights': '', 'forecasts': [[1, 'm', 2.0]]}),
    json.dumps({'version': 1, 'horizon': DAY, 'weights': '', 'forecasts': 3}),
    json.dumps({'version': 1, 'horizon': DAY, 'weights': '', 'forecasts': [[1, 'm']]}),
    json.dumps({'version': 1, 'horizon': DAY, 'weights': '', 'forecasts': [[1, 'm', 'x']]}),
    json.dumps({'version': 1, 'horizon': DAY, 'weights': '', 'forecasts': [[float('inf'), 'm', 1.0]]})])
def test_a_bad_or_older_file_is_an_empty_record(tmp_path, text):
    path = tmp_path / 'Stand.record'
    path.write_text(text)
    record = Record.load(str(path), DAY, '')
    assert record.forecasts == {} and (record.horizon, record.weights) == (DAY, '')


def test_no_file_is_an_empty_record_and_a_failed_save_leaves_no_part_file(tmp_path):
    assert Record.load(str(tmp_path / 'none'), DAY, '').forecasts == {}
    (tmp_path / 'taken').mkdir()
    record = Record(DAY, '')
    assert record.save(str(tmp_path / 'taken')) is False
    assert [p.name for p in tmp_path.iterdir()] == ['taken']


# ── as the engine uses it ───────────────────────────────────────────

class Kept(PretrainedAdapter):
    """A pretrained stand in for the engine, on a daily stream whose values are `truth`: it forecasts the share of the
    move to come that `shares` gives for its inputs."""

    keepsRecord, weightsId = True, 'these'
    truth, made = None, []
    shares = {(): 0.5, ('b',): 0.5}
    others = None

    def __init__(self, **kwargs):
        ModelAdapter.__init__(self)
        self.model = True
        self.neighbours, self.alone, self.searched, self.horizon, self.aloneError = [], True, None, None, None

    def load(self, path, *args, inputs=False, **kwargs):
        return super().load(path)

    def predictMany(self, frames, horizonSeconds=None):
        out = []
        for data in frames:
            row = len(data) - 1
            type(self).made.append(row)
            now, ahead = self.truth[row], self.truth[min(row + 1, len(self.truth) - 1)]
            out.append(now + self.shares[tuple(self.neighbours)] * (ahead - now))
        return out


@pytest.fixture
def kept(tmp_path, monkeypatch):
    stand = type('Kept', (Kept,), {'made': [], 'truth': walk(451)})
    monkeypatch.setattr(StreamModel, 'modelPath', lambda m: str(tmp_path / f'{m.adapter.__name__}.joblib'))
    monkeypatch.setattr(engine_module, 'AUTO_FIRST', [stand])
    monkeypatch.setattr(engine_module, 'AUTO_EXTRAS', [])
    monkeypatch.setattr(StreamModel, 'inputsFrom', 0.0)     # a start in an earlier test leaves it set

    def stream(preferred=None):
        m = StreamModel.__new__(StreamModel)
        m._modelLock = threading.RLock()
        m.streamUuid = m.predictionStreamUuid = 'record-uuid'
        m.horizonSeconds, m.cpu, m.failedAdapters = DAY, 4, []
        m.preferredAdapters = m.defaultAdapters = preferred or [XgbAdapter, StarterAdapter]
        m.data = frame(stand.truth)
        m.adapter = m.preferredAdapters[0]
        m.pilot, m.stable = m.adapter(uid='record-uuid'), None
        return m
    return SimpleNamespace(Adapter=stand, stream=stream, folder=tmp_path)


def _tried(kept, error, lastValue):
    """One _tryExtras of a stream whose Chronos stand in has this share of the last value's error."""
    kept.Adapter.shares = {(): 1 - error}
    m = kept.stream()
    return m, m._tryExtras(m.data, DAY, lastValue)


def _verdicts(kept):
    return sorted(p.name for p in kept.folder.glob('*.passed'))


@pytest.mark.parametrize('lastValue', [False, True])
def test_chronos_is_checked_as_every_model_is_and_one_that_passes_makes_no_record(kept, lastValue):
    m, told = _tried(kept, 0.5, lastValue)
    assert told is True and type(m.extra) is kept.Adapter and len(kept.Adapter.made) == 40
    assert (kept.folder / 'Kept.passed').read_text() == str(DAY)
    assert not (kept.folder / 'Kept.record').exists() and not m._awaitedIsIn()


def test_over_a_default_that_passed_only_todays_check_lets_chronos_speak(kept):
    m, told = _tried(kept, 0.95, False)             # its record would pass it
    assert told is True and m.extra is None and _verdicts(kept) == [] and len(kept.Adapter.made) == 40
    assert not (kept.folder / 'Kept.record').exists() and not m._awaitedIsIn()


@pytest.mark.parametrize('recorded, joint, used', [(0.4, 0.5, False), (0.9, 0.7, True)])
def test_inputs_are_compared_with_the_error_of_alone_as_it_was_checked(kept, monkeypatch, recorded, joint, used):
    _search(monkeypatch, kept)
    kept.Adapter.shares = {(): 0.0, ('b',): 1 - joint}
    m = kept.stream()
    model = kept.Adapter()
    model.checkError = recorded
    got, passed, stay = m._withInputs(model, True, m.data, DAY, None)
    assert passed is True and stay is None and (got.neighbours == ['b']) is used and len(kept.Adapter.made) == 40
    assert got.aloneError == pytest.approx(recorded) if used else got is model


def test_chronos_keeps_a_record_by_its_weights_and_the_others_keep_none():
    for other in (ModelAdapter, adapters.ETSAdapter, adapters.TimesFmAdapter, adapters.NeighboursAdapter):
        assert other is None or other.keepsRecord is False
    chronos = pytest.importorskip('satoriengine.veda.adapters.chronos.chronos_adapter')
    assert chronos.ChronosAdapter.keepsRecord is True
    assert chronos.ChronosAdapter.weightsId == chronos.CHRONOS_SHA256


# ── horizons counted honestly ───────────────────────────────────────

def test_the_gap_that_decides_the_rows_is_that_of_the_newest_200_values():
    """700 daily values, then 400 hourly ones: by the gap of them all, 200 rows over 8 days were 200 horizons."""
    seconds = np.r_[np.arange(700) * DAY, 699 * DAY + np.arange(1, 401) * HOUR]
    data = frame(walk(1100), seconds=seconds)
    model = Stand(data, DAY)
    record, _ = fill(model, data, DAY)
    hourly = pd.to_datetime(data['date_time'].iloc[[row for row in made(model) if row >= 700]])
    assert set(hourly.dt.hour) == {0, 6, 12, 18} and len(record.forecasts) == 400


@pytest.mark.parametrize('error, passes', [(0.949, True), (0.951, False)])
def test_horizons_are_no_more_than_the_time_the_rows_cover(error, passes):
    """A value each 10 h, a day ahead: k is 2, but 200 rows cover 84 days, not 100."""
    data = frame(walk(300), step=10 * HOUR)
    model = Stand(data, DAY, share=1 - error)
    record, passed = fill(model, data, DAY)
    assert len(record.forecasts) == 200 and passed is passes


# ── older values, and times as the store keeps them ──────────────────

def test_older_values_that_arrive_have_the_record_made_again_in_one_check():
    values = walk(401)
    data = frame(values)
    record, passed = fill(Stand(data, DAY, share=0.04), data, DAY)
    assert passed is True
    longer = frame(np.r_[walk(50, seed=2), values], seconds=np.arange(-50, 401) * DAY)
    model = Stand(longer, DAY, share=0.04)
    assert fill(model, longer, DAY, record)[1] is True and model.checkError == pytest.approx(0.96)
    assert model.calls == [list(range(449, 249, -1))] and len(record.forecasts) == 200


def test_the_records_times_are_whole_seconds_as_the_store_keeps_them(tmp_path):
    """central's times have fractions, the store keeps the second: after a restart the entries still fit."""
    path = str(tmp_path / 'Stand.record')
    values, seconds = walk(251), np.arange(251) * DAY
    live = frame(values, seconds=seconds + 0.955)
    model = Stand(live, DAY)
    record, passed = fill(model, live, DAY)
    record.save(path)
    stored = frame(values, seconds=seconds)
    again = Stand(stored, DAY)
    assert fill(again, stored, DAY, Record.load(path, DAY, ''))[1] is passed
    assert again.calls == [] and again.checkError == model.checkError


def _search(monkeypatch, kept):
    """A search for inputs that finds `b`; its calls, by the number of values."""
    searched = []

    class Search:
        others = None               # no profile is made

        @staticmethod
        def condition():
            return 1.0

        def __init__(self, **kwargs):
            self.model, self.neighbours, self.belowFloor = None, [], False

        def fit(self, data, horizonSeconds=None, **kwargs):
            searched.append(len(data))
            self.model, self.neighbours = object(), ['b']

        def profileOf(self, data, horizonSeconds=None):
            return []

    monkeypatch.setattr(engine_module, 'NeighboursAdapter', Search)
    kept.Adapter.others = staticmethod(lambda uid: {'b': None})
    return searched


@pytest.mark.parametrize('first, second', [(0, 0), (0.2, 0.7)])
def test_of_two_rows_at_one_time_the_later_one_is_the_row(first, second):
    seconds = np.sort(np.r_[np.arange(60.0) * DAY, 30 * DAY])   # rows 30 and 31
    seconds[30] += first
    seconds[31] += second
    data = frame(walk(61), seconds=seconds)
    model = Stand(data, DAY)
    ask, last = model.predictMany, []
    model.predictMany = lambda frames, h: last.extend(f.index[-1] for f in frames) or ask(frames, h)
    record, _ = fill(model, data, DAY)
    assert 31 in last and 30 not in last and len(record.forecasts) == len(last) == 59
    fill(model, data, DAY, record)
    assert len(last) == 59


# ── the record's pass has its own place ─────────────────────────────

def _default(passed, horizon=DAY):
    """A default model that passed its own check, or one that gives the last value."""
    model = XgbAdapter(uid='record-uuid')
    model.model, model.belowFloor, model.horizonSeconds = object(), not passed, horizon
    return model


def _speaks(m, passed):
    m.stable = _default(passed, m.horizonSeconds)
    return m.forecastsWith()


def _restarted(kept, horizon=DAY):
    m = kept.stream()
    m.horizonSeconds = horizon
    m._loadExtra()
    return m


def _passing(kept, horizon=DAY):
    """A stream with a pass by the record (an error of 0.949 is under its bar), nothing else on disk."""
    kept.Adapter.shares = {**kept.Adapter.shares, (): 0.051}
    m = kept.stream()
    m.horizonSeconds = horizon
    assert m._byRecord(kept.Adapter(), m.data, horizon)
    kept.Adapter.made.clear()
    return m


def _recorded(kept):
    """Whether the record's file says it passed."""
    path = kept.folder / 'Kept.record'
    return path.is_file() and json.loads(path.read_text())['passed'] is not None


def test_the_records_pass_speaks_only_where_the_default_gives_the_last_value_over_a_restart_too(kept):
    m = _passing(kept)
    assert m.extra is None and [p.name for p in kept.folder.iterdir()] == ['Kept.record']
    again = _restarted(kept)
    assert again.extra is None and again.recordPass.missRange == pytest.approx(m.recordPass.missRange)
    for stream in (m, again):               # the default retrained and passed, then a restart
        stream.recordPass.model = None      # not loaded yet
        assert _speaks(stream, True) == 'XgbAdapter' and _speaks(stream, False) is None
        stream.recordPass.model = True
        assert _speaks(stream, True) == 'XgbAdapter' and _speaks(stream, False) == 'Kept'


@pytest.mark.parametrize('change', [
    {'horizon': 2 * DAY}, {'weights': 'other'}, {'version': 0}, {'passed': None}, 'no passed', {'passed': 'x'}])
def test_a_record_of_another_kind_holds_no_pass(kept, change):
    _passing(kept)
    path = kept.folder / 'Kept.record'
    state = json.loads(path.read_text())
    if change == 'no passed':               # as an earlier version wrote it
        del state['passed']
    else:
        state.update(change)
    path.write_text(json.dumps(state))
    assert _restarted(kept).recordPass is None


def test_the_records_pass_speaks_only_at_the_horizon_it_passed_at(kept, monkeypatch):
    monkeypatch.setattr(engine_module, 'moves', lambda data, horizon: True)
    m = _passing(kept)
    m.horizonSeconds = 2 * DAY              # changed, and no turn at it yet
    assert _speaks(m, False) is None
    m.horizonSeconds = DAY
    assert _speaks(m, False) == 'Kept'


def test_where_the_records_pass_raises_the_default_model_forecasts(kept, monkeypatch):
    m = _passing(kept)
    m.data = m.data.iloc[:-1]
    last = m.data['value'].iloc[-1]
    assert _forecast(m)[0] != last

    def broke(*args, **kwargs):
        raise RuntimeError('broke')
    monkeypatch.setattr(kept.Adapter, 'predict', broke)
    assert _forecast(m)[:2] == (last, None)


# ── a soft pass speaks only while the stream moves ──────────────────

def _still(kept):
    """The stream's values, then 10 days on which the newest one stands."""
    return frame(np.r_[kept.Adapter.truth[:-10], np.full(10, kept.Adapter.truth[-11])])


def _soft(kept):
    m = _passing(kept)
    m.recordPass.missRange = (-123.0, 123.0)
    return m


def _strict(kept):
    m = kept.stream()
    extra = kept.Adapter()
    extra.missRange = (-123.0, 123.0)
    m._keepExtra(extra, DAY)
    return m


def _forecast(m, passed=False):
    """(the value given, forecastsWith, the range) of one forecast."""
    m.stable = _default(passed)
    value = float(m._runForecast(m.stable)['pred'].iloc[0])
    return value, m.forecastsWith(), m._rangeAround(value)


@pytest.mark.parametrize('restart', [False, True])
def test_a_soft_pass_gives_the_last_value_while_still_and_chronos_once_it_moves(kept, restart):
    m = _soft(kept)
    if restart:
        m = _restarted(kept)
        m.recordPass.missRange = (-123.0, 123.0)
    m.data = _still(kept)
    last = m.data['value'].iloc[-1]
    value, name, (low, high) = _forecast(m)
    assert value == last and name is None and kept.Adapter.made == []
    assert high - low < 100                             # of the stream's changes, not the record's misses
    moving = frame(kept.Adapter.truth)
    m.data = moving.iloc[:-1]
    value, name, (low, high) = _forecast(m)
    assert value != m.data['value'].iloc[-1] and name == 'Kept' and high - low == pytest.approx(246)


def test_a_strict_pass_and_the_extras_speak_on_a_still_stream(kept, extra):
    m = _strict(kept)
    m.data = _still(kept)
    assert _speaks(m, True) == 'Kept' and _speaks(m, False) == 'Kept'
    m.extra = extra()
    assert _speaks(m, False) == 'Other'


def test_it_is_asked_only_where_a_soft_pass_could_speak(kept, monkeypatch):
    asked = []
    monkeypatch.setattr(engine_module, 'moves', lambda data, horizon: asked.append(horizon) or True)
    assert _speaks(_strict(kept), False) == 'Kept'
    assert _speaks(_soft(kept), True) == 'XgbAdapter'
    assert asked == []
    assert _speaks(_soft(kept), False) == 'Kept' and asked == [DAY]


def test_a_raise_counts_as_not_moving(kept, monkeypatch):
    def broke(data, horizon):
        raise RuntimeError('broke')
    monkeypatch.setattr(engine_module, 'moves', broke)
    m = _soft(kept)
    value, name, _ = _forecast(m)
    assert value == m.data['value'].iloc[-1] and name is None


# ── the record is asked last ────────────────────────────────────────

class Other(PretrainedAdapter):
    """An extra the engine checks: `passes` is what its check says."""

    passes, ready = False, True

    def __init__(self, **kwargs):
        ModelAdapter.__init__(self)
        self.model = True

    @classmethod
    def readiness(cls):
        return cls.ready


@pytest.fixture
def extra(kept, monkeypatch):
    other = type('Other', (Other,), {})
    check = engine_module.beatsLastValue
    monkeypatch.setattr(engine_module, 'AUTO_EXTRAS', [other])
    monkeypatch.setattr(engine_module, 'beatsLastValue', lambda model, data, horizon: (
        type(model).passes if isinstance(model, Other) else check(model, data, horizon)))
    return other


@pytest.fixture
def looked(monkeypatch):
    """The records the engine asked: the class of the model of each."""
    asked, ask = [], records.recordBeatsLastValue
    monkeypatch.setattr(engine_module, 'recordBeatsLastValue', lambda model, *args: (
        asked.append(type(model).__name__) or ask(model, *args)), raising=False)
    return asked


def test_where_the_last_value_would_be_given_chronos_speaks_if_its_record_lets_it(kept, extra, looked):
    m, told = _tried(kept, 0.949, True)
    assert told is True and looked == ['Kept'] and m.extra is None and type(m.recordPass) is kept.Adapter
    assert _verdicts(kept) == [] and _recorded(kept) and not (kept.folder / 'Kept.joblib').exists()
    assert m.recordPass.checkError == pytest.approx(0.949) and m.recordPass.missRange is not None
    assert len(kept.Adapter.made) == 40 + 200 and not m._awaitedIsIn()
    assert _speaks(m, False) == 'Kept' and _speaks(m, True) == 'XgbAdapter'


def test_a_record_that_does_not_pass_leaves_the_last_value(kept, extra, looked):
    m, told = _tried(kept, 0.971, True)
    assert told is True and looked == ['Kept'] and m.extra is None and m.recordPass is None and not _recorded(kept)


@pytest.mark.parametrize('error, lastValue, other', [
    (0.949, False, False),      # the default passed
    (0.5, True, False),         # chronos passed today's check
    (0.949, True, True)])       # an extra passed
def test_elsewhere_the_record_is_not_asked(kept, extra, looked, error, lastValue, other):
    extra.passes = other
    m, told = _tried(kept, error, lastValue)
    assert told is True and looked == [] and not m._awaitedIsIn()
    assert not (kept.folder / 'Kept.record').exists()


def test_the_record_is_filled_whole_in_the_turn_that_asks_and_no_turn_follows(kept, looked):
    kept.Adapter.shares = {(): 0.051}
    m = kept.stream()
    m._single_training_iteration()
    assert len(kept.Adapter.made) == 240 and not m._awaitedIsIn() and m.recordPass is not None
    m._single_training_iteration()                  # nothing new: no turn
    assert len(kept.Adapter.made) == 240 and len(looked) == 1
    assert len(Record.load(str(kept.folder / 'Kept.record'), DAY, 'these').forecasts) == 200
    again = kept.stream()                           # after a restart: loaded at the first use
    again._single_training_iteration()
    assert len(kept.Adapter.made) == 280 and len(looked) == 2


def test_the_record_is_kept_for_each_horizon(kept):
    m = kept.stream()
    for horizon in (DAY, None, DAY):
        m._byRecord(kept.Adapter(), m.data, horizon)
    assert len(kept.Adapter.made) == 400            # 200 of each horizon, none twice
    assert set(m._records) == {(kept.Adapter, DAY), (kept.Adapter, None)}


@pytest.mark.parametrize('error, speaks', [(0.969, True), (0.971, False)])
def test_while_an_extra_is_loading_the_record_is_asked_and_a_pass_speaks_meanwhile(
        kept, extra, looked, error, speaks):
    extra.ready = None
    m = kept.stream()
    kept.Adapter.shares = {(): 1 - error}
    assert m._tryExtras(m.data, DAY, True) is False and looked == ['Kept']
    assert m.extra is None and (m.recordPass is not None) is speaks and _recorded(kept) is speaks


@pytest.mark.parametrize('error', [0.969, 0.971])
def test_a_search_made_is_kept_whatever_the_record_says(kept, looked, error):
    saved = []
    kept.Adapter.others = staticmethod(lambda uid: {'b': None})
    kept.Adapter.save = lambda self, path: saved.append(self.searched) or True
    kept.Adapter.shares = {(): 1 - error}
    m = kept.stream()
    before = time.time()
    m._searched = {DAY: (before, [])}
    m._tryExtras(m.data, DAY, True)
    assert looked == ['Kept'] and saved == [before]


@pytest.mark.parametrize('error, passed', [(0.5, True), (0.949, False)])
def test_a_chosen_chronos_is_checked_as_every_model_is(kept, looked, error, passed):
    kept.Adapter.shares = {(): 1 - error}
    m = kept.stream([kept.Adapter, XgbAdapter, StarterAdapter])
    m._single_training_iteration()
    assert (m._passedCheck is kept.Adapter) is passed and looked == []
    assert (kept.folder / 'Kept.passed').is_file() is passed
    assert not (kept.folder / 'Kept.record').exists() and len(kept.Adapter.made) == 40


@pytest.mark.parametrize('horizon', [DAY, 2 * DAY])
def test_while_an_extra_is_loading_a_kept_verdict_of_the_others_stays_as_it_is(
        kept, extra, looked, monkeypatch, horizon):
    """The record is not asked where it would speak. At another horizon it is, and the verdict stays."""
    later = type('Later', (Other,), {'ready': None})
    monkeypatch.setattr(engine_module, 'AUTO_EXTRAS', [extra, later])
    m = kept.stream()
    m._keepExtra(extra(), horizon)
    kept.Adapter.shares = {(): 1 - 0.949}
    assert m._tryExtras(m.data, DAY, True) is False
    assert type(m.extra) is extra and m._extraHorizon == horizon and _verdicts(kept) == ['Other.passed']
    assert looked == ([] if horizon == DAY else ['Kept'])
    assert _speaks(m, False) == ('Other' if horizon == DAY else 'Kept')


# ── with the rule of a model in force (StreamModel._mayStay) ────────

def _in_force(kept, neighbours=(), alone=True):
    """A stream whose Chronos stand in is the extra, as an earlier turn left it."""
    m = kept.stream()
    extra = kept.Adapter()
    extra.neighbours, extra.alone, extra.stayed = list(neighbours), alone, bool(neighbours)
    m._keepExtra(extra, DAY)
    return m


def _turn(kept, m, error):
    kept.Adapter.shares = {**kept.Adapter.shares, (): 1 - error}
    return m._tryExtras(m.data, DAY, True)


def _state(m):
    assert m.extra is None or m.recordPass is None      # never both at one horizon
    return 'soft' if m.recordPass is not None else None if m.extra is None else 'hard'


def _said(monkeypatch):
    said = []
    monkeypatch.setattr(engine_module, 'info', lambda text, **kwargs: said.append(text))
    return said


@pytest.mark.parametrize('error, then', [(0.949, 'soft'), (0.98, None)])     # the record passes, and not
def test_a_soft_extra_is_not_in_force_and_so_never_becomes_a_kept_one(kept, extra, looked, monkeypatch, error, then):
    said = _said(monkeypatch)
    m = _passing(kept)
    (kept.folder / 'Kept.record').unlink()                  # a record keeps the share it was made with
    m._records, looked[:] = None, []
    assert _turn(kept, m, error) is True and looked == ['Kept'] and _state(m) == then
    assert not any('is kept' in line for line in said)


def test_what_may_stay_wins_over_the_record(kept, extra, looked, monkeypatch):
    said = _said(monkeypatch)
    m = _in_force(kept)
    assert _turn(kept, m, 0.949) is True and looked == [] and _state(m) == 'hard'     # the record would pass it
    assert m.extra.checkError == pytest.approx(0.949) and not (kept.folder / 'Kept.record').exists()
    assert (kept.folder / 'Kept.passed').read_text() == str(DAY)
    assert any('is kept' in line for line in said) and not any('beat the last value on' in line for line in said)


@pytest.mark.parametrize('loading', [False, True])
def test_a_model_that_may_no_longer_stay_gives_way_to_the_record_in_the_same_turn(kept, extra, looked, monkeypatch, loading):
    def worse(model, data, horizon):
        model.checkError = 1.2
        return False
    monkeypatch.setattr(engine_module, 'beatsLastValue', worse)
    extra.ready = None if loading else True
    m = _in_force(kept)
    assert _turn(kept, m, 0.5) is not loading and looked == ['Kept'] and _state(m) == 'soft'
    assert _verdicts(kept) == [] and _recorded(kept)


@pytest.mark.parametrize('soft, error, then, asked', [
    (False, 0.949, 'hard', 0),      # it stays: as before the record
    (False, 1.01, None, 1),         # it may not, and its record does not pass
    (True, 0.949, 'soft', 1),       # a soft one is asked again
    (True, 0.98, None, 1)])         # and is not kept without it
def test_while_an_extra_is_loading_the_same_order_holds(kept, extra, looked, soft, error, then, asked):
    extra.ready = None
    m = _passing(kept) if soft else _in_force(kept)
    if soft:
        (kept.folder / 'Kept.record').unlink()
        m._records, looked[:] = None, []
    assert _turn(kept, m, error) is False and len(looked) == asked and _state(m) == then


@pytest.mark.parametrize('state, first, then', [
    ('hard', 0.5, 0.98),        # passed: kept at the next turn
    ('hard', None, 0.98),       # stayed: kept again
    ('soft', 0.949, 0.98),      # soft: dropped once its record does not pass
    (None, 0.98, 0.949)])       # none: a soft pass as soon as the record has one
def test_a_restart_comes_back_in_the_state_it_left(kept, extra, state, first, then):
    if first is None:           # stayed: in force, and then not clearly better
        m = _in_force(kept)
        first = 0.95
    else:
        m = kept.stream()
    _turn(kept, m, first)
    assert _state(m) == state
    again = _restarted(kept)
    assert _state(again) == state
    (kept.folder / 'Kept.record').unlink(missing_ok=True)       # a record keeps the share it was made with
    again._records = None
    _turn(kept, again, then)
    assert _state(again) == {'hard': 'hard', 'soft': None, None: 'soft'}[state]


@pytest.mark.parametrize('neighbours, joint, then, asked', [
    (('b',), 0.95, 'hard', []),             # the same inputs stay: the record is not asked
    (('b',), 1.2, 'soft', [[]]),            # they may not, nor may alone: chronos alone is asked
    (('c',), 0.95, 'soft', [[]])])          # other inputs are not those in force
def test_the_record_is_of_chronos_alone_and_only_where_no_inputs_stay(
        kept, extra, monkeypatch, neighbours, joint, then, asked):
    _search(monkeypatch, kept)
    kept.Adapter.shares = {(): 0.0, ('b',): 1 - joint}
    given, ask = [], records.recordBeatsLastValue
    monkeypatch.setattr(engine_module, 'recordBeatsLastValue', lambda model, *args: (
        given.append(list(model.neighbours)) or ask(model, *args)))
    m = _in_force(kept, neighbours=neighbours, alone=False)     # alone had not passed: it may not stay alone
    _turn(kept, m, 0.949)
    assert given == asked and _state(m) == then
    assert m.extra.neighbours == ['b'] if then == 'hard' else m.extra is None


@pytest.mark.parametrize('how, left', [
    ('passes', False), ('the default passes', False), ('record fails', False), ('raises', False),
    ('another horizon', False), ('loading', True), ('not for this stream', False)])
def test_the_records_pass_goes_where_a_turn_finds_another_or_none_and_stays_where_chronos_was_not_asked(
        kept, monkeypatch, how, left):
    m = _passing(kept)
    if how == 'record fails':       # a record keeps the share it was made with
        (kept.folder / 'Kept.record').unlink()
        m._records = None
    m.recordPass.model = None if how == 'loading' else True
    lastValue, horizon = how != 'the default passes', DAY
    kept.Adapter.shares = {(): 0.5 if how == 'passes' else 0.0}
    if how == 'loading':
        monkeypatch.setattr(kept.Adapter, 'readiness', classmethod(lambda cls: None), raising=False)
    if how == 'raises':
        def broke(self, *args, **kwargs):
            raise RuntimeError('broke')
        monkeypatch.setattr(kept.Adapter, 'fit', broke)
    if how in ('not for this stream', 'another horizon'):
        monkeypatch.setattr(kept.Adapter, 'condition', staticmethod(lambda *args, **kwargs: 0.0), raising=False)
    if how == 'another horizon':
        horizon = m.horizonSeconds = 2 * DAY
    before = m.recordPass
    assert m._tryExtras(m.data, horizon, lastValue) is True
    assert (m.recordPass is before) is left
    if not left:
        assert m.recordPass is None and _restarted(kept).recordPass is None


def test_the_record_of_another_horizon_is_not_written_over_by_the_pass_that_goes(kept):
    m = _passing(kept)
    kept.Adapter.shares = {(): 0.0}                 # and at this one it does not pass
    assert not m._byRecord(kept.Adapter(), m.data, 2 * DAY) and m.recordPass is None
    state = json.loads((kept.folder / 'Kept.record').read_text())
    assert state['horizon'] == 2 * DAY and state['passed'] is None and state['forecasts']


@pytest.mark.parametrize('loading', [False, True])
def test_the_log_says_a_pass_is_by_the_longer_record(kept, extra, monkeypatch, loading):
    said = _said(monkeypatch)
    extra.ready = None if loading else True
    _tried(kept, 0.949, True)
    line, = said
    assert 'passed by its longer record, used while the stream moves' in line


def test_the_record_changes_no_extra_and_no_file_but_its_own(kept, monkeypatch):
    """Two streams walk the same turns, horizons, restarts and loadings, one with the record and one without."""
    ChronosAdapter = pytest.importorskip('satoriengine.veda.adapters.chronos.chronos_adapter').ChronosAdapter
    now = {}
    errors = [0.5, 0.9, 0.95, 0.999, 1.0, 1.2, float('nan')]

    def check(model, data, horizon):
        key = 'joint' if getattr(model, 'neighbours', None) else type(model).__name__
        model.checkError, model.missRange = now[key], (-2.0, 2.0)
        return model.checkError <= 0.9

    def record(model, data, horizon, kept_):
        model.checkError, model.missRange = 0.777, (-1.0, 1.0)     # as the real one, it sets both
        return now['on'] and now['record']

    def asked(name):
        return classmethod(lambda cls: None if now['loading'] == name else True)

    def suits(name):
        return staticmethod(lambda *args, **kwargs: 0.0 if now['off'] == name else 1.0)

    def fit(self, *args, **kwargs):
        if now['raises'] == type(self).__name__:
            raise RuntimeError('raised')

    # Chronos with its own files (save and load), its forecasts and its loading stood in for
    chronos = type('Kept', (ChronosAdapter,), {
        'keepsRecord': True, 'weightsId': 'these', 'model': property(lambda self: True), 'predictMany': Kept.predictMany,
        'truth': kept.Adapter.truth, 'made': [], 'shares': {(): 0.5, ('b',): 0.5, ('c',): 0.5},
        'readiness': asked('Kept'), 'condition': suits('Kept'), 'fit': fit,
        'others': staticmethod(lambda uid: dict(now['held']))})
    early, late = (
        type(name, (Other,), {'readiness': asked(name), 'condition': suits(name), 'fit': fit})
        for name in ('Early', 'Late'))
    _search(monkeypatch, SimpleNamespace(Adapter=chronos))
    chronos.others = staticmethod(lambda uid: dict(now['held']))
    monkeypatch.setattr(engine_module.NeighboursAdapter, 'fit', lambda self, **kwargs: (
        setattr(self, 'model', object()), setattr(self, 'neighbours', list(now['found']))))
    monkeypatch.setattr(engine_module, 'AUTO_FIRST', [chronos])
    monkeypatch.setattr(engine_module, 'AUTO_EXTRAS', [early, late])
    monkeypatch.setattr(engine_module, 'beatsLastValue', check)
    monkeypatch.setattr(engine_module, 'recordBeatsLastValue', record)
    monkeypatch.setattr(engine_module, 'info', lambda *args, **kwargs: None)
    monkeypatch.setattr(engine_module, 'warning', lambda *args, **kwargs: None)
    monkeypatch.setattr(StreamModel, 'modelPath', lambda m: str(m.folder / f'{m.adapter.__name__}.joblib'))

    def files(m):
        """Every file but the record's, the time of a search aside: the two searched one after the other."""
        out = {}
        for path in m.folder.iterdir():
            if path.suffix != '.record':
                text = path.read_text()
                if text.startswith('{'):
                    text = json.loads(text)
                    text['searched'] = text['searched'] is not None
                out[path.name] = repr(text)
        return out

    def extraOf(m):
        return (type(m.extra).__name__, m._extraHorizon if m.extra is not None else None, *(
            repr(getattr(m.extra, name, None)) for name in ('neighbours', 'alone', 'stayed', 'checkError')))

    byRecord = stayed = inputs = 0
    for seed in range(200):
        rng = np.random.default_rng(seed)

        def stream(on, horizon, restart):
            m = kept.stream()
            m.folder, m.horizonSeconds = kept.folder / f'{seed}-{on}', horizon
            m.folder.mkdir(exist_ok=True)
            if restart:
                m._loadExtra()
            return m
        horizon = DAY
        pair = [stream(on, horizon, False) for on in (0, 1)]
        for turn in range(30):
            if rng.random() < 0.15:
                horizon = DAY if horizon == 2 * DAY else 2 * DAY
            if rng.random() < 0.2:
                pair = [stream(on, horizon, True) for on in (0, 1)]
            now.update({name: errors[rng.integers(len(errors))] for name in ('Kept', 'joint', 'Early', 'Late')})
            now['record'] = rng.random() < 0.6
            for key, often in (('loading', 0.5), ('off', 0.15), ('raises', 0.1)):
                now[key] = ['Kept', 'Early', 'Late'][rng.integers(3)] if rng.random() < often else None
            now['held'] = {} if rng.random() < 0.3 else {'b': None, 'c': None}
            now['found'] = [['b'], ['c'], []][rng.integers(3)]
            monkeypatch.setattr(engine_module, 'CHRONOS_INPUTS_EVERY', 0 if rng.random() < 0.3 else 24 * HOUR)
            lastValue = rng.random() < 0.8
            told, spoke = [], []
            for on, m in enumerate(pair):
                now['on'] = bool(on)
                m.horizonSeconds = horizon
                told.append(m._tryExtras(m.data, horizon, lastValue))
                m.stable = _default(not lastValue, horizon)
                name = m.forecastsWith()
                spoke.append(None if name in (None, 'XgbAdapter') else (name, getattr(m.extra, 'neighbours', None)))
            off, on = pair
            where = f'seed {seed}, turn {turn}'
            assert told[0] == told[1], where
            assert extraOf(on) == extraOf(off), where
            assert files(on) == files(off), where
            if spoke[0] is not None:
                assert spoke[1] == spoke[0], where
            byRecord += spoke[0] is None and spoke[1] is not None
            stayed += off.extra is not None and (off.extra.checkError or 0) > 0.9
            inputs += bool(getattr(off.extra, 'neighbours', None))
    assert min(byRecord, stayed, inputs) > 100          # the walk went through all of it
