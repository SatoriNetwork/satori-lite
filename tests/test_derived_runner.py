"""Derived streams, sitting 2: the runner. `run_pass` over a real NetworkDB with a fake `publish` that does what the
neuron's private publish path does (bumps the publication's seq, saves the value dated and keyed as it is told).

Most tests run a probe transform, so they are about the runner and not about km_moved: windows, the cursor, the grace,
backfill and the round guard. Two run km_moved through the real DbSeries end to end.
The rules are in docs/derived-streams.md ("When it runs", "Timing and numbering", "Backfill").
"""
import json
import math
from datetime import datetime, timezone

import pytest

from satorineuron import derived
from satorineuron.derived import GRACE, WAIT, Transform, run_pass
from satorineuron.network_db import NetworkDB

ME = 'me-pubkey'
INGEST = 'ingest-pubkey'
LOC = 'owntracks-ab-location'
LOC2 = 'owntracks-cd-location'
KM = 'owntracks-ab-km-per-day'
RELAY = 'wss://relay.example'

DAY = 86400
D0 = int(datetime(2024, 6, 10, tzinfo=timezone.utc).timestamp())  # a UTC midnight


def D(n, h=0, m=0, s=0):
    """Seconds: n days after D0, at h:m:s UTC."""
    return D0 + n * DAY + h * 3600 + m * 60 + s


def inp(name=LOC, provider=INGEST):
    return {'stream_name': name, 'provider_pubkey': provider}


class Probe(Transform):
    """The number of points in the window of the first input, plus 100 for each in the second. `script` overrides a
    window by its end: a float, None or WAIT. `seen` is every Window it was asked."""
    name = 'probe'
    arity = None
    trigger = 'day'
    defaults = {'tz': 'UTC'}

    def __init__(self):
        self.seen = []
        self.script = {}
        self.boom = None  # a window end at which it raises

    def window(self, win, inputs, params):
        self.seen.append(win)
        if win.end == self.boom:
            raise RuntimeError('boom')
        if win.end in self.script:
            return self.script[win.end]
        n = len(inputs[0].points(win.start, win.end))
        if len(inputs) > 1:
            n += 100 * len(inputs[1].points(win.start, win.end))
        return float(n)


class Crash(Exception):
    pass


class Rig:
    """A db, a probe transform in the registry and a fake publish that records its calls."""

    def __init__(self, db, probe):
        self.db, self.probe = db, probe
        self.calls = []  # (value, timestamp, round_num, predict), in order
        self.crash_on_call = None  # the 1-based call that saves its value and then raises, like a crash after the save
        self.saves = True

    def publish(self, stream_name, value, *, timestamp, round_num, predict):
        assert stream_name == KM
        self.calls.append((value, timestamp, round_num, predict))
        if not self.saves:
            return 0
        seq = self.db.mark_published(stream_name)
        env = json.dumps({'stream_name': stream_name, 'timestamp': timestamp, 'value': value, 'seq_num': seq})
        self.db.save_observation(stream_name, ME, env, None, seq, timestamp, round_num)
        if self.crash_on_call == len(self.calls):
            raise Crash()
        return 0

    def point(self, t, value=None, stream=LOC):
        v = value if value is not None else {'tst': t}
        env = json.dumps({'stream_name': stream, 'timestamp': t, 'value': v, 'seq_num': t})
        assert self.db.save_observation(stream, INGEST, env, None, t, t)

    def run(self, now, **kw):
        return run_pass(self.db, KM, now, self.publish, ME, **kw)

    def make(self, transform='probe', inputs=None, params=None, subscribe=True):
        if subscribe:
            self.db.subscribe({'stream_name': LOC, 'nostr_pubkey': INGEST, 'privacy': 'private'}, RELAY)
        return derived.create(self.db, transform, inputs or [inp()], ME, KM, params=params)

    @property
    def rounds(self):
        return [c[2] for c in self.calls]

    @property
    def cursor(self):
        return self.db.get_derived(KM)['cursor']

    def stored(self):
        """(seq_num, observed_at, round) of the saved values, in seq order."""
        rows = self.db._get_conn().execute(
            'SELECT seq_num, observed_at, round FROM observations WHERE stream_name = ? ORDER BY seq_num', (KM,))
        return [tuple(r) for r in rows]


@pytest.fixture
def rig(tmp_path, monkeypatch):
    probe = Probe()
    monkeypatch.setitem(derived.REGISTRY, 'probe', probe)
    return Rig(NetworkDB(str(tmp_path / 'network.db')), probe)


