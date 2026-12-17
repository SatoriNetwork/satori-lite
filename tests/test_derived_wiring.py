"""Derived streams, sitting 3: the wiring. The publish path's three new parameters, the cadence pin (ten daily values
through the real `_relayPredict`), `derived.next_due`, `derived.ensure` (the auto-creation for Ingest), and the loop
(`_networkDerivedOnce`, `_networkDerivedLoop`).

The runner itself is tests/test_derived_runner.py's; here it runs over the neuron's own methods (start.py's StartupDag
as the pipeline tests build it) with a probe transform, and `_relayPredict` replaced by a recorder where the engine is
not the point. The rules are in docs/derived-streams.md ("The loop", "Timing and numbering", "Auto-creation for
Ingest", "Wiring").
"""
import asyncio
import importlib
import json
import threading
import time
import types
import unittest.mock as mock
from datetime import datetime, timezone

import pytest
from satorilib.satori_nostr import SatoriNostrConfig
from satorilib.satori_nostr.models import DatastreamObservation, InboundObservation

from satorineuron import derived, ingest, network_db
from satorineuron.derived import GRACE, WAIT, next_due
from satorineuron.network_db import NetworkDB
from tests.neuron_start import start
from tests.test_derived_runner import D, D0, DAY, INGEST, KM, LOC, LOC2, RELAY, Probe, inp
from tests.test_ingest import BASE, FakeIngest, theirs  # noqa: F401  (theirs is a fixture)
from tests.test_ingest_e2e import code, ingest_keys, keys, neuron, server, stream_of  # noqa: F401  (fixtures)
from tests.test_network_pipeline import harness, make_observation  # noqa: F401  (harness is a fixture)
from tests.test_relay_path import make_fake

StartupDag = start.StartupDag


def run(coro):
    return asyncio.run(coro)


def at(h, t):
    """The neuron's clock at epoch `t` (the seam `_networkPredictionDue` already reads)."""
    h._utcNow = lambda: datetime.fromtimestamp(t, timezone.utc)


def point(db, t, stream=LOC, provider=INGEST):
    env = json.dumps({'stream_name': stream, 'timestamp': t, 'value': {'tst': t}, 'seq_num': t})
    assert db.save_observation(stream, provider, env, None, t, t)


def rows(db, stream=KM):
    """(seq_num, observed_at, round) of the saved values of a stream, in seq order."""
    return [tuple(r) for r in db._get_conn().execute(
        'SELECT seq_num, observed_at, round FROM observations WHERE stream_name = ? ORDER BY seq_num', (stream,))]


# ── _networkProcessObservation: round_num and predict ────────────────────────


class TestProcessObservation:

    def test_a_given_round_is_the_round_the_value_is_saved_under(self, harness):
        run(harness._networkProcessObservation(make_observation(), round_num=4242))
        assert harness.networkDB.has_round('btc-price', 'pub123', 4242)

    def test_a_given_round_wins_over_the_one_in_the_value(self, harness):
        obs = make_observation(value={'round': 7, 'raw': '1'})
        run(harness._networkProcessObservation(obs, round_num=9))
        assert harness.networkDB.has_round('btc-price', 'pub123', 9)
        assert not harness.networkDB.has_round('btc-price', 'pub123', 7)

    def test_with_no_round_given_the_one_in_the_value_is_still_read(self, harness):
        run(harness._networkProcessObservation(make_observation(value={'round': 7, 'raw': '1'})))
        assert harness.networkDB.has_round('btc-price', 'pub123', 7)

    def test_a_scalar_with_no_round_given_has_none(self, harness):
        run(harness._networkProcessObservation(make_observation()))
        assert harness.networkDB.observed_range('btc-price', 'pub123')  # saved
        assert [r[2] for r in rows(harness.networkDB, 'btc-price')] == [None]

    def _predicting(self, h):
        h.networkDB.add_publication('btc-price_pred', source_stream_name='btc-price', source_provider_pubkey='pub123')
        h.calls = []
        h._relayPredict = lambda s, p, o, v, **k: (h.calls.append((s, o.timestamp, v, k.get('predict', True))), '1.5')[1]

    def test_predict_false_feeds_the_engine_and_makes_no_forecast(self, harness):
        self._predicting(harness)
        run(harness._networkProcessObservation(make_observation(value='3', timestamp=D0), predict=False))
        assert harness.calls == [('btc-price', D0, 3.0, False)]
        assert harness.networkDB.get_predictions('btc-price', 'pub123') == []

    def test_predict_defaults_to_a_forecast_as_before(self, harness):
        self._predicting(harness)
        run(harness._networkProcessObservation(make_observation(value='3', timestamp=D0)))
        assert harness.calls == [('btc-price', D0, 3.0, True)]
        assert [p['value'] for p in harness.networkDB.get_predictions('btc-price', 'pub123')] == ['1.5']

    def test_predict_false_on_a_stream_nothing_predicts_does_nothing_more(self, harness):
        harness._relayPredict = lambda *a, **k: pytest.fail('nothing predicts this stream')
        run(harness._networkProcessObservation(make_observation(), predict=False))
        assert len(harness.networkDB.get_observations('btc-price', 'pub123')) == 1


