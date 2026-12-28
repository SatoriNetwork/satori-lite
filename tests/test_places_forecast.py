"""Where a person will be, by hour (satorineuron.places.forecast). Pure: made weeks of visits in, no database, no clock."""
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from satorineuron.places import Visit
from satorineuron.places.forecast import OUT, by_hour, chances, expect, skill

LONDON = "Europe/London"
HOME, WORK, SHOP, HOTEL = 0, 1, 2, 3
MONDAY = date(2026, 1, 5)


def utc(day, hour, tz=LONDON):
    """The UTC second of `hour` (a float) on `day`'s wall clock."""
    return int((datetime.combine(day, datetime.min.time(), ZoneInfo(tz)) + timedelta(hours=hour)).timestamp())


def lived(first, days, plan, until=None, tz=LONDON):
    """The visits of `days` days from `first`: plan(day) is that day's [(place, from, to)] away from home, and home is the
    rest but for the 45 minutes on the road each side. Cut at `until`, whose visit is open."""
    visits, start = [], utc(first, 0, tz)
    for day in (first + timedelta(n) for n in range(days)):
        for place, a, b in plan(day):
            visits += [Visit(HOME, start, utc(day, a - 0.75, tz)), Visit(place, utc(day, a, tz), utc(day, b, tz))]
            start = utc(day, b + 0.75, tz)
    visits.append(Visit(HOME, start, None))
    if until is not None:
        visits = [v for v in visits if v.start < until]
        visits[-1] = Visit(visits[-1].place, visits[-1].start, None)
    return visits


def work_and_shop(day):
    return [(WORK, 9, 17)] if day.weekday() < 5 else [(SHOP, 11, 13)] if day.weekday() == 5 else []


def told(expected, tz=LONDON):
    """[(place, from hour, to hour)] on the wall clock, 24 for the midnight that ends the day."""
    def hour(t):
        return datetime.fromtimestamp(t, ZoneInfo(tz)).hour
    return [(e.place, hour(e.start), hour(e.end) or 24) for e in expected]


def test_tomorrow_is_the_weekday_it_is():
    sunday, friday = utc(MONDAY + timedelta(27), 20), utc(MONDAY + timedelta(25), 20)
    assert told(expect(lived(MONDAY, 28, work_and_shop, sunday), sunday, LONDON)[1]) == [
        (HOME, 0, 8), (WORK, 9, 17), (HOME, 18, 24)]
    assert told(expect(lived(MONDAY, 28, work_and_shop, friday), friday, LONDON)[1]) == [
        (HOME, 0, 10), (SHOP, 11, 13), (HOME, 14, 24)]


def test_the_rest_of_today_follows_where_they_are_now():
    tuesday = MONDAY + timedelta(29)
    now = utc(tuesday, 10.5)
    past = lived(MONDAY, 29, work_and_shop)[:-1]
    at_work = past + [Visit(HOME, utc(tuesday - timedelta(1), 17.75), utc(tuesday, 8.25)), Visit(WORK, utc(tuesday, 9), None)]
    at_home = past + [Visit(HOME, utc(tuesday - timedelta(1), 17.75), None)]
    assert told(expect(at_work, now, LONDON)[0]) == [(WORK, 11, 17), (HOME, 18, 24)]
    assert told(expect(at_home, now, LONDON)[0]) == [(HOME, 11, 24)]


def test_away_for_some_nights_tomorrow_is_there_too():
    left = MONDAY + timedelta(28)
    now = utc(left + timedelta(3), 21)
    visits = lived(MONDAY, 28, work_and_shop)[:-1] + [
        Visit(HOME, utc(left - timedelta(1), 0), utc(left, 9)), Visit(HOTEL, utc(left, 14), None)]
    assert {e.place for e in expect(visits, now, LONDON)[1]} == {HOTEL}


def test_one_day_says_nothing_yet():
    now = utc(MONDAY, 22)
    assert expect(lived(MONDAY, 1, work_and_shop, now), now, LONDON) == ([], [])


def test_nobody_seen_says_nothing():
    now = utc(MONDAY, 22)
    assert expect([], now, LONDON) == ([], []) and skill([], now, LONDON) is None


def test_the_chances_are_the_days_before_each_group_leaning_on_the_wider_one():
    """By hand, Monday the 26th at nine: a Monday at work, then a Tuesday and a Sunday at home, asked on Sunday at 20."""
    day, sunday = date(2026, 1, 26), date(2026, 1, 25)
    seen = {day - timedelta(7): {9: WORK}, day - timedelta(6): {9: HOME}, sunday: {9: HOME, 20: HOME},
            day: {9: SHOP}, day + timedelta(1): {9: SHOP}}       # the day itself and later ones are not read
    monday, tuesday, last = 0.5 ** (7 / 28), 0.5 ** (6 / 28), 0.5 ** (1 / 28)

    # Nobody knows where they are: every day, then the weekdays, then the Mondays.
    work = monday / (monday + tuesday + last + 4)
    work = (monday + 4 * work) / (monday + tuesday + 4)
    work = (monday + 4 * work) / (monday + 4)
    home = (tuesday + last) / (monday + tuesday + last + 4)
    home = 4 * (tuesday + 4 * home) / (monday + tuesday + 4) / (monday + 4)
    assert chances(seen, day, (sunday, 20, None))[9] == pytest.approx({WORK: work, HOME: home})

    # On the road, as on no evening before: every day, and nothing nearer.
    total = monday + tuesday + last + 4
    assert chances(seen, day, (sunday, 20, OUT))[9] == pytest.approx({WORK: monday / total, HOME: (tuesday + last) / total})

    # At home, as the evening before that Monday, which they left: once out of once, so home is less likely than on any day.
    seen[day - timedelta(8)] = {20: HOME}
    usual = (tuesday + last) / total
    stay = 4 * usual / (monday + 4)
    work = monday / total * (1 - stay) / (1 - usual)
    for _ in range(3):      # that one Monday is the days alike, the weekdays among them and the Mondays among those
        work, stay = (monday + 4 * work) / (monday + 4), 4 * stay / (monday + 4)
    assert chances(seen, day, (sunday, 20, HOME))[9] == pytest.approx({WORK: work, HOME: stay})


