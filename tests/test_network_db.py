"""Tests for NetworkDB — local SQLite storage for network datastreams."""

import importlib.util
import inspect
import os
import sqlite3
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
import pytest

# Import NetworkDB directly to avoid __init__.py dependency chain
_spec = importlib.util.spec_from_file_location(
    'network_db',
    os.path.join(os.path.dirname(__file__),
                 '..', 'neuron-lite', 'satorineuron', 'network_db.py'))
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)
NetworkDB = _mod.NetworkDB


@pytest.fixture
def db():
    """Create a fresh NetworkDB in a temp directory for each test."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, 'test_network.db')
        yield NetworkDB(db_path)


@pytest.fixture
def sample_stream():
    return {
        'stream_name': 'btc-price',
        'nostr_pubkey': 'abc123',
        'name': 'Bitcoin Price',
        'description': 'BTC/USD spot price',
        'cadence_seconds': 3600,
        'price_per_obs': 0,
        'encrypted': False,
        'tags': ['bitcoin', 'price'],
    }


# ── Schema ────────────────────────────────────────────────────────


class TestSchema:

    def test_creates_all_tables(self, db):
        conn = db._get_conn()
        tables = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall()
        names = {r['name'] for r in tables}
        assert names >= {
            'subscriptions', 'observations', 'relays',
            'publications', 'predictions', 'data_sources',
        }

    def test_idempotent_schema_init(self, db):
        """Calling _init_schema twice shouldn't fail."""
        db._init_schema()
        conn = db._get_conn()
        tables = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
        assert len(tables) >= 6


# ── Subscriptions ─────────────────────────────────────────────────


class TestSubscriptions:

    def test_subscribe(self, db, sample_stream):
        row_id = db.subscribe(sample_stream, 'wss://relay1.example.com')
        assert row_id > 0

    def test_subscribe_returns_in_active(self, db, sample_stream):
        db.subscribe(sample_stream, 'wss://relay1.example.com')
        active = db.get_active()
        assert len(active) == 1
        assert active[0]['stream_name'] == 'btc-price'
        assert active[0]['provider_pubkey'] == 'abc123'
        assert active[0]['active'] == 1

    def test_subscribe_saves_metadata(self, db, sample_stream):
        db.subscribe(sample_stream, 'wss://relay1.example.com')
        sub = db.get_active()[0]
        assert sub['name'] == 'Bitcoin Price'
        assert sub['description'] == 'BTC/USD spot price'
        assert sub['cadence_seconds'] == 3600
        assert sub['price_per_obs'] == 0
        assert sub['encrypted'] == 0
        assert sub['tags'] == 'bitcoin,price'

    def test_subscribe_upsert(self, db, sample_stream):
        """Subscribing again updates fields instead of duplicating."""
        db.subscribe(sample_stream, 'wss://relay1.example.com')
        sample_stream['name'] = 'BTC Price Updated'
        db.subscribe(sample_stream, 'wss://relay2.example.com')
        active = db.get_active()
        assert len(active) == 1
        assert active[0]['name'] == 'BTC Price Updated'
        assert active[0]['relay_url'] == 'wss://relay2.example.com'

    def test_unsubscribe(self, db, sample_stream):
        db.subscribe(sample_stream, 'wss://relay1.example.com')
        db.unsubscribe('btc-price', 'abc123')
        assert len(db.get_active()) == 0
        assert len(db.get_all()) == 1
        sub = db.get_all()[0]
        assert sub['active'] == 0
        assert sub['unsubscribed_at'] is not None

    def test_unsubscribing_by_hand_makes_it_the_users_choice(self, db, sample_stream):
        db.subscribe(sample_stream, 'wss://relay1.example.com', True)   # one of central's streams
        db.unsubscribe('btc-price', 'abc123', assigned=True)          # it left central's list
        assert db.get_all()[0]['assigned'] == 1
        db.subscribe(sample_stream, 'wss://relay1.example.com', True)
        db.unsubscribe('btc-price', 'abc123')                         # the user unsubscribed
        assert (db.get_all()[0]['active'], db.get_all()[0]['assigned']) == (0, 0)

    def test_resubscribe_after_unsubscribe(self, db, sample_stream):
        db.subscribe(sample_stream, 'wss://relay1.example.com')
        db.unsubscribe('btc-price', 'abc123')
        db.subscribe(sample_stream, 'wss://relay1.example.com')
        active = db.get_active()
        assert len(active) == 1
        assert active[0]['active'] == 1

    def test_is_subscribed(self, db, sample_stream):
        assert not db.is_subscribed('btc-price', 'abc123')
        db.subscribe(sample_stream, 'wss://relay1.example.com')
        assert db.is_subscribed('btc-price', 'abc123')
        db.unsubscribe('btc-price', 'abc123')
        assert not db.is_subscribed('btc-price', 'abc123')

    def test_mark_stale_and_clear(self, db, sample_stream):
        db.subscribe(sample_stream, 'wss://relay1.example.com')
        db.mark_stale('btc-price', 'abc123')
        sub = db.get_active()[0]
        assert sub['stale_since'] is not None
        db.clear_stale('btc-price', 'abc123')
        sub = db.get_active()[0]
        assert sub['stale_since'] is None

    def test_update_relay(self, db, sample_stream):
        db.subscribe(sample_stream, 'wss://relay1.example.com')
        db.mark_stale('btc-price', 'abc123')
        db.update_relay('btc-price', 'abc123', 'wss://relay2.example.com')
        sub = db.get_active()[0]
        assert sub['relay_url'] == 'wss://relay2.example.com'
        assert sub['stale_since'] is None

    def test_should_recheck_stale(self, db):
        assert db.should_recheck_stale(None) is True
        assert db.should_recheck_stale(int(time.time())) is False
        assert db.should_recheck_stale(int(time.time()) - 100000) is True

    def test_subscribe_also_upserts_relay(self, db, sample_stream):
        db.subscribe(sample_stream, 'wss://relay1.example.com')
        relays = db.get_relays()
        assert any(r['relay_url'] == 'wss://relay1.example.com' for r in relays)


# ── Observations ──────────────────────────────────────────────────


