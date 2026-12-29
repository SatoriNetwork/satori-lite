"""The neuron's side of Ingest (central ingest/SPEC.md parts 1, 3, 5, 6): the label of a stream, the identity code and its
counter, the NIP-98 directory request, and the directory's answer applied to subscription rows.

Ingest's own code makes everything the neuron's is checked against (central ingest/satori_ingest: crypto.py,
identity.py, neuron.py, event.py, directory.py), not a copy of it: the suite skips without that checkout
(SATORI_INGEST_DIR, else /code/Satori/central/ingest). Ingest's FastAPI app is not run: `FakeIngest` answers a post
as the app's /directory route does, with Ingest's own `identity.verify_nip98` and `Directory`.
"""
import base64
import functools
import importlib.util
import json
import os
import sys
import time
import urllib.parse
from pathlib import Path

import pytest
from nostr_sdk import Keys

from satorineuron import ingest
from satorineuron.network_db import NetworkDB

INGEST_DIR = Path(os.environ.get("SATORI_INGEST_DIR", "/code/Satori/central/ingest"))
BASE = "https://ingest.satorinet.io"
RELAY = "wss://relay.satorinet.io"
NOW = 1765950000


@pytest.fixture(scope="module")
def theirs():
    """Ingest's own `crypto`, `identity`, `neuron`, `event` and `directory` modules."""
    if not (INGEST_DIR / "satori_ingest" / "event.py").exists():
        pytest.skip(f"no Ingest code at {INGEST_DIR} (SATORI_INGEST_DIR)")
    added = [str(INGEST_DIR), str(INGEST_DIR.parent)]     # its identity.py takes NIP-98's verifier from Central's src
    sys.path[:0] = added
    try:
        from satori_ingest import crypto, directory, event, identity, neuron
    finally:
        for path in added:
            sys.path.remove(path)

    class Theirs:
        pass

    t = Theirs()
    t.crypto, t.directory, t.event, t.identity, t.neuron = crypto, directory, event, identity, neuron
    return t


@pytest.fixture
def db(tmp_path):
    return NetworkDB(str(tmp_path / "network.db"))


@pytest.fixture
def keys():
    """The neuron's keys."""
    return Keys.generate()


@pytest.fixture
def secret(keys):
    return keys.secret_key().to_hex()


@pytest.fixture
def ingest_keys():
    return Keys.generate()


class Answer:
    """What `requests.post` returns, as far as the neuron reads it."""

    def __init__(self, status, body):
        self.status_code = status
        self._body = body

    def json(self):
        if isinstance(self._body, (dict, list)):
            return self._body
        return json.loads(self._body)


class FakeIngest:
    """Ingest's /directory and /wipe routes (app.py), without FastAPI: the same NIP-98 check and the same Directory. `post` is
    what the neuron calls in place of `requests.post`; `sent` keeps what it was called with."""

    def __init__(self, theirs, ingest_keys, relay=RELAY, now=NOW):
        self.theirs, self.now, self.relay = theirs, now, relay
        self.public = ingest_keys.public_key().to_hex()
        self.directory = theirs.directory.Directory(":memory:")
        self.sent = []
        self.override = None  # (status, body) to answer instead

    def post(self, url, data=None, headers=None, timeout=None):
        self.sent.append((url, data, headers))
        if self.override is not None:
            return Answer(*self.override)
        if url.endswith("/wipe"):
            wipe = self.theirs_url().replace("/directory", "/wipe")
            pubkey = self.theirs.identity.verify_nip98(headers.get("Authorization"), wipe, "POST", data, self.now,
                                                      self.theirs.identity.NIP98_WINDOW)
            if url != wipe or pubkey is None:
                return Answer(401, {"detail": "bad event"})
            return Answer(200, {"streams": self.directory.streams(pubkey)})
        pubkey = self.theirs.identity.verify_nip98(headers.get("Authorization"), self.theirs_url(), "POST", data, self.now,
                                                  self.theirs.identity.NIP98_WINDOW)
        if url != self.theirs_url() or pubkey is None:
            return Answer(401, {"detail": "bad event"})
        counter = json.loads(data)["counter"]
        relay = self.directory.admit(pubkey, counter, self.relay)
        if relay is None:
            return Answer(401, {"detail": "older code"})
        return Answer(200, {"ingest": self.public, "relay": relay, "streams": self.directory.streams(pubkey)})

    def theirs_url(self):
        return BASE + "/directory"


