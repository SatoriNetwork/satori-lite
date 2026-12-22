"""Where a person's day starts and ends: window boundaries in the zone `tz`.

A window is half open [start, end) in UTC epoch seconds, and its end is the next local midnight after the previous
boundary, so a changed zone, a 23 or 25 hour DST day and a midnight that is skipped or repeated all leave the windows
end to end, with no gap and no overlap.
"""
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo


def _zone(name):
    if not isinstance(name, str) or not name:
        raise ValueError(f"tz {name!r} is not an IANA zone name")
    try:
        return ZoneInfo(name)
    except (KeyError, ValueError, OSError):  # not found, a path or a bad name, a folder or a file that is no zone
        raise ValueError(f"tz {name!r} is not an IANA zone name") from None


def check_tz(name):
    """`name` if it is an IANA zone, else ValueError."""
    _zone(name)
    return name


def next_boundary(t, tz):
    """The next local midnight in zone `tz` after the UTC epoch second `t`.

    A midnight that happens twice is read as its first (fold 0). One the clocks skip (00:00 jumps to 01:00) is read
    with the offset from before the jump, which is the jump itself: the first instant of that local date. That holds
    for every zone in the tz database from 1970 to 2040, where a gap that skips midnight starts at it."""
    zone = _zone(tz)
    day = datetime.fromtimestamp(t, zone).date() + timedelta(days=1)
    return int(datetime.combine(day, time.min, tzinfo=zone).timestamp())


def day_of(end, tz):
    """The local date, as ISO text, of the window that ends at the UTC epoch second `end` in zone `tz`: the date of its
    last second, since `end` itself is the first second of the next window. A value is stamped at its window's end, so
    a day's value is dated by this and never by its stamp, which is the next midnight."""
    return datetime.fromtimestamp(end - 1, _zone(tz)).date().isoformat()


def hours(day, tz):
    """[(hour, start, end)] of the local date `day` in zone `tz`, in UTC epoch seconds: the time its clocks read that
    hour. One they skip is not there and one they repeat is as long as both, so an hour means the same on every day."""
    zone = _zone(tz)
    at = [int(datetime.combine(day, time(h), zone).timestamp()) for h in range(24)]
    at.append(int(datetime.combine(day + timedelta(days=1), time.min, zone).timestamp()))
    return [(h, a, b) for h, (a, b) in enumerate(zip(at, at[1:])) if a < b]
