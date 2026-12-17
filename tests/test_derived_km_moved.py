"""Derived streams, sitting 1: km_moved, the first transform. Pure: a list of (time, OwnTracks object) in, a number out.

Expected distances are never computed with the haversine under test. Every position here lies on one meridian (the
same longitude), where the great-circle distance is exactly R * (difference of latitudes in radians); `north(m)` is
the point m metres north of HOME by that identity. The rules are in /tmp/owner-satori/derived-design.md (and, after
sitting 2, docs/derived-streams.md): "km_moved" and "What a silence is".
"""
import math
import time
from datetime import datetime, timezone

import pytest

from satorineuron.derived import WAIT, Window, get
from satorineuron.derived.km_moved import haversine_km

R_KM = 6371.0088  # mean earth radius, km
M_PER_DEG = math.radians(1) * R_KM * 1000.0  # metres along a meridian per degree of latitude
HOME = (51.5000, -0.1000)

DAY = 86400
D0 = int(datetime(2024, 6, 10, tzinfo=timezone.utc).timestamp())  # day 0 starts here, UTC
QUIET = 3 * DAY  # the default quiet_days, in seconds


def T(day, h=0, m=0, s=0):
    """Seconds: `day` days from day 0, at hh:mm:ss UTC."""
    return D0 + day * DAY + h * 3600 + m * 60 + s


def north(m, base=HOME):
    return (base[0] + m / M_PER_DEG, base[1])


def pt(t, pos, acc=None, **extra):
    """A stored point as ingest keeps it: (observed_at, the OwnTracks object)."""
    value = {"_type": "location", "lat": pos[0], "lon": pos[1], "tst": t}
    if acc is not None:
        value["acc"] = acc
    value.update(extra)
    return (t, value)


class FakeSeries:
    """What the framework backs with the DB: ordered by observed_at; [start, end) for points, strictly before for
    `before` (newest first), at or after for `after` (oldest first)."""

    def __init__(self, points):
        self._pts = sorted(points, key=lambda p: p[0])

    def points(self, start, end):
        return [p for p in self._pts if start <= p[0] < end]

    def before(self, t, n=20):
        return [p for p in reversed(self._pts) if p[0] < t][:n]

    def after(self, t, n=1):
        return [p for p in self._pts if p[0] >= t][:n]


def day(d, known_until=None):
    """The window of day `d` (UTC)."""
    return Window(T(d), T(d + 1), "UTC", known_until if known_until is not None else T(d + 1, 3))


def run(points, win, **params):
    transform = get("km_moved")
    return transform.window(win, [FakeSeries(points)], transform.validate(params))


# ---- haversine: the textbook formula, mean radius 6371.0088 km -------------------------------------------------


def test_haversine_pole_to_equator_is_a_quarter_meridian():
    assert haversine_km(90.0, 0.0, 0.0, 0.0) == pytest.approx(math.pi / 2 * R_KM, abs=1e-6)  # 10007.557 km


def test_haversine_one_degree_of_latitude():
    assert haversine_km(10.0, 20.0, 11.0, 20.0) == pytest.approx(111.19508, abs=1e-4)


def test_haversine_a_quarter_of_the_equator():
    assert haversine_km(0.0, 0.0, 0.0, 90.0) == pytest.approx(math.pi / 2 * R_KM, abs=1e-6)


def test_haversine_antipodes_are_half_the_circumference_and_do_not_blow_up():
    # the haversine term can come out a hair over 1 (see the clamp test below); the answer must stay half the circle
    assert haversine_km(0.0, 0.0, 0.0, 180.0) == pytest.approx(math.pi * R_KM, abs=1e-6)
    assert haversine_km(37.0, 10.0, -37.0, -170.0) == pytest.approx(math.pi * R_KM, abs=1e-6)