def test_an_hour_is_the_place_that_held_most_of_it():
    now = utc(MONDAY, 12.5)
    seen = by_hour([Visit(HOME, utc(MONDAY, 1.25), utc(MONDAY, 8.75)), Visit(WORK, utc(MONDAY, 9.25), utc(MONDAY, 10.5)),
                    Visit(SHOP, utc(MONDAY, 10.5), None)], now, LONDON)
    assert seen == {MONDAY: {1: HOME, 2: HOME, 3: HOME, 4: HOME, 5: HOME, 6: HOME, 7: HOME, 8: HOME, 9: WORK, 10: OUT,
                             11: SHOP}}      # hour 0 was before the first visit, hour 12 is not over


def test_a_phone_that_was_off_leaves_no_hours():
    seen = by_hour([Visit(HOME, utc(MONDAY, 0), utc(MONDAY, 6)), Visit(HOME, utc(MONDAY + timedelta(4), 12), None)],
                   utc(MONDAY + timedelta(4), 14), LONDON)
    assert {d: list(h) for d, h in seen.items()} == {MONDAY: [0, 1, 2, 3, 4, 5], MONDAY + timedelta(4): [12, 13]}
    # Last heard from four days ago: where they are now is unknown, and so is every hour since.
    gone = [Visit(HOME, utc(MONDAY, 0), utc(MONDAY, 6))]
    assert list(by_hour(gone, utc(MONDAY + timedelta(4), 12), LONDON)) == [MONDAY]


@pytest.mark.parametrize("day, hours", [(date(2026, 3, 29), [0, *range(2, 24)]), (date(2026, 10, 25), list(range(24)))])
def test_a_clock_change_day_keeps_its_hours(day, hours):
    """London loses 01:00 in March; in October 01:00 lasts two hours. Work is at nine on the wall clock before and after."""
    now = utc(day + timedelta(1), 20)
    visits = lived(day - timedelta(27), 29, lambda d: [(WORK, 9, 17)], now)
    seen = by_hour(visits, now, LONDON)
    assert list(seen[day]) == hours and [h for h, p in seen[day].items() if p == WORK] == list(range(9, 17))
    assert told(expect(visits, now, LONDON)[1]) == [(HOME, 0, 8), (WORK, 9, 17), (HOME, 18, 24)]


def test_its_skill_beats_yesterdays_hours_where_the_weekday_matters():
    now = utc(MONDAY + timedelta(56), 12)
    got = skill(lived(MONDAY, 57, work_and_shop, now), now, LONDON)
    assert got.hours == 28 * 24
    # Yesterday's place is wrong on Saturdays, Sundays and Mondays; the weekday's own is wrong on none of them.
    assert got.right > 0.99 > 0.9 > got.yesterday
    assert got.week == 1.0  # the same weekday a week before is the guess a person would make, and here never wrong


def test_its_skill_reads_only_whole_days_with_a_day_before():
    now = utc(MONDAY + timedelta(2), 12)
    got = skill(lived(MONDAY, 3, lambda d: [], now), now, LONDON)
    assert (got.hours, got.right, got.yesterday, got.week) == (24, 1.0, 1.0, None)  # Tuesday against Monday, no more


def test_the_week_before_is_scored_over_the_hours_that_have_one():
    """Ten days, a second Tuesday at work unlike the first: of the eight scored days two have a week before."""
    odd = MONDAY + timedelta(8)
    now = utc(MONDAY + timedelta(9), 12)
    got = skill(lived(MONDAY, 10, lambda d: [(WORK, 9, 17)] if d == odd else [], now), now, LONDON)
    assert (got.hours, got.yesterday, got.week) == (8 * 24, 1 - 10 / (8 * 24), 1 - 10 / (2 * 24))


def test_the_forecast_a_day_is_scored_by_never_saw_that_day():
    """One Wednesday unlike all the others: its forecast is wrong for its eight hours, as it was then."""
    odd = MONDAY + timedelta(23)
    now = utc(odd + timedelta(1), 12)
    got = skill(lived(MONDAY, 25, lambda d: [(SHOP if d == odd else WORK, 9, 17)], now), now, LONDON)
    assert got.hours == 23 * 24 and round((1 - got.right) * got.hours) == 8
