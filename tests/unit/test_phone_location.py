"""Your phone's location on My life: how to stop it, Download it, Wipe it (satorineuron/places/holding.py).

Through the real routes on a real NetworkDB. The engine, the neuron's own relay and Ingest are recorded stand-ins here;
what they do is in tests/engine/test_forget_stream.py, tests/test_relay_manager.py and central ingest/tests/test_wipe.py.
"""
import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
from contextlib import nullcontext
from html import escape
from types import SimpleNamespace

import pytest
import requests
from nostr_sdk import Keys

from satorineuron import derived, ingest, network_db
from satorineuron.derived.windows import next_boundary
from satorineuron.network_db import NetworkDB
from satorineuron.places import holding
from satorineuron.relay_ids import relay_stream_ids
from tests.unit.test_derived_page import function_source
from tests.unit.test_own_routes import (  # noqa: F401  (the fixtures)
    INGEST, KM, LOC, ME, RELAY, agent, app, bearer, browser, folder, neuron, token)
from tests.unit.test_words import TEMPLATES, visible_text

OLD_KEY, OTHER = 'pub_ingest_old', 'pub_other'
OLD_LOC = 'owntracks-cd-location'
NOW = 1_797_800_000
DAY = 86400
LAT, PLACE = 51.512345678, 'Grandmother Quillfeather flat'
MEALS = 'meals-per-day'
PHONE_KEYS = (OLD_KEY, INGEST)


class Recorded:
    """The engine and the own relay, as far as a wipe calls them."""

    def __init__(self):
        self.forgotten, self.relay = [], []

    def forget(self, sub_uuid, pred_uuid):
        self.forgotten.append((sub_uuid, pred_uuid))

    def delete_events(self, pubkeys):
        self.relay.append(sorted(pubkeys))


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    monkeypatch.setattr(holding.time, 'time', lambda: NOW)


@pytest.fixture
def parts(neuron):
    seen = Recorded()
    neuron.aiengine, neuron.localRelay, neuron._engineLock = seen, seen, nullcontext()
    neuron.ensureEngine = lambda: seen
    return seen


class Ingest:
    """Ingest's /wipe as the neuron posts to it: `status` and `streams` are its answer, `raises` not reaching it;
    `asked` keeps each URL and `seen` what was still held here when it came."""

    def __init__(self, neuron):
        self.neuron, self.asked, self.seen = neuron, [], []
        self.status, self.streams, self.raises, self.relay = 200, [OLD_LOC, LOC], None, None

    def post(self, url, data=None, headers=None, timeout=None):
        self.asked.append(url)
        self.seen.append((held(self.neuron.networkDB), list(self.relay.relay if self.relay else [])))
        if self.raises:
            raise self.raises
        return SimpleNamespace(status_code=self.status, json=lambda: {'streams': self.streams})


@pytest.fixture(autouse=True)
def server(neuron, monkeypatch):
    """No test here reaches the real Ingest."""
    fake = Ingest(neuron)
    neuron._networkSecretHex, neuron.ingestUrl = Keys.generate().secret_key().to_hex(), 'https://ingest.test'
    monkeypatch.setattr(ingest.requests, 'post', fake.post)
    return fake


def point(db, stream, provider, at, value=None):
    value = value or {'_type': 'location', 'lat': LAT, 'lon': -0.1, 'tst': at}
    raw = json.dumps({'stream_name': stream, 'timestamp': at, 'value': value, 'seq_num': at})
    return db.save_observation(stream, provider, raw, None, at, at)


def world(db):
    """A phone and one before it (another key of Ingest's, unsubscribed), km a day, place names, a time zone, a
    lunch log and a public stream, each with values and forecasts."""
    ingest.apply_answer(db, {'ingest': 'a' * 64, 'relay': RELAY, 'streams': []})   # the answer's own shape
    db.set_meta(ingest.META_PUBKEY, INGEST)
    db.set_meta(ingest.META_PUBKEYS, json.dumps([OLD_KEY]))
    db.set_meta(ingest.META_COUNTER, '17')
    db.set_meta('owner_tz', 'UTC')
    db.set_meta('place_names', json.dumps([{'lat': LAT, 'lon': -0.1, 'name': PLACE}]))
    for name, key in ((LOC, INGEST), (OLD_LOC, OLD_KEY)):
        db.subscribe({'stream_name': name, 'nostr_pubkey': key, 'privacy': 'private'}, RELAY)
    db.unsubscribe(OLD_LOC, OLD_KEY)
    db.subscribe({'stream_name': 'gold', 'nostr_pubkey': OTHER}, RELAY)
    db.add_derived(KM, 'km_moved', [{'stream_name': LOC, 'provider_pubkey': INGEST}], {}, 'default', ME)
    db.add_publication('lunch', privacy='private')
    db.add_derived(MEALS, 'km_moved', [{'stream_name': 'lunch', 'provider_pubkey': ME}], {}, 'default', ME)
    for at in (NOW - 3 * DAY, NOW - DAY, NOW - 60):
        assert point(db, LOC, INGEST, at)
        assert point(db, OLD_LOC, OLD_KEY, at)
        db.save_prediction(LOC, INGEST, json.dumps({'lat': LAT}), observed_at=at)
        assert point(db, 'lunch', ME, at, 'a burrito')
        db.save_prediction('lunch', ME, 'soup', observed_at=at)
        assert point(db, 'gold', OTHER, at, 7)
    assert point(db, LOC, INGEST, NOW - 30, {'_type': 'transition', 'event': 'enter', 'desc': 'gym', 'tst': NOW - 30})
    midnight = NOW - NOW % DAY
    assert point(db, KM, ME, midnight, 4.5)
    db.save_prediction(KM, ME, '5.1', observed_at=midnight)
    db.set_derived_cursor(KM, midnight)
    assert point(db, MEALS, ME, midnight, 3)
    db.save_prediction(MEALS, ME, '2', observed_at=midnight)
    db.set_derived_cursor(MEALS, midnight)