def test_haversine_clamps_a_term_whose_root_would_pass_one(monkeypatch):
    """On this libm, sin^2 + cos*cos*sin^2 for these antipodes is 1.0000000000000002, whose root rounds to 1.0, which
    asin takes. No input here makes the root pass 1, so a sin that rounds up stands for a libm that does: without
    the clamp asin would raise, and a window that raises is never decided, so its stream's cursor would not move."""
    assert haversine_km(-82.0, -180.0, 82.0, 0.0) == pytest.approx(math.pi * R_KM, abs=1e-6)
    monkeypatch.setattr(math, "sin", lambda x: 1.0000000000000004)
    assert haversine_km(0.0, 0.0, 0.0, 180.0) == pytest.approx(math.pi * R_KM, abs=1e-6)


def test_haversine_is_zero_for_one_place_and_symmetric():
    assert haversine_km(51.5, -0.1, 51.5, -0.1) == 0.0
    assert haversine_km(51.5, -0.1, 48.85, 2.35) == haversine_km(48.85, 2.35, 51.5, -0.1)


@pytest.mark.parametrize(
    "a,b",
    [((51.5074, -0.1278), (48.8566, 2.3522)), ((40.7128, -74.0060), (34.0522, -118.2437)), ((-33.8688, 151.2093), (35.6762, 139.6503))],
)
def test_haversine_agrees_with_the_spherical_law_of_cosines(a, b):
    """A different formula for the same sphere, in the test, so the two cannot share a slip."""
    p1, l1, p2, l2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    other = R_KM * math.acos(math.sin(p1) * math.sin(p2) + math.cos(p1) * math.cos(p2) * math.cos(l2 - l1))
    assert haversine_km(a[0], a[1], b[0], b[1]) == pytest.approx(other, rel=1e-9)


# ---- a walk: the sum of its legs --------------------------------------------------------------------------------


def test_a_walk_is_the_sum_of_its_legs():
    pts = [pt(T(0, 8), HOME), pt(T(0, 9), north(1000)), pt(T(0, 10), north(3000)), pt(T(0, 11), north(3500))]
    assert run(pts, day(0)) == 3.5


def test_the_leg_from_the_day_before_is_part_of_the_day():
    """A day with one point has one segment: from the last usable point of the day before."""
    pts = [pt(T(-1, 20), HOME), pt(T(0, 8), north(2000))]
    assert run(pts, day(0)) == 2.0


# ---- rest: jitter is not moving ---------------------------------------------------------------------------------


def test_rest_jitter_is_zero_kilometres_not_missing():
    pts = [pt(T(-1, 22), HOME, acc=30)] + [pt(T(0, h), north(5 * (h % 3)), acc=30) for h in range(1, 9)]
    assert run(pts, day(0)) == 0.0


def test_a_repeated_position_is_zero():
    pts = [pt(T(-1, 22), HOME), pt(T(0, 8), HOME), pt(T(0, 9), HOME)]
    assert run(pts, day(0)) == 0.0


def test_noise_around_a_place_never_sums_up():
    """Points flick 20 m either side of home (40 m from each other, 20 m from the anchor, which stays). Summing the
    legs would be about 1.5 km; the anchor rule says 0."""
    pts = [pt(T(-1, 22), HOME, acc=25)]
    pts += [pt(T(0, 1) + 60 * i, north(20 if i % 2 == 0 else -20), acc=25) for i in range(40)]
    assert run(pts, day(0)) == 0.0


def test_a_slow_real_walk_is_counted_from_the_anchor_not_lost_in_the_jitter():
    """Steps of 15 m under a 25 m jitter bound. The anchor stays at 0, so the 30 m point counts and becomes the
    anchor, and so on: four legs of 30 m. (An anchor that follows every point would count 0 for a person walking.)"""
    pts = [pt(T(-1, 22), HOME, acc=25)] + [pt(T(0, 1, i), north(15 * (i + 1)), acc=25) for i in range(9)]
    assert run(pts, day(0)) == 0.12