@pytest.fixture
def server(theirs, ingest_keys):
    return FakeIngest(theirs, ingest_keys)


def ask(db, secret, server, **kw):
    return ingest.ask_directory(db, secret, BASE, post=server.post, now=NOW, **kw)


# ── The label ────────────────────────────────────────────────────────


class TestLabel:
    def test_the_conversation_key_is_the_one_ingest_gets_from_its_own_secret(self, theirs, keys, ingest_keys):
        mine = ingest.conversation_key(keys.secret_key().to_hex(), ingest_keys.public_key().to_hex())
        assert mine == theirs.crypto.conversation_key(ingest_keys.secret_key().to_hex(), keys.public_key().to_hex())

    def test_the_label_is_the_one_ingest_computes_from_its_secret_and_the_neurons_key(self, theirs, keys, ingest_keys):
        name = "owntracks-ab-location"
        theirs_label = theirs.crypto.label(
            theirs.crypto.conversation_key(ingest_keys.secret_key().to_hex(), keys.public_key().to_hex()), name)
        assert ingest.label(keys.secret_key().to_hex(), ingest_keys.public_key().to_hex(), name) == theirs_label

    def test_the_label_is_the_d_tag_ingest_puts_on_the_event_for_that_stream(self, theirs, keys, ingest_keys):
        name = "owntracks-ab-transition"
        point = {"_type": "transition", "tst": NOW}
        ev = theirs.event.Signer(ingest_keys, lambda: NOW + 5).observation(keys.public_key().to_hex(), name, point)
        d = [t.to_vec()[1] for t in ev.tags() if t.to_vec()[0] == "d"]
        assert d == [ingest.label(keys.secret_key().to_hex(), ingest_keys.public_key().to_hex(), name)]

    def test_the_label_is_the_one_ingests_own_neuron_helper_names(self, theirs, keys, ingest_keys):
        name = "owntracks-ab-location"
        assert ingest.label(keys.secret_key().to_hex(), ingest_keys.public_key().to_hex(), name) == \
            theirs.neuron.stream_label(keys, ingest_keys.public_key().to_hex(), name)

    def test_a_label_is_64_hex_and_differs_by_stream_and_by_neuron(self, keys, ingest_keys):
        pub, secret = ingest_keys.public_key().to_hex(), keys.secret_key().to_hex()
        a, b = ingest.label(secret, pub, "owntracks-ab-location"), ingest.label(secret, pub, "owntracks-ab-transition")
        other = ingest.label(Keys.generate().secret_key().to_hex(), pub, "owntracks-ab-location")
        assert len(a) == 64 and int(a, 16) >= 0
        assert len({a, b, other}) == 3


# ── The code and its counter ─────────────────────────────────────────