class TestObservations:

    def test_save_and_get(self, db):
        db.save_observation('btc-price', 'abc123', '42000.50',
                            'evt1', seq_num=1, observed_at=1000)
        obs = db.get_observations('btc-price', 'abc123')
        assert len(obs) == 1
        assert obs[0]['value'] == '42000.50'
        assert obs[0]['seq_num'] == 1
        assert obs[0]['observed_at'] == 1000
        assert obs[0]['event_id'] == 'evt1'
        assert obs[0]['received_at'] is not None

    def test_dedup_by_event_id(self, db):
        db.save_observation('btc-price', 'abc123', '42000', 'evt1')
        db.save_observation('btc-price', 'abc123', '42001', 'evt1')
        obs = db.get_observations('btc-price', 'abc123')
        assert len(obs) == 1
        assert obs[0]['value'] == '42000'

    def test_no_dedup_without_event_id(self, db):
        """Observations without event_id are always inserted."""
        db.save_observation('btc-price', 'abc123', '42000')
        db.save_observation('btc-price', 'abc123', '42001')
        obs = db.get_observations('btc-price', 'abc123')
        assert len(obs) == 2

    def test_different_event_ids_both_saved(self, db):
        db.save_observation('btc-price', 'abc123', '42000', 'evt1')
        db.save_observation('btc-price', 'abc123', '42001', 'evt2')
        obs = db.get_observations('btc-price', 'abc123')
        assert len(obs) == 2

    def test_get_observations_ordered_newest_first(self, db):
        db.save_observation('btc-price', 'abc123', '100', 'e1')
        time.sleep(1.1)  # ensure different received_at timestamps
        db.save_observation('btc-price', 'abc123', '200', 'e2')
        obs = db.get_observations('btc-price', 'abc123')
        assert obs[0]['value'] == '200'
        assert obs[1]['value'] == '100'

    # A batch saved in one second (a derived stream's backfill, a relay's history on connecting) has one received_at: the order
    # of its rows is then the values' own, the newest first (base predict reads observations[0] as the stream's current value).

    @pytest.fixture
    def one_second(self, monkeypatch):
        monkeypatch.setattr(time, 'time', lambda: 1_797_504_586.4)

    def test_a_batch_saved_in_one_second_comes_back_newest_first(self, db, one_second):
        for day in range(1, 8):    # a derived stream: oldest day first, each under its round, its seq counting up
            db.save_observation('km', 'me', str(day), None, seq_num=day, observed_at=day * 86400, round_num=day * 86400)
        assert [o['value'] for o in db.get_observations('km', 'me')] == ['7', '6', '5', '4', '3', '2', '1']
        assert [o['value'] for o in db.get_observations('km', 'me', limit=3)] == ['7', '6', '5']   # the newest three, not any three

    def test_the_values_own_time_orders_a_batch_not_the_order_it_was_stored_in(self, db, one_second):
        for day in (5, 3, 7, 4, 6):    # a relay's history, as it came
            db.save_observation('btc-price', 'abc123', str(day), f'e{day}', seq_num=day, observed_at=day * 3600)
        assert [o['value'] for o in db.get_observations('btc-price', 'abc123')] == ['7', '6', '5', '4', '3']

    def test_a_publisher_that_began_counting_again_has_its_newer_values_first(self, db, one_second):
        """Its seq_num went back to 1 (it lost its database); its values, observed later, are still the newest."""
        for seq, at in ((8, 1000), (9, 2000), (1, 3000), (2, 4000)):
            db.save_observation('btc-price', 'abc123', f'{at}', None, seq_num=seq, observed_at=at)
        assert [o['value'] for o in db.get_observations('btc-price', 'abc123')] == ['4000', '3000', '2000', '1000']

    def test_a_batch_with_no_observed_time_comes_back_newest_stored_first(self, db, one_second):
        for value in ('a', 'b', 'c'):
            db.save_observation('btc-price', 'abc123', value)
        assert [o['value'] for o in db.get_observations('btc-price', 'abc123')] == ['c', 'b', 'a']

    def test_when_it_was_received_still_comes_before_the_values_own_time(self, db, monkeypatch):
        """A value that came in late is the latest one received: only a tie is broken by the values' time."""
        monkeypatch.setattr(time, 'time', lambda: 1000.0)
        db.save_observation('btc-price', 'abc123', 'newer value, early', None, observed_at=9000)
        monkeypatch.setattr(time, 'time', lambda: 2000.0)
        db.save_observation('btc-price', 'abc123', 'older value, late', None, observed_at=100)
        assert [o['value'] for o in db.get_observations('btc-price', 'abc123')] == ['older value, late', 'newer value, early']

    def test_get_observations_respects_limit(self, db):
        for i in range(10):
            db.save_observation('btc-price', 'abc123', str(i), f'e{i}')
        obs = db.get_observations('btc-price', 'abc123', limit=3)
        assert len(obs) == 3

    def test_get_observations_filters_by_stream(self, db):
        db.save_observation('btc-price', 'abc123', '100', 'e1')
        db.save_observation('eth-price', 'abc123', '200', 'e2')
        obs = db.get_observations('btc-price', 'abc123')
        assert len(obs) == 1
        assert obs[0]['stream_name'] == 'btc-price'

    def test_last_observation_time(self, db):
        assert db.last_observation_time('btc-price', 'abc123') is None
        db.save_observation('btc-price', 'abc123', '100', 'e1')
        t = db.last_observation_time('btc-price', 'abc123')
        assert t is not None
        assert abs(t - int(time.time())) < 2

    def test_is_locally_stale_no_observations(self, db):
        assert db.is_locally_stale('btc-price', 'abc123', 3600) is True

    def test_is_locally_stale_recent_observation(self, db):
        db.save_observation('btc-price', 'abc123', '100', 'e1')
        assert db.is_locally_stale('btc-price', 'abc123', 3600) is False

    def test_is_locally_stale_no_cadence_always_live(self, db):
        """Streams with no cadence are never stale."""
        assert db.is_locally_stale('btc-price', 'abc123', None) is True  # no obs = stale
        db.save_observation('btc-price', 'abc123', '100', 'e1')
        assert db.is_locally_stale('btc-price', 'abc123', None) is False
        assert db.is_locally_stale('btc-price', 'abc123', 0) is False


