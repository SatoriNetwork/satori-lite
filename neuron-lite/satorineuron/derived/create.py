"""Making a derived stream, and the owner's zone it takes."""
import re

from satorilib import logging

from . import get, validate
from .windows import check_tz

OWNER_TZ = "owner_tz"  # the meta key of the person's zone


def owner_tz(db):
    """The person's IANA zone, as their browser reported it, or None while it was never known."""
    return db.get_meta(OWNER_TZ)


def set_owner_tz(db, tz):
    """Keep the person's zone. ValueError (and nothing changed) if it is no IANA zone.

    A derived stream that never knew the zone (`tz_from` 'default': UTC) takes it from its next window, and from then
    on it is the person's: a later zone does not move it. Returns the names it moved. One that cannot be moved is
    logged and left, and the others go on."""
    db.set_meta(OWNER_TZ, check_tz(tz))
    moved = []
    for row in db.get_active_derived():
        if row["tz_from"] != "default":
            continue
        try:
            if "tz" not in get(row["transform"]).defaults:  # a transform that does not cut days has no zone
                continue
            update(db, row["stream_name"], {"tz": tz})
        except Exception as e:
            logging.warning(f"Derived: {row['stream_name']} did not follow the zone {tz}: {e}")
            continue
        moved.append(row["stream_name"])
    return moved


def check_inputs(inputs):
    """The inputs as the storage keeps them, or ValueError."""
    if not isinstance(inputs, (list, tuple)):
        raise ValueError("inputs must be a list")
    out = []
    for i in inputs:
        name = i.get("stream_name") if isinstance(i, dict) else None
        provider = i.get("provider_pubkey") if isinstance(i, dict) else None
        if not (isinstance(name, str) and name and isinstance(provider, str) and provider):
            raise ValueError(f"an input needs a stream_name and a provider_pubkey, not {i!r}")
        out.append({"stream_name": name, "provider_pubkey": provider})
    return out


def create(db, transform, inputs, pubkey, stream_name, params=None, name="", description=""):
    """Make (or, for a name that was removed, make again) the derived stream `stream_name`: its output publication,
    its `_pred` and its row. Returns the row. ValueError, with nothing made, for a bad transform, inputs or params.

    A day is the person's calendar day, so the zone is the one given in `params`, else the owner's (`tz_from` 'set'),
    else UTC when none was ever known (`tz_from` 'default': the page can ask the person). Only the params that differ
    from the transform's defaults are stored, so a default that changes later changes this stream's too."""
    if not isinstance(stream_name, str) or not stream_name:
        raise ValueError(f"a derived stream needs a name, not {stream_name!r}")
    inputs = check_inputs(inputs)
    given = {} if params is None else params
    transform_ = get(transform)
    tz_from = "default"
    if "tz" in transform_.defaults and isinstance(given, dict):  # (anything else is validate's ValueError)
        if "tz" in given:
            tz_from = "set"
        elif owner_tz(db) is not None:
            given = {**given, "tz": owner_tz(db)}
            tz_from = "set"
    stored = _stored(transform_, validate(transform, len(inputs), given))
    db.add_derived(stream_name, transform, inputs, stored, tz_from, pubkey, trigger=transform_.trigger,
                   name=name, description=description)
    return db.get_derived(stream_name)


def _stored(transform, whole):
    """The params a row keeps: only those that differ from the transform's defaults."""
    return {k: v for k, v in whole.items() if k not in transform.defaults or v != transform.defaults[k]}


def update(db, stream_name, params):
    """Change the params of the active derived stream `stream_name`, for the windows to come: the ones given are laid
    over the stored ones, the whole is validated as at creation, and only what differs from the defaults is stored.
    The cursor stays, so the next window is cut from where the last one ended, in the new zone. Returns the row.

    LookupError for a stream that is no derived stream or was deleted, ValueError (nothing changed) for params that
    are not an object or do not validate. A `tz` given makes the zone the person's (`tz_from` 'set'), also `UTC`;
    any other param leaves where the zone came from. What was published stays as it was."""
    row = db.get_derived(stream_name)
    if row is None or not row["active"]:
        raise LookupError(f"no derived stream named {stream_name!r}")
    if not isinstance(params, dict):
        raise ValueError(f"params must be an object, not {type(params).__name__}")
    whole = validate(row["transform"], len(row["inputs"]), {**row["params"], **params})
    db.set_derived_params(stream_name, _stored(get(row["transform"]), whole), "set" if "tz" in params else None)
    return db.get_derived(stream_name)


# What Ingest makes of a phone's OwnTracks points that gets a derived stream with no one asking (docs/derived-streams.md,
# "Auto-creation for Ingest"): each device's location stream gives its km per day.
_AUTO_INPUT = re.compile(r"^owntracks-(.+)-location$")
_AUTO_TRANSFORM = "km_moved"


def ensure(db, ingest_key, pubkey, cap):
    """Make the km-per-day stream of each OwnTracks location stream this neuron follows from Ingest (`ingest_key`) that
    has none, private, and return the names it made. Once per input, ever: an input that has any row for the transform,
    a deleted one too, is left (a person who deleted it does not get it back), and so is a name that is already taken
    (a stream by hand, or a row of another input): never taken over. It stops at `cap` (the routes' formula: the
    person's active publications without their `_pred` and their own active subscriptions), the rest waiting for room,
    and one that cannot be made does not stop the others."""
    if not ingest_key:
        return []
    done = set()
    taken = {p["stream_name"] for p in db.get_all_publications()}
    for row in db.get_all_derived():
        taken.add(row["stream_name"])
        if row["transform"] == _AUTO_TRANSFORM:
            done.update((i["stream_name"], i["provider_pubkey"]) for i in row["inputs"])
    made = []
    for sub in sorted(db.get_all(), key=lambda s: s["stream_name"]):
        match = _AUTO_INPUT.match(sub["stream_name"])
        if not (sub["active"] and sub["provider_pubkey"] == ingest_key and match):
            continue
        name = f"owntracks-{match.group(1)}-km-per-day"
        if (sub["stream_name"], ingest_key) in done or name in taken:
            continue
        if db.count_active_user_publications() + db.count_active_subscriptions() >= cap:
            logging.warning(f"Derived: no room under the stream cap ({cap}) for {name}; it waits for room")
            break
        try:
            create(db, _AUTO_TRANSFORM, [{"stream_name": sub["stream_name"], "provider_pubkey": ingest_key}], pubkey,
                   name, name=f"Km per day of {match.group(1)}",
                   description=f"Kilometres moved each whole day, from {sub['stream_name']}")
        except Exception as e:
            logging.warning(f"Derived: {name} was not made: {e}")
            continue
        made.append(name)
    return made
