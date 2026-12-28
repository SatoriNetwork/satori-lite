"""Visits and places from a phone's points (satorineuron.places). Pure: a list of (time, OwnTracks object) in.

Positions lie on one meridian, where metres are degrees of latitude times a constant, so no distance expected here is
computed by the code under test."""
import math

from satorineuron.places import Visit, read

M_PER_DEG = math.radians(1) * 6371008.8
DAY = 86400
T0 = 1_700_000_000


def at(hours, metres, acc=10, lat0=51.5, lon=-0.1):
    """A point `metres` north of home at `hours` after T0."""
    return T0 + round(hours * 3600), {"_type": "location", "lat": lat0 + metres / M_PER_DEG, "lon": lon, "acc": acc}


def visits(points, now):
    return [(v.place, None if v.start is None else (v.start - T0) / 3600,
             None if v.end is None else (v.end - T0) / 3600) for v in read(points, T0 + round(now * 3600))[1]]


HOME, WORK, SHOP = 0, 9000, 4000
# Home until 8, a drive reported each kilometre, work until 17, the shop, home: a phone at rest posts nothing.
OUT = [at(8 + m / 60, m * 1000) for m in range(1, 9)]
BACK = [at(17 + m / 60, WORK - m * 1000) for m in range(1, 5)]
A_DAY = [at(0, HOME)] + OUT + [at(8.2, WORK), at(8.3, WORK + 40)] + BACK + [at(17.1, SHOP), at(17.8, 2000), at(18, HOME)]


def test_a_days_visits_are_the_stays_and_the_drives_are_none():
    assert visits(A_DAY, 23) == [(0, 0, 8 + 1 / 60), (1, 8.2, 17 + 1 / 60), (2, 17.1, 17.8), (0, 18, None)]


def test_the_places_centre_is_where_they_were():
    places = read(A_DAY, T0 + 23 * 3600)[0]
    assert [round((p.lat - 51.5) * M_PER_DEG) for p in places] == [HOME, WORK + 20, SHOP]


def test_a_stop_under_20_minutes_is_no_visit():
    assert visits([at(0, 0), at(1, 5000), at(1.3, 9000), at(2, 0)], 3) == [(0, 0, 1), (1, 1.3, 2), (0, 2, None)]


def test_a_wobble_over_the_edge_of_the_place_is_one_visit():
    assert visits([at(0, 0), at(3, 210), at(3.1, 20), at(5, -30)], 6) == [(0, 0, None)]


def test_a_coarse_fix_says_nothing():
    assert visits([at(0, 0), at(3, 5000, acc=900)], 6) == [(0, 0, None)]


def test_the_last_point_of_a_drive_is_not_where_it_ended():
    """It stopped within the next report's distance and went silent: it is where it reports from at rest, since it stopped."""
    drive = [at(1, 5000), (at(1.1, 9000)[0], {**at(1.1, 9000)[1], "vel": 53})]
    assert visits([at(0, 0)] + drive + [at(1.8, 9335), at(4, 0)], 5) == [(0, 0, 1), (1, 1.1, 4), (0, 4, None)]
    places = read([at(0, 0)] + drive + [at(1.8, 9335), at(4, 0)], T0 + 5 * 3600)[0]
    assert round((places[1].lat - 51.5) * M_PER_DEG) == 9335
    # Reported further on than that, it had driven on: the silence was the road's.
    assert visits([at(0, 0)] + drive + [at(1.8, 12000), at(4, 0)], 5)[1:] == [(1, 1.1, 1.8), (2, 1.8, 4), (0, 4, None)]


def test_two_places_300_m_apart_are_two():
    assert visits([at(0, 0), at(2, 300), at(4, 0)], 6) == [(0, 0, 2), (1, 2, 4), (0, 4, None)]


def test_a_phone_silent_past_three_days_was_off_not_at_home():
    seen = [at(0, 0), at(5, 10), at(5 + 24 * 4, 0)]
    assert visits(seen, 5 + 24 * 4 + 1) == [(0, 0, 5), (0, 101, None)]
    assert visits(seen[:2], 24 * 4) == [(0, 0, 5)]          # not heard from since: nobody knows it is still there


def test_a_silence_of_two_days_is_rest():
    assert visits([at(0, 0), at(48, 9000)], 49) == [(0, 0, 48), (1, 48, None)]


def test_more_points_never_renumber_a_place():
    week = [(t + d * DAY, v) for d in range(7) for t, v in A_DAY]
    first = read(week, T0 + 7 * DAY)[1]
    for d in range(1, 7):
        part = read([p for p in week if p[0] < T0 + d * DAY], T0 + d * DAY)[1]
        assert [(v.place, v.start) for v in part] == [(v.place, v.start) for v in first][:len(part)]


def test_a_place_on_the_date_line_is_one():
    east, west = at(0, 0, lon=179.9995), at(1, 0, lon=-179.9995)
    places, seen = read([east, west], T0 + 5 * 3600)
    assert seen == [Visit(0, T0, None)] and abs(places[0].lon) > 179.99


def test_no_points_and_points_that_are_none():
    assert read([], T0) == ([], [])
    assert read([(T0, "burrito"), (T0, None), (T0 + 1, {"lat": 95, "lon": 0})], T0 + DAY) == ([], [])