def seed_days(rig, days, per_day=1, hour=10):
    """`per_day` points on each of the days 0..days-1, from the first of them."""
    for day in range(days):
        for i in range(per_day):
            rig.point(D(day, hour, i))


# ── The first window and which are due ───────────────────────────────────────


class TestWhichWindows:

    def test_the_first_window_starts_at_the_next_midnight_after_the_first_point(self, rig):
        rig.make()
        rig.point(D(0, 12))  # the first, partial day: skipped
        rig.point(D(1, 10))
        rig.point(D(2, 10))
        rig.run(D(3) + GRACE)
        assert rig.rounds == [D(2), D(3)], 'the day of the first point has no value'
        assert [(w.start, w.end) for w in rig.probe.seen] == [(D(1), D(2)), (D(2), D(3))]

    def test_a_window_is_due_when_its_end_plus_the_grace_has_passed(self, rig):
        rig.make()
        seed_days(rig, 4)
        rig.run(D(3) + GRACE - 1)
        assert rig.rounds == [D(2)]
        rig.run(D(3) + GRACE)
        assert rig.rounds == [D(2), D(3)], 'at exactly end + grace it is due'

    def test_the_grace_is_three_hours_and_can_be_given(self, rig):
        assert GRACE == 3 * 3600
        rig.make()
        seed_days(rig, 3)
        rig.run(D(2) + 3600, grace=3600)
        assert rig.rounds == [D(2)]

    def test_the_transform_is_told_the_zone_and_what_is_final(self, rig):
        rig.make()
        seed_days(rig, 3)
        now = D(2) + GRACE + 99
        rig.run(now)
        win = rig.probe.seen[0]
        assert (win.start, win.end, win.tz) == (D(1), D(2), 'UTC')
        assert win.known_until == now - GRACE

    def test_the_streams_own_zone_cuts_the_days(self, rig):
        rig.make(params={'tz': 'Asia/Kolkata'})
        rig.point(D(0, 3))
        rig.point(D(1, 10))
        rig.run(D(3))
        india_midnight = D(0) - int(5.5 * 3600) + DAY  # 00:00 on the 11th in India
        assert rig.probe.seen[0].start == india_midnight
        assert rig.probe.seen[0].tz == 'Asia/Kolkata'

    def test_with_no_points_nothing_runs_and_the_cursor_stays_empty(self, rig):
        rig.make()
        assert rig.run(D(30)) == 0
        assert rig.calls == [] and rig.probe.seen == [] and rig.cursor is None

    def test_a_first_point_still_inside_its_first_day_has_no_window_due(self, rig):
        rig.make()
        rig.point(D(0, 12))
        rig.run(D(1, 12))
        assert rig.calls == [] and rig.cursor is None

    def test_it_returns_how_many_windows_it_went_past(self, rig):
        rig.make()
        seed_days(rig, 5)
        rig.probe.script[D(3)] = None
        assert rig.run(D(4) + GRACE) == 3  # D2, D3 (no value), D4
        assert rig.run(D(4) + GRACE) == 0

    def test_the_earliest_point_of_any_input_starts_it(self, rig):
        rig.db.subscribe({'stream_name': LOC2, 'nostr_pubkey': INGEST, 'privacy': 'private'}, RELAY)
        rig.make(inputs=[inp(LOC), inp(LOC2)])
        rig.point(D(3, 10), stream=LOC)
        rig.point(D(1, 10), stream=LOC2)
        rig.run(D(4))
        assert rig.probe.seen[0].start == D(2)

    def test_inputs_reach_the_transform_in_position_order(self, rig):
        rig.db.subscribe({'stream_name': LOC2, 'nostr_pubkey': INGEST, 'privacy': 'private'}, RELAY)
        rig.make(inputs=[inp(LOC2), inp(LOC)])  # position 0 is the second stream
        rig.point(D(0, 5), stream=LOC2)
        rig.point(D(1, 6), stream=LOC2)
        rig.point(D(1, 7), stream=LOC)
        rig.point(D(1, 8), stream=LOC)
        rig.run(D(2) + GRACE)
        assert rig.calls[0][0] == 1 + 100 * 2


# ── What is published, and how ───────────────────────────────────────────────