# ── _networkPublishObservation: timestamp, round_num and predict ─────────────


class TestPublishObservation:

    def _private(self, h, name='mine'):
        h.networkDB.add_publication(name, privacy='private')
        h.networkDB.add_publication(name + '_pred', source_stream_name=name, source_provider_pubkey=h.nostrPubkey,
                                    privacy='private')
        h.calls = []
        h._relayPredict = lambda s, p, o, v, **k: (h.calls.append((o.timestamp, v, k.get('predict', True))), '2.5')[1]
        h.client = mock.AsyncMock()
        h._networkClients['wss://r1'] = h.client

    def test_a_private_value_is_dated_and_keyed_as_told_and_predicted_or_not(self, harness):
        self._private(harness)
        run(harness._networkPublishObservation('mine', 4.5, timestamp=D(3), round_num=D(3), predict=False))
        assert rows(harness.networkDB, 'mine') == [(1, D(3), D(3))]
        assert harness.networkDB.has_round('mine', harness.nostrPubkey, D(3))
        assert harness.calls == [(D(3), 4.5, False)]
        assert harness.networkDB.get_predictions('mine', harness.nostrPubkey) == []

    def test_the_last_value_of_a_pass_is_predicted(self, harness):
        self._private(harness)
        run(harness._networkPublishObservation('mine', 4.5, timestamp=D(3), round_num=D(3), predict=True))
        assert harness.calls == [(D(3), 4.5, True)]
        assert [p['value'] for p in harness.networkDB.get_predictions('mine', harness.nostrPubkey)] == ['2.5']
        assert harness.networkDB.get_predictions('mine', harness.nostrPubkey)[0]['observed_at'] == D(3)

    def test_a_private_value_goes_to_no_relay_and_is_held_for_none(self, harness):
        self._private(harness)
        run(harness._networkPublishObservation('mine', 4.5, timestamp=D(3), round_num=D(3), predict=False))
        run(harness._networkPublishObservation('mine', 5.5, timestamp=D(4), round_num=D(4), predict=True))
        harness.client.publish_observation.assert_not_called()
        assert harness._networkUnsent == {}

    def test_the_seq_is_the_publications_own_counter_in_order(self, harness):
        self._private(harness)
        for n in range(3):
            run(harness._networkPublishObservation('mine', n, timestamp=D(n), round_num=D(n), predict=False))
        assert [r[0] for r in rows(harness.networkDB, 'mine')] == [1, 2, 3]

    def test_called_as_today_it_stamps_now_and_predicts(self, harness):
        self._private(harness)
        before = int(time.time())
        run(harness._networkPublishObservation('mine', 4.5))
        (seq, observed_at, rnd), = rows(harness.networkDB, 'mine')
        assert before <= observed_at <= int(time.time()) and rnd is None
        assert harness.calls[0][2] is True

    def test_a_public_value_is_saved_dated_and_keyed_as_told_and_sent_so(self, harness):
        harness.networkDB.add_publication('open')
        c = mock.AsyncMock()
        harness._networkClients['wss://r1'] = c
        run(harness._networkPublishObservation('open', 4.5, timestamp=D(3), round_num=D(3)))
        assert rows(harness.networkDB, 'open') == [(1, D(3), D(3))]
        assert c.publish_observation.call_args[0][0].timestamp == D(3)

    def test_a_public_value_called_as_today_is_stamped_now(self, harness):
        harness.networkDB.add_publication('open')
        harness._networkClients['wss://r1'] = mock.AsyncMock()
        before = int(time.time())
        run(harness._networkPublishObservation('open', 4.5))
        (seq, observed_at, rnd), = rows(harness.networkDB, 'open')
        assert before <= observed_at <= int(time.time()) and rnd is None

    def test_the_new_parameters_are_keyword_only(self, harness):
        harness.networkDB.add_publication('open')
        with pytest.raises(TypeError):
            run(harness._networkPublishObservation('open', 4.5, None, D(3)))


# ── The cadence pin ──────────────────────────────────────────────────────────


