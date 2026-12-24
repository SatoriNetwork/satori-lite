"""Your phone's location on My life: how to stop it, Download it, Wipe it (satorineuron/places/holding.py).

Through the real routes on a real NetworkDB. The engine and the neuron's own relay are recorded stand-ins here; what
they do is in tests/engine/test_forget_stream.py and tests/test_relay_manager.py.
"""
import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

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


def held(db, providers_and_streams=None):
    """Every row of observations and predictions of the phone's streams, or of the others."""
    mine = "(provider_pubkey IN ('pub_ingest', 'pub_ingest_old') OR stream_name LIKE '%km-per-day')"
    where = mine if providers_and_streams != 'others' else f'NOT {mine}'
    conn = db._get_conn()
    return {t: [tuple(r) for r in conn.execute(f'SELECT * FROM {t} WHERE {where} ORDER BY id')]
            for t in ('observations', 'predictions')}


NOTHING = {'observations': [], 'predictions': []}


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
            'Deletes them from this neuron. A relay keeps each phone\'s newest point, encrypted so only this neuron and '
            'our server can read it, until a newer one replaces it.'):
        assert sentence in re.sub(r' ([,.])', r'\1', said).replace('&gt;', '>')
    page = browser.get('/my-life').get_data(as_text=True)
    assert ('Wipe all phone location from this neuron? This cannot be undone. A phone still sending goes on adding '
            'points.') in page
    assert re.search(r'id="phoneBlock"[^>]*display: none', page)
    assert re.search(r'<a[^>]*href="/p2p"[^>]*>New code</a>', page)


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
    world(db)
    db.set_meta('place_names', json.dumps([{'lat': LAT, 'lon': -0.1, 'name': 'Renamed since'}]))
    assert PLACE.encode() in files(db) and str(LAT).encode() in files(db)      # there to be deleted
    r = wipe(browser)
    assert r.status_code == 200 and r.get_json() == {'success': True}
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
    assert not point(db, LOC, INGEST, mark) and point(db, LOC, INGEST, mark + 1)
    assert wipe(browser).status_code == 200                    # a second wipe never lowers the mark
    assert not point(db, LOC, INGEST, mark)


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

    before, others = kept(), held(db, 'others')
    assert others['observations'] and others['predictions']
    assert wipe(browser).status_code == 200
    assert kept() == before and held(db, 'others') == others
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
    assert wipe(browser).get_json() == {'success': True}
    assert held(again) == NOTHING and parts.forgotten and parts.relay
    assert str(LAT).encode() not in files(again) and PLACE.encode() not in files(again)


@pytest.mark.parametrize('part, error, said', [
    ('forget', RuntimeError('the model is stuck'), 'the model is stuck'),
    ('delete_events', RuntimeError('strfry said no'), 'strfry said no'),
    ('scrub', sqlite3.OperationalError('database or disk is full'), 'disk is short')])
def test_a_part_that_fails_is_said_and_never_wiped(neuron, parts, browser, monkeypatch, part, error, said):
    world(neuron.networkDB)

    def fail(*a, **k):
        raise error

    monkeypatch.setattr(NetworkDB if part == 'scrub' else parts, part, fail)
    r = wipe(browser)
    assert r.status_code == 500 and 'success' not in r.get_json()
    assert r.get_json()['error'].startswith('Not wiped: ') and said in r.get_json()['error']
    assert r.get_json()['error'].endswith('Press Wipe again.')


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