class TestPublishing:

    def test_a_value_is_dated_by_its_window_end_and_that_end_is_its_round(self, rig):
        rig.make()
        seed_days(rig, 4)
        rig.run(D(4) + GRACE)
        assert [(c[1], c[2]) for c in rig.calls] == [(D(2), D(2)), (D(3), D(3)), (D(4), D(4))]
        assert rig.stored() == [(1, D(2), D(2)), (2, D(3), D(3)), (3, D(4), D(4))]

    def test_the_value_is_the_transforms_number(self, rig):
        rig.make()
        rig.point(D(0, 5))
        for i in range(3):
            rig.point(D(1, 5, i))
        rig.run(D(2) + GRACE)
        assert rig.calls[0][0] == 3.0 and isinstance(rig.calls[0][0], float)

    def test_the_seq_is_the_publications_own_counter_with_no_gap(self, rig):
        rig.make()
        seed_days(rig, 5)
        rig.probe.script[D(3)] = None
        rig.run(D(5) + GRACE)
        assert [s for s, _, _ in rig.stored()] == [1, 2, 3]

    def test_only_the_last_value_of_a_pass_is_predicted(self, rig):
        rig.make()
        seed_days(rig, 6)
        rig.run(D(5) + GRACE)
        assert [c[3] for c in rig.calls] == [False, False, False, True]

    def test_one_window_is_predicted(self, rig):
        rig.make()
        seed_days(rig, 3)
        rig.run(D(2) + GRACE)
        assert [c[3] for c in rig.calls] == [True]

    def test_the_last_window_with_a_value_is_the_one_predicted_when_later_ones_have_none(self, rig):
        rig.make()
        seed_days(rig, 6)
        rig.probe.script[D(4)] = None
        rig.probe.script[D(5)] = None
        rig.run(D(5) + GRACE)
        assert rig.rounds == [D(2), D(3)] and [c[3] for c in rig.calls] == [False, True]

    def test_a_window_with_no_value_publishes_nothing_and_is_final(self, rig):
        rig.make()
        seed_days(rig, 5)
        rig.probe.script[D(3)] = None
        rig.run(D(4) + GRACE)
        assert rig.rounds == [D(2), D(4)] and rig.cursor == D(4)
        rig.probe.script.clear()
        for i in range(3):  # late points in the window already looked at
            rig.point(D(2, 20, i))
        rig.run(D(4) + GRACE)
        rig.run(D(5) + GRACE)
        assert D(3) not in rig.rounds, 'a window looked at is not looked at again'

    def test_nothing_is_published_when_no_window_has_a_value(self, rig):
        rig.make()
        seed_days(rig, 4)
        for end in (D(2), D(3)):
            rig.probe.script[end] = None
        rig.run(D(3) + GRACE)
        assert rig.calls == [] and rig.cursor == D(3)

    def test_wait_stops_the_pass_and_holds_the_cursor(self, rig):
        rig.make()
        seed_days(rig, 6)
        rig.probe.script[D(3)] = WAIT
        rig.run(D(5) + GRACE)
        assert rig.rounds == [D(2)] and rig.cursor == D(2)
        assert [w.end for w in rig.probe.seen] == [D(2), D(3)], 'nothing after the window that waits is looked at'

    def test_the_value_that_waited_is_published_later_in_order_with_nothing_lost(self, rig):
        rig.make()
        seed_days(rig, 6)
        rig.probe.script[D(3)] = WAIT
        rig.run(D(5) + GRACE)
        rig.probe.script.clear()
        rig.run(D(5) + GRACE)
        assert rig.rounds == [D(2), D(3), D(4), D(5)]
        assert [s for s, _, _ in rig.stored()] == [1, 2, 3, 4]

    def test_a_first_window_that_waits_leaves_the_cursor_empty(self, rig):
        rig.make()
        seed_days(rig, 3)
        rig.probe.script[D(2)] = WAIT
        rig.run(D(2) + GRACE)
        assert rig.calls == [] and rig.cursor is None
        rig.probe.script.clear()
        rig.run(D(2) + GRACE)
        assert rig.rounds == [D(2)]

    def test_a_transform_that_raises_changes_nothing(self, rig):
        """A pass computes its windows whole before it publishes one (only the last value is predicted, so it must
        know which is last): a window that fails leaves no value and no cursor move, and the pass is tried again."""
        rig.make()
        seed_days(rig, 6)
        rig.probe.boom = D(4)
        with pytest.raises(RuntimeError):
            rig.run(D(5) + GRACE)
        assert rig.cursor is None and rig.calls == []
        rig.probe.boom = None
        rig.run(D(5) + GRACE)
        assert rig.rounds == [D(2), D(3), D(4), D(5)]