class TestCadencePin:
    """docs/derived-streams.md, Timing and numbering: StreamModel reads the engine's cadence from the timestamps, and
    a derived value is dated at its window's end, a day apart. Ten of them through the real `_relayPredict`, the way
    a pass sends them (all but the last with no forecast), give one."""

    NAME = 'owntracks-ab-km-per-day'
    KMS = [5.2, 0.0, 12.4, 7.9, 3.3, 8.1, 6.6, 0.4, 9.0, 4.7]

    def _feed(self, stamps):
        fake, engine = make_fake([])
        out = []
        for n, (t, v) in enumerate(zip(stamps, self.KMS)):
            obs = types.SimpleNamespace(timestamp=t, value=v, seq_num=n + 1)
            last = n == len(stamps) - 1
            out.append(StartupDag._relayPredict(fake, self.NAME, 'me', obs, v, predict=last))
        return out, engine

    def test_ten_daily_values_give_a_forecast(self):
        out, engine = self._feed([D(n) for n in range(10)])
        assert out[:-1] == [None] * 9
        float(out[-1])
        assert len(engine.streamModels) == 1

    def test_ten_values_across_a_25_hour_day_give_a_forecast(self):
        # Europe/London, 2026-10-25: the clocks go back, so local midnights are 24, 24, 25 and 24 hours apart.
        from satorineuron.derived.windows import next_boundary
        stamps = [int(datetime(2026, 10, 22, tzinfo=timezone.utc).timestamp()) - 3600]  # 00:00 BST on the 22nd
        for _ in range(9):
            stamps.append(next_boundary(stamps[-1], 'Europe/London'))
        assert {b - a for a, b in zip(stamps, stamps[1:])} == {DAY, DAY + 3600}
        out, _ = self._feed(stamps)
        float(out[-1])

    def test_ten_daily_values_each_forecast_end_in_one(self):
        fake, _ = make_fake([])
        outs = []
        for n in range(10):
            obs = types.SimpleNamespace(timestamp=D(n), value=self.KMS[n], seq_num=n + 1)
            outs.append(StartupDag._relayPredict(fake, self.NAME, 'me', obs, self.KMS[n]))
        assert outs[-1] is not None


# ── derived.next_due ─────────────────────────────────────────────────────────


@pytest.fixture
def db(tmp_path):
    return NetworkDB(str(tmp_path / 'network.db'))


def made(db, tz=None, name=KM, inputs=None, transform='km_moved'):
    db.subscribe({'stream_name': LOC, 'nostr_pubkey': INGEST, 'privacy': 'private'}, RELAY)
    return derived.create(db, transform, inputs or [inp()], 'me-pubkey', name, params={'tz': tz} if tz else None)


class TestNextDue:

    def test_a_stream_with_no_points_and_no_cursor_is_due_never(self, db):
        made(db)
        assert next_due(db, KM) is None

    def test_with_no_cursor_it_is_the_first_whole_days_end_plus_grace(self, db):
        made(db)
        point(db, D(0, 12))
        assert next_due(db, KM) == D(2) + GRACE  # the first, partial day is skipped: the window is day 1

    def test_with_a_cursor_it_is_the_next_boundary_plus_grace(self, db):
        made(db)
        db.set_derived_cursor(KM, D(5))
        assert next_due(db, KM) == D(6) + GRACE

    def test_the_boundary_is_the_zones(self, db):
        made(db, tz='Europe/London')
        db.set_derived_cursor(KM, D(5) - 3600)  # 00:00 BST on the 10th of June + 5
        assert next_due(db, KM) == D(6) - 3600 + GRACE

    def test_a_grace_is_taken(self, db):
        made(db)
        db.set_derived_cursor(KM, D(5))
        assert next_due(db, KM, grace=60) == D(6) + 60

    def test_a_removed_or_unknown_stream_is_due_never(self, db):
        made(db)
        db.set_derived_cursor(KM, D(5))
        db.remove_derived(KM)
        assert next_due(db, KM) is None
        assert next_due(db, 'no-such-stream') is None

    def test_it_agrees_with_run_pass_about_what_is_due(self, db):
        """At now == next_due a pass goes past a window, one second before it does not."""
        made(db)
        point(db, D(0, 12))
        point(db, D(1, 12))
        due = next_due(db, KM)
        seen = []

        def publish(name, value, **kw):
            seen.append(name)

        assert derived.run_pass(db, KM, due - 1, publish, 'me-pubkey') == 0
        assert derived.run_pass(db, KM, due, publish, 'me-pubkey') == 1


# ── derived.ensure ───────────────────────────────────────────────────────────

ME = 'me-pubkey'


def subscribe(db, name, key=INGEST, privacy='private'):
    db.subscribe({'stream_name': name, 'nostr_pubkey': key, 'privacy': privacy}, RELAY)


