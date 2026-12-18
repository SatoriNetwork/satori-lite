"""Derived streams, sitting 1: where a day starts and ends.

A window is half open [start, end) in UTC epoch seconds; its end is "the next local midnight after the previous
boundary in the zone `tz`". Every expected instant here is written as a UTC calendar literal worked out from the
zone's rule by hand, never computed with the function under test.
"""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from satorineuron.derived.windows import check_tz, day_of, next_boundary

HOUR = 3600


def utc(y, mo, d, h=0, mi=0, s=0):
    return int(datetime(y, mo, d, h, mi, s, tzinfo=timezone.utc).timestamp())


# ---- UTC -------------------------------------------------------------------------------------------------------


def test_utc_boundary_is_the_next_midnight():
    assert next_boundary(utc(2024, 6, 10, 13, 0), "UTC") == utc(2024, 6, 11)


def test_the_boundary_is_strictly_after_so_a_midnight_gives_the_next_one():
    assert next_boundary(utc(2024, 6, 10), "UTC") == utc(2024, 6, 11)


def test_one_second_before_midnight_gives_that_midnight():
    assert next_boundary(utc(2024, 6, 10, 23, 59, 59), "UTC") == utc(2024, 6, 11)


def test_one_second_after_midnight_gives_the_following_midnight():
    assert next_boundary(utc(2024, 6, 10, 0, 0, 1), "UTC") == utc(2024, 6, 11)


def test_utc_month_and_year_ends():
    assert next_boundary(utc(2024, 2, 28, 12), "UTC") == utc(2024, 2, 29)  # a leap year
    assert next_boundary(utc(2024, 2, 29, 12), "UTC") == utc(2024, 3, 1)
    assert next_boundary(utc(2024, 12, 31, 12), "UTC") == utc(2025, 1, 1)


# ---- a zone with a half hour offset ---------------------------------------------------------------------------


def test_kolkata_days_start_at_18_30_utc():
    # 2024-06-10 00:00Z is 05:30 in Kolkata, so its next midnight is 18:30Z the same day
    assert next_boundary(utc(2024, 6, 10), "Asia/Kolkata") == utc(2024, 6, 10, 18, 30)
    assert next_boundary(utc(2024, 6, 10, 18, 30), "Asia/Kolkata") == utc(2024, 6, 11, 18, 30)


def test_a_zone_west_of_utc_has_its_midnight_late_in_the_utc_day():
    # New York in winter is UTC-5: local midnight is 05:00Z
    assert next_boundary(utc(2024, 1, 15, 12), "America/New_York") == utc(2024, 1, 16, 5)


# ---- DST days are 23 and 25 hours ----------------------------------------------------------------------------


def test_london_spring_forward_day_is_23_hours():
    # 2024-03-31 clocks go 01:00 -> 02:00 GMT/BST: the day from midnight GMT to midnight BST is 23 h
    start = utc(2024, 3, 31)
    end = next_boundary(start, "Europe/London")
    assert end == utc(2024, 3, 31, 23)
    assert end - start == 23 * HOUR


def test_london_day_after_spring_forward_is_24_hours_again():
    start = utc(2024, 3, 31, 23)
    assert next_boundary(start, "Europe/London") == utc(2024, 4, 1, 23)


def test_london_fall_back_day_is_25_hours():
    # 2024-10-27 clocks go 02:00 BST -> 01:00 GMT: midnight BST (Oct 26 23:00Z) to midnight GMT (Oct 28 00:00Z)
    start = utc(2024, 10, 26, 23)
    end = next_boundary(start, "Europe/London")
    assert end == utc(2024, 10, 28)
    assert end - start == 25 * HOUR


def test_the_day_before_spring_forward_is_24_hours():
    assert next_boundary(utc(2024, 3, 30), "Europe/London") == utc(2024, 3, 31)


# ---- a midnight that does not exist, and one that happens twice ----------------------------------------------


def test_havana_spring_forward_skips_midnight_so_the_day_starts_at_its_first_instant():
    tz = ZoneInfo("America/Havana")
    # the premise: 2024-03-10 00:00 does not exist in Havana (00:00 CST jumps to 01:00 CDT)
    ghost = datetime(2024, 3, 10, 0, 0, tzinfo=tz)
    assert ghost.astimezone(timezone.utc).astimezone(tz).hour == 1
    # midnight of Mar 9 CST (UTC-5) is 05:00Z; Mar 10 begins at the jump itself, 05:00Z on the 10th
    start = utc(2024, 3, 9, 5)
    end = next_boundary(start, "America/Havana")
    assert end == utc(2024, 3, 10, 5)
    # and the day after is 23 hours, from 05:00Z to the midnight of Mar 11 CDT (UTC-4) at 04:00Z
    assert next_boundary(end, "America/Havana") == utc(2024, 3, 11, 4)


def test_beirut_spring_forward_skips_midnight_so_the_day_starts_at_its_first_instant():
    tz = ZoneInfo("Asia/Beirut")
    ghost = datetime(2024, 3, 31, 0, 0, tzinfo=tz)
    assert ghost.astimezone(timezone.utc).astimezone(tz).hour == 1
    # midnight of Mar 30 EET (UTC+2) is 22:00Z on the 29th; Mar 31 begins at the jump, 22:00Z on the 30th
    start = utc(2024, 3, 29, 22)
    end = next_boundary(start, "Asia/Beirut")
    assert end == utc(2024, 3, 30, 22)
    # Apr 1 midnight EEST (UTC+3) is 21:00Z on Mar 31: a 23 hour day
    assert next_boundary(end, "Asia/Beirut") == utc(2024, 3, 31, 21)