# ── Relays ────────────────────────────────────────────────────────


class TestRelays:

    def test_upsert_and_get(self, db):
        db.upsert_relay('wss://relay1.example.com')
        relays = db.get_relays()
        assert len(relays) == 1
        assert relays[0]['relay_url'] == 'wss://relay1.example.com'

    def test_upsert_updates_last_active(self, db):
        db.upsert_relay('wss://relay1.example.com')
        first = db.get_relays()[0]['last_active']
        time.sleep(0.01)
        db.upsert_relay('wss://relay1.example.com')
        second = db.get_relays()[0]['last_active']
        assert second >= first

    def test_upsert_no_duplicates(self, db):
        db.upsert_relay('wss://relay1.example.com')
        db.upsert_relay('wss://relay1.example.com')
        assert len(db.get_relays()) == 1

    def test_delete_relay(self, db):
        db.upsert_relay('wss://relay1.example.com')
        db.delete_relay('wss://relay1.example.com')
        assert len(db.get_relays()) == 0

    def test_multiple_relays_ordered(self, db):
        db.upsert_relay('wss://old.example.com')
        time.sleep(1.1)  # ensure different last_active timestamps
        db.upsert_relay('wss://new.example.com')
        relays = db.get_relays()
        assert relays[0]['relay_url'] == 'wss://new.example.com'


# ── Publications ──────────────────────────────────────────────────


class TestPublications:

    def test_add_publication(self, db):
        row_id = db.add_publication('my-stream', name='My Stream')
        assert row_id > 0
        pubs = db.get_active_publications()
        assert len(pubs) == 1
        assert pubs[0]['stream_name'] == 'my-stream'
        assert pubs[0]['active'] == 1
        assert pubs[0]['last_seq_num'] == 0

    def test_add_publication_upsert(self, db):
        db.add_publication('my-stream', name='V1')
        db.add_publication('my-stream', name='V2')
        pubs = db.get_active_publications()
        assert len(pubs) == 1
        assert pubs[0]['name'] == 'V2'

    def test_add_publication_with_source(self, db):
        db.add_publication('btc-price_pred',
                           source_stream_name='btc-price',
                           source_provider_pubkey='abc123')
        pub = db.get_active_publications()[0]
        assert pub['source_stream_name'] == 'btc-price'
        assert pub['source_provider_pubkey'] == 'abc123'

    def test_remove_publication(self, db):
        db.add_publication('my-stream')
        db.remove_publication('my-stream')
        assert len(db.get_active_publications()) == 0
        assert len(db.get_all_publications()) == 1

    def test_is_predicting(self, db):
        assert not db.is_predicting('btc-price', 'abc123')
        db.add_publication('btc-price_pred',
                           source_stream_name='btc-price',
                           source_provider_pubkey='abc123')
        assert db.is_predicting('btc-price', 'abc123')
        db.remove_publication('btc-price_pred')
        assert not db.is_predicting('btc-price', 'abc123')

    def test_mark_published_increments_seq(self, db):
        db.add_publication('my-stream')
        seq1 = db.mark_published('my-stream')
        seq2 = db.mark_published('my-stream')
        seq3 = db.mark_published('my-stream')
        assert seq1 == 1
        assert seq2 == 2
        assert seq3 == 3

    def test_mark_published_updates_timestamp(self, db):
        db.add_publication('my-stream')
        db.mark_published('my-stream')
        pub = db.get_active_publications()[0]
        assert pub['last_published_at'] is not None
        assert abs(pub['last_published_at'] - int(time.time())) < 2

    def test_publication_with_pricing(self, db):
        db.add_publication('paid-stream', price_per_obs=100, encrypted=True)
        pub = db.get_active_publications()[0]
        assert pub['price_per_obs'] == 100
        assert pub['encrypted'] == 1

    def test_publication_no_cadence(self, db):
        db.add_publication('ext-stream', cadence_seconds=None)
        pub = db.get_active_publications()[0]
        assert pub['cadence_seconds'] is None


# ── Predictions ───────────────────────────────────────────────────


class TestPredictions:

    def test_save_and_get(self, db):
        pred_id = db.save_prediction('btc-price', 'abc123', '42500',
                                     observation_seq=5, observed_at=1000)
        assert pred_id > 0
        preds = db.get_predictions('btc-price', 'abc123')
        assert len(preds) == 1
        assert preds[0]['value'] == '42500'
        assert preds[0]['observation_seq'] == 5
        assert preds[0]['published'] == 0

    def test_get_predictions_by_stream_only(self, db):
        db.save_prediction('btc-price', 'abc123', '100')
        db.save_prediction('btc-price', 'def456', '200')
        preds = db.get_predictions('btc-price')
        assert len(preds) == 2

    def test_get_predictions_by_stream_and_pubkey(self, db):
        db.save_prediction('btc-price', 'abc123', '100')
        db.save_prediction('btc-price', 'def456', '200')
        preds = db.get_predictions('btc-price', 'abc123')
        assert len(preds) == 1
        assert preds[0]['value'] == '100'

    def test_mark_prediction_published(self, db):
        pred_id = db.save_prediction('btc-price', 'abc123', '42500')
        db.mark_prediction_published(pred_id)
        preds = db.get_predictions('btc-price', 'abc123')
        assert preds[0]['published'] == 1

    def test_get_unpublished_predictions(self, db):
        p1 = db.save_prediction('btc-price', 'abc123', '100')
        db.save_prediction('btc-price', 'abc123', '200')
        db.mark_prediction_published(p1)
        unpub = db.get_unpublished_predictions()
        assert len(unpub) == 1
        assert unpub[0]['value'] == '200'

    def test_unpublished_ordered_oldest_first(self, db):
        db.save_prediction('btc-price', 'abc123', 'first')
        db.save_prediction('btc-price', 'abc123', 'second')
        unpub = db.get_unpublished_predictions()
        assert unpub[0]['value'] == 'first'
        assert unpub[1]['value'] == 'second'