# ── The cursor ───────────────────────────────────────────────────────────────


class TestCursor:

    def test_it_is_the_end_of_the_last_window_looked_at(self, rig):
        rig.make()
        seed_days(rig, 5)
        rig.run(D(4) + GRACE)
        assert rig.cursor == D(4)

    def test_a_second_pass_at_the_same_time_does_nothing(self, rig):
        rig.make()
        seed_days(rig, 5)
        rig.run(D(4) + GRACE)
        looked, calls = len(rig.probe.seen), len(rig.calls)
        assert rig.run(D(4) + GRACE) == 0
        assert len(rig.probe.seen) == looked and len(rig.calls) == calls

    def test_it_never_goes_back(self, rig):
        rig.make()
        seed_days(rig, 5)
        rig.run(D(4) + GRACE)
        rig.run(D(1))  # an earlier clock
        assert rig.cursor == D(4)

    def test_every_window_moves_it_so_a_failure_keeps_what_was_done(self, rig):
        rig.make()
        seed_days(rig, 6)
        rig.crash_on_call = 3
        with pytest.raises(Crash):
            rig.run(D(5) + GRACE)
        assert rig.cursor == D(3), 'two windows were done and moved it'


# ── Backfill, downtime ───────────────────────────────────────────────────────


class TestBackfill:

    def test_a_stream_made_late_backfills_every_whole_day_it_holds(self, rig):
        seed_days(rig, 10)  # ten days of points before the derived stream exists
        rig.make()
        rig.run(D(9) + GRACE + 5)
        assert rig.rounds == [D(n) for n in range(2, 10)] and rig.cursor == D(9)
        assert [c[3] for c in rig.calls] == [False] * 7 + [True], 'a week back costs one forecast'

    def test_after_downtime_the_missing_windows_are_computed_in_order_from_what_was_stored(self, rig):
        rig.make()
        seed_days(rig, 4)
        rig.run(D(3) + GRACE)
        assert rig.cursor == D(3)
        for day in range(4, 11):
            rig.point(D(day, 10))
        rig.run(D(10) + GRACE)
        assert rig.rounds == [D(n) for n in range(2, 11)]
        assert [s for s, _, _ in rig.stored()] == list(range(1, 10))
        assert [c[3] for c in rig.calls[2:]] == [False] * 6 + [True]

    def test_after_a_long_silence_it_is_the_same_loop(self, rig):
        rig.make()
        seed_days(rig, 3)
        rig.run(D(2) + GRACE)
        rig.run(D(40) + GRACE)  # a month with no points
        assert rig.cursor == D(40)
        assert rig.rounds[0] == D(2)

    def test_points_that_arrive_late_within_the_grace_are_counted(self, rig):
        rig.make()
        rig.point(D(0, 5))
        rig.point(D(1, 5))
        rig.point(D(1, 23, 59))
        rig.run(D(2) + GRACE - 1)
        assert rig.calls == []
        rig.point(D(1, 23, 59, 30))  # posted on landing, after its day ended
        rig.run(D(2) + GRACE)
        assert rig.calls[0][0] == 3.0

    def test_points_that_arrive_after_the_grace_are_not_counted_for_a_window_already_looked_at(self, rig):
        rig.make()
        rig.point(D(0, 5))
        rig.point(D(1, 5))
        rig.run(D(2) + GRACE)
        rig.point(D(1, 12))
        rig.run(D(3) + GRACE)
        assert rig.calls[0][0] == 1.0 and rig.rounds == [D(2), D(3)]


# ── The round guard, crashes ─────────────────────────────────────────────────


