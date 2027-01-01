"""Derived streams, sitting 2: storage. The tables, the observed_at index and an old database, the NetworkDB methods,
making a derived stream (with the owner's zone it takes) and its privacy, and the Series that reads stored points.

The rules are in docs/derived-streams.md ("Tables", "Privacy", "Time zone").
"""
import importlib
import json
import sqlite3
from unittest import mock

import pytest

from satorineuron import derived
from satorineuron.network_db import NetworkDB

ME = 'me-pubkey'  # this neuron's own key
INGEST = 'ingest-pubkey'
OTHER = 'other-pubkey'
LOC = 'owntracks-ab-location'
LOC2 = 'owntracks-cd-location'
KM = 'owntracks-ab-km-per-day'
RELAY = 'wss://relay.example'


@pytest.fixture
def db(tmp_path):
    return NetworkDB(str(tmp_path / 'network.db'))


def subscribe(db, name=LOC, provider=INGEST, privacy='private'):
    db.subscribe({'stream_name': name, 'nostr_pubkey': provider, 'privacy': privacy}, RELAY)


def inp(name=LOC, provider=INGEST):
    return {'stream_name': name, 'provider_pubkey': provider}


def make(db, stream=KM, inputs=None, params=None, tz_from='set', **kw):
    """A derived row made straight through the db (no registry): the storage under test."""
    return db.add_derived(stream, 'km_moved', inputs or [inp()], params or {}, tz_from, ME, **kw)


def envelope(stream, t, value, seq=None):
    return json.dumps({'stream_name': stream, 'timestamp': t, 'value': value, 'seq_num': seq or t})


def put(db, stream, t, value, provider=INGEST, seq=None):
    """A point as ingest stores it: seq_num = observed_at = its time."""
    assert db.save_observation(stream, provider, envelope(stream, t, value, seq), None, seq or t, t)


def pub_privacy(db, name):
    return next(p['privacy'] for p in db.get_all_publications() if p['stream_name'] == name)


# ── The tables, the index, an old database ───────────────────────────────────