def test_a_counted_move_makes_its_point_the_new_anchor():
    pts = [
        pt(T(0, 8), HOME),
        pt(T(0, 9), north(1000)),  # counted, the anchor is now here
        pt(T(0, 10), north(1010)),  # 10 m from the new anchor: jitter
        pt(T(0, 11), north(2000)),  # 1000 m from the anchor (990 m from the jitter point, which is not the anchor)
    ]
    assert run(pts, day(0)) == 2.0


# ---- jitter bound: the larger of the two accuracies and min_move_m --------------------------------------------


def test_min_move_floors_the_bound_when_there_is_no_accuracy():
    assert run([pt(T(0, 8), HOME), pt(T(0, 9), north(15))], day(0)) == 0.0  # 15 m <= 20 m
    assert run([pt(T(0, 8), HOME), pt(T(0, 9), north(25))], day(0)) == 0.025  # 25 m > 20 m


def test_min_move_is_a_param():
    pts = [pt(T(0, 8), HOME), pt(T(0, 9), north(25))]
    assert run(pts, day(0), min_move_m=30) == 0.0
    assert run(pts, day(0), min_move_m=0) == 0.025
    assert run([pt(T(0, 8), HOME), pt(T(0, 9), north(5))], day(0), min_move_m=0) == 0.005


def test_the_points_own_accuracy_widens_the_bound():
    assert run([pt(T(0, 8), HOME, acc=5), pt(T(0, 9), north(50), acc=60)], day(0)) == 0.0
    assert run([pt(T(0, 8), HOME, acc=5), pt(T(0, 9), north(70), acc=60)], day(0)) == 0.07


def test_the_anchors_accuracy_widens_the_bound():
    assert run([pt(T(0, 8), HOME, acc=60), pt(T(0, 9), north(50), acc=5)], day(0)) == 0.0
    assert run([pt(T(0, 8), HOME, acc=60), pt(T(0, 9), north(70), acc=5)], day(0)) == 0.07


# ---- usable fixes -----------------------------------------------------------------------------------------------


def test_a_poor_fix_is_ignored_whole_so_it_makes_no_spike():
    """A 5 km jump at accuracy 500 and straight back: ignored, not counted twice."""
    pts = [pt(T(0, 8), HOME), pt(T(0, 9), north(5000), acc=500), pt(T(0, 10), HOME)]
    assert run(pts, day(0)) == 0.0


def test_accuracy_at_the_limit_is_usable_one_over_is_not():
    far = north(1000)
    assert run([pt(T(0, 8), HOME), pt(T(0, 9), far, acc=100)], day(0), min_move_m=0) == 1.0
    assert run([pt(T(0, 8), HOME), pt(T(0, 9), far, acc=101)], day(0), min_move_m=0) is None  # no usable second point


def test_acc_max_m_is_a_param():
    pts = [pt(T(0, 8), HOME), pt(T(0, 9), north(1000), acc=500)]
    assert run(pts, day(0)) is None
    assert run(pts, day(0), acc_max_m=500) == 1.0


def test_a_poor_fix_as_the_anchor_is_not_one():
    """The newest earlier point is poor: the anchor is the usable one before it."""
    pts = [pt(T(-1, 20), HOME), pt(T(-1, 22), north(9000), acc=900), pt(T(0, 8), north(1000))]
    assert run(pts, day(0)) == 1.0


def test_the_anchor_is_found_past_a_long_run_of_poor_fixes():
    """The series is read 20 points at a time: 45 poor fixes in front of the day take three reads to get past."""
    pts = [pt(T(-3, 12), HOME)] + [pt(T(-1, 0, i), north(9000), acc=900) for i in range(45)] + [pt(T(0, 8), north(1000))]
    assert run(pts, day(0)) == 1.0