# ── Data Sources ──────────────────────────────────────────────────


class TestDataSources:

    def test_add_and_get(self, db):
        row_id = db.add_data_source(
            'btc-price', url='https://api.example.com/price',
            cadence_seconds=3600, parser_type='json_path',
            parser_config='data.price', name='BTC Price')
        assert row_id > 0
        ds = db.get_data_source('btc-price')
        assert ds is not None
        assert ds['url'] == 'https://api.example.com/price'
        assert ds['cadence_seconds'] == 3600
        assert ds['parser_type'] == 'json_path'
        assert ds['parser_config'] == 'data.price'

    def test_add_upsert(self, db):
        db.add_data_source('btc-price', url='https://old.com',
                           cadence_seconds=60, parser_type='json_path',
                           parser_config='old')
        db.add_data_source('btc-price', url='https://new.com',
                           cadence_seconds=120, parser_type='json_path',
                           parser_config='new')
        sources = db.get_active_data_sources()
        assert len(sources) == 1
        assert sources[0]['url'] == 'https://new.com'
        assert sources[0]['parser_config'] == 'new'

    def test_add_without_url(self, db):
        """External-push data source with no URL."""
        row_id = db.add_data_source('ext-stream', name='External')
        assert row_id > 0
        ds = db.get_data_source('ext-stream')
        assert ds['url'] == ''
        assert ds['cadence_seconds'] == 0

    def test_remove_data_source(self, db):
        db.add_data_source('btc-price', url='https://example.com',
                           cadence_seconds=60, parser_type='json_path',
                           parser_config='data.price')
        db.remove_data_source('btc-price')
        assert len(db.get_active_data_sources()) == 0
        assert len(db.get_all_data_sources()) == 1

    def test_get_data_source_not_found(self, db):
        assert db.get_data_source('nonexistent') is None

    def test_reactivate_after_remove(self, db):
        db.add_data_source('btc-price', url='https://example.com',
                           cadence_seconds=60, parser_type='json_path',
                           parser_config='x')
        db.remove_data_source('btc-price')
        db.add_data_source('btc-price', url='https://example.com',
                           cadence_seconds=60, parser_type='json_path',
                           parser_config='x')
        assert len(db.get_active_data_sources()) == 1

    def test_data_source_with_headers(self, db):
        db.add_data_source('btc-price', url='https://example.com',
                           cadence_seconds=60, parser_type='json_path',
                           parser_config='x',
                           headers='{"Authorization": "Bearer tok"}')
        ds = db.get_data_source('btc-price')
        assert ds['headers'] == '{"Authorization": "Bearer tok"}'

    def test_data_source_python_parser(self, db):
        db.add_data_source('btc-price', url='https://example.com',
                           cadence_seconds=60, parser_type='python',
                           parser_config='return text.split(",")[0]')
        ds = db.get_data_source('btc-price')
        assert ds['parser_type'] == 'python'


# ── Cross-table interactions ──────────────────────────────────────


class TestCrossTable:

    def test_subscribe_creates_relay(self, db, sample_stream):
        """Subscribing should also upsert the relay."""
        db.subscribe(sample_stream, 'wss://relay1.example.com')
        relays = db.get_relays()
        urls = [r['relay_url'] for r in relays]
        assert 'wss://relay1.example.com' in urls

    def test_prediction_flow(self, db, sample_stream):
        """Full flow: subscribe → predict → save prediction → publish."""
        db.subscribe(sample_stream, 'wss://relay1.example.com')
        db.add_publication('btc-price_pred',
                           source_stream_name='btc-price',
                           source_provider_pubkey='abc123')
        assert db.is_predicting('btc-price', 'abc123')
        pred_id = db.save_prediction('btc-price', 'abc123', '42500',
                                     observation_seq=1)
        db.mark_prediction_published(pred_id)
        seq = db.mark_published('btc-price_pred')
        assert seq == 1
        preds = db.get_predictions('btc-price', 'abc123')
        assert preds[0]['published'] == 1

    def test_data_source_publication_flow(self, db):
        """Data source creates both a data_source and publication record."""
        db.add_data_source('weather', url='https://api.weather.com',
                           cadence_seconds=3600, parser_type='json_path',
                           parser_config='temp')
        db.add_publication('weather', cadence_seconds=3600)
        pubs = db.get_active_publications()
        sources = db.get_active_data_sources()
        assert len(pubs) == 1
        assert len(sources) == 1
        assert pubs[0]['stream_name'] == sources[0]['stream_name']

    def test_external_push_flow(self, db):
        """External data source: no URL, no cadence, just a publication slot."""
        db.add_data_source('ext-stream')
        db.add_publication('ext-stream')
        ds = db.get_data_source('ext-stream')
        assert ds['url'] == ''
        assert ds['cadence_seconds'] == 0
        # Publishing still works
        seq = db.mark_published('ext-stream')
        assert seq == 1

    def test_multiple_streams_isolated(self, db):
        """Operations on one stream don't affect another."""
        db.save_observation('btc-price', 'abc', '100', 'e1')
        db.save_observation('eth-price', 'abc', '200', 'e2')
        db.save_prediction('btc-price', 'abc', '101')
        assert len(db.get_observations('btc-price', 'abc')) == 1
        assert len(db.get_observations('eth-price', 'abc')) == 1
        assert len(db.get_predictions('btc-price', 'abc')) == 1
        assert len(db.get_predictions('eth-price', 'abc')) == 0


# ── Round dedupe (bridge streams) ────────────────────────────────────


