"""The neuron's side of Ingest, our server for private streams (central ingest/SPEC.md parts 1, 3, 5, 6, 7): the
label Ingest tags a stream's points with, the identity code and its counter (made, or shown again), what OwnTracks is
given to use it, the signed request that asks which streams are ours, the answer applied to subscription rows, and the
signed request that takes our last points off the relay.

Everything here is computed from the neuron's secret key and what Ingest says, the same bytes as Ingest's own
`crypto.py`, `identity.py` and `neuron.py` (tests/test_ingest.py checks it against that code).
"""
import base64
import hashlib
import hmac
import json
import re
import threading
import time
import urllib.parse

import requests
from coincurve import PublicKey
from nostr_sdk import EventBuilder, Keys, Kind, Tag, Timestamp

from satorineuron.network_db import PRIVATE

CODE_PREFIX = "satori-ingest:v1:"          # what a code's signature is over
LABEL_PREFIX = b"satori-ingest:v1:label:"  # what a label's HMAC is over, before the stream's name
NIP98_KIND = 27235
META_PUBKEY = "ingest_pubkey"    # networkDB meta: Ingest's key, as its last valid answer gave it
META_COUNTER = "ingest_counter"  # networkDB meta: the counter of the newest code this neuron made
META_PUBKEYS = "ingest_pubkeys"  # networkDB meta: every key of Ingest's this neuron kept, JSON (a Wipe covers them)
MAX_STREAMS = 32                 # a key's streams at Ingest (its directory.py MAX_STREAMS)
MAX_AHEAD = 86400                # Ingest refuses a counter more than a day past its clock (SPEC part 1)
OWNTRACKS_PATH = "/owntracks"    # where a phone posts (SPEC part 2)
OWNTRACKS_HTTP = 3               # OwnTracks' `mode` for HTTP (booklet tech/json); 0 is MQTT

_KEY = re.compile(r"[0-9a-f]{64}")
_NAME = re.compile(r"[a-z0-9][a-z0-9_.-]{0,127}")
_RELAY = re.compile(r"wss?://[^\s/?#@]+(/\S*)?")
_PHONE_STREAM = re.compile(r"owntracks-(.+)-([^-]+)")  # what Ingest calls a phone's stream: the phone, the point's _type
_codeLock = threading.Lock()


class IngestError(Exception):
    """Ingest's answer to the directory request was not a valid one; nothing of it was applied."""


def phone_of(name: str) -> tuple[str, str] | None:
    """(phone, kind of point) of a stream named as Ingest names a phone's, `owntracks-<phone>-<kind>`; else None."""
    found = _PHONE_STREAM.fullmatch(name)
    return (found[1], found[2]) if found else None


# ── The label ────────────────────────────────────────────────────────

def conversation_key(secret_hex: str, ingest_pub: str) -> bytes:
    """NIP-44 v2's conversation key of two keys: HKDF-extract (salt "nip44-v2") of the x coordinate of their ECDH
    point. Ingest gets the same from its secret and the neuron's public key."""
    x = PublicKey(b"\x02" + bytes.fromhex(ingest_pub)).multiply(bytes.fromhex(secret_hex)).point()[0]
    return hmac.new(b"nip44-v2", x.to_bytes(32, "big"), hashlib.sha256).digest()


def label(secret_hex: str, ingest_pub: str, name: str) -> str:
    """The `d` tag of the events Ingest publishes for this neuron's stream `name`: 64 hex, stable per stream."""
    key = conversation_key(secret_hex, ingest_pub)
    return hmac.new(key, LABEL_PREFIX + name.encode(), hashlib.sha256).hexdigest()


# ── The code and its counter ─────────────────────────────────────────

def counter(db) -> int | None:
    """The counter of the newest code made, None when no code was made."""
    value = db.get_meta(META_COUNTER)
    return int(value) if value else None


def _signed(secret_hex: str, n: int) -> tuple[str, str]:
    keys = Keys.parse(secret_hex)
    return keys.public_key().to_hex(), f"{n}.{keys.sign_schnorr(f'{CODE_PREFIX}{n}'.encode())}"