BAD_VALUES = [
    pytest.param({"lon": -0.1}, id="no lat"),
    pytest.param({"lat": 51.5}, id="no lon"),
    pytest.param({"lat": "51.5", "lon": "-0.1"}, id="strings"),
    pytest.param({"lat": None, "lon": None}, id="nulls"),
    pytest.param({"lat": True, "lon": False}, id="booleans"),
    pytest.param({"lat": 91.0, "lon": 0.0}, id="lat out of range"),
    pytest.param({"lat": -90.5, "lon": 0.0}, id="lat out of range, south"),
    pytest.param({"lat": 10.0, "lon": 181.0}, id="lon out of range"),
    pytest.param({"lat": float("nan"), "lon": 0.0}, id="nan lat"),
    pytest.param({"lat": 10.0, "lon": float("inf")}, id="inf lon"),
    pytest.param({"lat": 10**400, "lon": 0.0}, id="an integer too big for a float"),
    pytest.param("a string", id="not an object"),
    pytest.param(None, id="null value"),
    pytest.param([51.5, -0.1], id="a list"),
    pytest.param({"lat": 40.0, "lon": 40.0, "acc": "10"}, id="acc a string"),
    pytest.param({"lat": 40.0, "lon": 40.0, "acc": -1}, id="negative acc"),
    pytest.param({"lat": 40.0, "lon": 40.0, "acc": float("nan")}, id="nan acc"),
    pytest.param({"lat": 40.0, "lon": 40.0, "acc": True}, id="boolean acc"),
]


@pytest.mark.parametrize("value", BAD_VALUES)
def test_a_point_without_a_usable_fix_is_ignored(value):
    pts = [pt(T(0, 8), HOME), (T(0, 9), value), pt(T(0, 10), north(1000))]
    assert run(pts, day(0)) == 1.0


def test_extreme_but_valid_coordinates_are_usable():
    pts = [(T(0, 8), {"lat": 90.0, "lon": 180.0}), (T(0, 9), {"lat": -90.0, "lon": -180.0})]
    assert run(pts, day(0)) == pytest.approx(math.pi * R_KM, abs=0.001)


def test_zero_accuracy_is_usable():
    assert run([pt(T(0, 8), HOME, acc=0), pt(T(0, 9), north(1000), acc=0)], day(0)) == 1.0


def test_a_day_whose_points_are_all_unusable_has_no_value():
    pts = [pt(T(-1, 20), HOME), pt(T(0, 8), north(1000), acc=900), pt(T(0, 9), north(2000), acc=900)]
    assert run(pts, day(0)) is None


def test_the_time_is_the_stored_observed_at_not_a_field_of_the_object():
    """`tst` inside the object is not read: observed_at is the one time (it is the same number, stored once)."""
    a = (T(0, 8), {"lat": HOME[0], "lon": HOME[1], "tst": 1})
    b = (T(0, 9), {"lat": north(1000)[0], "lon": north(1000)[1], "tst": 2})
    assert run([a, b], day(0)) == 1.0


# ---- the overnight case: a silence is rest, up to quiet_days -----------------------------------------------------


def test_the_overnight_move_counts():
    """Last point at home at 21:30, the next at 10:00 at work 6 km away: 12.5 h of silence while the phone rested.
    OwnTracks in its default Significant mode posts nothing at rest, so the 6 km are real and are today's."""
    pts = [pt(T(-1, 21, 30), HOME), pt(T(0, 10), north(6000))]
    assert T(0, 10) - T(-1, 21, 30) == 12.5 * 3600
    assert run(pts, day(0)) == 6.0


def test_a_commuters_whole_day_counts_both_ways():
    pts = [pt(T(-1, 21, 30), HOME), pt(T(0, 10), north(6000)), pt(T(0, 17, 30), HOME)]
    assert run(pts, day(0)) == 12.0


def test_a_long_weekend_in_is_still_rest():
    """Friday 19:00 at home, nothing till Monday 08:00 (61 h), then work 6 km away."""
    pts = [pt(T(0, 19), HOME), pt(T(3, 8), north(6000))]
    assert run(pts, day(3)) == 6.0