class TestRoundDedupe:
    """Bridge streams key idempotency on the on-chain round.

    A bridge restart republishes the same round under a FRESH event id and a
    BUMPED seq_num — both existing guards pass, so without the round check the
    replay reaches the engine as a genuine new observation.
    """

    def test_same_round_fresh_event_and_seq_is_a_duplicate(self, db):
        assert db.save_observation(
            'satori-84532-1', 'bridgepub', '{"raw":"1"}',
            'evt-a', seq_num=1, round_num=41373) is True
        # the replay: same round, everything about the delivery different
        assert db.save_observation(
            'satori-84532-1', 'bridgepub', '{"raw":"1"}',
            'evt-b', seq_num=7, round_num=41373) is False
        assert len(db.get_observations('satori-84532-1', 'bridgepub')) == 1

    def test_distinct_rounds_both_land(self, db):
        assert db.save_observation(
            'satori-84532-1', 'bridgepub', '{"raw":"0"}',
            'e1', seq_num=1, round_num=41373) is True
        assert db.save_observation(
            'satori-84532-1', 'bridgepub', '{"raw":"1"}',
            'e2', seq_num=2, round_num=41374) is True
        assert len(db.get_observations('satori-84532-1', 'bridgepub')) == 2

    def test_round_is_scoped_to_stream_and_publisher(self, db):
        """Round 41373 on stream 1 and round 41373 on stream 2 are different
        observations; so are the same round from two publishers."""
        assert db.save_observation(
            'satori-84532-1', 'bridgepub', '{"raw":"1"}',
            'e1', seq_num=1, round_num=41373) is True
        assert db.save_observation(
            'satori-84532-2', 'bridgepub', '{"raw":"1"}',
            'e2', seq_num=1, round_num=41373) is True
        assert db.save_observation(
            'satori-84532-1', 'otherpub', '{"raw":"1"}',
            'e3', seq_num=1, round_num=41373) is True

    def test_ordinary_streams_unaffected(self, db):
        """No round passed: exactly the pre-existing behaviour, including that
        rows without event ids or seqs are never deduped against each other."""
        assert db.save_observation('btc-price', 'abc', '100') is True
        assert db.save_observation('btc-price', 'abc', '100') is True

    def test_migration_adds_the_range_of_a_prediction_to_an_existing_db(self, tmp_path):
        import sqlite3
        path = str(tmp_path / 'old.db')
        old = sqlite3.connect(path)
        old.execute("""CREATE TABLE predictions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, stream_name TEXT NOT NULL, provider_pubkey TEXT NOT NULL,
            observation_seq INTEGER, value TEXT NOT NULL, observed_at INTEGER, created_at INTEGER NOT NULL,
            published INTEGER NOT NULL DEFAULT 0)""")
        old.execute("INSERT INTO predictions (stream_name, provider_pubkey, value, created_at) VALUES ('a', 'k', '1', 1)")
        old.commit()
        old.close()
        for _ in range(2):      # a second start changes nothing
            db = NetworkDB(path)
        db.save_prediction('a', 'k', '2', range_=(1.5, 2.5))
        assert [(r['value'], r['low'], r['high']) for r in db.get_predictions('a', 'k')] == [
            ('2', 1.5, 2.5), ('1', None, None)]

    def test_migration_adds_the_horizon_of_a_prediction_to_an_existing_db(self, tmp_path):
        path = str(tmp_path / 'old.db')
        old = sqlite3.connect(path)
        old.execute("""CREATE TABLE predictions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, stream_name TEXT NOT NULL, provider_pubkey TEXT NOT NULL,
            observation_seq INTEGER, value TEXT NOT NULL, observed_at INTEGER, created_at INTEGER NOT NULL,
            published INTEGER NOT NULL DEFAULT 0, low REAL, high REAL)""")
        old.execute("INSERT INTO predictions (stream_name, provider_pubkey, value, created_at) VALUES ('a', 'k', '1', 1)")
        old.commit()
        old.close()
        for _ in range(2):      # a second start changes nothing
            db = NetworkDB(path)
        db.save_prediction('a', 'k', '2', horizon_seconds=0)
        db.save_prediction('a', 'k', '3', horizon_seconds=86400)
        assert sorted((r['value'], r['horizon_seconds']) for r in db.get_predictions('a', 'k')) == [
            ('1', None), ('2', 0), ('3', 86400)]

    def test_migration_adds_round_to_an_existing_db(self, tmp_path):
        """An existing database (no round column) must migrate on open, keep
        its rows, and dedupe from then on."""
        import sqlite3 as sql
        path = str(tmp_path / 'old.db')
        conn = sql.connect(path)
        conn.execute("""
            CREATE TABLE observations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                stream_name TEXT NOT NULL,
                provider_pubkey TEXT NOT NULL,
                seq_num INTEGER,
                observed_at INTEGER,
                received_at INTEGER NOT NULL,
                value TEXT,
                event_id TEXT
            )
        """)
        conn.execute(
            "INSERT INTO observations (stream_name, provider_pubkey, seq_num,"
            " received_at, value, event_id) VALUES ('s', 'p', 1, 0, 'v', 'e0')")
        conn.commit()
        conn.close()
        db2 = NetworkDB(path)  # module-level import, same as every other test
        assert len(db2.get_observations('s', 'p')) == 1, 'existing rows kept'
        assert db2.save_observation(
            's', 'p', 'v2', 'e1', seq_num=2, round_num=41373) is True
        assert db2.save_observation(
            's', 'p', 'v2', 'e2', seq_num=3, round_num=41373) is False


class TestSeqDedupe:
    """The same seq is the same value, unless it was observed later: then
    the publisher began its count again (it lost its database, kept its
    key) and would be ignored until the count passed the old one."""

    def test_the_same_seq_from_another_relay_is_a_duplicate(self, db):
        assert db.save_observation('gold', 'pub', '1', 'evt1', 7, 1000) is True
        assert db.save_observation('gold', 'pub', '1', 'evt2', 7, 1000) is False
        assert db.save_observation('gold', 'pub', '1', 'evt3', 7, 900) is False
        assert db.save_observation('gold', 'pub', '1', 'evt4', 7, None) is False

    def test_a_seq_seen_before_but_observed_later_is_a_new_value(self, db):
        for seq in (1, 2, 3):
            db.save_observation('gold', 'pub', str(seq), f'old{seq}', seq, 1000 + seq)
        assert db.save_observation('gold', 'pub', '9', 'new1', 1, 5000) is True
        # and that one's own copy from another relay is still a duplicate
        assert db.save_observation('gold', 'pub', '9', 'new1b', 1, 5000) is False
        assert db.save_observation('gold', 'pub', '9', 'new2', 2, 5060) is True

    def test_a_time_that_is_no_number_is_a_duplicate_not_an_error(self, db):
        db.save_observation('gold', 'pub', '1', 'evt1', 7, 1000)
        assert db.save_observation('gold', 'pub', '1', 'evt2', 7, 'soon') is False