def test_a_midnight_that_happens_twice_takes_the_first_one():
    tz = ZoneInfo("America/Havana")
    # the premise: on 2024-11-03 Havana's 00:00-01:00 happens twice (CDT then CST)
    first = datetime(2024, 11, 3, 0, 0, tzinfo=tz, fold=0).astimezone(timezone.utc)
    second = datetime(2024, 11, 3, 0, 0, tzinfo=tz, fold=1).astimezone(timezone.utc)
    assert second > first
    # from midnight CDT of Nov 2 (04:00Z), the next boundary is the FIRST midnight of Nov 3, 04:00Z
    start = utc(2024, 11, 2, 4)
    end = next_boundary(start, "America/Havana")
    assert end == utc(2024, 11, 3, 4)
    # the day after is 25 hours, to midnight CST of Nov 4 (UTC-5) at 05:00Z
    assert next_boundary(end, "America/Havana") == utc(2024, 11, 4, 5)


# ---- the zone changes between two windows ---------------------------------------------------------------------


def test_a_zone_switch_leaves_no_gap_and_no_overlap():
    """The cursor is the previous boundary; the next window starts there and ends at the next midnight of the NEW
    zone. So the windows tile the time line whatever zone each was cut in."""
    zones = ["UTC", "Asia/Kolkata", "America/New_York", "Europe/London", "Pacific/Honolulu", "UTC", "Asia/Tokyo"]
    start = utc(2024, 5, 1, 7, 13)
    cursor = next_boundary(start, zones[0])
    seen = [start, cursor]
    for tz in zones[1:]:
        end = next_boundary(cursor, tz)
        assert 0 < end - cursor <= 25 * HOUR
        seen.append(end)
        cursor = end
    assert seen == sorted(set(seen))  # strictly increasing: each window starts exactly where the last ended


def test_the_window_after_a_switch_ends_at_a_midnight_of_the_new_zone():
    # the day was cut in UTC (boundary 00:00Z); the person says they live in Kolkata: the next window is 18.5 h
    cursor = utc(2024, 6, 11)
    assert next_boundary(cursor, "Asia/Kolkata") == utc(2024, 6, 11, 18, 30)
    # and then days are Kolkata's
    assert next_boundary(utc(2024, 6, 11, 18, 30), "Asia/Kolkata") == utc(2024, 6, 12, 18, 30)


def test_a_switch_to_a_zone_whose_midnight_is_an_hour_away_makes_a_short_window():
    cursor = utc(2024, 6, 11)  # 00:00Z is 23:00 the day before in a fixed UTC-1 zone, whose midnight is 01:00Z
    assert next_boundary(cursor, "Etc/GMT+1") == utc(2024, 6, 11, 1)


# ---- the first window of a stream: the next local midnight after its first stored point -----------------------


def test_a_first_point_just_before_midnight_gives_a_one_second_first_window():
    assert next_boundary(utc(2024, 6, 10, 23, 59, 59), "UTC") == utc(2024, 6, 11)


# ---- the zone name --------------------------------------------------------------------------------------------


def test_check_tz_accepts_an_iana_name():
    assert check_tz("Europe/London") == "Europe/London"
    assert check_tz("UTC") == "UTC"


@pytest.mark.parametrize("bad", ["", "Nowhere/Land", "europe london", "../etc/passwd", "/etc/localtime", "Europe", "zone.tab", None, 5, b"UTC"])
def test_check_tz_refuses_what_is_not_a_zone(bad):
    with pytest.raises(ValueError):
        check_tz(bad)


def test_next_boundary_refuses_a_bad_zone():
    with pytest.raises(ValueError):
        next_boundary(utc(2024, 6, 10), "Nowhere/Land")


# ---- The day a window covers -----------------------------------------------------------------------------------


@pytest.mark.parametrize("end, tz, day", [
    (utc(2024, 6, 11), "UTC", "2024-06-10"),
    (utc(2024, 6, 10, 15), "Asia/Tokyo", "2024-06-10"),          # 00:00 on the 11th in Tokyo (UTC+9)
    (utc(2024, 6, 11, 4), "America/New_York", "2024-06-10"),     # 00:00 on the 11th in New York (UTC-4)
    (utc(2024, 3, 31, 23), "Europe/London", "2024-03-31"),       # the 23 hour day: BST began at 01:00 UTC
    (utc(2024, 10, 28), "Europe/London", "2024-10-27"),          # the 25 hour day: BST ended at 01:00 UTC
    (utc(2024, 3, 1), "UTC", "2024-02-29"),                      # a leap day
    (utc(2025, 1, 1), "UTC", "2024-12-31"),                      # a year's last day
])
def test_the_day_a_window_covers_is_the_local_date_of_its_last_second(end, tz, day):
    assert day_of(end, tz) == day


def test_the_day_is_the_one_the_window_began_on_and_never_the_one_it_ends_at():
    """A value is dated at its window's end, which is the next midnight: that instant is the next day's first second."""
    end = next_boundary(utc(2024, 6, 10, 13), "Asia/Tokyo")
    assert datetime.fromtimestamp(end, ZoneInfo("Asia/Tokyo")).date().isoformat() == "2024-06-11"
    assert day_of(end, "Asia/Tokyo") == "2024-06-10"


def test_a_name_that_is_no_zone_is_refused_as_the_other_functions_refuse_it():
    with pytest.raises(ValueError):
        day_of(utc(2024, 6, 11), "Not/AZone")