def test_the_silence_may_be_exactly_quiet_days_and_not_a_second_more():
    anchor_t = T(0, 1) - QUIET
    assert run([pt(anchor_t, HOME), pt(T(0, 1), north(1000))], day(0)) == 1.0
    assert run([pt(anchor_t - 1, HOME), pt(T(0, 1), north(1000))], day(0)) is None  # one second too long: unknown


def test_quiet_days_is_a_param():
    pts = [pt(T(-1, 22), HOME), pt(T(0, 23), north(1000))]  # 25 h of silence
    assert run(pts, day(0)) == 1.0
    assert run(pts, day(0), quiet_days=1) is None  # a day is 24 h
    pts = [pt(T(-1, 22), HOME), pt(T(0, 22), north(1000))]  # exactly 24 h
    assert run(pts, day(0), quiet_days=1) == 1.0


def test_jitter_posts_break_the_silence_though_they_move_nothing():
    """The phone keeps posting from home for days: its first real move is not 'after five days of silence'. The
    silence runs from the last usable fix, not from the anchor, which stays put."""
    pts = [
        pt(T(-5, 20), HOME),  # the anchor, five days ago
        pt(T(0, 1), HOME),  # still home (jitter): over quiet_days since the anchor, a day since the last fix
        pt(T(0, 20), north(6000)),  # 19 h after the last fix
    ]
    assert run(pts, day(0)) == 6.0


def test_a_poor_fix_does_not_break_a_silence():
    """Unusable fixes are ignored whole, their time included: the silence is still the one between usable fixes."""
    pts = [pt(T(-3, 0, 0), HOME), pt(T(-1, 12), north(100), acc=900), pt(T(0, 0, 1), north(1000))]
    # usable fixes are 3 days and 1 s apart
    assert run(pts, day(0)) is None


# ---- a phone off for a week: no spike ---------------------------------------------------------------------------


def test_a_phone_off_for_a_week_gives_no_spike():
    """Last seen at home, back on 3000 km away a week later. The move is unknown, not 3000 km."""
    pts = [pt(T(-7, 21, 30), HOME), pt(T(0, 10), north(3_000_000))]
    assert run(pts, day(0)) is None


def test_after_the_unknown_leg_the_new_place_is_the_anchor():
    """The day has a known leg too (5 km after landing): that, and only that, is the day's number."""
    far = north(3_000_000)
    pts = [pt(T(-7, 21, 30), HOME), pt(T(0, 10), far), pt(T(0, 12), north(3_005_000))]
    assert run(pts, day(0)) == 5.0


def test_a_week_away_and_back_to_the_same_place_is_known_to_be_nowhere_new():
    """Jitter does not wait on the silence: the phone is where it was. Zero, known."""
    pts = [pt(T(-7, 21, 30), HOME), pt(T(0, 10), HOME)]
    assert run(pts, day(0)) == 0.0


# ---- the first points of a stream ------------------------------------------------------------------------------


def test_a_single_point_and_no_anchor_is_no_value():
    assert run([pt(T(0, 8), HOME)], day(0)) is None


def test_with_no_anchor_the_first_point_starts_the_track():
    assert run([pt(T(0, 8), HOME), pt(T(0, 9), north(1000))], day(0)) == 1.0


# ---- a segment belongs to the day of its later point -----------------------------------------------------------


def test_a_leg_across_midnight_belongs_to_the_day_it_ends_in():
    pts = [
        pt(T(-1, 23), HOME),
        pt(T(0, 1), HOME),
        pt(T(1) - 60, north(1000)),  # 23:59 on day 0: a leg of 1 km, day 0's
        pt(T(1) + 60, north(3000)),  # 00:01 on day 1: a leg of 2 km, day 1's
    ]
    assert run(pts, day(0)) == 1.0
    assert run(pts, day(1)) == 2.0


