"""What a phone's location stream says of its person (satorineuron.places.life), on a real NetworkDB: points stored as the
neuron stores Ingest's, two weeks of work on weekdays and home else, in Tokyo so no day is UTC's."""
import json
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from satorineuron import derived
from satorineuron.network_db import NetworkDB
from satorineuron.places import is_location, life, name_place
from satorineuron.places.life import NAMES

TOKYO, LOC, INGEST = "Asia/Tokyo", "owntracks-ab-location", "pub_ingest"
HOME, WORK, SHOP = (35.60, 139.70), (35.68, 139.76), (35.65, 139.70)
MONDAY = date(2026, 1, 5)


def utc(day, hour):
    return int((datetime.combine(MONDAY + timedelta(day), datetime.min.time(), ZoneInfo(TOKYO)) + timedelta(hours=hour)).timestamp())


@pytest.fixture
def db(tmp_path):
    db = NetworkDB(str(tmp_path / "data" / "network.db"))
    derived.set_owner_tz(db, TOKYO)
    db.subscribe({"stream_name": LOC, "nostr_pubkey": INGEST, "privacy": "private"}, "wss://r1")
    return db


def post(db, at, where, seq=[0], **more):
    seq[0] += 1
    raw = json.dumps({"stream_name": LOC, "timestamp": at, "seq_num": seq[0],
                      "value": {"_type": "location", "lat": where[0], "lon": where[1], "acc": 10, "tst": at, **more}})
    assert db.save_observation(LOC, INGEST, raw, None, seq[0], at)


def two_weeks(db, days=14):
    """Home, and on weekdays at work from 9 to 17, each way driven in 45 minutes with a point each nine of them."""
    post(db, utc(0, 0), HOME)
    for day in range(days):
        if (MONDAY + timedelta(day)).weekday() < 5:
            for leaves, a, b in ((8.25, HOME, WORK), (17, WORK, HOME)):
                for k in range(6):
                    post(db, utc(day, leaves + k * 0.15), [x + (y - x) * (k + 1) / 6 for x, y in zip(a, b)])


def told(visits):
    def hour(t):
        return datetime.fromtimestamp(t, ZoneInfo(TOKYO)).hour
    return [(v["name"], hour(v["start"]), hour(v["end"]) or 24) for v in visits]


def test_where_they_are_were_and_will_be_in_their_own_days(db):
    two_weeks(db)
    now = utc(13, 20)                                             # the second Sunday evening
    got = life(db, LOC, INGEST, now)
    assert got["tz"] == TOKYO
    assert got["now"] == {"at": "place", "name": "Home", "since": utc(11, 17.75)}
    assert got["visits"][0] == {"place": 0, "name": "Home", "start": utc(0, 0), "end": utc(0, 8.25)}
    assert len(got["visits"]) == 21 and got["visits"][-1]["end"] is None
    assert told(got["today"]) == [("Home", 21, 24)]
    assert told(got["tomorrow"]) == [("Home", 0, 8), ("Place 2", 9, 17), ("Home", 18, 24)]
    assert all(0.5 <= v["chance"] < 1 for v in got["today"] + got["tomorrow"])
    assert got["places"] == [
        {"place": 0, "name": "Home", "lat": 35.6, "lon": 139.7, "visits": 11, "last": now},
        {"place": 1, "name": "Place 2", "lat": 35.68, "lon": 139.76, "visits": 10, "last": utc(11, 17)}]
    assert got["skill"]["hours"] == 12 * 24 and got["skill"]["right"] > got["skill"]["yesterday"]
    assert set(got["skill"]) == {"right", "yesterday", "week", "hours"} and 0 <= got["skill"]["week"] <= 1
    json.dumps(got)


def test_a_chance_is_never_certain(db):
    post(db, utc(0, 0), HOME)
    post(db, utc(41, 12), HOME)
    for day in range(41):
        post(db, utc(day, 12), HOME)
    assert {v["chance"] for v in life(db, LOC, INGEST, utc(41, 20))["tomorrow"]} == {0.99}


def test_a_name_given_stays_with_the_place_and_an_empty_one_goes(db):
    two_weeks(db, 3)
    name_place(db, WORK[0] + 0.0005, WORK[1], "  The   office ")    # 55 m off, as a centre moves with more visits
    assert [p["name"] for p in life(db, LOC, INGEST, utc(2, 20))["places"]] == ["Home", "The office"]
    name_place(db, *WORK, "Work")
    assert [p["name"] for p in life(db, LOC, INGEST, utc(2, 20))["places"]] == ["Home", "Work"]
    assert len(json.loads(db.get_meta(NAMES))) == 1
    name_place(db, *WORK, " ")
    assert [p["name"] for p in life(db, LOC, INGEST, utc(2, 20))["places"]] == ["Home", "Place 2"]
    assert json.loads(db.get_meta(NAMES)) == []
    with pytest.raises(ValueError):
        name_place(db, *WORK, "x" * 41)


def test_only_one_place_is_home(db):
    two_weeks(db, 3)
    name_place(db, *WORK, "home")
    assert [p["name"] for p in life(db, LOC, INGEST, utc(2, 20))["places"]] == ["Place 1", "home"]


def test_on_the_road_and_not_heard_from(db):
    two_weeks(db, 1)
    post(db, utc(1, 8), (35.62, 139.71), vel=50)
    assert life(db, LOC, INGEST, utc(1, 8.1))["now"] == {"at": "moving", "name": None, "since": utc(1, 8)}
    gone = life(db, LOC, INGEST, utc(9, 12))
    assert gone["now"]["at"] == "unknown" and gone["today"] == []


def test_no_points_yet(db):
    assert life(db, LOC, INGEST, utc(0, 9)) == {"tz": TOKYO, "now": None, "visits": [], "today": [], "tomorrow": [],
                                                "places": [], "skill": None}


def test_a_zone_never_known_is_utc(tmp_path):
    assert life(NetworkDB(str(tmp_path / "n.db")), LOC, INGEST, utc(0, 9))["tz"] == "UTC"


@pytest.mark.parametrize("stream, provider, key, yes", [
    (LOC, INGEST, INGEST, True), ("owntracks-my-pixel-8-location", INGEST, INGEST, True), (LOC, "other", INGEST, False),
    ("owntracks-ab-transition", INGEST, INGEST, False), (LOC, None, None, False)])
def test_which_streams_are_a_phones_location(stream, provider, key, yes):
    assert is_location(stream, provider, key) is yes