class TestCode:
    def test_the_code_is_one_ingest_accepts_for_the_neurons_key_and_the_counter(self, theirs, db, secret, keys):
        user, password = ingest.make_code(db, secret, now=NOW)
        assert user == keys.public_key().to_hex()
        assert theirs.identity.parse(theirs.neuron.basic(user, password)) == (keys.public_key().to_hex(), NOW)

    def test_the_counter_is_now_when_none_is_stored(self, db, secret):
        assert ingest.counter(db) is None
        ingest.make_code(db, secret, now=NOW)
        assert ingest.counter(db) == NOW

    def test_the_counter_is_now_by_default(self, db, secret):
        before = int(time.time())
        ingest.make_code(db, secret)
        assert before <= ingest.counter(db) <= int(time.time()) + 1

    def test_two_codes_in_one_second_are_one_counter_apart(self, theirs, db, secret, keys):
        ingest.make_code(db, secret, now=NOW)
        user, password = ingest.make_code(db, secret, now=NOW)
        assert theirs.identity.parse(theirs.neuron.basic(user, password)) == (keys.public_key().to_hex(), NOW + 1)
        assert ingest.counter(db) == NOW + 1

    def test_a_clock_behind_the_stored_counter_makes_one_past_it(self, db, secret):
        ingest.make_code(db, secret, now=NOW + 500)
        ingest.make_code(db, secret, now=NOW)
        assert ingest.counter(db) == NOW + 501

    def test_a_later_clock_makes_now(self, db, secret):
        ingest.make_code(db, secret, now=NOW)
        ingest.make_code(db, secret, now=NOW + 60)
        assert ingest.counter(db) == NOW + 60

    def test_the_newest_counter_is_kept_across_a_reopened_database(self, db, secret, tmp_path):
        ingest.make_code(db, secret, now=NOW)
        assert ingest.counter(NetworkDB(str(tmp_path / "network.db"))) == NOW

    def test_a_counter_more_than_a_day_ahead_of_now_is_not_built_on(self, db, secret):
        # A clock that once ran ahead made it; Ingest refused it (SPEC part 1) and would refuse the next one too.
        ingest.make_code(db, secret, now=NOW + 3 * 86400)
        ingest.make_code(db, secret, now=NOW)
        assert ingest.counter(db) == NOW

    def test_a_counter_within_a_day_ahead_is_still_built_on(self, db, secret):
        ingest.make_code(db, secret, now=NOW + 3600)
        ingest.make_code(db, secret, now=NOW)
        assert ingest.counter(db) == NOW + 3601


class TestShowCode:
    """'Show my code': the code already made, signed again, so showing it to a second phone does not cut off the
    first (each new code retires every older one)."""

    def test_with_no_code_made_it_makes_the_first_one_at_now(self, theirs, db, secret, keys):
        user, password = ingest.show_code(db, secret, now=NOW)
        assert ingest.counter(db) == NOW
        assert theirs.identity.parse(theirs.neuron.basic(user, password)) == (keys.public_key().to_hex(), NOW)

    def test_with_a_code_made_it_is_the_same_counter_signed_again_and_ingest_accepts_it(self, theirs, db, secret, keys):
        ingest.make_code(db, secret, now=NOW)
        user, password = ingest.show_code(db, secret, now=NOW + 500)
        assert ingest.counter(db) == NOW                  # no new code: the clock is not read
        assert theirs.identity.parse(theirs.neuron.basic(user, password)) == (keys.public_key().to_hex(), NOW)

    def test_shown_again_and_again_the_counter_stays(self, db, secret):
        ingest.make_code(db, secret, now=NOW)
        for later in (NOW + 1, NOW + 60, NOW + 86400):
            ingest.show_code(db, secret, now=later)
        assert ingest.counter(db) == NOW

    def test_ingest_takes_the_shown_code_after_it_holds_the_counter(self, theirs, db, secret, keys, server):
        ingest.make_code(db, secret, now=NOW)
        ask(db, secret, server)                            # Ingest holds the counter
        user, password = ingest.show_code(db, secret, now=NOW + 5)
        pubkey, n = theirs.identity.parse(theirs.neuron.basic(user, password))
        assert server.directory.admit(pubkey, n, RELAY) is not None   # a counter equal to the newest is accepted

    def test_a_new_code_after_it_is_a_later_counter(self, db, secret):
        ingest.make_code(db, secret, now=NOW)
        ingest.show_code(db, secret, now=NOW)
        ingest.make_code(db, secret, now=NOW)
        assert ingest.counter(db) == NOW + 1

    def test_a_counter_more_than_a_day_ahead_is_no_code_ingest_takes_so_a_first_one_is_made(self, theirs, db, secret, keys):
        db.set_meta(ingest.META_COUNTER, str(NOW + 3 * 86400))
        user, password = ingest.show_code(db, secret, now=NOW)
        assert ingest.counter(db) == NOW
        assert theirs.identity.parse(theirs.neuron.basic(user, password)) == (keys.public_key().to_hex(), NOW)