def test_a_point_exactly_at_midnight_is_in_the_day_that_starts_there():
    pts = [pt(T(0, 12), HOME), pt(T(1), north(1000))]
    assert run(pts, day(0)) is None  # day 0 holds one point and no anchor; the point at 00:00 is not day 0's
    assert run(pts, day(1)) == 1.0  # day 1 holds it, and its leg from day 0's point


# ---- days with no point -----------------------------------------------------------------------------------------


def test_a_silent_day_between_two_points_at_rest_is_zero_kilometres():
    pts = [pt(T(-1, 20), HOME), pt(T(1, 8), HOME)]  # 36 h of silence
    assert run(pts, day(0)) == 0.0


def test_a_silent_day_is_rest_when_the_silence_is_exactly_quiet_days_and_not_a_second_more():
    after = T(2, 6)  # day 0 is silent; the points either side of it are exactly quiet_days apart
    assert run([pt(after - QUIET, HOME), pt(after, HOME)], day(0)) == 0.0
    assert run([pt(after - QUIET - 1, HOME), pt(after, HOME)], day(0)) is None


def test_the_silent_day_and_the_day_of_the_move_agree():
    """Friday 21:30 at home, nothing all Saturday, Sunday 10:00 at work 6 km away. The move is Sunday's (the later
    point's day); Saturday was rest. Not 'Saturday unknown because the places differ' beside Sunday's 6 km."""
    pts = [pt(T(0, 21, 30), HOME), pt(T(2, 10), north(6000))]
    assert run(pts, day(1)) == 0.0
    assert run(pts, day(2)) == 6.0


def test_a_silent_day_with_nothing_after_it_yet_waits():
    pts = [pt(T(-1, 21), HOME)]
    assert run(pts, day(0, known_until=T(1, 3))) is WAIT


def test_a_silent_day_waits_until_the_silence_so_far_passes_quiet_days_then_has_no_value():
    last = T(-1, 21)
    pts = [pt(last, HOME)]
    assert run(pts, day(0, known_until=last + QUIET)) is WAIT  # exactly quiet_days so far: a point may still come
    assert run(pts, day(0, known_until=last + QUIET + 1)) is None  # one second more: whatever comes is too late


def test_a_silent_day_with_nothing_before_it_has_no_value():
    assert run([], day(0, known_until=T(1, 3))) is None
    assert run([pt(T(2, 8), HOME)], day(0)) is None


def test_a_silent_week_has_no_values_and_the_return_has_no_spike():
    """Seven silent days. Each has a later point (the return, on day 7) but a silence of over quiet_days."""
    pts = [pt(T(-1, 21, 30), HOME), pt(T(7, 10), north(3_000_000))]
    assert [run(pts, day(d)) for d in range(0, 7)] == [None] * 7
    assert run(pts, day(7)) is None  # only an unknown leg


def test_a_poor_later_fix_is_not_a_later_fix():
    poor = pt(T(1, 8), north(9000), acc=900)  # 35 h after the last usable fix, inside quiet_days
    # the usable fix after silent day 0 is at day 4, 08:00: over quiet_days after the last one, whatever the poor one says
    assert run([pt(T(-1, 21), HOME), poor, pt(T(4, 8), HOME)], day(0)) is None
    # a poor fix alone after the day does not end the wait
    assert run([pt(T(-1, 21), HOME), poor], day(0, known_until=T(1, 3))) is WAIT


def test_the_later_fix_is_found_past_a_long_run_of_poor_fixes():
    poor = [pt(T(1, 0, i), north(9000), acc=900) for i in range(45)]
    pts = [pt(T(-1, 21), HOME)] + poor + [pt(T(1, 5), HOME)]  # the usable one is 32 h after the last: rest
    assert run(pts, day(0)) == 0.0
    assert run(pts[:-1], day(0, known_until=T(1, 3))) is WAIT  # the same without it: nothing usable yet


def test_wait_is_not_a_number_and_not_none():
    pts = [pt(T(-1, 21), HOME)]
    out = run(pts, day(0, known_until=T(1, 3)))
    assert out is WAIT
    assert out is not None and not isinstance(out, (int, float))
    assert repr(WAIT) == "WAIT"