class TestRoundGuard:

    def test_a_crash_between_the_save_and_the_cursor_recomputes_the_window_and_saves_it_once(self, rig):
        rig.make()
        seed_days(rig, 5)
        rig.crash_on_call = 2  # window D3 is saved, then the runner dies before the cursor moves
        with pytest.raises(Crash):
            rig.run(D(4) + GRACE)
        assert rig.cursor == D(2)
        assert rig.db.has_round(KM, ME, D(3))
        rig.crash_on_call = None
        rig.calls.clear()
        rig.run(D(4) + GRACE)
        assert rig.rounds == [D(4)], 'the saved window is not published again'
        assert rig.cursor == D(4)
        assert rig.stored() == [(1, D(2), D(2)), (2, D(3), D(3)), (3, D(4), D(4))], 'one row a round, seq with no gap'

    def test_the_guard_checks_the_round_before_the_seq_is_bumped(self, rig):
        rig.make()
        seed_days(rig, 4)
        rig.crash_on_call = 1
        with pytest.raises(Crash):
            rig.run(D(3) + GRACE)
        rig.crash_on_call = None
        rig.run(D(3) + GRACE)
        published = next(p for p in rig.db.get_active_publications() if p['stream_name'] == KM)
        assert published['last_seq_num'] == 2

    def test_the_last_value_that_was_already_saved_is_not_predicted_again_and_not_published(self, rig):
        rig.make()
        seed_days(rig, 3)
        rig.crash_on_call = 1
        with pytest.raises(Crash):
            rig.run(D(2) + GRACE)
        rig.crash_on_call = None
        rig.calls.clear()
        rig.run(D(2) + GRACE)
        assert rig.calls == [] and rig.cursor == D(2)

    def test_a_publish_that_saved_nothing_holds_the_cursor_and_is_tried_again(self, rig):
        """The publish path returns 0 for 'not registered' and for a private stream alike: the saved round is the proof."""
        rig.make()
        seed_days(rig, 5)
        rig.saves = False
        rig.run(D(4) + GRACE)
        assert rig.cursor is None and len(rig.calls) == 1, 'it stops at the first one that did not take'
        rig.saves = True
        rig.calls.clear()
        rig.run(D(4) + GRACE)
        assert rig.rounds == [D(2), D(3), D(4)]

    def test_a_publish_that_raises_leaves_the_cursor_where_it_was(self, rig):
        rig.make()
        seed_days(rig, 5)

        def broken(*a, **k):
            raise RuntimeError('relay down')
        with pytest.raises(RuntimeError):
            run_pass(rig.db, KM, D(4) + GRACE, broken, ME)
        assert rig.cursor is None


# ── Delete, recreate, tz ─────────────────────────────────────────────────────


class TestLifecycle:

    def test_a_deleted_stream_does_not_run(self, rig):
        rig.make()
        seed_days(rig, 6)
        rig.run(D(3) + GRACE)
        rig.db.remove_derived(KM)
        assert rig.run(D(5) + GRACE) == 0
        assert rig.rounds == [D(2), D(3)] and rig.cursor == D(3)

    def test_a_name_that_is_not_a_derived_stream_does_not_run(self, rig):
        assert run_pass(rig.db, 'nope', D(5), rig.publish, ME) == 0

    def test_deleted_then_recreated_goes_on_from_its_cursor_with_no_gap_and_no_repeat(self, rig):
        rig.make()
        seed_days(rig, 8)
        rig.run(D(3) + GRACE)
        rig.db.remove_derived(KM)
        rig.run(D(5) + GRACE)  # nothing
        rig.make(subscribe=False)  # the same name again
        assert rig.cursor == D(3) and rig.db.get_derived(KM)['active'] == 1
        rig.run(D(7) + GRACE)
        assert rig.rounds == [D(n) for n in range(2, 8)]
        assert [s for s, _, _ in rig.stored()] == [1, 2, 3, 4, 5, 6]

    def test_a_zone_change_takes_effect_from_the_next_window_with_no_gap_and_no_overlap(self, rig):
        rig.make()
        seed_days(rig, 9)
        rig.run(D(3) + GRACE)
        assert rig.cursor == D(3)
        rig.db.set_derived_params(KM, {'tz': 'Asia/Kolkata'}, tz_from='set')
        rig.run(D(8) + GRACE)
        seen = rig.probe.seen[2:]
        assert seen[0].start == D(3), 'the first new window starts where the last one ended'
        kolkata_midnight = D(3) + int(18.5 * 3600)  # 00:00 India after 05:30 India at D3
        assert seen[0].end == kolkata_midnight and 0 < seen[0].end - seen[0].start <= 25 * 3600
        assert all(a.end == b.start for a, b in zip(seen, seen[1:])), 'no gap, no overlap'
        assert all(w.tz == 'Asia/Kolkata' for w in seen)
        assert all(b.end - b.start == DAY for b in seen[1:])
        ends = rig.rounds
        assert ends == sorted(set(ends)), 'rounds strictly increase: a window is never written twice'

    def test_a_window_that_waited_is_cut_again_from_the_cursor_in_the_zone_it_has_now(self, rig):
        rig.make()
        seed_days(rig, 6)
        rig.probe.script[D(3)] = WAIT
        rig.run(D(4) + GRACE)
        rig.probe.script.clear()
        rig.db.set_derived_params(KM, {'tz': 'Asia/Kolkata'}, tz_from='set')
        rig.run(D(5) + GRACE)
        retried = rig.probe.seen[2]
        assert retried.tz == 'Asia/Kolkata' and retried.start == D(2)
        assert retried.end == D(2) + int(18.5 * 3600), 'a window never looked at has no zone yet: the next midnight there'