class TestMeta:
    def test_get_set_meta(self, db):
        assert db.get_meta('market') is None
        db.set_meta('market', '{"sales": {}}')
        db.set_meta('market', '{"sales": {"a": 1}}')
        assert db.get_meta('market') == '{"sales": {"a": 1}}'


# ── The alias pubkey columns ──────────────────────────────────────


class TestAliasPubkeyColumns:
    """subscriptions.provider_alias_pubkey."""

    def test_a_new_database_has_it(self, db):
        conn = db._get_conn()
        subs = {r[1] for r in conn.execute('PRAGMA table_info(subscriptions)')}
        assert 'provider_alias_pubkey' in subs and 'provider_wallet_pubkey' not in subs

    def test_an_older_database_keeps_its_keys_under_the_new_names(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, 'older.db')
            conn = sqlite3.connect(path)
            conn.execute(
                'CREATE TABLE subscriptions (id INTEGER PRIMARY KEY AUTOINCREMENT, '
                'stream_name TEXT NOT NULL, relay_url TEXT NOT NULL, '
                'provider_pubkey TEXT NOT NULL, provider_wallet_pubkey TEXT, '
                'subscribed_at INTEGER NOT NULL, '
                'UNIQUE(stream_name, provider_pubkey))')
            conn.execute(
                "INSERT INTO subscriptions (stream_name, relay_url, provider_pubkey, "
                "provider_wallet_pubkey, subscribed_at) VALUES ('s', 'r', 'p', '02aa', 1)")
            conn.commit()
            conn.close()
            db = NetworkDB(path)
            row = db._get_conn().execute(
                'SELECT provider_alias_pubkey FROM subscriptions').fetchone()
            assert row[0] == '02aa'

    def test_subscribe_reads_the_announced_alias_pubkey(self, db, sample_stream):
        conn = db._get_conn()
        db.subscribe({**sample_stream, 'metadata': {'alias_pubkey': '02cc'}}, 'wss://r')
        assert conn.execute(
            'SELECT provider_alias_pubkey FROM subscriptions').fetchone()[0] == '02cc'

    def test_subscribe_reads_an_older_announcements_wallet_pubkey_as_the_alias(self, db, sample_stream):
        conn = db._get_conn()
        db.subscribe({**sample_stream, 'metadata': {'wallet_pubkey': '02dd'}}, 'wss://r')
        assert conn.execute(
            'SELECT provider_alias_pubkey FROM subscriptions').fetchone()[0] == '02dd'


# ── Privacy ────────────────────────────────────────────────────────


