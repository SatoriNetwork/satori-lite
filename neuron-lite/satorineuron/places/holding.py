"""What a neuron holds of its person's phones, given to them as one file (Download) or deleted (Wipe): every point and
event Ingest signed, what was made from them (km a day, each forecast, the models that read them), the names of their
places, and Ingest's events on the neuron's own relay. A Wipe then has Ingest replace each phone's newest point on the
relay it publishes to. The pairing, the stream names and the time zone stay."""
import json
import logging
import math
import sqlite3
import time

from .. import derived, ingest
from ..derived.windows import next_boundary
from ..network_db import stored_value
from ..relay_ids import relay_stream_ids
from .life import NAMES, _names


logger = logging.getLogger(__name__)

PAGE = 5000        # how many points a Download reads and sends at once
RELAY_RETRY_SECONDS = 3     # a Wipe that restarted the own relay waits this before asking Ingest again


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
    """Every point held from the phones, as sent, with the places' names and the daily kilometres: the text of one JSON
    file, as json.dumps(..., indent=1) writes it, given a page of points at a time, so that what a Download takes in
    memory does not grow with what is held."""
    made, kilometres = wiped_streams(db, me), []
    for row in db.get_all_derived():
        name, provider = row["stream_name"], row["provider_pubkey"]
        if row["transform"] == "km_moved" and (name, provider) in made:
            tz = derived.rules(db, name)["tz"]
            days = [{"day": derived.day_of(at, tz), "km": stored_value(raw)}
                    for at, raw in db.observed_range(name, provider)]
            if days:
                kilometres.append({"stream": name, "days": days})
    rest = json.dumps({"place_names": _names(db), "daily_kilometres": kilometres}, indent=1)
    yield '{\n "streams": ['
    streams = [(row["stream_name"], row["provider_pubkey"])
               for row in sorted(_phone_rows(db), key=lambda r: r["stream_name"])]
    last = None                 # the stream being written: one with no point is not in the file
    for stream, rows in db.observation_pages(streams, PAGE):
        points = ",\n".join("    " + json.dumps(
            {"observed_at": o["observed_at"], "received_at": o["received_at"], "value": stored_value(o["value"])},
            indent=1).replace("\n", "\n    ") for o in rows)         # the only bare newlines are indent's
        if stream == last:
            yield ",\n" + points
        else:
            yield (("\n   ]\n  }," if last else "") + '\n  {\n   "stream": ' + json.dumps(stream[0])
                   + ',\n   "points": [\n' + points)
            last = stream
    yield ("\n   ]\n  }\n ]" if last else "]") + "," + rest[1:]


def wipe(startup) -> bool:
    """Delete all of it here, then have Ingest replace the relay's copy (ingest.wipe_relay). Every step can run again
    and finds its work without what an earlier one deleted, so a Wipe cut off is finished by the next, and one with
    nothing left here still asks Ingest. NotWiped, with words for the person, for whatever did not finish here; else
    True when the relay's copy is replaced too, False when it is still there."""
    try:
        db, me = startup.networkDB, startup.nostrPubkey
        keys, made = ingest.ingest_pubkeys(db), wiped_streams(db, me)
        now = int(time.time())
        # A point dated at or before the mark is never saved again. A phone's clock may run ahead of this one's: the
        # newest point held counts, at most a day ahead.
        mark = max(int(db.get_meta(db.WIPED_AT) or 0),
                   min(max(now, math.ceil(db.newest_observed(keys) or 0)), now + 86400))
        # A derived stream starts again at the first whole day after the mark.
        cursors = [(next_boundary(mark, derived.rules(db, name)["tz"]), name)
                   for name, _ in made if derived.rules(db, name)]
        db.wipe_streams(keys, made, mark, cursors, forget_meta=[NAMES])
        db.scrub()
        streams = [(r["stream_name"], r["provider_pubkey"]) for r in _phone_rows(db)] + sorted(made)
        if streams:
            engine = startup.aiengine or startup.ensureEngine()
            if engine is None:
                raise NotWiped("the AI engine did not start")
            with startup._engineLock:           # no model of one is half made
                for name, provider in streams:
                    engine.forget(*(i.uuid for i in relay_stream_ids(name, provider)))
        restarted = startup.localRelay.delete_events(keys)
    except NotWiped:
        raise
    except sqlite3.OperationalError as e:
        if "disk is full" in str(e):
            raise NotWiped("the disk is short: rewriting the database takes about twice its size in free space") from e
        raise NotWiped(str(e)) from e
    except Exception as e:
        raise NotWiped(str(e) or type(e).__name__) from e
    try:
        try:
            ingest.wipe_relay(db, startup._networkSecretHex, startup.ingestUrl)
        except Exception:
            if not restarted:
                raise
            # The restart dropped Ingest's connection to the own relay: its first publish can time out meanwhile.
            time.sleep(RELAY_RETRY_SECONDS)
            ingest.wipe_relay(db, startup._networkSecretHex, startup.ingestUrl)
    except Exception as e:
        logger.warning("The relay's copy of the phone location was not replaced: %s", e)
        return False
    return True