def held(db, providers_and_streams=None):
    """Every row of observations and predictions of the phone's streams, or of the others."""
    mine = "(provider_pubkey IN ('pub_ingest', 'pub_ingest_old') OR stream_name LIKE '%km-per-day')"
    where = mine if providers_and_streams != 'others' else f'NOT {mine}'
    conn = db._get_conn()
    return {t: [tuple(r) for r in conn.execute(f'SELECT * FROM {t} WHERE {where} ORDER BY id')]
            for t in ('observations', 'predictions')}


NOTHING = {'observations': [], 'predictions': []}


def keeps_freed_bytes(db):
    """This box's SQLite zeroes what it frees (SECURE_DELETE) and not every build does: without it here, so the bytes
    are the Wipe's own doing."""
    db._get_conn().execute('PRAGMA secure_delete = OFF')


def files(db):
    out = b''
    for path in (db._db_path, db._db_path + '-wal'):
        if os.path.exists(path):
            with open(path, 'rb') as f:
                out += f.read()
    return out


def wipe(browser):
    return browser.post('/api/my-life/location/wipe', json={})


# ── 1. The block ────────────────────────────────────────────────────

def test_the_block_shows_while_a_phone_is_followed_or_its_points_held_and_not_otherwise(neuron, browser):
    db = neuron.networkDB
    db.subscribe({'stream_name': 'gold', 'nostr_pubkey': OTHER}, RELAY)
    db.add_publication('lunch', privacy='private')
    assert browser.get('/api/my-life').get_json()['phone'] is False
    db.set_meta(ingest.META_PUBKEY, INGEST)
    assert browser.get('/api/my-life').get_json()['phone'] is False
    db.subscribe({'stream_name': LOC, 'nostr_pubkey': INGEST, 'privacy': 'private'}, RELAY)
    assert browser.get('/api/my-life').get_json()['phone'] is True
    db.unsubscribe(LOC, INGEST)
    assert browser.get('/api/my-life').get_json()['phone'] is True


def test_the_block_says_the_studys_three_sentences_and_the_confirm(browser):
    path = TEMPLATES / 'my_life.html'
    said = ' '.join(visible_text(path))
    for sentence in (
            'On the phone, turn off Settings > Phone data in the Satori app, or uninstall OwnTracks. Without the phone, '
            'New code cuts off every phone set up before.',
            'Every point held here from your phones, as sent, with your place names and daily kilometres.',
            'Deletes from this neuron your phones\' points, your place names and your daily kilometres. A relay keeps each phone\'s newest point, encrypted so only this neuron and '
            'our server can read it: Wipe puts an empty one in its place. Stop first: a phone still sending puts its '
            'next point here and on the relay again.'):
        assert sentence in re.sub(r' ([,.])', r'\1', said).replace('&gt;', '>')
    page = browser.get('/my-life').get_data(as_text=True)
    assert ('Wipe all phone location, here and on the relay? This cannot be undone. A phone still sending adds '
            'points again.') in page
    assert re.search(r'id="phoneBlock"[^>]*display: none', page)


@pytest.mark.skipif(shutil.which('node') is None, reason="no node here to run the page's function")
def test_the_page_shows_the_block_as_the_data_says(browser):
    page = browser.get('/my-life').get_data(as_text=True)
    for phone, shown in ((True, ''), (False, 'none')):
        script = f'''const els = {{}}; const el = (id) => els[id] ||= {{style: {{}}}};
            const document = {{getElementById: el}}; const showAlert = () => {{}}; const renderStream = () => '';
            const fetch = async () => ({{json: async () => ({{streams: [], phone: {json.dumps(phone)}}})}});
            {function_source(page, 'loadStreams')}
            loadStreams().then(() => console.log(JSON.stringify(el('phoneBlock').style.display)));'''
        done = subprocess.run(['node', '-e', script], capture_output=True, text=True, timeout=60)
        assert json.loads(done.stdout) == shown, done.stderr


def test_the_download_is_a_plain_link_and_the_route_names_the_file(browser):
    """Behind a certificate warning clicked through, as a neuron's own certificate is met, Chrome fails a link that has
    `download` ('Failed - Network error') and saves the same answer of a plain one."""
    page = browser.get('/my-life').get_data(as_text=True)
    [link] = re.findall(r'<a [^>]*href="/api/my-life/location"[^>]*>', page)
    assert not re.search(r'\sdownload\b', link)