class TestEnsure:

    def test_a_location_stream_of_ingest_gets_a_km_per_day_stream_private_with_its_pred(self, db):
        subscribe(db, 'owntracks-ab-location')
        assert derived.ensure(db, INGEST, ME, 100) == ['owntracks-ab-km-per-day']
        row = db.get_derived('owntracks-ab-km-per-day')
        assert row['transform'] == 'km_moved' and row['active']
        assert row['inputs'] == [{'stream_name': 'owntracks-ab-location', 'provider_pubkey': INGEST}]
        assert row['provider_pubkey'] == ME
        pubs = {p['stream_name']: p for p in db.get_active_publications()}
        assert pubs['owntracks-ab-km-per-day']['privacy'] == 'private'
        assert pubs['owntracks-ab-km-per-day_pred']['privacy'] == 'private'
        assert pubs['owntracks-ab-km-per-day_pred']['source_stream_name'] == 'owntracks-ab-km-per-day'
        assert pubs['owntracks-ab-km-per-day_pred']['source_provider_pubkey'] == ME

    def test_a_device_name_with_hyphens_keeps_them(self, db):
        subscribe(db, 'owntracks-my-pixel-8-location')
        assert derived.ensure(db, INGEST, ME, 100) == ['owntracks-my-pixel-8-km-per-day']

    def test_it_is_made_once_per_input(self, db):
        subscribe(db, 'owntracks-ab-location')
        derived.ensure(db, INGEST, ME, 100)
        assert derived.ensure(db, INGEST, ME, 100) == []
        assert len(db.get_all_derived()) == 1

    def test_a_cursor_it_has_is_left_alone(self, db):
        subscribe(db, 'owntracks-ab-location')
        derived.ensure(db, INGEST, ME, 100)
        db.set_derived_cursor('owntracks-ab-km-per-day', D(5))
        derived.ensure(db, INGEST, ME, 100)
        assert db.get_derived('owntracks-ab-km-per-day')['cursor'] == D(5)

    def test_a_deleted_one_is_never_made_again(self, db):
        subscribe(db, 'owntracks-ab-location')
        derived.ensure(db, INGEST, ME, 100)
        db.remove_derived('owntracks-ab-km-per-day')
        assert derived.ensure(db, INGEST, ME, 100) == []
        assert not db.get_derived('owntracks-ab-km-per-day')['active']

    def test_a_deleted_one_stays_deleted_when_its_input_is_subscribed_again(self, db):
        subscribe(db, 'owntracks-ab-location')
        derived.ensure(db, INGEST, ME, 100)
        db.remove_derived('owntracks-ab-km-per-day')
        db.unsubscribe('owntracks-ab-location', INGEST)
        subscribe(db, 'owntracks-ab-location')
        assert derived.ensure(db, INGEST, ME, 100) == []

    def test_each_phone_gets_its_own(self, db):
        subscribe(db, 'owntracks-ab-location')
        subscribe(db, 'owntracks-cd-location')
        assert sorted(derived.ensure(db, INGEST, ME, 100)) == ['owntracks-ab-km-per-day', 'owntracks-cd-km-per-day']

    def test_only_a_location_stream_of_ingests_key_counts(self, db):
        subscribe(db, 'owntracks-ab-transition')
        subscribe(db, 'owntracks-ab-location', key='someone-else')
        subscribe(db, 'owntracks-location')
        subscribe(db, 'temp_canberra')
        assert derived.ensure(db, INGEST, ME, 100) == []
        assert db.get_all_derived() == []

    def test_a_stream_the_person_unsubscribed_gets_none(self, db):
        subscribe(db, 'owntracks-ab-location')
        db.unsubscribe('owntracks-ab-location', INGEST)
        assert derived.ensure(db, INGEST, ME, 100) == []

    def test_no_key_for_ingest_makes_none(self, db):
        subscribe(db, 'owntracks-ab-location')
        assert derived.ensure(db, None, ME, 100) == []

    def test_it_takes_the_owners_zone_when_it_is_known(self, db):
        derived.set_owner_tz(db, 'Asia/Kolkata')
        subscribe(db, 'owntracks-ab-location')
        derived.ensure(db, INGEST, ME, 100)
        row = db.get_derived('owntracks-ab-km-per-day')
        assert row['params'] == {'tz': 'Asia/Kolkata'} and row['tz_from'] == 'set'

    def test_with_no_zone_known_it_is_utc_and_says_so(self, db):
        subscribe(db, 'owntracks-ab-location')
        derived.ensure(db, INGEST, ME, 100)
        assert db.get_derived('owntracks-ab-km-per-day')['tz_from'] == 'default'

    # The cap: active user publications (no `_pred`) + the person's own active subscriptions, as the routes count it.

    def _used(self, db):
        return db.count_active_user_publications() + db.count_active_subscriptions()

    def test_with_no_room_none_is_made(self, db):
        subscribe(db, 'owntracks-ab-location')
        assert derived.ensure(db, INGEST, ME, self._used(db)) == []
        assert db.get_all_derived() == []
        assert [p['stream_name'] for p in db.get_all_publications()] == []

    def test_with_room_for_one_of_two_one_is_made_and_the_other_waits_for_room(self, db):
        subscribe(db, 'owntracks-ab-location')
        subscribe(db, 'owntracks-cd-location')
        assert len(derived.ensure(db, INGEST, ME, self._used(db) + 1)) == 1
        assert len(db.get_all_derived()) == 1
        assert len(derived.ensure(db, INGEST, ME, self._used(db) + 1)) == 1   # room again: the other
        assert len(db.get_all_derived()) == 2

    def test_a_derived_stream_counts_against_the_cap_it_is_made_under(self, db):
        for d in ('ab', 'cd', 'ef'):
            subscribe(db, f'owntracks-{d}-location')
        cap = self._used(db) + 2
        assert len(derived.ensure(db, INGEST, ME, cap)) == 2
        assert self._used(db) == cap

    def test_a_deleted_one_makes_room_and_is_still_not_made_again(self, db):
        subscribe(db, 'owntracks-ab-location')
        derived.ensure(db, INGEST, ME, 100)
        db.remove_derived('owntracks-ab-km-per-day')
        db.remove_publication('owntracks-ab-km-per-day')
        assert derived.ensure(db, INGEST, ME, 100) == []

    def test_a_name_a_person_made_by_hand_is_not_taken_over(self, db):
        subscribe(db, 'owntracks-ab-location')
        db.add_publication('owntracks-ab-km-per-day', name='mine', description='my own')
        assert derived.ensure(db, INGEST, ME, 100) == []
        assert db.get_derived('owntracks-ab-km-per-day') is None
        assert [p['description'] for p in db.get_all_publications()] == ['my own']

    def test_one_that_cannot_be_made_does_not_stop_the_others(self, db, monkeypatch):
        subscribe(db, 'owntracks-ab-location')
        subscribe(db, 'owntracks-cd-location')
        real = derived.create

        def create(db_, transform, inputs, pubkey, stream_name, **kw):
            if 'ab' in stream_name:
                raise ValueError('boom')
            return real(db_, transform, inputs, pubkey, stream_name, **kw)
        monkeypatch.setattr(importlib.import_module('satorineuron.derived.create'), 'create', create)
        assert derived.ensure(db, INGEST, ME, 100) == ['owntracks-cd-km-per-day']