def make_code(db, secret_hex: str, now: int | None = None) -> tuple[str, str]:
    """A new identity code, (username, password) for OwnTracks: the neuron's key and `<counter>.<BIP-340 signature
    over satori-ingest:v1:<counter>>`. The counter is now in unix seconds, or one past the last if that is not
    behind it; the newest is kept, and it is what the directory request carries. A last more than a day ahead of now
    is not built on: Ingest refused it (it never took one that far ahead of its clock), and a clock that once ran
    ahead would otherwise lock out every later code."""
    now = int(time.time()) if now is None else int(now)
    with _codeLock:
        last = counter(db)
        n = now if last is None or last > now + MAX_AHEAD else max(now, last + 1)
        db.set_meta(META_COUNTER, str(n))
    return _signed(secret_hex, n)


def show_code(db, secret_hex: str, now: int | None = None) -> tuple[str, str]:
    """The code already made, signed again: its counter is the newest, which Ingest accepts, and no other code is
    retired, so showing it for a second phone leaves the first working. A first code when none was made, or when the
    counter kept is one Ingest would refuse (more than a day ahead of now)."""
    now = int(time.time()) if now is None else int(now)
    with _codeLock:
        last = counter(db)
        if last is not None and last <= now + MAX_AHEAD:
            return _signed(secret_hex, last)
    return make_code(db, secret_hex, now)


# ── What OwnTracks is given ──────────────────────────────────────────

def owntracks_config(base_url: str, username: str, password: str) -> dict:
    """OwnTracks' configuration (booklet tech/json) for HTTP mode to Ingest, with the code in its Username and
    Password and `auth` on. `deviceId` and `tid` are left unset, so each phone keeps its own name, and its stream."""
    return {"_type": "configuration", "mode": OWNTRACKS_HTTP, "url": base_url.rstrip("/") + OWNTRACKS_PATH,
            "auth": True, "username": username, "password": password}


def owntracks_link(config: dict) -> str:
    """The link that sets OwnTracks up (booklet features/remoteconfig): `owntracks:///config?inline=` and the
    configuration's JSON in base64. Percent-encoded: Android's app reads the query with URLDecoder, which turns a
    raw + (base64 has them) into a space and breaks the value."""
    inline = base64.b64encode(json.dumps(config, separators=(",", ":")).encode()).decode()
    return "owntracks:///config?inline=" + urllib.parse.quote(inline, safe="")


# ── The signed requests ──────────────────────────────────────────────

def directory_request(secret_hex: str, base_url: str, n: int, now: int | None = None) -> tuple[str, bytes, str]:
    """(url, body, Authorization header) of the signed request that asks Ingest for this neuron's streams and
    carries the counter `n`: NIP-98, kind 27235 with tags u (the url), method POST and payload (the body's sha256),
    its header `Nostr <base64 of the event JSON>`."""
    return _signed_post(secret_hex, base_url.rstrip("/") + "/directory", {"counter": n}, now)


def _signed_post(secret_hex: str, url: str, data: dict, now: int | None) -> tuple[str, bytes, str]:
    """(url, body, Authorization header) of a POST of `data` as JSON to `url`, signed with the neuron's key."""
    body = json.dumps(data, separators=(",", ":")).encode()
    tags = [Tag.parse(["u", url]), Tag.parse(["method", "POST"]),
            Tag.parse(["payload", hashlib.sha256(body).hexdigest()])]
    builder = EventBuilder(Kind(NIP98_KIND), "").tags(tags)
    if now is not None:
        builder = builder.custom_created_at(Timestamp.from_secs(int(now)))
    event = builder.finalize(Keys.parse(secret_hex))
    return url, body, "Nostr " + base64.b64encode(event.as_json().encode()).decode()


def ask_directory(db, secret_hex: str, base_url: str, post=None, now: int | None = None,
                  timeout: float = 15) -> list[str] | None:
    """Ask Ingest which streams are this neuron's and apply the answer (`apply_answer`): the names of the streams
    newly subscribed or moved to another relay. None, and nothing asked, when no code was made. Raises IngestError
    for an answer that is not valid (nothing applied), and what `post` raises when Ingest is not reached."""
    n = counter(db)
    if n is None:
        return None
    url, body, header = directory_request(secret_hex, base_url, n, now)
    response = (post or requests.post)(
        url, data=body, headers={"Authorization": header, "Content-Type": "application/json"}, timeout=timeout)
    if response.status_code != 200:
        raise IngestError(f"the directory answered {response.status_code}")
    try:
        answer = response.json()
    except ValueError:
        raise IngestError("the directory's answer is not JSON") from None
    return apply_answer(db, answer)