@pytest.mark.skipif(shutil.which('node') is None, reason="no node here to run the page's function")
def test_the_wipes_answer_is_said_at_its_button_and_nowhere_else(browser):
    page = browser.get('/my-life').get_data(as_text=True)
    assert re.search(r'id="wipeBtn"(?:(?!</button>).)*</button>\s*<div id="wipeSaid"', page, re.S)
    for answer, said in (
            ('({json: async () => ({success: true, relay_replaced: true})})',
             'Wiped here, and the relay&#39;s copy is replaced with an empty one.'),
            ('({json: async () => ({success: true, relay_replaced: false})})',
             'Wiped here. The relay&#39;s copy is still there: press Wipe again.'),
            ('({json: async () => ({error: "Not wiped: the disk is short. Press Wipe again."})})',
             'Not wiped: the disk is short. Press Wipe again.'),
            ('Promise.reject("gone")', 'The Wipe may not have finished: press Wipe again. (gone)')):
        script = f'''const els = {{}}; const seen = [];
            const el = (id) => els[id] ||= {{innerHTML: '', scrollIntoView: () => seen.push('shown ' + id)}};
            const document = {{getElementById: el}}; const confirm = () => true; const loadStreams = async () => {{}};
            const fetch = () => {{ seen.push(el('wipeSaid').innerHTML); return {answer}; }};
            {function_source(page, 'esc')}
            {function_source(page, 'showAlert')}
            {function_source(page, 'wipeLocation')}
            wipeLocation({{}}).then(() => console.log(JSON.stringify([seen, el('wipeSaid').innerHTML,
                el('alertArea').innerHTML])));'''
        done = subprocess.run(['node', '-e', script], capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, done.stderr
        (first, while_asking, last), after, top = json.loads(done.stdout)
        assert 'Wiping…' in while_asking and said in after and top == ''
        assert first == last == 'shown wipeSaid'              # each answer is brought on screen


# ── 2. Download ─────────────────────────────────────────────────────

def test_download_is_one_file_of_every_point_the_place_names_and_the_kilometres(neuron, browser):
    db = neuron.networkDB
    world(db)
    r = browser.get('/api/my-life/location')
    assert r.status_code == 200 and r.headers['Cache-Control'] == 'no-store'
    assert re.fullmatch(r'attachment; filename="phone-location-\d{4}-\d\d-\d\d\.json"', r.headers['Content-Disposition'])
    got = json.loads(r.get_data())
    points = {s['stream']: s['points'] for s in got['streams']}
    assert set(points) == {LOC, OLD_LOC}                       # the unsubscribed phone of the earlier key too
    assert [p['observed_at'] for p in points[LOC]] == [NOW - 3 * DAY, NOW - DAY, NOW - 60, NOW - 30]
    assert points[LOC][0]['value'] == {'_type': 'location', 'lat': LAT, 'lon': -0.1, 'tst': NOW - 3 * DAY}
    assert points[LOC][-1]['value']['event'] == 'enter'
    assert got['place_names'] == [{'lat': LAT, 'lon': -0.1, 'name': PLACE}]
    midnight = NOW - NOW % DAY
    assert got['daily_kilometres'] == [{'stream': KM, 'days': [{'day': derived.day_of(midnight, 'UTC'), 'km': 4.5}]}]
    assert b'burrito' not in r.get_data() and b'gold' not in r.get_data()


def test_download_is_sent_a_page_at_a_time_as_it_is_read(neuron, browser, monkeypatch):
    world(neuron.networkDB)
    monkeypatch.setattr(holding, 'PAGE', 2, raising=False)
    read, real = [], holding.stored_value
    monkeypatch.setattr(holding, 'stored_value', lambda raw: read.append(1) or real(raw))
    r = browser.get('/api/my-life/location', buffered=False)
    begun = len(read)
    body = b''.join(r.response)
    assert r.status_code == 200
    assert begun <= 3 < len(read)                      # the kilometres' one day and at most a page, of seven points
    assert body.decode() == json.dumps(json.loads(body), indent=1)


def test_download_has_every_point_once_and_in_order_across_pages(neuron, browser, monkeypatch):
    db = neuron.networkDB
    db.set_meta(ingest.META_PUBKEY, INGEST)
    db.subscribe({'stream_name': LOC, 'nostr_pubkey': INGEST, 'privacy': 'private'}, RELAY)
    monkeypatch.setattr(holding, 'PAGE', 2, raising=False)

    def got():
        body = browser.get('/api/my-life/location').get_data()
        assert body.decode() == json.dumps(json.loads(body), indent=1)
        return json.loads(body)

    assert got() == {'streams': [], 'place_names': [], 'daily_kilometres': []}
    for n, at in enumerate((None, NOW, NOW, None, NOW - DAY, None, NOW, NOW + 1, NOW)):
        assert db.save_observation(LOC, INGEST, json.dumps({'n': n}), observed_at=at)
    assert [p['value']['n'] for p in got()['streams'][0]['points']] == [0, 3, 5, 4, 1, 2, 6, 8, 7]


def test_a_page_of_the_download_is_read_off_the_index_and_never_sorted(tmp_path, monkeypatch):
    db = NetworkDB(str(tmp_path / 'network.db'))
    for at in (None, None, NOW, NOW, NOW + 1):
        db.save_observation(LOC, INGEST, 'v', observed_at=at)
    real, seen = sqlite3.connect, []

    def traced(*a, **k):
        conn = real(*a, **k)
        conn.set_trace_callback(seen.append)
        return conn

    monkeypatch.setattr(network_db.sqlite3, 'connect', traced)
    assert [len(rows) for _, rows in db.observation_pages([(LOC, INGEST)], 1)] == [1] * 5
    reads = [sql for sql in seen if sql.lstrip().startswith('SELECT')]
    assert reads
    for sql in reads:
        plan = [r[3] for r in db._get_conn().execute('EXPLAIN QUERY PLAN ' + sql)]
        assert [p for p in plan if 'idx_obs_observed' in p], (sql, plan)
        assert not [p for p in plan if 'TEMP B-TREE' in p], (sql, plan)


def test_a_wipe_while_a_download_is_being_sent_loses_none_of_the_file(neuron, parts, browser, monkeypatch):
    monkeypatch.setattr(network_db, 'SQLITE_BUSY_TIMEOUT_MS', 100)
    db = neuron.networkDB = NetworkDB(neuron.networkDB._db_path + '.2')
    world(db)
    monkeypatch.setattr(holding, 'PAGE', 2, raising=False)
    r = browser.get('/api/my-life/location', buffered=False)
    sending = iter(r.response)
    body = next(sending) + next(sending)               # the first page is on its way
    w = wipe(browser)
    body += b''.join(sending)
    assert {s['stream']: len(s['points']) for s in json.loads(body)['streams']} == {LOC: 4, OLD_LOC: 3}
    assert w.status_code == 500 and w.get_json() == {'error': 'Not wiped: the database is in use. Press Wipe again.'}
    assert wipe(browser).status_code == 200 and held(db) == NOTHING and str(LAT).encode() not in files(db)


def test_a_download_given_up_halfway_holds_nothing_back(neuron, parts, browser, monkeypatch):
    monkeypatch.setattr(network_db, 'SQLITE_BUSY_TIMEOUT_MS', 100)
    db = neuron.networkDB = NetworkDB(neuron.networkDB._db_path + '.2')
    world(db)
    monkeypatch.setattr(holding, 'PAGE', 2, raising=False)
    r = browser.get('/api/my-life/location', buffered=False)
    sending = iter(r.response)
    next(sending), next(sending)
    r.close()
    assert wipe(browser).status_code == 200 and held(db) == NOTHING


@pytest.mark.parametrize('method, path', [('get', '/api/my-life/location'), ('post', '/api/my-life/location/wipe')])
def test_the_agents_token_neither_downloads_nor_wipes(neuron, parts, agent, token, method, path):
    world(neuron.networkDB)
    before = held(neuron.networkDB)
    r = getattr(agent, method)(path, headers=bearer(token), **({'json': {}} if method == 'post' else {}))
    assert r.status_code == 302 and LAT.hex() not in r.get_data(as_text=True)
    assert held(neuron.networkDB) == before


# ── 3. Wipe ─────────────────────────────────────────────────────────

def test_wipe_deletes_the_five(neuron, parts, browser):
    db = neuron.networkDB
    keeps_freed_bytes(db)
    world(db)
    db.set_meta('place_names', json.dumps([{'lat': LAT, 'lon': -0.1, 'name': 'Renamed since'}]))
    assert PLACE.encode() in files(db) and str(LAT).encode() in files(db)      # there to be deleted
    r = wipe(browser)
    assert r.status_code == 200 and r.get_json() == {'success': True, 'relay_replaced': True}
    assert held(db) == NOTHING
    assert db.get_meta('place_names') is None
    assert db.get_derived(KM)['cursor'] == next_boundary(NOW, 'UTC')          # the next whole day
    streams = {(LOC, INGEST), (OLD_LOC, OLD_KEY), *holding.wiped_streams(db, ME)}
    assert set(parts.forgotten) == {tuple(i.uuid for i in relay_stream_ids(n, p)) for n, p in streams}
    assert tuple(i.uuid for i in relay_stream_ids(KM, ME)) in parts.forgotten
    assert parts.relay == [sorted(PHONE_KEYS)]
    for gone in (str(LAT).encode(), PLACE.encode(), b'Renamed since'):
        assert gone not in files(db), gone


@pytest.mark.parametrize('send', [
    {}, {'data': '{}', 'content_type': 'text/plain'}, {'data': {'a': 'b'}}, {'json': []}, {'json': 'yes'}])
def test_wipe_takes_a_json_body_and_nothing_a_form_can_send(neuron, parts, browser, send):
    world(neuron.networkDB)
    before = held(neuron.networkDB)
    assert browser.post('/api/my-life/location/wipe', **send).status_code == 400
    assert held(neuron.networkDB) == before and not parts.relay


# ── 4. Nothing dated at or before the wipe comes back ───────────────

def test_after_a_wipe_no_older_point_is_saved_and_a_later_one_is(neuron, parts, browser):
    db = neuron.networkDB
    world(db)
    assert wipe(browser).status_code == 200
    for stream, provider in ((LOC, INGEST), (OLD_LOC, OLD_KEY), ('owntracks-new-location', INGEST), (KM, ME)):
        for at in (NOW - DAY, NOW, None, 'yesterday'):
            raw = json.dumps({'value': LAT})
            assert db.save_observation(stream, provider, raw, None, None, at) is False, (stream, at)
            assert db.save_prediction(stream, provider, raw, observed_at=at) == 0
    assert held(db) == NOTHING
    assert point(db, LOC, INGEST, NOW + 1) and db.save_prediction(LOC, INGEST, 'x', observed_at=NOW + 1)


def test_the_relays_newest_at_a_reconnect_is_not_saved_again(neuron, parts, browser):
    db = neuron.networkDB
    world(db)
    raw = json.dumps({'value': LAT})
    assert wipe(browser).status_code == 200
    assert db.save_observation(LOC, INGEST, raw, 'the-relays-event', 9, NOW - 30) is False


@pytest.mark.parametrize('newest, mark', [(NOW - 60, NOW), (NOW + 7200, NOW + 7200), (NOW + 3 * DAY, NOW + DAY)])
def test_the_mark_is_the_later_of_now_and_the_newest_point_at_most_a_day_ahead(neuron, parts, browser, newest, mark):
    db = neuron.networkDB
    db.set_meta(ingest.META_PUBKEY, INGEST)
    db.subscribe({'stream_name': LOC, 'nostr_pubkey': INGEST, 'privacy': 'private'}, RELAY)
    point(db, LOC, INGEST, newest)
    assert wipe(browser).status_code == 200 and held(db) == NOTHING
    assert wipe(browser).status_code == 200            # again, with no point left to say how far ahead the phone was
    assert not point(db, LOC, INGEST, mark) and point(db, LOC, INGEST, mark + 1)


def test_the_km_stream_starts_again_at_the_next_whole_day(neuron, parts, browser):
    db = neuron.networkDB
    world(db)
    assert wipe(browser).status_code == 200
    start = next_boundary(NOW, 'UTC')
    for at in (NOW + 60, start + 3600, start + 7200):
        assert point(db, LOC, INGEST, at, {'_type': 'location', 'lat': 1.0 + at % 7, 'lon': 2.0, 'tst': at, 'acc': 5})
    saved = []

    def publish(stream, value, *, timestamp, round_num, predict):
        saved.append(timestamp)
        db.save_observation(stream, ME, json.dumps({'value': value}), None, None, timestamp, round_num)

    derived.run_pass(db, KM, start + 2 * DAY, publish, ME)
    assert saved == [start + DAY]


# ── The gate changes nothing for another stream ─────────────────────

def test_another_streams_save_is_the_same_row_with_a_mark_and_without(tmp_path):
    rows = []
    for marked in (False, True):
        db = NetworkDB(str(tmp_path / str(marked) / 'network.db'))
        if marked:
            db.wipe_streams({INGEST}, {(KM, ME)}, NOW, ())
        for stream, provider in (('gold', OTHER), ('lunch', ME), (LOC, OTHER), (KM, OTHER)):
            for n, at in enumerate((NOW - DAY, NOW + 1, None, 'noon', NOW - 0.5)):
                assert db.save_observation(stream, provider, f'v{n}', f'{stream}{provider}{n}', n, at, n)
                assert db.save_prediction(stream, provider, f'p{n}', n, at, (1.0, 2.0))
        conn = db._get_conn()
        rows.append([[tuple(r) for r in conn.execute(
            f'SELECT stream_name, provider_pubkey, observed_at, value, typeof(observed_at), typeof(value) FROM {t} '
            f'ORDER BY id')] for t in ('observations', 'predictions')])
    assert rows[0] == rows[1] and len(rows[0][0]) == 20


@pytest.mark.parametrize('table', ['observations', 'predictions'])
def test_the_gate_looks_up_and_never_scans(tmp_path, table):
    db = NetworkDB(str(tmp_path / 'network.db'))
    db.wipe_streams({INGEST}, set(), NOW, ())
    seen = []
    db._get_conn().set_trace_callback(seen.append)
    if table == 'observations':
        db.save_observation(LOC, INGEST, 'v', observed_at=NOW)
    else:
        db.save_prediction(LOC, INGEST, 'v', observed_at=NOW)
    sql = next(s for s in seen if s.lstrip().startswith(f'INSERT INTO {table}'))
    plan = [r[3] for r in db._get_conn().execute('EXPLAIN QUERY PLAN ' + sql)]
    assert [p for p in plan if 'meta' in p and p.startswith('SEARCH')] and not [
        p for p in plan if p.startswith('SCAN') and 'CONSTANT ROW' not in p], plan


# ── 5. What stays ───────────────────────────────────────────────────

def test_the_rest_stays_as_it_was(neuron, parts, browser):
    db = neuron.networkDB
    world(db)
    conn = db._get_conn()

    def kept():
        return {t: [tuple(r) for r in conn.execute(f'SELECT * FROM {t} ORDER BY rowid')]
                for t in ('subscriptions', 'publications', 'derived_inputs', 'relays')}

    before, others, meals = kept(), held(db, 'others'), db.get_derived(MEALS)
    assert others['observations'] and others['predictions']
    assert MEALS in {r[1] for r in others['observations']} & {r[1] for r in others['predictions']}
    assert wipe(browser).status_code == 200
    assert kept() == before and held(db, 'others') == others and db.get_derived(MEALS) == meals
    assert [db.get_meta(k) for k in (ingest.META_PUBKEY, ingest.META_COUNTER, 'owner_tz')] == [INGEST, '17', 'UTC']
    assert db.get_derived(KM)['active']


# ── 6. A wipe cut off halfway ───────────────────────────────────────

class Killed(BaseException):
    """No `except Exception` in the way sees it, as none sees a kill."""


def cut(*a, **k):
    raise Killed


@pytest.mark.parametrize('at', ['rows', 'scrub', 'engine', 'relay'])
def test_a_wipe_cut_off_is_finished_by_the_next(neuron, parts, browser, monkeypatch, at):
    db = neuron.networkDB
    world(db)
    with monkeypatch.context() as m:
        if at == 'rows':       # inside the one transaction: all of it or none
            m.setattr(holding, 'NAMES', SimpleNamespace(__conform__=cut))
        else:
            m.setattr(*{'scrub': (NetworkDB, 'scrub'), 'engine': (parts, 'forget'),
                        'relay': (parts, 'delete_events')}[at], cut)
        with pytest.raises(BaseException):
            holding.wipe(neuron)
    again = NetworkDB(db._db_path)                  # as the neuron opens it after a kill
    if at == 'rows':
        assert held(again)['observations']
    neuron.networkDB, parts.forgotten, parts.relay = again, [], []
    assert wipe(browser).get_json() == {'success': True, 'relay_replaced': True}
    assert held(again) == NOTHING and parts.forgotten and parts.relay
    assert str(LAT).encode() not in files(again) and PLACE.encode() not in files(again)


@pytest.mark.parametrize('part, error, said', [
    ('forget', RuntimeError('the model is stuck'), 'the model is stuck'),
    ('delete_events', RuntimeError('strfry said no'), 'strfry said no'),
    ('scrub', sqlite3.OperationalError('database or disk is full'), 'disk is short'),
    ('wipe_streams', sqlite3.OperationalError('database or disk is full'), 'disk is short'),
    ('get_all_derived', sqlite3.DatabaseError('database disk image is malformed'), 'malformed')])
def test_a_part_that_fails_is_said_and_never_wiped(neuron, parts, browser, monkeypatch, part, error, said):
    world(neuron.networkDB)

    def fail(*a, **k):
        raise error

    monkeypatch.setattr(parts if hasattr(parts, part) else NetworkDB, part, fail)
    r = wipe(browser)
    assert r.status_code == 500 and 'success' not in r.get_json()
    assert r.get_json()['error'].startswith('Not wiped: ') and said in r.get_json()['error']
    assert r.get_json()['error'].endswith('Press Wipe again.')


def test_no_ai_engine_is_said_and_never_wiped(neuron, parts, browser):
    world(neuron.networkDB)
    neuron.aiengine, neuron.ensureEngine = None, lambda: None
    r = wipe(browser)
    assert r.status_code == 500
    assert r.get_json() == {'error': 'Not wiped: the AI engine did not start. Press Wipe again.'}


def test_a_database_another_is_writing_is_not_wiped_and_says_so(neuron, parts, browser, monkeypatch):
    monkeypatch.setattr(network_db, 'SQLITE_BUSY_TIMEOUT_MS', 100)
    db = neuron.networkDB = NetworkDB(neuron.networkDB._db_path + '.2')
    world(db)
    before = held(db)
    writer = sqlite3.connect(db._db_path)
    writer.execute('BEGIN IMMEDIATE')                  # the Wipe's first step cannot begin
    r = wipe(browser)
    assert r.status_code == 500
    assert r.get_json() == {'error': 'Not wiped: database is locked. Press Wipe again.'}
    writer.rollback()
    assert held(db) == before
    assert wipe(browser).status_code == 200 and held(db) == NOTHING


def test_a_database_held_open_by_another_is_not_wiped(neuron, parts, browser, monkeypatch):
    monkeypatch.setattr(network_db, 'SQLITE_BUSY_TIMEOUT_MS', 100)
    db = neuron.networkDB = NetworkDB(neuron.networkDB._db_path + '.2')
    world(db)
    reader = sqlite3.connect(db._db_path)
    reader.execute('BEGIN')
    reader.execute('SELECT COUNT(*) FROM observations').fetchone()     # holds a snapshot in the WAL
    other = threading.Thread(target=point, args=(db, 'gold', OTHER, NOW + 5, 7))
    other.start()
    other.join()
    r = wipe(browser)
    assert r.status_code == 500 and r.get_json()['error'].startswith('Not wiped: ')
    reader.close()
    assert wipe(browser).status_code == 200
    assert str(LAT).encode() not in files(db)


# ── 5. The relay's copy ─────────────────────────────────────────────

def test_ingest_is_asked_after_everything_here_is_deleted(neuron, parts, server, browser):
    server.relay = parts
    world(neuron.networkDB)
    assert wipe(browser).get_json() == {'success': True, 'relay_replaced': True}
    assert server.asked == ['https://ingest.test/wipe']
    assert server.seen == [(NOTHING, [sorted(PHONE_KEYS)])]     # deleted here, the own relay's events too, then asked


def test_a_wipe_with_nothing_left_here_still_asks(neuron, parts, server, browser):
    world(neuron.networkDB)
    server.raises = requests.ConnectionError('down')
    assert wipe(browser).get_json() == {'success': True, 'relay_replaced': False}
    assert held(neuron.networkDB) == NOTHING
    server.raises = None
    assert wipe(browser).get_json() == {'success': True, 'relay_replaced': True}
    assert len(server.asked) == 2 and browser.get('/api/my-life').get_json()['phone'] is True   # the button is there


@pytest.mark.parametrize('answer', [
    {'raises': requests.ConnectionError('down')},       # not reached
    {'raises': requests.Timeout('slow')},
    {'status': 404},                                    # an Ingest with no such route yet
    {'status': 503},                                    # the relay did not take it
    {'streams': []},                                    # it does not know the stream this neuron has from it
    {'streams': None},
], ids=['not-reached', 'timeout', 'no-route', 'relay-no', 'not-its-stream', 'not-an-answer'])
def test_the_relays_copy_is_said_to_be_still_there(neuron, parts, server, browser, answer):
    world(neuron.networkDB)
    for name, value in answer.items():
        setattr(server, name, value)
    r = wipe(browser)
    assert r.status_code == 200 and r.get_json() == {'success': True, 'relay_replaced': False}
    assert held(neuron.networkDB) == NOTHING                    # wiped here all the same


def test_a_neuron_whose_network_never_started_says_the_relays_copy_is_still_there(neuron, parts, server, browser):
    world(neuron.networkDB)
    del neuron._networkSecretHex
    assert wipe(browser).get_json() == {'success': True, 'relay_replaced': False} and server.asked == []


def test_nothing_is_asked_of_ingest_when_the_wipe_here_did_not_finish(neuron, parts, server, browser):
    world(neuron.networkDB)
    neuron.aiengine, neuron.ensureEngine = None, lambda: None
    assert wipe(browser).status_code == 500 and server.asked == []


# The own relay's restart drops Ingest's connection to it, and the first
# publish after that can time out while Ingest reconnects.

@pytest.mark.parametrize('restarted, back, replaced, asks, waits', [
    (True, True, True, 2, [3]),         # the second ask gets through
    (True, False, False, 2, [3]),       # two asks and no more
    (False, True, False, 1, []),        # no relay restarted: one ask, no wait
])
def test_ingest_is_asked_once_more_when_the_own_relay_was_restarted(
        neuron, parts, server, browser, monkeypatch, restarted, back, replaced, asks, waits):
    world(neuron.networkDB)
    server.raises, waited = requests.Timeout('slow'), []

    def sleep(seconds):
        waited.append(seconds)
        if back:
            server.raises = None
    monkeypatch.setattr(holding, 'time', SimpleNamespace(time=lambda: NOW, sleep=sleep))
    monkeypatch.setattr(parts, 'delete_events', lambda keys: restarted)
    assert wipe(browser).get_json() == {'success': True, 'relay_replaced': replaced}
    assert len(server.asked) == asks and waited == waits


# ── 6. New code, for a lost phone ───────────────────────────────────

NEW_CODE_SAID = 'Phones set up before are cut off'


def test_a_new_code_says_whether_the_older_ones_are_cut_off(neuron, server, browser, monkeypatch):
    """Ingest retires the older codes only once it has heard of the new one: the route tells it at once and says."""
    neuron.ingestMakeCode = lambda: ingest.make_code(neuron.networkDB, neuron._networkSecretHex)
    asked, status = [], [200]

    def directory(url, data=None, headers=None, timeout=None):
        asked.append((url, json.loads(data)))
        if status[0] is None:
            raise requests.ConnectionError('down')
        return SimpleNamespace(status_code=status[0], json=lambda: {'ingest': 'a' * 64, 'relay': RELAY, 'streams': []})

    monkeypatch.setattr(ingest.requests, 'post', directory)
    for answer, cut_off in ((200, True), (503, False), (None, False)):
        status[0] = answer
        r = browser.post('/api/ingest/code/new')
        assert r.status_code == 200 and r.get_json()['cut_off'] is cut_off, answer
        assert asked[-1] == ('https://ingest.test/directory', {'counter': ingest.counter(neuron.networkDB)})


def test_a_lost_phone_is_cut_off_from_my_life_itself(browser):
    page = browser.get('/my-life').get_data(as_text=True)
    block = page[page.index('id="phoneBlock"'):page.index('id="wipeBtn"')]
    press = re.escape("satoriNewCode(this, document.getElementById('newCodeSaid'), '/p2p#show-my-code')")
    assert re.search(r'<button[^>]*onclick="' + press + r'"[^>]*>(?:(?!</button>).)*New code\s*</button>\s*'
                     r'<div id="newCodeSaid"', block, re.S)
    assert 'href="/p2p"' not in block                          # nothing to hunt for on another page


@pytest.mark.skipif(shutil.which('node') is None, reason="no node here to run the page's function")
@pytest.mark.parametrize('path', ['/p2p', '/my-life'])
def test_new_code_asks_first_and_answers_under_its_button(browser, path):
    page = browser.get(path).get_data(as_text=True)
    assert page.count("'/api/ingest/code/new'") == 1                  # one place makes one, asked first
    made = '({ok: true, json: async () => ({username: "u", cut_off: true})})'
    for yes, answer, said, kind, username in (
            ('false', made, None, None, None),
            ('true', made, NEW_CODE_SAID, 'success', 'u'),
            ('true', '({ok: true, json: async () => ({username: "u", cut_off: false})})',
             'The new code is made, but our server did not take it yet, so phones set up before are not cut off. '
             'This neuron keeps telling it.', 'warning', 'u'),
            ('true', '({ok: false, json: async () => ({error: "The network is not running yet."})})',
             'The network is not running yet.', 'danger', None),
            ('true', 'Promise.reject("gone")',
             'No answer from the neuron: the new code may not have been made. Press New code again.', 'danger', None)):
        script = f'''const asked = [], posted = [], during = [];
            const confirm = (question) => (asked.push(question), {yes});
            const area = {{line: null, replaceChildren(line) {{ this.line = line; }}, scrollIntoView() {{}}}};
            const document = {{createElement: () => ({{}})}};
            const button = {{}};
            const fetch = async (url, o) => {{ posted.push([url, o.method]); during.push(button.disabled); return {answer}; }};
            {function_source(page, 'satoriNewCode')}
            satoriNewCode(button, area).then((data) => console.log(JSON.stringify([asked, posted, during,
                area.line && area.line.textContent, area.line && area.line.className, data && data.username,
                button.disabled])));'''
        done = subprocess.run(['node', '-e', script], capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, done.stderr
        asked, posted, during, text, classes, got, disabled = json.loads(done.stdout)
        assert asked == ['Make a new code? It cuts off every phone set up before, and each has to be set up again.']
        if yes == 'false':
            assert (posted, text, got) == ([], None, None)
            continue
        assert posted == [['/api/ingest/code/new', 'POST']] and during == [True] and disabled is False
        assert (text, got) == (said, username) and f'alert-{kind}' in classes


@pytest.mark.skipif(shutil.which('node') is None, reason="no node here to run the page's function")
def test_my_lifes_new_code_leads_to_where_a_phone_is_set_up(browser):
    """The code is under Pub/Sub, 'Show my code', which a walker would not have guessed."""
    page = browser.get('/my-life').get_data(as_text=True)
    [press] = re.findall(r'onclick="(satoriNewCode\([^"]*)"', page)
    for answer, leads in (('({ok: true, json: async () => ({cut_off: true})})', True),
                          ('({ok: true, json: async () => ({cut_off: false})})', True),
                          ('({ok: false, json: async () => ({error: "no"})})', False),
                          ('Promise.reject("gone")', False)):
        script = f'''const confirm = () => true;
            const area = {{line: null, replaceChildren(line) {{ this.line = line; }}, scrollIntoView() {{}}}};
            const document = {{getElementById: () => area,
                createElement: () => ({{kids: [], append(...more) {{ this.kids.push(...more); }}}})}};
            const fetch = async () => {answer};
            {function_source(page, 'satoriNewCode')}
            (function () {{ return {press}; }}).call({{}}).then(() =>
                console.log(JSON.stringify(area.line.kids.map((a) => [a.textContent, a.href]))));'''
        done = subprocess.run(['node', '-e', script], capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, done.stderr
        assert json.loads(done.stdout) == ([['Set up your phone', '/p2p#show-my-code']] if leads else []), answer


@pytest.mark.skipif(shutil.which('node') is None, reason="no node here to run the page's function")
def test_that_link_lands_on_pub_sub_with_show_my_code_open(browser):
    page = browser.get('/p2p').get_data(as_text=True)
    assert re.search(r"if \(pageMode === 'p2p'\) \{[^}]*openShowMyCode\(\);", page)          # asked as the page loads
    for came_by, opened in (('#show-my-code', [True, 'ingestPanel']), ('', [])):
        script = f'''const did = [], location = {{hash: '{came_by}'}};
            const toggleIngestPanel = (show) => did.push(show);
            const document = {{getElementById: (id) => ({{scrollIntoView: () => did.push(id)}})}};
            {function_source(page, 'openShowMyCode')}
            openShowMyCode(); console.log(JSON.stringify(did));'''
        done = subprocess.run(['node', '-e', script], capture_output=True, text=True, timeout=60)
        assert json.loads(done.stdout) == opened, done.stderr


@pytest.mark.skipif(shutil.which('node') is None, reason="no node here to run the page's function")
def test_the_dashboards_new_code_answers_under_its_button_and_shows_the_code_made(browser):
    page = browser.get('/p2p').get_data(as_text=True)
    assert re.search(r'id="ingestNewBtn"[^>]*>New code</button>(?:(?!</div>).)*</div>\s*<div id="ingestNewSaid"',
                     page, re.S)
    for answer, filled in (('{username: "u"}', ['u']), ('null', [])):
        script = f'''const filled = [], asked = [];
            const document = {{getElementById: (id) => id}};
            const satoriNewCode = async (button, area) => (asked.push([button, area]), {answer});
            const fillIngestCode = (data) => filled.push(data.username);
            {function_source(page, 'newIngestCode')}
            newIngestCode('the button').then(() => console.log(JSON.stringify([asked, filled])));'''
        done = subprocess.run(['node', '-e', script], capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, done.stderr
        assert json.loads(done.stdout) == [[['the button', 'ingestNewSaid']], filled]


@pytest.mark.parametrize('kind', ['success', 'warning', 'danger'])
def test_an_answer_under_a_button_can_be_read_on_a_light_page(kind):
    """The alerts' own colours are the dark page's: on the light one they are pale on pale."""
    found = re.search(r'\[data-theme="light"\] \.alert-' + kind + r'\b[^{]*\{\s*color: #([0-9a-f]{6});',
                      (TEMPLATES / 'base.html').read_text())
    assert found
    linear = (c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
              for c in (int(found[1][i:i + 2], 16) / 255 for i in (0, 2, 4)))
    luminance = sum(w * c for w, c in zip((0.2126, 0.7152, 0.0722), linear))
    assert 1.05 / (luminance + 0.05) >= 4.5                    # WCAG's ratio for small text, against white


CHROME = shutil.which('google-chrome') or shutil.which('chromium')
# What Bootstrap and the icon font give the bar, stood in for: the test loads nothing from outside.
STAND_INS = ('<style>*{box-sizing:border-box} body{margin:0} .d-none,.dropdown-menu{display:none}'
             ' .material-icons{display:inline-block;width:1em;overflow:hidden;white-space:nowrap}</style>')
MEASURE = """<script>onload = () => {
    const page = document.querySelector('iframe').contentDocument;
    const box = (s) => page.querySelector(s).getBoundingClientRect();
    const nav = box('.satori-navbar'), pill = page.querySelector('.satori-nav-pill'), row = box('.satori-nav-pill');
    const items = [...pill.querySelectorAll('.snp-item')].map((a) => a.getBoundingClientRect());
    document.body.dataset.found = [items.length,
        items.filter((r) => r.left >= row.left && r.right <= row.right + 0.5 && r.right <= nav.right).length,
        pill.scrollWidth - pill.clientWidth, row.bottom <= nav.bottom,
        Math.abs((row.left - nav.left) - (nav.right - row.right)) < 1].join(' ');
};</script>"""


@pytest.mark.skipif(CHROME is None, reason='no Chrome here to lay the page out')
@pytest.mark.parametrize('glass', ['', 'glass-nav'])
@pytest.mark.parametrize('width', [360, 411, 641, 768, 991])
def test_on_a_phone_every_pages_icon_in_the_top_bar_is_whole_with_no_swipe(browser, tmp_path, width, glass):
    """A walker did not find My life: its icon was a sliver at the edge of a row that had to be guessed to swipe.
    A phone held sideways and a small tablet are under 992 too."""
    html = browser.get('/my-life').get_data(as_text=True)
    bar = (f'<!DOCTYPE html><html class="{glass}">{STAND_INS}' + ''.join(re.findall(r'<style>.*?</style>', html, re.S))
           + re.search(r'<nav class="satori-navbar">.*?</nav>', html, re.S)[0])
    at = tmp_path / 'bar.html'
    at.write_text(f'<body><iframe style="width:{width}px;border:0" srcdoc="{escape(bar)}"></iframe>{MEASURE}')
    done = subprocess.run([CHROME, '--headless', '--no-sandbox', '--disable-gpu', f'--user-data-dir={tmp_path}/chrome',
                           '--dump-dom', at.as_uri()], capture_output=True, text=True, timeout=60)
    found = re.search(r'data-found="([^"]*)"', done.stdout)
    assert found, done.stderr
    # the pages, those whole, the pixels left to swipe, the row inside the bar, and as far from one side as the other
    assert found[1] == '8 8 0 true true'