# ── _networkIngestAsk makes them ─────────────────────────────────────────────

KMNAME = 'owntracks-ab-km-per-day'


class TestIngestAsk:

    def _ask(self, neuron, server, name='owntracks-ab-location'):
        code(neuron)
        stream_of(server, neuron, name)
        neuron._networkConnect = mock.AsyncMock()
        neuron._networkRefreshFollowed = mock.AsyncMock()
        return run(neuron._networkIngestAsk(SatoriNostrConfig))

    def test_the_stream_it_subscribes_gets_its_km_per_day_stream_private(self, neuron, server):
        assert self._ask(neuron, server) is True
        db = neuron.networkDB
        assert db.get_derived(KMNAME)['inputs'] == [
            {'stream_name': 'owntracks-ab-location', 'provider_pubkey': server.public}]
        assert db.is_private_publication(KMNAME) and db.is_private_publication(KMNAME + '_pred')

    def test_the_second_ask_makes_nothing_more(self, neuron, server):
        self._ask(neuron, server)
        run(neuron._networkIngestAsk(SatoriNostrConfig))
        assert len(neuron.networkDB.get_all_derived()) == 1

    def test_a_stream_the_person_deleted_stays_deleted_through_later_asks(self, neuron, server):
        self._ask(neuron, server)
        neuron.networkDB.remove_derived(KMNAME)
        run(neuron._networkIngestAsk(SatoriNostrConfig))
        assert not neuron.networkDB.get_derived(KMNAME)['active']

    def test_a_crash_between_subscribing_and_deriving_is_repaired_on_the_next_ask(self, neuron, server):
        """Subscribed with no derived stream (the ask that subscribed died before it): the next ask, which finds
        nothing new, makes it."""
        self._ask(neuron, server)
        db = neuron.networkDB
        db._get_conn().execute('DELETE FROM derived_inputs')
        db._get_conn().execute('DELETE FROM derived_streams')
        db._get_conn().execute("DELETE FROM publications WHERE stream_name LIKE 'owntracks-ab-km%'")
        db._get_conn().commit()
        assert run(neuron._networkIngestAsk(SatoriNostrConfig)) is False
        assert db.get_derived(KMNAME)['active']

    def test_a_relay_that_cannot_be_reached_does_not_stop_it(self, neuron, server):
        code(neuron)
        stream_of(server, neuron)
        neuron._networkConnect = mock.AsyncMock(side_effect=RuntimeError('no relay'))
        neuron._networkRefreshFollowed = mock.AsyncMock()
        with pytest.raises(RuntimeError):
            run(neuron._networkIngestAsk(SatoriNostrConfig))
        assert neuron.networkDB.get_derived(KMNAME)['active']

    def test_a_failure_of_the_derivation_does_not_fail_the_ask(self, neuron, server, monkeypatch):
        monkeypatch.setattr(derived, 'ensure', mock.Mock(side_effect=RuntimeError('boom')))
        assert self._ask(neuron, server) is True

    def test_the_cap_is_the_networks(self, neuron, server, monkeypatch):
        monkeypatch.setattr(network_db, '_max_total_streams_override', 1)
        self._ask(neuron, server)      # the subscription alone fills it
        assert neuron.networkDB.get_all_derived() == []

    def test_making_one_wakes_the_loop(self, neuron, server):
        async def body():
            neuron._networkLoop = asyncio.get_running_loop()
            neuron._derivedWake = asyncio.Event()
            code(neuron)
            stream_of(server, neuron)
            neuron._networkConnect = mock.AsyncMock()
            neuron._networkRefreshFollowed = mock.AsyncMock()
            await neuron._networkIngestAsk(SatoriNostrConfig)
            await asyncio.sleep(0.05)
            assert neuron._derivedWake.is_set()
            neuron._derivedWake.clear()
            await neuron._networkIngestAsk(SatoriNostrConfig)   # nothing made: no wake
            await asyncio.sleep(0.05)
            assert not neuron._derivedWake.is_set()
        run(body())