# ── km_moved through the real series, end to end ─────────────────────────────


R_KM = 6371.0088
M_PER_DEG = math.radians(1) * R_KM * 1000.0
HOME = (51.5000, -0.1000)


def north(m):
    return (HOME[0] + m / M_PER_DEG, HOME[1])


class TestKmMovedEndToEnd:

    def put_fix(self, rig, t, pos, **extra):
        value = {'_type': 'location', 'lat': pos[0], 'lon': pos[1], 'tst': t, **extra}
        rig.point(t, value)

    def test_days_of_points_become_km_a_day_through_the_database(self, rig):
        rig.make('km_moved')
        self.put_fix(rig, D(0, 20), HOME)
        self.put_fix(rig, D(1, 8), HOME)
        self.put_fix(rig, D(1, 9), north(2000))
        self.put_fix(rig, D(3, 10), north(2000))
        rig.run(D(4) + GRACE)
        assert [c[0] for c in rig.calls] == [2.0, 0.0, 0.0]
        assert rig.rounds == [D(2), D(3), D(4)]

    def test_a_silent_day_waits_for_the_next_fix_then_is_rest(self, rig):
        rig.make('km_moved')
        self.put_fix(rig, D(0, 20), HOME)
        self.put_fix(rig, D(1, 9), north(2000))
        rig.run(D(3) + GRACE)  # day 2 is silent and nothing later is known: it waits
        assert [c[0] for c in rig.calls] == [2.0]
        assert rig.cursor == D(2)
        self.put_fix(rig, D(3, 9), north(2000))
        rig.run(D(4) + GRACE)
        assert [c[0] for c in rig.calls] == [2.0, 0.0, 0.0]

    def test_a_week_dark_has_no_values_and_no_spike(self, rig):
        rig.make('km_moved')
        self.put_fix(rig, D(0, 20), HOME)
        self.put_fix(rig, D(1, 9), north(1000))
        self.put_fix(rig, D(12, 9), (HOME[0] + 20.0, HOME[1]))  # far away, after eleven days dark
        rig.run(D(13) + GRACE)
        assert [c[0] for c in rig.calls] == [1.0], 'only the one real day: the dark days and the jump make no value'
        assert rig.cursor == D(13)


# ── The rules a person can be told ───────────────────────────────────────────

class TestRules:
    """`derived.rules`: how the windows of a stream are made, for the page that tells a person what to wait for."""

    def test_a_derived_streams_rules_are_its_unit_its_zone_and_the_grace(self, rig):
        rig.make(params={'tz': 'Asia/Tokyo'})
        assert derived.rules(rig.db, KM) == {'unit': 'day', 'tz': 'Asia/Tokyo', 'grace': GRACE}

    def test_the_zone_is_the_one_the_runner_cuts_days_in(self, rig):
        rig.make()
        assert derived.rules(rig.db, KM)['tz'] == 'UTC'
        derived.update(rig.db, KM, {'tz': 'Europe/London'})
        assert derived.rules(rig.db, KM)['tz'] == 'Europe/London'

    def test_the_grace_is_the_one_run_pass_waits(self, rig):
        import inspect
        rig.make()
        assert derived.rules(rig.db, KM)['grace'] == inspect.signature(run_pass).parameters['grace'].default

    def test_the_unit_is_the_transforms_trigger(self, rig):
        rig.make()
        assert derived.rules(rig.db, KM)['unit'] == rig.probe.trigger

    def test_a_stream_that_is_not_derived_has_no_rules(self, rig):
        rig.make()
        assert derived.rules(rig.db, 'lunch') is None
        assert derived.rules(rig.db, LOC) is None

    def test_a_removed_derived_stream_still_has_them(self, rig):
        """Its values stay, so the day each covers can still be said."""
        rig.make()
        rig.db.remove_derived(KM)
        assert derived.rules(rig.db, KM)['unit'] == 'day'