class TestPrivacy:
    """subscriptions.privacy and publications.privacy: 'public' or 'private'.
    A private stream is predicted locally and never published, announced or
    sent to Central. Anything not 'public' reads as private."""

    def _privacy(self, db, table, stream_name):
        return db._get_conn().execute(
            f'SELECT privacy FROM {table} WHERE stream_name = ?',
            (stream_name,)).fetchone()[0]

    def test_the_levels(self):
        assert (_mod.PUBLIC, _mod.PRIVATE) == ('public', 'private')

    def test_a_new_row_is_public(self, db, sample_stream):
        db.subscribe(sample_stream, 'wss://r')
        db.add_publication('own')
        assert self._privacy(db, 'subscriptions', 'btc-price') == 'public'
        assert self._privacy(db, 'publications', 'own') == 'public'

    def test_an_older_database_migrates_to_public(self, tmp_path):
        """A database from before the column keeps its rows, all public."""
        import sqlite3 as sql
        path = str(tmp_path / 'old.db')
        conn = sql.connect(path)
        conn.execute("""
            CREATE TABLE subscriptions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                stream_name TEXT NOT NULL, relay_url TEXT NOT NULL,
                provider_pubkey TEXT NOT NULL, provider_alias_pubkey TEXT,
                name TEXT, description TEXT, cadence_seconds INTEGER,
                price_per_obs INTEGER DEFAULT 0, encrypted INTEGER DEFAULT 0,
                tags TEXT, active INTEGER DEFAULT 1,
                subscribed_at INTEGER NOT NULL, unsubscribed_at INTEGER,
                stale_since INTEGER, UNIQUE(stream_name, provider_pubkey)
            )
        """)
        conn.execute("""
            CREATE TABLE publications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                stream_name TEXT NOT NULL UNIQUE,
                source_stream_name TEXT, source_provider_pubkey TEXT,
                name TEXT, description TEXT, cadence_seconds INTEGER,
                price_per_obs INTEGER NOT NULL DEFAULT 0,
                encrypted INTEGER NOT NULL DEFAULT 0, tags TEXT,
                active INTEGER DEFAULT 1, created_at INTEGER NOT NULL,
                last_published_at INTEGER,
                last_seq_num INTEGER NOT NULL DEFAULT 0
            )
        """)
        conn.execute(
            "INSERT INTO subscriptions (stream_name, relay_url, provider_pubkey,"
            " subscribed_at) VALUES ('s', 'wss://r', 'p', 1)")
        conn.execute(
            "INSERT INTO publications (stream_name, created_at) VALUES ('own', 1)")
        conn.commit()
        conn.close()
        db2 = NetworkDB(path)
        assert self._privacy(db2, 'subscriptions', 's') == 'public'
        assert self._privacy(db2, 'publications', 'own') == 'public'
        assert not db2.is_private_subscription('s', 'p')
        assert not db2.is_private_publication('own')

    def test_opening_a_migrated_database_again_keeps_the_privacy(self, tmp_path):
        path = str(tmp_path / 'again.db')
        first = NetworkDB(path)
        first.add_publication('own', privacy='private')
        assert NetworkDB(path).is_private_publication('own')

    def test_is_private_fails_closed(self):
        assert _mod.is_private({'privacy': 'private'})
        assert _mod.is_private({'privacy': 'secret'})
        assert _mod.is_private({'privacy': ''})
        assert _mod.is_private({'privacy': None})
        assert not _mod.is_private({'privacy': 'public'})

    def test_subscribe_stores_the_privacy_it_is_given(self, db, sample_stream):
        db.subscribe({**sample_stream, 'privacy': 'private'}, 'wss://r')
        assert self._privacy(db, 'subscriptions', 'btc-price') == 'private'
        assert db.is_private_subscription('btc-price', 'abc123')

    def test_a_resubscribe_without_privacy_keeps_it(self, db, sample_stream):
        db.subscribe({**sample_stream, 'privacy': 'private'}, 'wss://r')
        db.subscribe(sample_stream, 'wss://r')
        assert db.is_private_subscription('btc-price', 'abc123')

    def test_a_resubscribe_with_privacy_changes_it(self, db, sample_stream):
        db.subscribe({**sample_stream, 'privacy': 'private'}, 'wss://r')
        db.subscribe({**sample_stream, 'privacy': 'public'}, 'wss://r')
        assert not db.is_private_subscription('btc-price', 'abc123')

    def test_a_publication_inherits_the_privacy_of_the_stream_it_predicts(
            self, db, sample_stream):
        db.subscribe({**sample_stream, 'privacy': 'private'}, 'wss://r')
        db.add_publication(
            'btc-price_pred', source_stream_name='btc-price',
            source_provider_pubkey='abc123')
        assert self._privacy(db, 'publications', 'btc-price_pred') == 'private'

    def test_a_publication_of_a_public_stream_is_public(self, db, sample_stream):
        db.subscribe(sample_stream, 'wss://r')
        db.add_publication(
            'btc-price_pred', source_stream_name='btc-price',
            source_provider_pubkey='abc123')
        assert self._privacy(db, 'publications', 'btc-price_pred') == 'public'

    def test_inheritance_matches_the_provider(self, db, sample_stream):
        db.subscribe({**sample_stream, 'privacy': 'private'}, 'wss://r')
        db.add_publication(
            'btc-price_pred', source_stream_name='btc-price',
            source_provider_pubkey='another-provider')
        assert self._privacy(db, 'publications', 'btc-price_pred') == 'public'

    def test_a_publication_given_its_privacy_uses_it(self, db, sample_stream):
        db.subscribe(sample_stream, 'wss://r')
        db.add_publication(
            'btc-price_pred', source_stream_name='btc-price',
            source_provider_pubkey='abc123', privacy='private')
        assert db.is_private_publication('btc-price_pred')

    def test_a_resave_inherits_again(self, db, sample_stream):
        db.subscribe(sample_stream, 'wss://r')
        db.add_publication(
            'btc-price_pred', source_stream_name='btc-price',
            source_provider_pubkey='abc123')
        db.subscribe({**sample_stream, 'privacy': 'private'}, 'wss://r')
        db.add_publication(
            'btc-price_pred', source_stream_name='btc-price',
            source_provider_pubkey='abc123')
        assert db.is_private_publication('btc-price_pred')

    def test_a_resave_of_an_own_private_stream_keeps_it_private(self, db):
        """No subscription to inherit from: the row's own privacy stands."""
        db.add_publication('own', privacy='private')
        db.add_publication('own', name='renamed')
        assert db.is_private_publication('own')
        assert db.get_active_publications()[0]['name'] == 'renamed'

    def test_a_resave_given_a_privacy_changes_it(self, db):
        db.add_publication('own', privacy='private')
        db.add_publication('own', privacy='public')
        assert not db.is_private_publication('own')

    def test_subscribe_cascades_its_privacy_to_its_predictions(
            self, db, sample_stream):
        db.subscribe(sample_stream, 'wss://r')
        db.add_publication(
            'btc-price_pred', source_stream_name='btc-price',
            source_provider_pubkey='abc123')
        db.subscribe({**sample_stream, 'privacy': 'private'}, 'wss://r')
        assert db.is_private_publication('btc-price_pred')
        db.subscribe({**sample_stream, 'privacy': 'public'}, 'wss://r')
        assert not db.is_private_publication('btc-price_pred')

    def test_a_subscribe_without_privacy_leaves_its_predictions_alone(
            self, db, sample_stream):
        db.add_publication(
            'btc-price_pred', source_stream_name='btc-price',
            source_provider_pubkey='abc123', privacy='private')
        db.subscribe(sample_stream, 'wss://r')
        assert db.is_private_publication('btc-price_pred')

    def test_the_cascade_reaches_only_that_streams_predictions(
            self, db, sample_stream):
        db.add_publication(
            'other_pred', source_stream_name='other',
            source_provider_pubkey='abc123')
        db.add_publication(
            'same-name_pred', source_stream_name='btc-price',
            source_provider_pubkey='another-provider')
        db.subscribe({**sample_stream, 'privacy': 'private'}, 'wss://r')
        assert not db.is_private_publication('other_pred')
        assert not db.is_private_publication('same-name_pred')

    def test_the_cascade_reaches_a_soft_deleted_prediction(
            self, db, sample_stream):
        db.add_publication(
            'btc-price_pred', source_stream_name='btc-price',
            source_provider_pubkey='abc123')
        db.remove_publication('btc-price_pred')
        db.subscribe({**sample_stream, 'privacy': 'private'}, 'wss://r')
        assert db.is_private_publication('btc-price_pred')

    def test_a_soft_deleted_private_publication_still_reads_private(self, db):
        db.add_publication('own', privacy='private')
        db.remove_publication('own')
        assert db.get_active_publications() == []
        assert db.is_private_publication('own')

    def test_a_soft_deleted_private_subscription_still_reads_private(
            self, db, sample_stream):
        db.subscribe({**sample_stream, 'privacy': 'private'}, 'wss://r')
        db.unsubscribe('btc-price', 'abc123')
        assert db.is_private_subscription('btc-price', 'abc123')

    def test_an_unknown_level_reads_as_private(self, db, sample_stream):
        db.add_publication('own', privacy='secret')
        db.subscribe({**sample_stream, 'privacy': 'secret'}, 'wss://r')
        assert db.is_private_publication('own')
        assert db.is_private_subscription('btc-price', 'abc123')

    def test_a_stream_that_is_not_there_is_not_private(self, db):
        assert not db.is_private_publication('nothing')
        assert not db.is_private_subscription('nothing', 'nobody')

    def test_a_subscription_is_matched_on_its_provider(self, db, sample_stream):
        db.subscribe({**sample_stream, 'privacy': 'private'}, 'wss://r')
        assert not db.is_private_subscription('btc-price', 'another-provider')