# ── What OwnTracks is given ──────────────────────────────────────────


def _inline(link):
    """The JSON a link's `inline` carries, read as each OwnTracks app reads it, then base64 (both standard alphabet):
    Android takes the raw query, splits on & and =, and runs java.net.URLDecoder on each value (a + is a space there:
    LoadViewModel.kt); iOS takes NSURLComponents' queryItems, whose values are percent-decoded and whose + stays a +
    (OwnTracksAppDelegate.m processURIConfig). The two must give the one JSON."""
    assert link.startswith("owntracks:///config?inline=")
    value = link.split("?inline=", 1)[1]
    android, ios = (json.loads(base64.b64decode(decode(value), validate=True))
                    for decode in (urllib.parse.unquote_plus, urllib.parse.unquote))
    assert android == ios
    return android


class TestOwnTracks:
    USER, PASSWORD = "ab" * 32, "1765950000." + "cd" * 64

    def test_the_configuration_is_http_mode_to_the_owntracks_path_with_auth_and_the_code(self):
        assert ingest.owntracks_config(BASE, self.USER, self.PASSWORD) == {
            "_type": "configuration", "mode": 3, "url": BASE + "/owntracks", "auth": True,
            "username": self.USER, "password": self.PASSWORD}

    def test_the_device_is_left_unset_so_each_phone_keeps_its_own_name(self):
        config = ingest.owntracks_config(BASE, self.USER, self.PASSWORD)
        assert "deviceId" not in config and "tid" not in config

    def test_a_trailing_slash_of_the_url_does_not_double(self):
        assert ingest.owntracks_config(BASE + "/", self.USER, self.PASSWORD)["url"] == BASE + "/owntracks"

    def test_the_link_carries_the_configuration(self):
        config = ingest.owntracks_config(BASE, self.USER, self.PASSWORD)
        assert _inline(ingest.owntracks_link(config)) == config

    def test_the_link_has_no_plus_or_equals_for_a_query_to_misread(self):
        # '>>>' is Pj4+ in base64 and '??' is Pz8=: a raw + is a space to Android's decoder, which breaks the base64
        config = ingest.owntracks_config(BASE, ">>>>>>>>>", "1.??>>??>>")
        link = ingest.owntracks_link(config)
        query = link.split("?inline=", 1)[1]
        assert "+" not in query and "=" not in query and "/" not in query
        assert _inline(link) == config


# ── The directory request ────────────────────────────────────────────


