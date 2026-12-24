"""What a neuron holds of its person's phones, given to them as one file (Download) or deleted (Wipe): every point and
event Ingest signed, what was made from them (km a day, each forecast, the models that read them), the names of their
places, and Ingest's events on the neuron's own relay. The pairing, the stream names and the time zone stay."""
import math
import sqlite3
import time

from .. import derived, ingest
from ..derived.windows import next_boundary
from ..network_db import stored_value
from ..relay_ids import relay_stream_ids
from .life import NAMES, _names


class NotWiped(Exception):
    """A part of the Wipe did not finish; the words are for the person."""


def wiped_streams(db, me):
    """{(stream, provider)} of what was made from a phone's streams, removed ones too: what is derived from one, what
    predicts one, and what is made from those in turn. The phone's own streams are Ingest's keys' (ingest_pubkeys)."""
    keys, made = ingest.ingest_pubkeys(db), set()
    inputs = [((d["stream_name"], d["provider_pubkey"]), [(i["stream_name"], i["provider_pubkey"]) for i in d["inputs"]])
              for d in db.get_all_derived()]
    inputs += [((p["stream_name"], me), [(p["source_stream_name"], p["source_provider_pubkey"])])
               for p in db.get_all_publications() if p["source_stream_name"]]
    while True:
        found = {out for out, ins in inputs if any(i[1] in keys or i in made for i in ins)}
        if found <= made:
            return made
        made |= found


def _phone_rows(db):
    """The subscriptions of a phone's streams, unsubscribed ones too: they are never deleted, so every point is under
    one."""
    keys = ingest.ingest_pubkeys(db)
    return [r for r in db.get_all() if r["provider_pubkey"] in keys]


def holds(db):
    """Whether this neuron holds a phone's points or follows a phone."""
    return bool(_phone_rows(db))


def export(db, me):
    """Every point held from the phones, as sent, with the places' names and the daily kilometres."""
    streams, kilometres = [], []
    for row in sorted(_phone_rows(db), key=lambda r: r["stream_name"]):
        held = db.get_observations(row["stream_name"], row["provider_pubkey"], limit=-1)
        points = [{"observed_at": o["observed_at"], "received_at": o["received_at"], "value": stored_value(o["value"])}
                  for o in sorted(held, key=lambda o: (o["observed_at"] or 0, o["id"]))]
        if points:
            streams.append({"stream": row["stream_name"], "points": points})
    made = wiped_streams(db, me)
    for row in db.get_all_derived():
        name, provider = row["stream_name"], row["provider_pubkey"]
        if row["transform"] == "km_moved" and (name, provider) in made:
            tz = derived.rules(db, name)["tz"]
            days = [{"day": derived.day_of(at, tz), "km": stored_value(raw)}
                    for at, raw in db.observed_range(name, provider)]
            if days:
                kilometres.append({"stream": name, "days": days})
    return {"streams": streams, "place_names": _names(db), "daily_kilometres": kilometres}


def wipe(startup):
    """Delete all of it. Every step can run again and finds its work without what an earlier one deleted, so a Wipe cut
    off is finished by the next. NotWiped when a part did not finish."""
    db, me = startup.networkDB, startup.nostrPubkey
    keys, made = ingest.ingest_pubkeys(db), wiped_streams(db, me)
    now = int(time.time())
    # A point dated at or before the mark is never saved again. A phone's clock may run ahead of this one's: the newest
    # point held counts, at most a day ahead.
    mark = max(int(db.get_meta(db.WIPED_AT) or 0), min(max(now, math.ceil(db.newest_observed(keys) or 0)), now + 86400))
    # A derived stream starts again at the first whole day after the mark.
    cursors = [(next_boundary(mark, derived.rules(db, name)["tz"]), name)
               for name, _ in made if derived.rules(db, name)]
    db.wipe_streams(keys, made, mark, cursors, forget_meta=[NAMES])
    try:
        db.scrub()
        streams = [(r["stream_name"], r["provider_pubkey"]) for r in _phone_rows(db)] + sorted(made)
        if streams:
            engine = startup.aiengine or startup.ensureEngine()
            if engine is None:
                raise NotWiped("the AI engine did not start")
            with startup._engineLock:           # no model of one is half made
                for name, provider in streams:
                    engine.forget(*(i.uuid for i in relay_stream_ids(name, provider)))
        startup.localRelay.delete_events(keys)
    except NotWiped:
        raise
    except sqlite3.OperationalError as e:
        if "disk is full" in str(e):
            raise NotWiped("the disk is short: rewriting the database takes about twice its size in free space") from e
        raise NotWiped(str(e)) from e
    except Exception as e:
        raise NotWiped(str(e) or type(e).__name__) from e