# ── The refusals three routes and the log route share ─────────────


class TestSharedRefusals:
    """`stream_cap_refusal` and `foreign_prediction_refusal`: the one place each sentence lives (the subscribe, predict,
    data-source and derived routes and the agent's log route say them through these)."""

    def test_the_cap_is_not_reached_below_the_total(self, db, sample_stream, monkeypatch):
        db.add_publication('a')
        db.subscribe(sample_stream, 'wss://r')
        monkeypatch.setattr(_mod, 'getMaxTotalStreams', lambda: 3)
        assert _mod.stream_cap_refusal(db) is None

    def test_the_cap_says_the_limit_and_what_to_do_once_publications_and_subscriptions_reach_it(
            self, db, sample_stream, monkeypatch):
        db.add_publication('a')
        db.subscribe(sample_stream, 'wss://r')
        monkeypatch.setattr(_mod, 'getMaxTotalStreams', lambda: 2)
        assert _mod.stream_cap_refusal(db) == (
            'Combined publication+subscription limit reached (2). Remove an existing publication or subscription '
            'before adding a new one.')

    def test_a_prediction_stream_and_an_assigned_subscription_do_not_count(self, db, sample_stream, monkeypatch):
        db.add_publication('a')
        db.add_publication('a_pred', source_stream_name='a', source_provider_pubkey='me')
        db.subscribe(sample_stream, 'wss://r', assigned=True)
        monkeypatch.setattr(_mod, 'getMaxTotalStreams', lambda: 2)
        assert _mod.stream_cap_refusal(db) is None

    def test_the_cap_is_read_when_asked_not_when_the_module_loads(self, db, monkeypatch):
        db.add_publication('a')
        assert _mod.stream_cap_refusal(db) is None
        monkeypatch.setattr(_mod, 'getMaxTotalStreams', lambda: 1)
        assert '(1)' in _mod.stream_cap_refusal(db)

    def test_no_prediction_stream_is_no_refusal(self, db):
        assert _mod.foreign_prediction_refusal(db, 'btc', 'me') is None

    def test_a_prediction_stream_of_ours_is_no_refusal(self, db):
        db.add_publication('btc_pred', source_stream_name='btc', source_provider_pubkey='me')
        assert _mod.foreign_prediction_refusal(db, 'btc', 'me') is None

    def test_a_prediction_stream_of_another_providers_stream_is_refused_with_what_to_do(self, db):
        db.add_publication('btc_pred', source_stream_name='btc', source_provider_pubkey='other')
        assert _mod.foreign_prediction_refusal(db, 'btc', 'me') == (
            'This neuron already predicts a stream named btc from another provider. Stop predicting that one first.')

    def test_a_prediction_stream_that_was_stopped_is_no_refusal(self, db):
        db.add_publication('btc_pred', source_stream_name='btc', source_provider_pubkey='other')
        db.remove_publication('btc_pred')
        assert _mod.foreign_prediction_refusal(db, 'btc', 'me') is None


# ── A write that raises ──────────────────────────────────────────


def _in_another_thread(call):
    """Run `call` in a thread of its own (with its own connection), raising
    what it raised."""
    with ThreadPoolExecutor(1) as pool:
        return pool.submit(call).result()


class TestFailedWrite:
    """A write that raises rolls its connection back: left in a transaction,
    it keeps the database locked against every later write."""

    @pytest.fixture(autouse=True)
    def short_wait(self, db, monkeypatch):
        # for the connections made from here on: a locked database is told at once
        monkeypatch.setattr(_mod, 'SQLITE_BUSY_TIMEOUT_MS', 300)
        db._local.conn = None

    @pytest.mark.parametrize('bad, error', [
        (dict(stream_name='x', requester_pubkey='r', requested_at=2**70), OverflowError),
        (dict(stream_name=None, requester_pubkey='r'), sqlite3.IntegrityError),
    ])
    def test_that_thread_and_the_others_write_on(self, db, bad, error):
        with pytest.raises(error):
            db.add_access_request(**bad)
        assert not db._get_conn().in_transaction
        db.get_all()
        _in_another_thread(lambda: db.save_observation('s', 'p', '1', event_id='e1'))
        db.save_observation('s', 'p', '2', event_id='e2')
        db.save_observation('s', 'p', '3', event_id='e3')
        _in_another_thread(lambda: db.save_observation('s', 'p', '4', event_id='e4'))
        assert db.observation_count('s', 'p') == 4

    def test_nothing_of_a_subscribe_is_kept(self, db, sample_stream, monkeypatch):
        """The failure comes from cascade_privacy, in the middle of subscribe's
        own transaction."""
        def fail(*args):
            raise RuntimeError('boom')
        monkeypatch.setattr(db, '_set_publications_privacy', fail)
        with pytest.raises(RuntimeError, match='boom'):
            db.subscribe({**sample_stream, 'privacy': 'private'}, 'wss://relay')
        assert not db._get_conn().in_transaction
        db.set_meta('k', 'v')  # commits whatever was left open
        assert db.get_all() == []

    def test_nothing_of_a_derived_stream_is_kept(self, db):
        with pytest.raises(sqlite3.IntegrityError):
            db.add_derived('out', 'sum', [{'stream_name': None, 'provider_pubkey': 'p'}],
                           {}, 'default', 'me')
        db.set_meta('k', 'v')
        assert db.get_all_derived() == []

    def test_every_method_that_writes_is_covered(self):
        writing = {name for name, method in vars(NetworkDB).items()
                   if callable(method) and not name.startswith('_')
                   and 'commit()' in inspect.getsource(method)}
        assert len(writing) > 20
        assert not {name for name in writing
                    if not hasattr(getattr(NetworkDB, name), '__wrapped__')}