class TestRequest:
    def test_the_body_is_exactly_the_counter_object(self, keys, secret):
        url, body, header = ingest.directory_request(secret, BASE, 1765950007, now=NOW)
        assert body == b'{"counter":1765950007}'

    def test_ingest_verifies_the_header_for_the_url_the_post_method_and_the_body(self, theirs, keys, secret):
        url, body, header = ingest.directory_request(secret, BASE, 1765950007, now=NOW)
        assert url == BASE + "/directory"
        assert header.startswith("Nostr ")
        assert theirs.identity.verify_nip98(header, url, "POST", body, NOW,
                                           theirs.identity.NIP98_WINDOW) == keys.public_key().to_hex()

    def test_the_header_is_not_good_for_another_body_url_or_time(self, theirs, secret):
        url, body, header = ingest.directory_request(secret, BASE, 1765950007, now=NOW)
        verify = functools.partial(theirs.identity.verify_nip98, window=theirs.identity.NIP98_WINDOW)
        assert verify(header, url, "POST", b'{"counter":1765950008}', NOW) is None
        assert verify(header, BASE + "/owntracks", "POST", body, NOW) is None
        assert verify(header, url, "POST", body, NOW + 61) is None

    def test_a_slash_at_the_end_of_the_url_makes_the_same_request(self, theirs, secret, keys):
        url, body, header = ingest.directory_request(secret, BASE + "/", 5, now=NOW)
        assert url == BASE + "/directory"
        assert theirs.identity.verify_nip98(header, url, "POST", body, NOW,
                                           theirs.identity.NIP98_WINDOW) == keys.public_key().to_hex()

    def test_satorilibs_nip98_builder_signs_it(self, secret, monkeypatch):
        from satorilib.server import nostr_proof
        asked = []
        monkeypatch.setattr(nostr_proof, "signedPost", lambda *args: asked.append(args) or (b"{}", "Nostr theirs"))
        assert ingest.directory_request(secret, BASE, 7, now=NOW) == (BASE + "/directory", b"{}", "Nostr theirs")
        assert asked == [(secret, BASE + "/directory", {"counter": 7}, NOW)]

    def test_under_a_satorilib_with_no_builder_the_module_still_loads(self, monkeypatch):
        """start.py imports it at the top, so failing to load would stop the neuron, its registration with it."""
        monkeypatch.setitem(sys.modules, "satorilib.server.nostr_proof", None)     # an import of it raises
        spec = importlib.util.spec_from_file_location("_ingest_alone", ingest.__file__)
        spec.loader.exec_module(importlib.util.module_from_spec(spec))

    def test_with_no_counter_stored_nothing_is_asked(self, db, secret, server):
        assert ask(db, secret, server) is None
        assert server.sent == []
        assert db.get_active() == []

    def test_the_post_carries_the_stored_counter_and_a_header_ingest_accepts(self, theirs, db, secret, keys, server):
        ingest.make_code(db, secret, now=NOW)
        ask(db, secret, server)
        (url, data, headers), = server.sent
        assert url == BASE + "/directory"
        assert json.loads(data) == {"counter": NOW}
        assert headers["Content-Type"] == "application/json"
        assert theirs.identity.verify_nip98(headers["Authorization"], url, "POST", data, NOW,
                                           theirs.identity.NIP98_WINDOW) == keys.public_key().to_hex()

    def test_asking_does_not_make_a_new_counter(self, db, secret, server):
        ingest.make_code(db, secret, now=NOW)
        ask(db, secret, server)
        ask(db, secret, server)
        assert ingest.counter(db) == NOW

    def test_a_counter_ingest_holds_above_ours_is_refused_and_applies_nothing(self, db, secret, server, keys):
        server.directory.admit(keys.public_key().to_hex(), NOW + 9, RELAY)
        ingest.make_code(db, secret, now=NOW)
        with pytest.raises(ingest.IngestError):
            ask(db, secret, server)
        assert db.get_active() == [] and db.get_meta(ingest.META_PUBKEY) is None


# ── The answer, applied ──────────────────────────────────────────────


NAMES = ["owntracks-ab-location", "owntracks-ab-transition"]


def streams_of(db, key):
    return {r["stream_name"]: r for r in db.get_active() if r["provider_pubkey"] == key}