# ── The loop ─────────────────────────────────────────────────────────────────

NOW = D(4) + GRACE + 10   # three whole days after the first point's: windows 1->2, 2->3, 3->4 are due


@pytest.fixture
def probe(harness, monkeypatch):
    p = Probe()
    monkeypatch.setitem(derived.REGISTRY, 'probe', p)
    h = harness
    h.networkDB.subscribe({'stream_name': LOC, 'nostr_pubkey': INGEST, 'privacy': 'private'}, RELAY)
    h.calls = []
    h._relayPredict = lambda s, pub, o, v, **k: (h.calls.append((o.timestamp, v, k.get('predict', True))), '1.5')[1]
    return p


def make_stream(h, name=KM, transform='probe', loc=LOC):
    if loc != LOC:
        h.networkDB.subscribe({'stream_name': loc, 'nostr_pubkey': INGEST, 'privacy': 'private'}, RELAY)
    return derived.create(h.networkDB, transform, [inp(loc)], h.nostrPubkey, name)


def seed(h, days=4, loc=LOC):
    for day in range(days):
        point(h.networkDB, D(day, 10), stream=loc)


class TestOnce:

    def test_with_no_derived_streams_it_sleeps_the_hour(self, harness, probe):
        at(harness, NOW)
        assert run(harness._networkDerivedOnce()) == 3600

    def test_a_pass_publishes_the_due_windows_and_forecasts_only_the_last(self, harness, probe):
        make_stream(harness)
        seed(harness)
        at(harness, NOW)
        run(harness._networkDerivedOnce())
        assert rows(harness.networkDB) == [(1, D(2), D(2)), (2, D(3), D(3)), (3, D(4), D(4))]
        assert harness.calls == [(D(2), 1.0, False), (D(3), 1.0, False), (D(4), 1.0, True)]
        assert harness.networkDB.get_derived(KM)['cursor'] == D(4)

    def test_the_values_go_to_no_relay(self, harness, probe):
        make_stream(harness)
        seed(harness)
        c = mock.AsyncMock()
        harness._networkClients['wss://r1'] = c
        harness._networkSend = mock.AsyncMock()
        at(harness, NOW)
        run(harness._networkDerivedOnce())
        c.publish_observation.assert_not_called()
        harness._networkSend.assert_not_called()
        assert harness._networkUnsent == {}

    def test_after_a_pass_it_sleeps_till_the_next_is_due_at_most_an_hour(self, harness, probe):
        make_stream(harness)
        seed(harness)
        at(harness, NOW)
        assert run(harness._networkDerivedOnce()) == 3600          # the next is a day away
        harness.networkDB.set_derived_cursor(KM, D(5))
        at(harness, D(6) + GRACE - 600)
        assert run(harness._networkDerivedOnce()) == 600           # ten minutes away: till then

    def test_a_stream_not_due_is_not_asked(self, harness, probe):
        make_stream(harness)
        seed(harness)
        harness.networkDB.set_derived_cursor(KM, D(5))
        at(harness, D(6) + GRACE - 600)
        run(harness._networkDerivedOnce())
        assert probe.seen == [] and rows(harness.networkDB) == []

    def test_a_stream_with_no_points_yet_waits_the_hour(self, harness, probe):
        make_stream(harness)
        at(harness, NOW)
        assert run(harness._networkDerivedOnce()) == 3600
        assert probe.seen == []

    def test_a_deleted_stream_is_not_run(self, harness, probe):
        make_stream(harness)
        seed(harness)
        harness.networkDB.remove_derived(KM)
        at(harness, NOW)
        assert run(harness._networkDerivedOnce()) == 3600
        assert probe.seen == [] and rows(harness.networkDB) == []

    def test_a_stream_held_by_wait_is_not_a_reason_to_come_back_at_once(self, harness, probe):
        make_stream(harness)
        seed(harness)
        probe.script[D(3)] = WAIT
        at(harness, NOW)
        assert run(harness._networkDerivedOnce()) == 3600
        assert harness.networkDB.get_derived(KM)['cursor'] == D(2)       # the first went through, the second waits
        assert [w.end for w in probe.seen].count(D(3)) == 1

    def test_a_publish_that_saves_nothing_is_not_a_reason_to_come_back_at_once(self, harness, probe):
        make_stream(harness)
        seed(harness)
        harness._networkPublishObservation = mock.AsyncMock(return_value=0)
        at(harness, NOW)
        assert run(harness._networkDerivedOnce()) == 3600
        assert harness.networkDB.get_derived(KM)['cursor'] is None
        assert harness._networkPublishObservation.await_count == 1       # the pass stopped at the first

    def test_a_held_stream_does_not_count_when_another_is_due_sooner(self, harness, probe):
        make_stream(harness)
        seed(harness)
        probe.script[D(3)] = WAIT
        harness.networkDB.set_derived_cursor(KM, D(2))
        make_stream(harness, name='owntracks-cd-km-per-day', loc=LOC2)
        seed(harness, days=1, loc=LOC2)
        harness.networkDB.set_derived_cursor('owntracks-cd-km-per-day', D(4))
        at(harness, D(5) + GRACE - 500)
        assert run(harness._networkDerivedOnce()) == 500        # the held one is not "due now" for the sleep
        assert [w.end for w in probe.seen].count(D(3)) == 1

    def test_one_that_raises_does_not_stop_the_others(self, harness, probe, monkeypatch):
        class Boom(Probe):
            name = 'boom'

            def window(self, win, inputs, params):
                raise RuntimeError('boom')
        monkeypatch.setitem(derived.REGISTRY, 'boom', Boom())
        make_stream(harness, name='owntracks-cd-km-per-day', transform='boom', loc=LOC2)
        make_stream(harness)
        seed(harness)
        seed(harness, loc=LOC2)
        at(harness, NOW)
        assert run(harness._networkDerivedOnce()) == 3600
        assert [r[1] for r in rows(harness.networkDB)] == [D(2), D(3), D(4)]
        assert rows(harness.networkDB, 'owntracks-cd-km-per-day') == []

    def test_the_pass_runs_off_the_event_loop(self, harness, probe):
        make_stream(harness)
        seed(harness)
        threads = []
        real = probe.window

        def window(win, inputs, params):
            threads.append(threading.current_thread())
            return real(win, inputs, params)
        probe.window = window
        at(harness, NOW)
        run(harness._networkDerivedOnce())
        assert threads and all(t is not threading.main_thread() for t in threads)

    def test_a_restart_goes_on_from_the_cursor_with_no_gap_and_no_repeat(self, harness, probe):
        make_stream(harness)
        seed(harness)
        at(harness, D(3) + GRACE + 10)
        run(harness._networkDerivedOnce())
        assert [r[1] for r in rows(harness.networkDB)] == [D(2), D(3)]
        at(harness, NOW)       # the neuron was down, and is up again
        run(harness._networkDerivedOnce())
        assert [r[1] for r in rows(harness.networkDB)] == [D(2), D(3), D(4)]
        assert [r[0] for r in rows(harness.networkDB)] == [1, 2, 3]