class TestTables:

    def test_a_new_database_has_the_derived_tables(self, db):
        tables = {r[0] for r in db._get_conn().execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {'derived_streams', 'derived_inputs'} <= tables

    def test_the_observed_at_index_is_on_stream_provider_and_observed_at(self, db):
        columns = [r[2] for r in db._get_conn().execute("PRAGMA index_info(idx_obs_observed)")]
        assert columns == ['stream_name', 'provider_pubkey', 'observed_at']

    @pytest.mark.parametrize('shape', ['between', 'before', 'after'])
    def test_each_read_of_points_goes_through_the_observed_at_index(self, db, shape):
        """A backfill of N days reads the stream N times: no read may scan it."""
        put(db, LOC, 1000, {'lat': 1})
        statements = []
        conn = db._get_conn()
        conn.set_trace_callback(statements.append)
        try:
            if shape == 'between':
                db.observed_range(LOC, INGEST, lo=500, hi=2000)
            elif shape == 'before':
                db.observed_range(LOC, INGEST, hi=2000, newest_first=True, limit=20)
            else:
                db.observed_range(LOC, INGEST, lo=500, limit=1)
        finally:
            conn.set_trace_callback(None)
        selects = [s for s in statements if s.lstrip().upper().startswith('SELECT')]
        assert selects, 'the read ran a SELECT'
        for sql in selects:
            plan = ' '.join(r[3] for r in conn.execute('EXPLAIN QUERY PLAN ' + sql))
            assert 'idx_obs_observed' in plan, plan
            assert 'SCAN' not in plan, plan

    def test_an_old_database_gets_the_tables_and_the_index_and_keeps_its_rows(self, tmp_path):
        path = str(tmp_path / 'old.db')
        first = NetworkDB(path)
        subscribe(first, privacy='public')
        first.add_publication('own', privacy='private')
        put(first, LOC, 1000, {'lat': 1})
        conn = first._get_conn()  # the database as the release before this one left it
        conn.execute('DROP INDEX idx_obs_observed')
        conn.execute('DROP TABLE derived_inputs')
        conn.execute('DROP TABLE derived_streams')
        conn.commit()
        conn.close()
        first._local.conn = None

        now = NetworkDB(path)
        c = now._get_conn()
        names = {r[0] for r in c.execute("SELECT name FROM sqlite_master")}
        assert {'derived_streams', 'derived_inputs', 'idx_obs_observed'} <= names
        assert len(now.get_active()) == 1 and now.is_private_publication('own')
        assert len(now.get_observations(LOC, INGEST)) == 1
        assert now.get_all_derived() == []

    def test_a_database_from_before_observed_at_existed_still_opens_and_is_indexed(self, tmp_path):
        """The index needs observed_at, which an older migration adds: the index comes after it."""
        path = str(tmp_path / 'older.db')
        raw = sqlite3.connect(path)
        raw.execute("""CREATE TABLE observations (
            id INTEGER PRIMARY KEY AUTOINCREMENT, stream_name TEXT NOT NULL, provider_pubkey TEXT NOT NULL,
            received_at INTEGER NOT NULL, value TEXT, event_id TEXT)""")
        raw.execute("INSERT INTO observations (stream_name, provider_pubkey, received_at, value, event_id)"
                    " VALUES ('s', 'p', 0, 'v', 'e0')")
        raw.commit()
        raw.close()
        now = NetworkDB(path)
        columns = [r[2] for r in now._get_conn().execute("PRAGMA index_info(idx_obs_observed)")]
        assert columns == ['stream_name', 'provider_pubkey', 'observed_at']
        assert len(now.get_observations('s', 'p')) == 1

    def test_opening_again_keeps_a_derived_row(self, tmp_path):
        path = str(tmp_path / 'again.db')
        make(NetworkDB(path))
        again = NetworkDB(path)
        assert [r['stream_name'] for r in again.get_all_derived()] == [KM]


# ── The NetworkDB methods ────────────────────────────────────────────────────


class TestRows:

    def test_a_row_reads_back_with_its_inputs_params_and_defaults(self, db):
        make(db, params={'tz': 'Europe/London', 'acc_max_m': 50}, tz_from='set')
        row = db.get_derived(KM)
        assert row['stream_name'] == KM and row['transform'] == 'km_moved' and row['trigger'] == 'day'
        assert row['params'] == {'tz': 'Europe/London', 'acc_max_m': 50}  # parsed, not a JSON string
        assert row['tz_from'] == 'set'
        assert row['cursor'] is None and row['active'] == 1
        assert row['inputs'] == [inp()]
        assert isinstance(row['created_at'], int)

    def test_a_row_that_does_not_exist_is_none(self, db):
        assert db.get_derived('nope') is None

    def test_inputs_come_back_in_position_order(self, db):
        a, b, c = inp('a', 'p1'), inp('b', 'p2'), inp('c', 'p1')
        make(db, inputs=[b, c, a])
        assert db.get_derived(KM)['inputs'] == [b, c, a]

    def test_active_and_all(self, db):
        make(db)
        make(db, 'other-km', inputs=[inp(LOC2)])
        db.remove_derived('other-km')
        assert [r['stream_name'] for r in db.get_active_derived()] == [KM]
        assert sorted(r['stream_name'] for r in db.get_all_derived()) == sorted([KM, 'other-km'])
        assert all('inputs' in r for r in db.get_all_derived())

    def test_the_cursor_is_set_and_read(self, db):
        make(db)
        db.set_derived_cursor(KM, 1_700_000_000)
        assert db.get_derived(KM)['cursor'] == 1_700_000_000

    def test_params_are_replaced_and_tz_from_only_when_given(self, db):
        make(db, params={'tz': 'UTC'}, tz_from='default')
        db.set_derived_params(KM, {'acc_max_m': 60})
        row = db.get_derived(KM)
        assert row['params'] == {'acc_max_m': 60} and row['tz_from'] == 'default'
        db.set_derived_params(KM, {'tz': 'Asia/Kolkata'}, tz_from='set')
        row = db.get_derived(KM)
        assert row['params'] == {'tz': 'Asia/Kolkata'} and row['tz_from'] == 'set'

    def test_params_change_leaves_the_cursor(self, db):
        make(db)
        db.set_derived_cursor(KM, 5)
        db.set_derived_params(KM, {'tz': 'Asia/Kolkata'}, tz_from='set')
        assert db.get_derived(KM)['cursor'] == 5

    def test_remove_is_a_soft_delete_that_keeps_the_row_and_its_cursor(self, db):
        make(db)
        db.set_derived_cursor(KM, 7)
        db.remove_derived(KM)
        row = db.get_derived(KM)
        assert row['active'] == 0 and row['cursor'] == 7

    def test_a_create_after_a_delete_reactivates_the_row_with_its_cursor(self, db):
        first = make(db)
        db.set_derived_cursor(KM, 7)
        created = db.get_derived(KM)['created_at']
        db.remove_derived(KM)
        again = make(db, inputs=[inp(LOC2)], params={'acc_max_m': 40})
        row = db.get_derived(KM)
        assert again == first and len(db.get_all_derived()) == 1
        assert row['active'] == 1 and row['cursor'] == 7 and row['created_at'] == created
        assert row['params'] == {'acc_max_m': 40} and row['inputs'] == [inp(LOC2)]

    def test_has_round_is_per_stream_and_provider(self, db):
        db.save_observation(KM, ME, 'v', None, 1, 100, 100)
        assert db.has_round(KM, ME, 100)
        assert not db.has_round(KM, ME, 101)
        assert not db.has_round(KM, OTHER, 100)
        assert not db.has_round('other', ME, 100)


# ── Reading points ───────────────────────────────────────────────────────────


class TestObservedRange:

    def test_between_is_half_open_and_oldest_first(self, db):
        for t in (100, 200, 300, 400):
            put(db, LOC, t, {'n': t})
        got = db.observed_range(LOC, INGEST, lo=200, hi=400)
        assert [t for t, _ in got] == [200, 300]

    def test_before_is_strictly_before_and_newest_first_and_limited(self, db):
        for t in (100, 200, 300, 400):
            put(db, LOC, t, {'n': t})
        got = db.observed_range(LOC, INGEST, hi=300, newest_first=True, limit=5)
        assert [t for t, _ in got] == [200, 100]
        assert [t for t, _ in db.observed_range(LOC, INGEST, hi=300, newest_first=True, limit=1)] == [200]

    def test_after_is_at_or_after_and_oldest_first_and_limited(self, db):
        for t in (100, 200, 300, 400):
            put(db, LOC, t, {'n': t})
        assert [t for t, _ in db.observed_range(LOC, INGEST, lo=200, limit=2)] == [200, 300]
        assert [t for t, _ in db.observed_range(LOC, INGEST, lo=401, limit=2)] == []

    def test_other_streams_providers_and_unknown_times_are_not_read(self, db):
        put(db, LOC, 100, {'n': 1})
        put(db, LOC2, 100, {'n': 2})
        put(db, LOC, 100, {'n': 3}, provider=OTHER)
        db.save_observation(LOC, INGEST, envelope(LOC, 0, {'n': 4}), None, 999, None)  # no observed_at
        got = db.observed_range(LOC, INGEST)
        assert len(got) == 1 and json.loads(got[0][1])['value'] == {'n': 1}

    def test_two_points_in_one_second_come_in_the_order_they_were_stored(self, db):
        db.save_observation(LOC, INGEST, envelope(LOC, 100, {'n': 1}), None, 1, 100)
        db.save_observation(LOC, INGEST, envelope(LOC, 100, {'n': 2}), None, 2, 100)
        assert [json.loads(v)['value']['n'] for _, v in db.observed_range(LOC, INGEST, lo=100, hi=101)] == [1, 2]


class TestDbSeries:

    def test_points_before_and_after_are_the_series_a_transform_reads(self, db):
        for t in (100, 200, 300, 400):
            put(db, LOC, t, {'n': t})
        s = derived.DbSeries(db, LOC, INGEST)
        assert s.points(200, 400) == [(200, {'n': 200}), (300, {'n': 300})]
        assert s.before(300, 5) == [(200, {'n': 200}), (100, {'n': 100})]
        assert s.before(300, 1) == [(200, {'n': 200})]
        assert s.after(300, 1) == [(300, {'n': 300})]
        assert s.after(300, 5) == [(300, {'n': 300}), (400, {'n': 400})]
        assert s.before(100) == [] and s.after(401) == []

    def test_before_defaults_to_twenty_and_after_to_one(self, db):
        for t in range(1, 31):
            put(db, LOC, t, {'n': t})
        s = derived.DbSeries(db, LOC, INGEST)
        assert len(s.before(31)) == 20 and len(s.after(1)) == 1

    def test_a_value_that_cannot_be_read_is_still_a_point_with_no_value(self, db):
        """It is counted (a page of the series stays a page) and a transform ignores it."""
        db.save_observation(LOC, INGEST, 'not json', None, 1, 100)
        db.save_observation(LOC, INGEST, json.dumps({'no': 'value key'}), None, 2, 200)
        db.save_observation(LOC, INGEST, None, None, 3, 300)
        s = derived.DbSeries(db, LOC, INGEST)
        assert s.points(0, 1000) == [(100, None), (200, None), (300, None)]


# ── The owner's zone, and what a derived stream takes at creation ────────────


class TestOwnerZone:

    def test_none_until_it_is_set(self, db):
        assert derived.owner_tz(db) is None

    def test_it_is_kept_and_survives_a_reopen(self, tmp_path):
        path = str(tmp_path / 'z.db')
        derived.set_owner_tz(NetworkDB(path), 'Europe/London')
        assert derived.owner_tz(NetworkDB(path)) == 'Europe/London'

    def test_it_can_change(self, db):
        derived.set_owner_tz(db, 'Europe/London')
        derived.set_owner_tz(db, 'Asia/Kolkata')
        assert derived.owner_tz(db) == 'Asia/Kolkata'

    @pytest.mark.parametrize('bad', ['', 'Mars/Olympus', '../etc/passwd', None, 5])
    def test_a_name_that_is_no_zone_is_refused_and_changes_nothing(self, db, bad):
        derived.set_owner_tz(db, 'Europe/London')
        with pytest.raises(ValueError):
            derived.set_owner_tz(db, bad)
        assert derived.owner_tz(db) == 'Europe/London'


class TestCreate:

    @pytest.fixture(autouse=True)
    def _subscribed(self, db):
        subscribe(db)

    def test_it_makes_the_row_the_output_and_its_prediction_stream(self, db):
        derived.create(db, 'km_moved', [inp()], ME, KM)
        row = db.get_derived(KM)
        assert row['transform'] == 'km_moved' and row['trigger'] == 'day' and row['inputs'] == [inp()]
        assert row['cursor'] is None and row['active'] == 1
        pubs = {p['stream_name']: p for p in db.get_active_publications()}
        assert set(pubs) == {KM, KM + '_pred'}
        assert not pubs[KM]['source_stream_name'], 'a derivation is not a prediction: it has no source columns'
        assert pubs[KM + '_pred']['source_stream_name'] == KM
        assert pubs[KM + '_pred']['source_provider_pubkey'] == ME
        assert db.is_predicting(KM, ME)
        assert not db.is_predicting(LOC, INGEST), 'the raw stream is not predicted by this'

    def test_the_output_counts_once_against_the_cap(self, db):
        derived.create(db, 'km_moved', [inp()], ME, KM)
        assert db.count_active_user_publications() == 1

    def test_it_takes_the_owners_zone(self, db):
        derived.set_owner_tz(db, 'Europe/London')
        derived.create(db, 'km_moved', [inp()], ME, KM)
        row = db.get_derived(KM)
        assert row['params'] == {'tz': 'Europe/London'} and row['tz_from'] == 'set'

    def test_the_owners_zone_changing_later_does_not_move_a_made_stream(self, db):
        derived.set_owner_tz(db, 'Europe/London')
        derived.create(db, 'km_moved', [inp()], ME, KM)
        derived.set_owner_tz(db, 'Asia/Kolkata')
        assert db.get_derived(KM)['params'] == {'tz': 'Europe/London'}

    def test_with_no_zone_known_it_is_utc_and_says_it_is_a_default(self, db):
        derived.create(db, 'km_moved', [inp()], ME, KM)
        row = db.get_derived(KM)
        assert 'tz' not in row['params'] and row['tz_from'] == 'default'
        assert derived.validate('km_moved', 1, row['params'])['tz'] == 'UTC'

    def test_an_owners_zone_of_utc_is_a_zone_that_was_set(self, db):
        derived.set_owner_tz(db, 'UTC')
        derived.create(db, 'km_moved', [inp()], ME, KM)
        row = db.get_derived(KM)
        assert row['params'] == {} and row['tz_from'] == 'set'

    def test_a_tz_given_wins_over_the_owners_and_is_a_zone_that_was_set(self, db):
        derived.set_owner_tz(db, 'Europe/London')
        derived.create(db, 'km_moved', [inp()], ME, KM, params={'tz': 'Asia/Kolkata'})
        row = db.get_derived(KM)
        assert row['params'] == {'tz': 'Asia/Kolkata'} and row['tz_from'] == 'set'
        assert derived.owner_tz(db) == 'Europe/London'

    def test_a_tz_given_with_no_owner_zone_is_set(self, db):
        derived.create(db, 'km_moved', [inp()], ME, KM, params={'tz': 'Asia/Kolkata'})
        assert db.get_derived(KM)['tz_from'] == 'set'

    def test_only_what_differs_from_the_defaults_is_stored(self, db):
        derived.set_owner_tz(db, 'Europe/London')
        derived.create(db, 'km_moved', [inp()], ME, KM, params={'acc_max_m': 50, 'quiet_days': 3})
        assert db.get_derived(KM)['params'] == {'tz': 'Europe/London', 'acc_max_m': 50}

    @pytest.mark.parametrize('kw', [
        {'params': {'tz': 'Mars/Olympus'}},
        {'params': {'nope': 1}},
        {'params': {'acc_max_m': -1}},
    ])
    def test_bad_params_make_nothing(self, db, kw):
        with pytest.raises(ValueError):
            derived.create(db, 'km_moved', [inp()], ME, KM, **kw)
        assert db.get_all_derived() == [] and db.get_all_publications() == []

    def test_the_wrong_number_of_inputs_makes_nothing(self, db):
        with pytest.raises(ValueError):
            derived.create(db, 'km_moved', [inp(), inp(LOC2)], ME, KM)
        with pytest.raises(ValueError):
            derived.create(db, 'km_moved', [], ME, KM)
        assert db.get_all_derived() == [] and db.get_all_publications() == []

    def test_an_unknown_transform_makes_nothing(self, db):
        with pytest.raises(ValueError):
            derived.create(db, 'no_such', [inp()], ME, KM)
        assert db.get_all_derived() == [] and db.get_all_publications() == []

    def test_it_stores_the_name_and_description_on_the_output(self, db):
        derived.create(db, 'km_moved', [inp()], ME, KM, name='Km per day', description='how far')
        pub = next(p for p in db.get_active_publications() if p['stream_name'] == KM)
        assert pub['name'] == 'Km per day' and pub['description'] == 'how far'
        assert pub['cadence_seconds'] == 86400


# ── Privacy ──────────────────────────────────────────────────────────────────


class TestUpdate:
    """derived.update: the params of a derived stream, for the windows to come."""

    @pytest.fixture(autouse=True)
    def _made(self, db):
        subscribe(db)
        derived.create(db, 'km_moved', [inp()], ME, KM)

    def test_the_params_given_are_laid_over_the_stored_ones_and_the_cursor_stays(self, db):
        db.set_derived_cursor(KM, 1765065600)
        db.set_derived_params(KM, {'acc_max_m': 50}, 'default')
        row = derived.update(db, KM, {'quiet_days': 5})
        assert (row['params'], row['cursor']) == ({'acc_max_m': 50, 'quiet_days': 5}, 1765065600)
        assert db.get_derived(KM) == row

    def test_a_zone_given_is_the_persons_whatever_it_is(self, db):
        assert derived.update(db, KM, {'tz': 'Asia/Kolkata'})['tz_from'] == 'set'
        db.set_derived_params(KM, {}, 'default')
        row = derived.update(db, KM, {'tz': 'UTC'})
        assert (row['params'], row['tz_from']) == ({}, 'set'), 'UTC is the default, so it is not stored'

    def test_another_param_leaves_where_the_zone_came_from(self, db):
        assert derived.update(db, KM, {'acc_max_m': 50})['tz_from'] == 'default'
        db.set_derived_params(KM, {'tz': 'Asia/Kolkata'}, 'set')
        assert derived.update(db, KM, {'acc_max_m': 60})['tz_from'] == 'set'

    def test_a_param_given_its_default_is_not_stored(self, db):
        derived.update(db, KM, {'acc_max_m': 50})
        assert derived.update(db, KM, {'acc_max_m': 100})['params'] == {}

    def test_what_was_published_stays(self, db):
        put(db, KM, 1764979200, 3.5, provider=ME)
        before = (db.get_observations(KM, ME), db.get_all_publications())
        derived.update(db, KM, {'tz': 'Europe/London'})
        assert (db.get_observations(KM, ME), db.get_all_publications()) == before

    @pytest.mark.parametrize('bad', [
        {'tz': 'Mars/Olympus'}, {'tz': ''}, {'tz': 5}, {'tz': None}, {'nope': 1}, {'acc_max_m': -1},
        {'acc_max_m': 'many'}, {'quiet_days': 0}, {'min_move_m': -1}])
    def test_a_param_that_does_not_validate_is_a_value_error_and_nothing_changes(self, db, bad):
        db.set_derived_params(KM, {'acc_max_m': 50}, 'default')
        before = db.get_derived(KM)
        with pytest.raises(ValueError):
            derived.update(db, KM, bad)
        assert db.get_derived(KM) == before

    @pytest.mark.parametrize('bad', [None, [], ['tz'], 'UTC', 5])
    def test_params_that_are_no_object_are_a_value_error(self, db, bad):
        with pytest.raises(ValueError):
            derived.update(db, KM, bad)

    def test_a_stream_that_is_not_derived_or_was_deleted_is_a_lookup_error(self, db):
        db.add_publication('by-hand')
        for name in ('by-hand', 'nothing'):
            with pytest.raises(LookupError):
                derived.update(db, name, {'tz': 'UTC'})
        db.remove_derived(KM)
        with pytest.raises(LookupError):
            derived.update(db, KM, {'tz': 'Asia/Kolkata'})
        assert db.get_derived(KM)['params'] == {}


class TestOwnerZoneFollows:
    """derived.set_owner_tz also moves the streams that never knew a zone."""

    @pytest.fixture(autouse=True)
    def _subscribed(self, db):
        subscribe(db)
        subscribe(db, LOC2)

    def test_a_stream_on_the_default_zone_takes_it_and_is_the_persons_from_then_on(self, db):
        derived.create(db, 'km_moved', [inp()], ME, KM)
        db.set_derived_cursor(KM, 1765065600)
        assert derived.set_owner_tz(db, 'Asia/Kolkata') == [KM]
        row = db.get_derived(KM)
        assert (row['params'], row['tz_from'], row['cursor']) == ({'tz': 'Asia/Kolkata'}, 'set', 1765065600)
        assert derived.set_owner_tz(db, 'Europe/London') == []
        assert db.get_derived(KM)['params'] == {'tz': 'Asia/Kolkata'}

    def test_a_zone_the_person_set_is_kept(self, db):
        derived.create(db, 'km_moved', [inp()], ME, KM, params={'tz': 'Asia/Kolkata'})
        assert derived.set_owner_tz(db, 'Europe/London') == []
        assert db.get_derived(KM)['params'] == {'tz': 'Asia/Kolkata'}

    def test_each_one_that_never_knew_it_is_moved_and_the_names_are_returned_in_order(self, db):
        derived.create(db, 'km_moved', [inp()], ME, KM)
        derived.create(db, 'km_moved', [inp(LOC2)], ME, 'owntracks-cd-km-per-day', params={'tz': 'UTC'})
        derived.create(db, 'km_moved', [inp()], ME, 'third')
        assert derived.set_owner_tz(db, 'Asia/Kolkata') == [KM, 'third']

    def test_a_deleted_stream_is_left_as_it_was(self, db):
        derived.create(db, 'km_moved', [inp()], ME, KM)
        db.remove_derived(KM)
        assert derived.set_owner_tz(db, 'Asia/Kolkata') == []
        row = db.get_derived(KM)
        assert (row['params'], row['tz_from']) == ({}, 'default')

    def test_a_zone_that_is_none_changes_nothing_and_moves_nothing(self, db):
        derived.create(db, 'km_moved', [inp()], ME, KM)
        derived.set_owner_tz(db, 'Europe/London')
        db.set_derived_params(KM, {}, 'default')
        with pytest.raises(ValueError):
            derived.set_owner_tz(db, 'Mars/Olympus')
        assert (derived.owner_tz(db), db.get_derived(KM)['tz_from']) == ('Europe/London', 'default')

    def test_one_that_cannot_be_moved_is_logged_and_left_and_the_others_go_on(self, db):
        derived.create(db, 'km_moved', [inp()], ME, KM)
        derived.create(db, 'km_moved', [inp(LOC2)], ME, 'owntracks-cd-km-per-day')
        real = derived.update

        def update(db_, name, params):
            if name == KM:
                raise ValueError('refused')
            return real(db_, name, params)
        # The module by its full name: `derived.create` is the function of that name.
        module = importlib.import_module('satorineuron.derived.create')
        with mock.patch.object(module, 'update', update):
            assert derived.set_owner_tz(db, 'Asia/Kolkata') == ['owntracks-cd-km-per-day']
        assert derived.owner_tz(db) == 'Asia/Kolkata'
        assert db.get_derived(KM)['tz_from'] == 'default'


class TestDerivedPrivacy:
    """The output is private if any input is private, or unknown: fail closed."""

    def test_public_inputs_make_a_public_output(self, db):
        subscribe(db, privacy='public')
        assert db.derived_privacy([inp()], ME) == 'public'

    def test_one_private_input_makes_it_private(self, db):
        subscribe(db, LOC, privacy='public')
        subscribe(db, LOC2, privacy='private')
        assert db.derived_privacy([inp(LOC), inp(LOC2)], ME) == 'private'
        assert db.derived_privacy([inp(LOC2), inp(LOC)], ME) == 'private'

    def test_an_unknown_input_is_private(self, db):
        subscribe(db, LOC, privacy='public')
        assert db.derived_privacy([inp('never-heard-of')], ME) == 'private'
        assert db.derived_privacy([inp(LOC), inp('never-heard-of')], ME) == 'private'

    def test_a_stream_of_another_provider_with_a_known_name_is_unknown(self, db):
        subscribe(db, LOC, INGEST, privacy='public')
        assert db.derived_privacy([inp(LOC, OTHER)], ME) == 'private'

    def test_no_inputs_is_private(self, db):
        assert db.derived_privacy([], ME) == 'private'

    def test_an_unsubscribed_stream_keeps_the_privacy_it_had(self, db):
        subscribe(db, privacy='private')
        db.unsubscribe(LOC, INGEST)
        assert db.derived_privacy([inp()], ME) == 'private'
        subscribe(db, LOC2, privacy='public')
        db.unsubscribe(LOC2, INGEST)
        assert db.derived_privacy([inp(LOC2)], ME) == 'public'

    def test_a_privacy_this_code_does_not_know_is_private(self, db):
        subscribe(db, privacy='secret')
        assert db.derived_privacy([inp()], ME) == 'private'

    def test_this_neurons_own_publication_is_an_input_too(self, db):
        db.add_publication('own-public', privacy='public')
        db.add_publication('own-private', privacy='private')
        assert db.derived_privacy([inp('own-public', ME)], ME) == 'public'
        assert db.derived_privacy([inp('own-private', ME)], ME) == 'private'

    def test_a_publication_is_only_this_neurons_own(self, db):
        db.add_publication('own-public', privacy='public')
        assert db.derived_privacy([inp('own-public', OTHER)], ME) == 'private'


class TestOutputPrivacy:

    def test_a_private_input_gives_a_private_output_and_prediction_stream(self, db):
        subscribe(db, privacy='private')
        derived.create(db, 'km_moved', [inp()], ME, KM)
        assert pub_privacy(db, KM) == 'private' and pub_privacy(db, KM + '_pred') == 'private'
        assert db.is_private_publication(KM)

    def test_an_unknown_input_gives_a_private_output(self, db):
        derived.create(db, 'km_moved', [inp()], ME, KM)  # no subscription row for it
        assert pub_privacy(db, KM) == 'private'

    def test_a_public_input_gives_a_public_output_and_a_private_prediction_stream(self, db):
        subscribe(db, privacy='public')
        derived.create(db, 'km_moved', [inp()], ME, KM)
        assert pub_privacy(db, KM) == 'public'
        assert pub_privacy(db, KM + '_pred') == 'private'

    def test_a_create_never_makes_a_private_output_public(self, db):
        """Only the user's own act on the output makes it public: a delete then a create with public inputs is not it."""
        subscribe(db, privacy='private')
        derived.create(db, 'km_moved', [inp()], ME, KM)
        db.remove_derived(KM)
        subscribe(db, privacy='public')
        derived.create(db, 'km_moved', [inp()], ME, KM)
        assert pub_privacy(db, KM) == 'private'

    def test_a_create_makes_a_public_output_private_when_an_input_now_is(self, db):
        subscribe(db, privacy='public')
        derived.create(db, 'km_moved', [inp()], ME, KM)
        db.remove_derived(KM)
        subscribe(db, privacy='private')
        derived.create(db, 'km_moved', [inp()], ME, KM)
        assert pub_privacy(db, KM) == 'private'


class TestCascade:
    """An input turning private makes every derived output reading it, and its prediction stream, private. The other
    way does not: a person's km a day does not become public because a stream did."""

    def test_an_input_turning_private_privatises_the_output_and_its_prediction_stream(self, db):
        subscribe(db, privacy='public')
        derived.create(db, 'km_moved', [inp()], ME, KM)
        assert pub_privacy(db, KM) == 'public'
        subscribe(db, privacy='private')  # subscribe calls cascade_privacy
        assert pub_privacy(db, KM) == 'private' and pub_privacy(db, KM + '_pred') == 'private'

    def test_an_input_turning_public_does_not_publicise_the_output(self, db):
        subscribe(db, privacy='private')
        derived.create(db, 'km_moved', [inp()], ME, KM)
        subscribe(db, privacy='public')
        assert pub_privacy(db, KM) == 'private' and pub_privacy(db, KM + '_pred') == 'private'

    def test_a_cascade_to_public_directly_does_not_either(self, db):
        subscribe(db, privacy='private')
        derived.create(db, 'km_moved', [inp()], ME, KM)
        db.cascade_privacy(LOC, INGEST, 'public')
        assert pub_privacy(db, KM) == 'private'

    def test_a_deleted_derived_output_is_privatised_too(self, db):
        subscribe(db, privacy='public')
        derived.create(db, 'km_moved', [inp()], ME, KM)
        db.remove_derived(KM)
        db.remove_publication(KM)
        db.remove_publication(KM + '_pred')
        subscribe(db, privacy='private')
        assert pub_privacy(db, KM) == 'private' and pub_privacy(db, KM + '_pred') == 'private'

    def test_only_the_streams_that_read_it_are_touched(self, db):
        subscribe(db, LOC, privacy='public')
        subscribe(db, LOC2, privacy='public')
        derived.create(db, 'km_moved', [inp(LOC)], ME, KM)
        derived.create(db, 'km_moved', [inp(LOC2)], ME, 'other-km')
        subscribe(db, LOC, privacy='private')
        assert pub_privacy(db, KM) == 'private'
        assert pub_privacy(db, 'other-km') == 'public'

    def test_the_same_name_from_another_provider_does_not_privatise_it(self, db):
        subscribe(db, LOC, INGEST, privacy='public')
        derived.create(db, 'km_moved', [inp(LOC, INGEST)], ME, KM)
        subscribe(db, LOC, OTHER, privacy='private')
        assert pub_privacy(db, KM) == 'public'

    def test_an_output_made_private_privatises_what_reads_it(self, db):
        """A derived stream of a derived stream: private goes all the way down."""
        subscribe(db, privacy='public')
        derived.create(db, 'km_moved', [inp()], ME, KM)
        db.add_derived('total', 'km_moved', [inp(KM, ME)], {}, 'set', ME)
        db.add_publication('total', privacy='public')
        db.add_publication('total_pred', source_stream_name='total', source_provider_pubkey=ME, privacy='public')
        subscribe(db, privacy='private')
        assert pub_privacy(db, 'total') == 'private' and pub_privacy(db, 'total_pred') == 'private'

    def test_an_own_stream_turning_private_privatises_what_reads_it(self, db):
        db.add_publication('own', privacy='public')
        derived.create(db, 'km_moved', [inp('own', ME)], ME, KM)
        assert pub_privacy(db, KM) == 'public'
        db.add_publication('own', privacy='private')
        db.cascade_privacy('own', ME, 'private')
        assert pub_privacy(db, KM) == 'private'

    def test_a_privacy_this_code_does_not_know_cascades_as_private(self, db):
        subscribe(db, privacy='public')
        derived.create(db, 'km_moved', [inp()], ME, KM)
        db.cascade_privacy(LOC, INGEST, 'secret')
        assert pub_privacy(db, KM) == 'private'

    def test_the_cascade_names_what_it_took_from_public_to_private(self, db):
        """So a caller can bring down what a public output put on the relays. The prediction stream is private from
        the start, so a public output alone names only itself."""
        subscribe(db, privacy='public')
        derived.create(db, 'km_moved', [inp()], ME, KM)
        assert db.cascade_privacy(LOC, INGEST, 'private') == [KM]
        assert db.cascade_privacy(LOC, INGEST, 'private') == [], 'nothing left to turn'

    def test_a_prediction_stream_the_user_made_public_is_named_too(self, db):
        subscribe(db, privacy='public')
        derived.create(db, 'km_moved', [inp()], ME, KM)
        db.cascade_privacy(KM, ME, 'public')  # the user's own act on the output: what predicts it follows
        assert pub_privacy(db, KM + '_pred') == 'public'
        assert sorted(db.cascade_privacy(LOC, INGEST, 'private')) == sorted([KM, KM + '_pred'])

    def test_what_is_named_goes_through_a_derived_stream_of_a_derived_stream(self, db):
        subscribe(db, privacy='public')
        derived.create(db, 'km_moved', [inp()], ME, KM)
        db.add_derived('total', 'km_moved', [inp(KM, ME)], {}, 'set', ME)
        assert sorted(db.cascade_privacy(LOC, INGEST, 'private')) == sorted([KM, 'total'])

    def test_a_cascade_with_no_derived_stream_reading_it_changes_the_publications_it_always_did(self, db):
        db.add_publication('pred', source_stream_name=LOC, source_provider_pubkey=INGEST, privacy='public')
        db.cascade_privacy(LOC, INGEST, 'private')
        assert pub_privacy(db, 'pred') == 'private'