class TestAnswer:
    def known(self, theirs, server, keys, names=NAMES):
        for name in names:
            server.directory.add_stream(keys.public_key().to_hex(), name)

    def test_a_stream_is_a_private_subscription_of_ingests_key_on_the_directorys_relay(self, theirs, db, secret, keys, server):
        self.known(theirs, server, keys)
        ingest.make_code(db, secret, now=NOW)
        assert sorted(ask(db, secret, server)) == NAMES
        rows = streams_of(db, server.public)
        assert sorted(rows) == NAMES
        for name, row in rows.items():
            assert row["relay_url"] == RELAY and row["assigned"] == 0
            assert db.is_private_subscription(name, server.public)
            assert db.is_subscribed(name, server.public)
            assert not db.is_predicting(name, server.public)

    def test_ingests_key_is_kept_in_meta(self, theirs, db, secret, keys, server):
        self.known(theirs, server, keys)
        ingest.make_code(db, secret, now=NOW)
        ask(db, secret, server)
        assert db.get_meta(ingest.META_PUBKEY) == server.public
        assert ingest.ingest_pubkey(db) == server.public

    def test_before_any_answer_ingests_key_is_unknown(self, db):
        assert ingest.ingest_pubkey(db) is None

    def test_a_new_key_with_no_stream_gets_its_relay_and_no_rows(self, db, secret, server):
        ingest.make_code(db, secret, now=NOW)
        assert ask(db, secret, server) == []
        assert db.get_active() == [] and ingest.ingest_pubkey(db) == server.public

    def test_the_same_answer_again_changes_nothing(self, theirs, db, secret, keys, server):
        self.known(theirs, server, keys)
        ingest.make_code(db, secret, now=NOW)
        ask(db, secret, server)
        before = {r["stream_name"]: r["subscribed_at"] for r in db.get_active()}
        assert ask(db, secret, server) == []
        assert {r["stream_name"]: r["subscribed_at"] for r in db.get_active()} == before

    def test_a_new_stream_in_a_later_answer_is_added_and_only_it_is_returned(self, theirs, db, secret, keys, server):
        self.known(theirs, server, keys, NAMES[:1])
        ingest.make_code(db, secret, now=NOW)
        ask(db, secret, server)
        self.known(theirs, server, keys, NAMES[1:])
        assert ask(db, secret, server) == NAMES[1:]
        assert sorted(streams_of(db, server.public)) == NAMES

    def test_a_stream_active_on_another_relay_is_moved_to_the_directorys(self, theirs, db, secret, keys, server):
        self.known(theirs, server, keys)
        ingest.make_code(db, secret, now=NOW)
        ask(db, secret, server)
        db.update_relay(NAMES[0], server.public, "wss://old.example.com")
        assert ask(db, secret, server) == NAMES[:1]
        assert {r["relay_url"] for r in streams_of(db, server.public).values()} == {RELAY}
        assert db.is_private_subscription(NAMES[0], server.public)

    def test_a_stream_the_user_unsubscribed_stays_unsubscribed(self, theirs, db, secret, keys, server):
        self.known(theirs, server, keys)
        ingest.make_code(db, secret, now=NOW)
        ask(db, secret, server)
        db.unsubscribe(NAMES[0], server.public)
        db.update_relay(NAMES[0], server.public, "wss://old.example.com")  # inactive: leaves it be
        assert ask(db, secret, server) == []
        assert sorted(streams_of(db, server.public)) == NAMES[1:]

    def test_another_key_from_ingest_replaces_the_old_one_and_retires_its_rows(self, theirs, db, secret, keys, server):
        self.known(theirs, server, keys)
        ingest.make_code(db, secret, now=NOW)
        ask(db, secret, server)
        old = server.public
        new_keys = Keys.generate()
        server.public = new_keys.public_key().to_hex()
        assert sorted(ask(db, secret, server)) == NAMES
        assert ingest.ingest_pubkey(db) == server.public
        assert streams_of(db, old) == {}
        assert sorted(streams_of(db, server.public)) == NAMES

    def test_another_providers_stream_of_the_same_name_is_left_alone(self, theirs, db, secret, keys, server):
        self.known(theirs, server, keys, NAMES[:1])
        db.subscribe({"stream_name": NAMES[0], "nostr_pubkey": "ab" * 32}, "wss://other.example.com")
        ingest.make_code(db, secret, now=NOW)
        ask(db, secret, server)
        other = [r for r in db.get_active() if r["provider_pubkey"] == "ab" * 32]
        assert len(other) == 1 and other[0]["relay_url"] == "wss://other.example.com"
        assert not db.is_private_subscription(NAMES[0], "ab" * 32)


GOOD = {"ingest": "ab" * 32, "relay": RELAY, "streams": ["owntracks-ab-location"]}


def bad(**changes):
    out = dict(GOOD)
    out.update(changes)
    return out


