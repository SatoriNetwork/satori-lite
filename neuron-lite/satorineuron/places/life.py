"""What a phone's location stream says of its person: where they are, their visits, their places by name, where they will
be and how well that has done. Read from the points at each ask. The one thing kept is the names they gave their places
(the meta key `place_names`), each by its centre, since a place's number is only the order it was first visited in."""
import json
import re

from ..derived import DbSeries, owner_tz
from .forecast import OUT, by_hour, expect, skill
from .visits import QUIET_S, near, read

NAMES = "place_names"
NAME_MAX = 40
_LOCATION = re.compile(r"^owntracks-(.+)-location$")  # what Ingest calls a phone's points


def is_location(stream, provider, ingest_key):
    """Whether this is a phone's location stream, as Ingest (`ingest_key`) sends it."""
    return bool(ingest_key) and provider == ingest_key and _LOCATION.match(stream) is not None


def _names(db):
    return json.loads(db.get_meta(NAMES) or "[]")


def name_place(db, lat, lon, name):
    """Call the place at (lat, lon) `name`; an empty name takes its name away. ValueError for a name too long."""
    name = " ".join(name.split())
    if len(name) > NAME_MAX:
        raise ValueError(f"a name is at most {NAME_MAX} characters")
    kept = [n for n in _names(db) if not near(n["lat"], n["lon"], (lat, lon))]
    db.set_meta(NAMES, json.dumps(kept + ([{"lat": lat, "lon": lon, "name": name}] if name else [])))


def _called(db, places, seen):
    """{place number: name}: the person's own, else Home for the one most nights were spent at, else its number."""
    given = {}
    for p in places:
        n = next((n for n in _names(db) if near(n["lat"], n["lon"], (p.lat, p.lon))), None)
        if n:
            given[p.number] = n["name"]
    nights = [held[3] for held in seen.values() if held.get(3, OUT) != OUT]
    home = max(set(nights), key=nights.count, default=None)
    if home is not None and home not in given and "home" not in (n.lower() for n in given.values()):
        given[home] = "Home"
    return {p.number: given.get(p.number, f"Place {p.number + 1}") for p in places}


def life(db, stream, provider, now):
    """The person's places, visits, whereabouts and forecast from the location stream `stream` of `provider`, as plain
    values. Times are UTC seconds; days are cut in the person's zone, `tz` (UTC while it was never known)."""
    tz = owner_tz(db) or "UTC"
    points = DbSeries(db, stream, provider).points(None, now + 1)
    places, visits = read(points, now)
    called = _called(db, places, by_hour(visits, now, tz))
    today, tomorrow = expect(visits, now, tz)
    done = skill(visits, now, tz)
    stays = [{"place": v.place, "name": called[v.place], "start": v.start, "end": v.end} for v in visits]

    def said(expected):
        return [{"place": e.place, "name": called[e.place], "start": e.start, "end": e.end, "chance": min(round(e.chance, 2), 0.99)}
                for e in expected]

    here = None
    if stays:
        last = stays[-1]
        here = ({"at": "place", "name": last["name"], "since": last["start"]} if last["end"] is None else
                {"at": "moving" if now - last["end"] <= QUIET_S else "unknown", "name": None, "since": last["end"]})
    return {"tz": tz, "now": here, "visits": stays, "today": said(today), "tomorrow": said(tomorrow),
            "places": [{"place": p.number, "name": called[p.number], "lat": round(p.lat, 5), "lon": round(p.lon, 5),
                        "visits": sum(s["place"] == p.number for s in stays),
                        "last": next(s["end"] or now for s in reversed(stays) if s["place"] == p.number)} for p in places],
            "skill": done and {"right": round(done.right, 3), "yesterday": round(done.yesterday, 3),
                               "week": done.week and round(done.week, 3), "hours": done.hours}}