# ---- the answer: kilometres, a float, rounded to 3 decimals ------------------------------------------------------


def test_the_total_is_rounded_once_to_three_decimals():
    """Three legs of 123.4 m: 0.3702 km, which is 0.370; rounding each leg first would give 0.369."""
    pts = [pt(T(0, 8), HOME)] + [pt(T(0, 9 + i), north(123.4 * (i + 1))) for i in range(3)]
    assert run(pts, day(0)) == 0.37


def test_it_rounds_and_does_not_truncate():
    assert run([pt(T(0, 8), HOME), pt(T(0, 9), north(1234.5678))], day(0)) == 1.235


def test_the_answer_is_a_float_never_nan_or_negative():
    cases = [
        [pt(T(0, 8), HOME), pt(T(0, 9), HOME)],
        [pt(T(0, 8), HOME), pt(T(0, 9), north(1000))],
        [pt(T(-1, 20), HOME), pt(T(0, 8), (-HOME[0], HOME[1] + 180))],  # near antipodal
    ]
    for pts in cases:
        out = run(pts, day(0))
        assert type(out) is float
        assert not math.isnan(out) and out >= 0.0
    assert math.copysign(1.0, run(cases[0], day(0))) == 1.0  # not -0.0


# ---- pure: the same input gives the same number, with no clock, no hidden state ---------------------------------


def test_the_same_points_give_the_same_number_again():
    pts = [pt(T(-1, 21, 30), HOME), pt(T(0, 10), north(6000)), pt(T(0, 17, 30), north(10))]
    assert run(pts, day(0)) == run(pts, day(0)) == run(list(reversed(pts)), day(0))


def test_a_decided_number_does_not_depend_on_how_much_is_known_after_the_window():
    pts = [pt(T(-1, 21, 30), HOME), pt(T(0, 10), north(6000)), pt(T(1, 9), north(7000))]
    assert run(pts, day(0, known_until=T(1))) == run(pts, day(0, known_until=T(30))) == 6.0
    silent = [pt(T(-1, 21), HOME), pt(T(1, 8), HOME)]
    assert run(silent, day(0, known_until=T(1))) == run(silent, day(0, known_until=T(30))) == 0.0


def test_the_inputs_are_not_changed():
    pts = [pt(T(-1, 21, 30), HOME), pt(T(0, 10), north(6000))]
    before = [(t, dict(v)) for t, v in pts]
    params = get("km_moved").validate({})
    snapshot = dict(params)
    run(pts, day(0))
    get("km_moved").window(day(0), [FakeSeries(pts)], params)
    assert pts == before and params == snapshot


def test_it_reads_no_clock(monkeypatch):
    pts = [pt(T(-1, 21, 30), HOME), pt(T(0, 10), north(6000))]
    expected = run(pts, day(0))

    def boom(*a, **k):
        raise AssertionError("a transform must not read the clock")

    for name in ("time", "time_ns", "monotonic", "perf_counter", "localtime", "gmtime"):
        monkeypatch.setattr(time, name, boom)
    assert run(pts, day(0)) == expected
    assert run([pt(T(-1, 21), HOME)], day(0, known_until=T(1, 3))) is WAIT


def test_the_zone_of_the_window_does_not_change_a_number():
    """The window carries its zone for the framework; the transform's number depends on the points it is given."""
    pts = [pt(T(-1, 21, 30), HOME), pt(T(0, 10), north(6000))]
    utc_win = Window(T(0), T(1), "UTC", T(1, 3))
    tokyo_win = Window(T(0), T(1), "Asia/Tokyo", T(1, 3))
    transform = get("km_moved")
    p = transform.validate({})
    assert transform.window(utc_win, [FakeSeries(pts)], p) == transform.window(tokyo_win, [FakeSeries(pts)], p) == 6.0