@pytest.mark.parametrize("status,body", [
    (401, {"detail": "bad event"}),
    (429, {"detail": "rate"}),
    (503, {"detail": "no relay"}),
    (200, "not json"),
    (200, []),
    (200, "null"),
    (200, {"relay": RELAY, "streams": []}),
    (200, {"ingest": "ab" * 32, "streams": []}),
    (200, {"ingest": "ab" * 32, "relay": RELAY}),
    (200, bad(ingest="AB" * 32)),
    (200, bad(ingest="ab" * 31)),
    (200, bad(ingest=5)),
    (200, bad(relay="https://relay.example.com")),
    (200, bad(relay="relay.example.com")),
    (200, bad(relay="wss://")),
    (200, bad(relay="wss://a b.example.com")),
    (200, bad(relay=None)),
    (200, bad(streams="owntracks-ab-location")),
    (200, bad(streams=None)),
    (200, bad(streams=[5])),
    (200, bad(streams=[""])),
    (200, bad(streams=["Has Space"])),
    (200, bad(streams=["../etc"])),
    (200, bad(streams=["a" * 129])),
    (200, bad(streams=["ok-one", "ok-one"])),
    (200, bad(streams=["s%d" % i for i in range(ingest.MAX_STREAMS + 1)])),
    (200, bad(streams=["ok-one", {"x": 1}])),
])
def test_an_answer_that_is_not_valid_raises_and_applies_nothing(db, secret, server, status, body):
    ingest.make_code(db, secret, now=NOW)
    server.override = (status, body)
    with pytest.raises(ingest.IngestError):
        ask(db, secret, server)
    assert db.get_active() == []
    assert db.get_meta(ingest.META_PUBKEY) is None


def test_a_full_valid_answer_with_a_stream_at_each_limit_is_applied(db, secret, server):
    names = ["s%d" % i for i in range(ingest.MAX_STREAMS - 1)] + ["a" * 128]
    ingest.make_code(db, secret, now=NOW)
    server.override = (200, bad(streams=names))
    assert sorted(ask(db, secret, server)) == sorted(names)


def test_the_keys_of_ingests_from_before_are_kept(db):
    """A Wipe and a Download cover the points an earlier key of Ingest's signed."""
    old, new = '1' * 64, '2' * 64
    db.set_meta(ingest.META_PUBKEY, old)                       # a neuron from before the keys were listed
    assert ingest.ingest_pubkeys(db) == {old}
    ingest.apply_answer(db, {'ingest': new, 'relay': 'wss://r', 'streams': []})
    assert ingest.ingest_pubkeys(db) == {old, new} and ingest.ingest_pubkey(db) == new


# ── The Wipe's ask (SPEC part 7) ─────────────────────────────────────

class TestWipeRelay:

    def wipe(self, db, keys, server, **kw):
        return ingest.wipe_relay(db, keys.secret_key().to_hex(), BASE, post=server.post, now=NOW, **kw)

    def test_the_ask_is_signed_by_the_neurons_key_for_the_wipes_own_address(self, db, keys, server):
        self.wipe(db, keys, server)         # Ingest's own NIP-98 check took it
        (url, body, _), = server.sent
        assert url == BASE + "/wipe" and json.loads(body) == {}

    def test_done_when_ingest_names_every_stream_this_neuron_has_from_it(self, db, keys, server):
        assert server.directory.add_stream(keys.public_key().to_hex(), "owntracks-ab-location")
        ingest.make_code(db, keys.secret_key().to_hex(), now=NOW)
        ask(db, keys.secret_key().to_hex(), server)
        assert self.wipe(db, keys, server) is None

    def test_an_ingest_that_names_no_stream_of_it_is_not_done(self, db, keys, server):
        assert server.directory.add_stream(keys.public_key().to_hex(), "owntracks-ab-location")
        ingest.make_code(db, keys.secret_key().to_hex(), now=NOW)
        ask(db, keys.secret_key().to_hex(), server)
        server.override = (200, {"streams": []})
        with pytest.raises(ingest.IngestError):
            self.wipe(db, keys, server)

    @pytest.mark.parametrize("override", [(404, {"detail": "Not Found"}), (503, {}), (200, ["a"]), (200, {})])
    def test_any_other_answer_is_not_done(self, db, keys, server, override):
        server.override = override
        with pytest.raises(ingest.IngestError):
            self.wipe(db, keys, server)