def wipe_relay(db, secret_hex: str, base_url: str, post=None, now: int | None = None, timeout: float = 30) -> None:
    """Have Ingest put an event with no point in the place of each stream's last one on the relay (SPEC part 7): the
    neuron cannot, those events being signed by Ingest's key. Returns when Ingest says it did so for every stream
    this neuron has of its key; else raises IngestError, or what `post` raises when Ingest is not reached."""
    url, body, header = _signed_post(secret_hex, base_url.rstrip("/") + "/wipe", {}, now)
    response = (post or requests.post)(
        url, data=body, headers={"Authorization": header, "Content-Type": "application/json"}, timeout=timeout)
    if response.status_code != 200:
        raise IngestError(f"the wipe answered {response.status_code}")
    try:
        replaced = set(response.json()["streams"])
    except (ValueError, KeyError, TypeError):
        raise IngestError("the wipe's answer names no streams") from None
    key = ingest_pubkey(db)
    if {r["stream_name"] for r in db.get_all() if r["provider_pubkey"] == key} - replaced:
        raise IngestError("Ingest did not replace every stream this neuron has from it")


# ── The answer ───────────────────────────────────────────────────────

def ingest_pubkey(db) -> str | None:
    """Ingest's key as its last valid answer gave it, None before any."""
    return db.get_meta(META_PUBKEY)


def ingest_pubkeys(db) -> set[str]:
    """Every key of Ingest's this neuron has kept, the current one with those before it."""
    current = ingest_pubkey(db)
    return set(json.loads(db.get_meta(META_PUBKEYS) or "[]")) | ({current} if current else set())


def validate_answer(answer) -> tuple[str, str, list[str]]:
    """(Ingest's key, the relay, the stream names) of an answer `{ingest, relay, streams}`, or IngestError."""
    if not isinstance(answer, dict):
        raise IngestError("the directory's answer is not an object")
    key, relay, streams = answer.get("ingest"), answer.get("relay"), answer.get("streams")
    if not isinstance(key, str) or not _KEY.fullmatch(key):
        raise IngestError("the directory's answer has no valid Ingest key")
    if not isinstance(relay, str) or len(relay) > 256 or not _RELAY.fullmatch(relay):
        raise IngestError("the directory's answer has no valid relay")
    if not isinstance(streams, list) or len(streams) > MAX_STREAMS:
        raise IngestError("the directory's answer has no valid streams")
    if not all(isinstance(s, str) and _NAME.fullmatch(s) for s in streams) or len(set(streams)) != len(streams):
        raise IngestError("the directory's answer names a stream that is not valid")
    return key, relay, streams


def apply_answer(db, answer) -> list[str]:
    """Validate the answer and make each of its streams a private subscription of Ingest's key on the directory's
    relay: subscribed when missing, or when active on another relay; one the user unsubscribed stays so. Another key
    than the one kept retires the old key's rows. The names newly subscribed or moved."""
    key, relay, streams = validate_answer(answer)
    kept = ingest_pubkey(db)
    if kept and kept != key:
        for row in db.get_active():
            if row["provider_pubkey"] == kept:
                db.unsubscribe(row["stream_name"], kept)
    db.set_meta(META_PUBKEYS, json.dumps(sorted(ingest_pubkeys(db) | {key})))
    db.set_meta(META_PUBKEY, key)
    rows = {r["stream_name"]: r for r in db.get_all() if r["provider_pubkey"] == key}
    changed = []
    for name in streams:
        row = rows.get(name)
        if row is None or (row["active"] and row["relay_url"] != relay):
            db.subscribe({"stream_name": name, "nostr_pubkey": key, "name": name, "privacy": PRIVATE}, relay)
            changed.append(name)
    return changed