class TestLoop:

    def test_it_makes_a_pass_at_once_then_sleeps_till_woken(self, harness):
        async def body():
            harness._networkLoop = asyncio.get_running_loop()
            count = []

            async def once():
                count.append(1)
                return 3600
            harness._networkDerivedOnce = once
            task = asyncio.create_task(harness._networkDerivedLoop())
            await asyncio.sleep(0.2)
            assert len(count) == 1
            harness.derivedWakeSync()
            await asyncio.sleep(0.2)
            assert len(count) == 2
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        run(body())

    def test_it_sleeps_the_time_a_pass_says(self, harness):
        async def body():
            harness._networkLoop = asyncio.get_running_loop()
            count = []

            async def once():
                count.append(time.monotonic())
                return 0.1
            harness._networkDerivedOnce = once
            task = asyncio.create_task(harness._networkDerivedLoop())
            await asyncio.sleep(0.55)
            task.cancel()
            assert 4 <= len(count) <= 7
            gaps = [b - a for a, b in zip(count, count[1:])]
            assert all(g >= 0.09 for g in gaps)
        run(body())

    def test_a_wake_from_another_thread_runs_a_pass(self, harness):
        async def body():
            harness._networkLoop = asyncio.get_running_loop()
            count = []

            async def once():
                count.append(1)
                return 3600
            harness._networkDerivedOnce = once
            task = asyncio.create_task(harness._networkDerivedLoop())
            await asyncio.sleep(0.1)
            threading.Thread(target=harness.derivedWakeSync).start()
            await asyncio.sleep(0.2)
            assert len(count) == 2
            task.cancel()
        run(body())

    def test_a_wake_during_a_pass_is_not_lost(self, harness):
        async def body():
            harness._networkLoop = asyncio.get_running_loop()
            count = []

            async def once():
                count.append(1)
                if len(count) == 1:
                    harness.derivedWakeSync()           # a stream created while it works
                    await asyncio.sleep(0.05)
                return 3600
            harness._networkDerivedOnce = once
            task = asyncio.create_task(harness._networkDerivedLoop())
            await asyncio.sleep(0.3)
            assert len(count) == 2
            task.cancel()
        run(body())

    def test_a_pass_that_fails_is_logged_and_the_next_waits_the_hour(self, harness):
        async def body():
            harness._networkLoop = asyncio.get_running_loop()
            count = []

            async def once():
                count.append(1)
                raise RuntimeError('boom')
            harness._networkDerivedOnce = once
            task = asyncio.create_task(harness._networkDerivedLoop())
            await asyncio.sleep(0.3)
            assert len(count) == 1 and not task.done()
            harness.derivedWakeSync()
            await asyncio.sleep(0.2)
            assert len(count) == 2
            task.cancel()
        run(body())

    def test_a_stream_a_pass_leaves_due_is_not_retried_in_a_tight_loop(self, harness, probe):
        """The real pass over a stream held by WAIT: asked once, then nothing till the hour or a wake."""
        make_stream(harness)
        seed(harness)
        probe.script[D(3)] = WAIT
        at(harness, NOW)

        async def body():
            harness._networkLoop = asyncio.get_running_loop()
            task = asyncio.create_task(harness._networkDerivedLoop())
            await asyncio.sleep(0.6)
            assert [w.end for w in probe.seen].count(D(3)) == 1
            harness.derivedWakeSync()
            await asyncio.sleep(0.3)
            assert [w.end for w in probe.seen].count(D(3)) == 2        # a wake asks again
            task.cancel()
        run(body())

    def test_a_publish_that_saves_nothing_is_not_retried_in_a_tight_loop(self, harness, probe):
        make_stream(harness)
        seed(harness)
        harness._networkPublishObservation = mock.AsyncMock(return_value=0)
        at(harness, NOW)

        async def body():
            harness._networkLoop = asyncio.get_running_loop()
            task = asyncio.create_task(harness._networkDerivedLoop())
            await asyncio.sleep(0.6)
            assert harness._networkPublishObservation.await_count == 1
            task.cancel()
        run(body())

    def test_a_stream_made_after_the_loop_started_is_run_on_the_wake(self, harness, probe):
        seed(harness)
        at(harness, NOW)

        async def body():
            harness._networkLoop = asyncio.get_running_loop()
            task = asyncio.create_task(harness._networkDerivedLoop())
            await asyncio.sleep(0.2)
            assert rows(harness.networkDB) == []
            make_stream(harness)
            harness.derivedWakeSync()
            await asyncio.sleep(0.5)
            assert [r[1] for r in rows(harness.networkDB)] == [D(2), D(3), D(4)]
            task.cancel()
        run(body())

    def test_waking_with_no_loop_running_is_nothing(self, harness):
        harness.derivedWakeSync()   # no `_networkLoop`, no event: not an error
