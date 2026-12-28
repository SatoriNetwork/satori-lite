"""Visits and places from location points.

A visit is a stay point (Li et al. 2008, with GeoLife's 200 m and 20 minutes): the points that follow an anchor within
STAY_M of it are one stay, and the first one outside ends it, at that point's own time: a phone at rest posts nothing,
so the silence before it was rest. A stay that began with a point of a drive is where the phone next reports from at
rest, if that is within REPORT_M: it stopped before its next report was due. A place is the visits within STAY_M of its
centre.
"""
from dataclasses import dataclass
from typing import Any, Iterable, List, Optional, Tuple

from ..location import fix, haversine_km, number

STAY_M = 200
STAY_S = 20 * 60
ACC_MAX_M = 100      # a coarser fix says nothing about a stay, as km_moved has it
REPORT_M = 500       # how far a phone moves between two reports (OwnTracks' significant changes)
MOVING_KMH = 10
QUIET_S = 3 * 86400  # after a silence longer than this where the phone was is unknown: it was off, not at rest


@dataclass(frozen=True)
class Visit:
    place: int           # its place's number
    start: int           # UTC seconds
    end: Optional[int]   # None: still there


@dataclass(frozen=True)
class Place:
    number: int  # in the order first visited, so more points never renumber it
    lat: float   # its centre: the mean of its visits, each by its length
    lon: float
    seconds: int


def near(lat, lon, f, metres=STAY_M):
    """Whether the fix or centre `f`, (lat, lon, ...), is within `metres` of (lat, lon)."""
    return haversine_km(lat, lon, f[0], f[1]) * 1000 <= metres


def _stays(points, now):
    """[(start, end or None, lat, lon)] of at least STAY_S, oldest first."""
    stays = []
    start = last = anchor = None
    members, driving = [], False  # driving: all of this stay so far is one point of a drive

    def close(end, still=False):
        if (now if still else end) - start >= STAY_S:
            lat = sum(m[0] for m in members) / len(members)
            lon = anchor[1] + sum(_turn(m[1] - anchor[1]) for m in members) / len(members)
            stays.append((start, None if still else end, lat, _turn(lon)))

    for t, value in points:
        f = fix(value, ACC_MAX_M)
        if f is None or t > now:
            continue
        moving = (number(value.get("vel")) or 0) > MOVING_KMH
        if anchor is not None:
            silent = t - last > QUIET_S
            if driving and not moving and not silent and near(anchor[0], anchor[1], f, REPORT_M):
                last, anchor, members, driving = t, f, [f], False
                continue
            if not silent and near(anchor[0], anchor[1], f):
                members.append(f)
                last = t
                continue
            close(last if silent else t)
        start, last, anchor, members, driving = t, t, f, [f], moving
    if anchor is not None:
        still = now - last <= QUIET_S
        close(last, still)
    return stays


def _turn(degrees):
    """Longitude degrees brought within -180 and 180: two sides of the date line are near."""
    return (degrees + 180) % 360 - 180


def read(points: Iterable[Tuple[int, Any]], now: int) -> Tuple[List[Place], List[Visit]]:
    """The places a phone stayed at and its visits, oldest first, from its (time, OwnTracks object) points, oldest
    first. A stay the points end at is open while the phone was heard from within QUIET_S."""
    places, visits = [], []
    for start, end, lat, lon in _stays(points, now):
        seconds = (now if end is None else end) - start
        n = min((p.number for p in places if near(p.lat, p.lon, (lat, lon))),
                key=lambda i: haversine_km(places[i].lat, places[i].lon, lat, lon), default=None)
        if n is None:
            n = len(places)
            places.append(Place(n, lat, lon, seconds))
        else:
            p = places[n]
            share = seconds / (p.seconds + seconds)
            places[n] = Place(n, p.lat + (lat - p.lat) * share, _turn(p.lon + _turn(lon - p.lon) * share),
                              p.seconds + seconds)
        before = visits[-1] if visits else None
        if before and before.place == n and before.end is not None and start - before.end < STAY_S:
            visits[-1] = Visit(n, before.start, end)  # stepped over the edge of the circle and back
        else:
            visits.append(Visit(n, start, end))
    return places, visits
