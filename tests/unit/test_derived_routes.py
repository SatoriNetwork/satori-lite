"""Derived streams, sitting 4a: the routes, through the real routes on a real NetworkDB (docs/derived-streams.md,
"Routes"). Make one, read them, change one's params for its future windows, delete one, see each on the publications
list; and the flips: a stream that turns private takes down what its derived outputs put on the relays (one tombstone
each, forced), and "Show my code" tells the neuron the person's zone, which a stream still on the default follows.

A route that refuses writes nothing and wakes nothing (each failure test says so).
"""
import json
from types import SimpleNamespace
from unittest import mock

import pytest

from satorineuron import derived
from satorineuron.network_db import NetworkDB

ME = 'pub_me'
INGEST = 'pub_ingest'
OTHER = 'pub_other'
LOC = 'owntracks-ab-location'
KM = 'owntracks-ab-km-per-day'
RELAY = 'wss://r1'
USER = 'ab' * 32
PASSWORD = '1765950000.' + 'cd' * 64


@pytest.fixture
def neuron(tmp_path):
    db = NetworkDB(str(tmp_path / 'network.db'))
    calls = []

    def tombstone(name, force=False):
        calls.append((name, force))

    return SimpleNamespace(
        networkDB=db, networkStreams=[], calls=calls, nostrPubkey=ME,
        derivedWakeSync=mock.Mock(),
        refreshFollowedSync=lambda: None,
        announceNowSync=lambda: None,
        publishNowSync=lambda name, value: None,
        triggerNetworkDiscover=lambda: None,
        marketBuyingSync=lambda provider, stream: False,
        marketBuySync=mock.Mock(),
        publishUnsubscribeSync=lambda stream, provider: None,
        tombstonePublicationSync=tombstone,
        ingestUrl='https://ingest.example.test',
        ingestShowCode=mock.Mock(return_value=(USER, PASSWORD)),
        ingestMakeCode=mock.Mock(return_value=(USER, PASSWORD)))


@pytest.fixture
def client(neuron):
    from web.app import create_app
    import web.routes as routes
    app = create_app(testing=True)
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['wallet_open'] = True
        sess['session_id'] = 'sid'
    with mock.patch.dict(routes._session_wallets, {'sid': mock.MagicMock()}), \
            mock.patch.object(routes, 'get_startup', return_value=neuron):
        yield client


def sub(neuron, name=LOC, provider=INGEST, privacy='private'):
    neuron.networkDB.subscribe({'stream_name': name, 'nostr_pubkey': provider, 'privacy': privacy}, RELAY)


def body(name=KM, **more):
    return {'transform': 'km_moved', 'inputs': [{'stream_name': LOC, 'nostr_pubkey': INGEST}],
            'stream_name': name, **more}


def make(client, name=KM, **more):
    return client.post('/api/network/derived', json=body(name, **more))


def put(db, stream, t, value, provider=ME):
    """A value of a stream, as the neuron saves one: its window's end is its observed_at and its round."""
    assert db.save_observation(stream, provider, json.dumps({'stream_name': stream, 'timestamp': t, 'value': value,
                                                             'seq_num': t}), None, t, t, t)


def pub(neuron, name):
    return next((p for p in neuron.networkDB.get_all_publications() if p['stream_name'] == name), None)


def written(neuron):
    """Everything a derived route writes: the publications and the derived rows."""
    return neuron.networkDB.get_all_publications(), neuron.networkDB.get_all_derived()


@pytest.fixture
def made(client, neuron):
    """The km stream of one phone, made."""
    sub(neuron)
    assert make(client).status_code == 200
    neuron.derivedWakeSync.reset_mock()
    return neuron


# ── Making one ───────────────────────────────────────────────────────

class TestCreate:

    def test_it_makes_the_row_the_output_and_its_prediction_stream_and_wakes_the_loop(self, client, neuron):
        sub(neuron)
        r = client.post('/api/network/derived', json={**body(), 'name': 'Km per day'})    # (make's name is the stream's)
        assert r.status_code == 200 and r.get_json()['success'] is True
        row = neuron.networkDB.get_derived(KM)
        assert (row['transform'], row['provider_pubkey'], row['active']) == ('km_moved', ME, 1)
        assert row['inputs'] == [{'stream_name': LOC, 'provider_pubkey': INGEST}]
        assert r.get_json()['derived'] == row
        out, pred = pub(neuron, KM), pub(neuron, KM + '_pred')
        assert (out['name'], out['active'], out['source_stream_name']) == ('Km per day', 1, None)
        assert (pred['source_stream_name'], pred['source_provider_pubkey'], pred['privacy']) == (KM, ME, 'private')
        neuron.derivedWakeSync.assert_called_once_with()

    def test_an_input_may_name_its_provider_as_a_subscription_row_does(self, client, neuron):
        sub(neuron)
        r = client.post('/api/network/derived', json=body(inputs=[{'stream_name': LOC, 'provider_pubkey': INGEST}]))
        assert r.status_code == 200
        assert neuron.networkDB.get_derived(KM)['inputs'] == [{'stream_name': LOC, 'provider_pubkey': INGEST}]

    def test_with_no_name_for_the_output_it_is_the_input_and_the_transform(self, client, neuron):
        sub(neuron)
        data = body()
        del data['stream_name']
        r = client.post('/api/network/derived', json=data)
        assert r.status_code == 200
        assert neuron.networkDB.get_derived(LOC + '-km-moved') is not None

    def test_the_output_is_private_when_its_input_is_private_or_unknown(self, client, neuron):
        sub(neuron)
        make(client)
        make(client, name='from-nowhere', inputs=[{'stream_name': 'nowhere', 'nostr_pubkey': OTHER}])
        assert (pub(neuron, KM)['privacy'], pub(neuron, 'from-nowhere')['privacy']) == ('private', 'private')

    def test_the_output_is_public_when_every_input_is(self, client, neuron):
        sub(neuron, privacy='public')
        make(client)
        assert pub(neuron, KM)['privacy'] == 'public' and pub(neuron, KM + '_pred')['privacy'] == 'private'

    def test_the_owners_zone_is_the_zone_and_a_zone_given_wins(self, client, neuron):
        sub(neuron)
        derived.set_owner_tz(neuron.networkDB, 'Europe/London')
        make(client)
        make(client, name='two', params={'tz': 'Asia/Kolkata'})
        assert [(r['params'], r['tz_from']) for r in neuron.networkDB.get_all_derived()] == [
            ({'tz': 'Europe/London'}, 'set'), ({'tz': 'Asia/Kolkata'}, 'set')]

    def test_with_no_zone_known_it_is_utc_and_says_so(self, client, neuron):
        sub(neuron)
        make(client)
        row = neuron.networkDB.get_derived(KM)
        assert row['params'] == {} and row['tz_from'] == 'default'

    def test_a_deleted_stream_made_again_goes_on_from_its_cursor(self, client, neuron):
        sub(neuron)
        make(client)
        neuron.networkDB.set_derived_cursor(KM, 1765000000)
        client.post('/api/network/publication/remove', json={'stream_name': KM})
        neuron.derivedWakeSync.reset_mock()
        assert make(client).status_code == 200
        row = neuron.networkDB.get_derived(KM)
        assert (row['active'], row['cursor']) == (1, 1765000000)
        assert (pub(neuron, KM)['active'], pub(neuron, KM + '_pred')['active']) == (1, 1)
        neuron.derivedWakeSync.assert_called_once_with()

    @pytest.mark.parametrize('bad', [
        {'transform': 'nope'},
        {'transform': None},
        {'transform': 5},
        {'inputs': []},
        {'inputs': None},
        {'inputs': 'owntracks-ab-location'},
        {'inputs': [{'stream_name': LOC, 'nostr_pubkey': INGEST}, {'stream_name': 'b', 'nostr_pubkey': INGEST}]},
        {'inputs': [{'stream_name': LOC}]},
        {'inputs': [{'nostr_pubkey': INGEST}]},
        {'inputs': ['owntracks-ab-location']},
        {'params': {'tz': 'Mars/Olympus'}},
        {'params': {'nope': 1}},
        {'params': {'acc_max_m': -1}},
        {'params': ['tz']},
        {'stream_name': ''},
        {'stream_name': 5},
        {'stream_name': 'rain_pred'},
        {'name': 5},
    ])
    def test_a_bad_request_is_refused_and_nothing_is_written_or_woken(self, client, neuron, bad):
        sub(neuron)
        r = client.post('/api/network/derived', json={**body(), **bad})
        assert r.status_code == 400 and r.get_json()['error']
        assert written(neuron) == ([], [])
        neuron.derivedWakeSync.assert_not_called()

    def test_no_body_is_refused(self, client, neuron):
        for r in (client.post('/api/network/derived'), client.post('/api/network/derived', json=[1])):
            assert r.status_code == 400
        assert written(neuron) == ([], [])

    def test_a_neuron_with_no_network_key_makes_none(self, client, neuron):
        sub(neuron)
        neuron.nostrPubkey = None
        r = make(client)
        assert r.status_code == 400 and 'key' in r.get_json()['error']
        assert written(neuron) == ([], [])
        neuron.derivedWakeSync.assert_not_called()

    def test_with_no_room_under_the_cap_none_is_made(self, client, neuron):
        sub(neuron)
        used = neuron.networkDB.count_active_user_publications() + neuron.networkDB.count_active_subscriptions()
        with mock.patch('satorineuron.network_db.getMaxTotalStreams', return_value=used):
            r = make(client)
        assert r.status_code == 400 and 'limit' in r.get_json()['error']
        assert written(neuron) == ([], [])
        neuron.derivedWakeSync.assert_not_called()

    def test_with_room_for_one_it_is_made_and_counts(self, client, neuron):
        sub(neuron)
        used = neuron.networkDB.count_active_user_publications() + neuron.networkDB.count_active_subscriptions()
        with mock.patch('satorineuron.network_db.getMaxTotalStreams', return_value=used + 1):
            assert make(client).status_code == 200
            assert make(client, name='two').status_code == 400
        assert [r['stream_name'] for r in neuron.networkDB.get_all_derived()] == [KM]

    def test_a_deleted_one_made_again_is_counted_against_the_cap_as_a_new_one_is(self, client, neuron):
        sub(neuron)
        make(client)
        client.post('/api/network/publication/remove', json={'stream_name': KM})
        used = neuron.networkDB.count_active_user_publications() + neuron.networkDB.count_active_subscriptions()
        with mock.patch('satorineuron.network_db.getMaxTotalStreams', return_value=used):
            assert make(client).status_code == 400
        assert neuron.networkDB.get_derived(KM)['active'] == 0

    def test_a_prediction_stream_another_provider_holds_refuses_it_and_nothing_is_written(self, client, neuron):
        sub(neuron)
        sub(neuron, name=KM, provider=OTHER, privacy='public')
        neuron.networkDB.add_publication(KM + '_pred', source_stream_name=KM, source_provider_pubkey=OTHER)
        r = make(client)
        assert r.status_code == 400 and KM + '_pred' in r.get_json()['error']
        assert pub(neuron, KM) is None and neuron.networkDB.get_derived(KM) is None
        assert pub(neuron, KM + '_pred')['source_provider_pubkey'] == OTHER
        neuron.derivedWakeSync.assert_not_called()

    def test_a_prediction_stream_a_person_made_by_hand_is_not_taken_over(self, client, neuron):
        sub(neuron)
        neuron.networkDB.add_publication(KM + '_pred', name='mine')
        assert make(client).status_code == 400
        assert pub(neuron, KM + '_pred')['name'] == 'mine' and neuron.networkDB.get_derived(KM) is None

    def test_a_prediction_stream_it_already_has_is_its_own_and_makes_no_trouble(self, client, neuron):
        sub(neuron)
        neuron.networkDB.add_publication(KM + '_pred', source_stream_name=KM, source_provider_pubkey=ME)
        assert make(client).status_code == 200

    def test_a_name_a_person_made_by_hand_is_not_taken_over(self, client, neuron):
        sub(neuron)
        neuron.networkDB.add_publication(KM, name='mine', description='my own')
        r = make(client)
        assert r.status_code == 400 and KM in r.get_json()['error']
        assert [(p['name'], p['description']) for p in neuron.networkDB.get_all_publications()] == [('mine', 'my own')]
        assert neuron.networkDB.get_all_derived() == []
        neuron.derivedWakeSync.assert_not_called()

    def test_a_name_a_person_deleted_by_hand_is_not_taken_over_either(self, client, neuron):
        sub(neuron)
        neuron.networkDB.add_publication(KM, name='mine')
        neuron.networkDB.remove_publication(KM)
        assert make(client).status_code == 400
        assert pub(neuron, KM)['active'] == 0 and neuron.networkDB.get_all_derived() == []

    def test_a_derived_stream_that_is_there_is_not_made_over(self, client, neuron):
        sub(neuron)
        make(client, params={'tz': 'Asia/Kolkata'})
        neuron.derivedWakeSync.reset_mock()
        r = make(client)
        assert r.status_code == 400 and 'update' in r.get_json()['error']
        assert neuron.networkDB.get_derived(KM)['params'] == {'tz': 'Asia/Kolkata'}
        neuron.derivedWakeSync.assert_not_called()

    def test_a_deleted_derived_stream_whose_name_a_person_took_by_hand_is_not_taken_back(self, client, neuron):
        sub(neuron)
        make(client)
        client.post('/api/network/publication/remove', json={'stream_name': KM})
        client.post('/api/network/data-source', json={'stream_name': KM, 'name': 'mine'})
        r = make(client)
        assert r.status_code == 400
        assert neuron.networkDB.get_derived(KM)['active'] == 0 and pub(neuron, KM)['name'] == 'mine'


# ── Reading them ─────────────────────────────────────────────────────

class TestRead:

    def test_none_made_is_an_empty_list(self, client):
        r = client.get('/api/network/derived')
        assert r.status_code == 200 and r.get_json() == {'derived': []}

    def test_a_row_with_its_inputs_params_cursor_values_and_last_window(self, client, made):
        made.networkDB.set_derived_params(KM, {'acc_max_m': 50}, 'set')
        made.networkDB.set_derived_cursor(KM, 1765065600)
        put(made.networkDB, KM, 1764979200, 3.5)
        put(made.networkDB, KM, 1765065600, 4.25)
        [row] = client.get('/api/network/derived').get_json()['derived']
        assert (row['stream_name'], row['transform'], row['params'], row['tz_from']) == (
            KM, 'km_moved', {'acc_max_m': 50}, 'set')
        assert row['inputs'] == [{'stream_name': LOC, 'provider_pubkey': INGEST}]
        assert (row['cursor'], row['values'], row['last_window_end']) == (1765065600, 2, 1765065600)

    def test_a_stream_with_no_value_yet(self, client, made):
        [row] = client.get('/api/network/derived').get_json()['derived']
        assert (row['cursor'], row['values'], row['last_window_end']) == (None, 0, None)

    def test_the_last_window_is_that_of_the_newest_value_not_of_the_cursor(self, client, made):
        put(made.networkDB, KM, 1764979200, 3.5)
        made.networkDB.set_derived_cursor(KM, 1765238400)    # two later windows had no value
        [row] = client.get('/api/network/derived').get_json()['derived']
        assert (row['cursor'], row['last_window_end']) == (1765238400, 1764979200)

    def test_values_are_counted_for_the_stream_of_the_row_only(self, client, made):
        put(made.networkDB, KM, 1764979200, 3.5)
        put(made.networkDB, KM, 1764979200, 9.0, provider=OTHER)
        put(made.networkDB, 'other-stream', 1764979200, 9.0)
        [row] = client.get('/api/network/derived').get_json()['derived']
        assert row['values'] == 1

    def test_a_deleted_one_is_listed_only_when_all_is_asked(self, client, made):
        client.post('/api/network/publication/remove', json={'stream_name': KM})
        assert client.get('/api/network/derived').get_json() == {'derived': []}
        [row] = client.get('/api/network/derived?all=1').get_json()['derived']
        assert (row['stream_name'], row['active']) == (KM, 0)

    def test_no_startup_is_a_503(self, client):
        import web.routes as routes
        with mock.patch.object(routes, 'get_startup', return_value=None):
            assert client.get('/api/network/derived').status_code == 503
            assert client.post('/api/network/derived', json=body()).status_code == 503
            assert client.post('/api/network/derived/update', json={}).status_code == 503

    def test_nobody_who_has_not_unlocked_the_wallet_reads_or_makes_any(self, neuron):
        from web.app import create_app
        import web.routes as routes
        with mock.patch.object(routes, 'get_startup', return_value=neuron):
            client = create_app(testing=True).test_client()
            assert client.get('/api/network/derived').status_code == 302
            assert client.post('/api/network/derived', json=body()).status_code == 302
            assert client.post('/api/network/derived/update', json={}).status_code == 302
        assert written(neuron) == ([], [])


# ── Changing one: its params, for the windows to come ────────────────

class TestUpdate:

    def _update(self, client, params, name=KM):
        return client.post('/api/network/derived/update', json={'stream_name': name, 'params': params})

    def test_a_zone_is_the_persons_from_then_on_and_wakes_the_loop(self, client, made):
        made.networkDB.set_derived_cursor(KM, 1765065600)
        r = self._update(client, {'tz': 'Europe/London'})
        assert r.status_code == 200 and r.get_json()['derived'] == made.networkDB.get_derived(KM)
        row = made.networkDB.get_derived(KM)
        assert (row['params'], row['tz_from'], row['cursor']) == ({'tz': 'Europe/London'}, 'set', 1765065600)
        made.derivedWakeSync.assert_called_once_with()

    def test_the_other_params_are_kept(self, client, made):
        made.networkDB.set_derived_params(KM, {'acc_max_m': 50, 'tz': 'Asia/Kolkata'}, 'set')
        self._update(client, {'quiet_days': 5})
        assert made.networkDB.get_derived(KM)['params'] == {'acc_max_m': 50, 'tz': 'Asia/Kolkata', 'quiet_days': 5}

    def test_a_param_given_its_default_is_not_stored_and_a_zone_of_utc_is_still_the_persons(self, client, made):
        self._update(client, {'acc_max_m': 50, 'tz': 'Asia/Kolkata'})
        self._update(client, {'acc_max_m': 100, 'tz': 'UTC'})
        row = made.networkDB.get_derived(KM)
        assert (row['params'], row['tz_from']) == ({}, 'set')

    def test_a_param_that_is_not_the_zone_leaves_where_the_zone_came_from(self, client, made):
        self._update(client, {'acc_max_m': 50})
        assert made.networkDB.get_derived(KM)['tz_from'] == 'default'

    def test_what_is_published_stays_as_it_was(self, client, made):
        put(made.networkDB, KM, 1764979200, 3.5)
        before = (made.networkDB.get_observations(KM, ME), pub(made, KM), pub(made, KM + '_pred'))
        self._update(client, {'tz': 'Europe/London'})
        assert (made.networkDB.get_observations(KM, ME), pub(made, KM), pub(made, KM + '_pred')) == before

    def test_a_window_from_the_cursor_is_cut_in_the_new_zone(self, client, made):
        """Future windows only: the cursor stays, so the next window is the next midnight of the new zone."""
        from satorineuron.derived.windows import next_boundary
        made.networkDB.set_derived_cursor(KM, 1765065600)            # 2025-12-07 00:00 UTC, 05:30 in Kolkata
        self._update(client, {'tz': 'Asia/Kolkata'})
        row = made.networkDB.get_derived(KM)
        assert next_boundary(row['cursor'], derived.validate('km_moved', 1, row['params'])['tz']) == 1765132200

    @pytest.mark.parametrize('bad', [
        {'tz': 'Mars/Olympus'}, {'tz': ''}, {'tz': 5}, {'tz': None}, {'nope': 1}, {'acc_max_m': -1},
        {'acc_max_m': 'many'}, {'quiet_days': 0}])
    def test_a_bad_param_is_refused_and_nothing_changes_or_wakes(self, client, made, bad):
        made.networkDB.set_derived_params(KM, {'acc_max_m': 50}, 'default')
        before = made.networkDB.get_derived(KM)
        r = self._update(client, bad)
        assert r.status_code == 400 and r.get_json()['error']
        assert made.networkDB.get_derived(KM) == before
        made.derivedWakeSync.assert_not_called()

    @pytest.mark.parametrize('payload', [
        {}, {'stream_name': KM}, {'params': {'tz': 'UTC'}}, {'stream_name': KM, 'params': ['tz']},
        {'stream_name': KM, 'params': {}},
        {'stream_name': KM, 'params': 'UTC'}, {'stream_name': 5, 'params': {}}])
    def test_a_request_with_no_stream_or_no_params_is_refused(self, client, made, payload):
        before = made.networkDB.get_derived(KM)
        assert client.post('/api/network/derived/update', json=payload).status_code == 400
        assert made.networkDB.get_derived(KM) == before
        made.derivedWakeSync.assert_not_called()

    def test_no_body_is_refused(self, client, made):
        assert client.post('/api/network/derived/update').status_code == 400

    def test_a_stream_that_is_not_derived_or_was_deleted_is_not_found(self, client, made):
        made.networkDB.add_publication('by-hand')
        assert self._update(client, {'tz': 'UTC'}, name='by-hand').status_code == 404
        assert self._update(client, {'tz': 'UTC'}, name='nothing').status_code == 404
        client.post('/api/network/publication/remove', json={'stream_name': KM})
        made.derivedWakeSync.reset_mock()
        assert self._update(client, {'tz': 'Asia/Kolkata'}).status_code == 404
        assert made.networkDB.get_derived(KM)['params'] == {}
        made.derivedWakeSync.assert_not_called()


# ── Deleting one ─────────────────────────────────────────────────────

class TestRemove:

    def test_the_route_that_removes_a_publication_removes_the_derivation_and_wakes_the_loop(self, client, made):
        put(made.networkDB, KM, 1764979200, 3.5)
        made.networkDB.set_derived_cursor(KM, 1765065600)
        assert client.post('/api/network/publication/remove', json={'stream_name': KM}).status_code == 200
        row = made.networkDB.get_derived(KM)
        assert (row['active'], row['cursor']) == (0, 1765065600)
        assert (pub(made, KM)['active'], pub(made, KM + '_pred')['active']) == (0, 0)
        assert made.networkDB.get_active_derived() == []
        made.derivedWakeSync.assert_called_once_with()

    def test_what_was_saved_stays(self, client, made):
        put(made.networkDB, KM, 1764979200, 3.5)
        client.post('/api/network/publication/remove', json={'stream_name': KM})
        assert len(made.networkDB.get_observations(KM, ME)) == 1

    def test_the_tombstones_are_the_ones_it_already_sends(self, client, made):
        client.post('/api/network/publication/remove', json={'stream_name': KM})
        assert made.calls == [(KM, False), (KM + '_pred', False)]

    def test_a_publication_that_is_not_derived_wakes_nothing(self, client, made):
        made.networkDB.add_publication('by-hand')
        client.post('/api/network/publication/remove', json={'stream_name': 'by-hand'})
        made.derivedWakeSync.assert_not_called()

    def test_a_derived_stream_already_deleted_wakes_nothing(self, client, made):
        client.post('/api/network/publication/remove', json={'stream_name': KM})
        made.derivedWakeSync.reset_mock()
        client.post('/api/network/publication/remove', json={'stream_name': KM})
        made.derivedWakeSync.assert_not_called()


# ── The publications list ────────────────────────────────────────────

class TestPublicationsList:

    def _listed(self, client, query=''):
        return {p['stream_name']: p for p in client.get('/api/network/publications' + query).get_json()['publications']}

    def test_a_derived_row_says_what_it_derives_and_in_which_zone(self, client, made):
        made.networkDB.set_derived_params(KM, {'tz': 'Europe/London'}, 'set')
        made.networkDB.set_derived_cursor(KM, 1765065600)
        d = self._listed(client)[KM]['derived']
        assert d == {'transform': 'km_moved', 'inputs': [{'stream_name': LOC, 'provider_pubkey': INGEST}],
                     'tz': 'Europe/London', 'tz_from': 'set', 'cursor': 1765065600}

    def test_a_stream_that_never_was_told_a_zone_is_in_utc_and_says_it_is_a_default(self, client, made):
        d = self._listed(client)[KM]['derived']
        assert (d['tz'], d['tz_from'], d['cursor']) == ('UTC', 'default', None)

    def test_its_prediction_stream_and_the_others_are_not_derived(self, client, made):
        made.networkDB.add_publication('by-hand')
        listed = self._listed(client)
        assert 'derived' not in listed[KM + '_pred'] and 'derived' not in listed['by-hand']

    def test_a_deleted_one_is_annotated_too_when_all_are_listed(self, client, made):
        client.post('/api/network/publication/remove', json={'stream_name': KM})
        assert KM not in self._listed(client)
        assert self._listed(client, '?all=1')[KM]['derived']['transform'] == 'km_moved'

    def test_a_name_a_person_took_by_hand_after_the_delete_is_no_derived_stream_any_more(self, client, made):
        client.post('/api/network/publication/remove', json={'stream_name': KM})
        client.post('/api/network/data-source', json={'stream_name': KM, 'name': 'mine'})
        assert 'derived' not in self._listed(client)[KM]


# ── Where a stream turns private: what a public output put on the relays comes down ──────────────────────

class TestFlips:

    def _public_output(self, client, neuron):
        """A derived output of a public subscription, public and announced."""
        sub(neuron, name='gold', provider=OTHER, privacy='public')
        r = make(client, name='gold-km', inputs=[{'stream_name': 'gold', 'nostr_pubkey': OTHER}])
        assert r.status_code == 200 and pub(neuron, 'gold-km')['privacy'] == 'public'
        neuron.calls.clear()

    def _subscribe(self, client, privacy):
        return client.post('/api/network/subscribe', json={
            'stream_name': 'gold', 'nostr_pubkey': OTHER, 'relay_url': RELAY, 'privacy': privacy})

    def test_a_subscription_made_private_takes_down_the_output_that_reads_it_once(self, client, neuron):
        self._public_output(client, neuron)
        assert self._subscribe(client, 'private').status_code == 200
        assert neuron.calls == [('gold-km', True)]
        assert pub(neuron, 'gold-km')['privacy'] == 'private'

    def test_what_reads_that_output_comes_down_with_it(self, client, neuron):
        self._public_output(client, neuron)
        make(client, name='gold-km-again', inputs=[{'stream_name': 'gold-km', 'nostr_pubkey': ME}])
        assert pub(neuron, 'gold-km-again')['privacy'] == 'public'
        neuron.calls.clear()
        self._subscribe(client, 'private')
        assert sorted(neuron.calls) == [('gold-km', True), ('gold-km-again', True)]

    def test_the_prediction_stream_of_the_stream_comes_down_with_the_output(self, client, neuron):
        self._public_output(client, neuron)
        client.post('/api/network/predict', json={'stream_name': 'gold', 'nostr_pubkey': OTHER})
        assert pub(neuron, 'gold_pred')['privacy'] == 'public'
        self._subscribe(client, 'private')
        assert sorted(neuron.calls) == [('gold-km', True), ('gold_pred', True)]

    def test_a_second_time_takes_down_nothing_more(self, client, neuron):
        self._public_output(client, neuron)
        self._subscribe(client, 'private')
        neuron.calls.clear()
        self._subscribe(client, 'private')
        self._subscribe(client, 'public')
        assert neuron.calls == []
        assert pub(neuron, 'gold-km')['privacy'] == 'private', 'it ratchets private: a stream turning public changes none'

    def test_an_output_that_was_private_is_not_taken_down(self, client, neuron):
        sub(neuron, name='gold', provider=OTHER, privacy='private')
        make(client, name='gold-km', inputs=[{'stream_name': 'gold', 'nostr_pubkey': OTHER}])
        self._subscribe(client, 'private')
        assert neuron.calls == []

    def test_a_deleted_output_is_not_taken_down_again_it_was_when_it_was_deleted(self, client, neuron):
        self._public_output(client, neuron)
        client.post('/api/network/publication/remove', json={'stream_name': 'gold-km'})
        neuron.calls.clear()
        self._subscribe(client, 'private')
        assert neuron.calls == []
        assert pub(neuron, 'gold-km')['privacy'] == 'private'

    def test_a_subscription_that_names_no_privacy_takes_down_nothing(self, client, neuron):
        self._public_output(client, neuron)
        r = client.post('/api/network/subscribe', json={'stream_name': 'gold', 'nostr_pubkey': OTHER, 'relay_url': RELAY})
        assert r.status_code == 200 and neuron.calls == []
        assert pub(neuron, 'gold-km')['privacy'] == 'public'

    def test_a_subscription_the_route_refuses_takes_down_nothing(self, client, neuron):
        self._public_output(client, neuron)
        r = self._subscribe(client, 'secret')
        assert r.status_code == 400 and neuron.calls == []

    # The data-source route: its own tombstones (the source, its announced _pred) and, from the list the cascade
    # returns, what derives from it; none twice.

    def _source(self, client, privacy):
        return client.post('/api/network/data-source', json={'stream_name': 'rain', 'name': 'Rain', 'privacy': privacy})

    def _public_rain_output(self, client, neuron):
        assert self._source(client, 'public').status_code == 200
        r = make(client, name='rain-km', inputs=[{'stream_name': 'rain', 'nostr_pubkey': ME}])
        assert r.status_code == 200 and pub(neuron, 'rain-km')['privacy'] == 'public'
        neuron.calls.clear()

    def test_a_source_made_private_takes_down_itself_and_the_output_that_reads_it_once_each(self, client, neuron):
        self._public_rain_output(client, neuron)
        assert self._source(client, 'private').status_code == 200
        assert sorted(neuron.calls) == [('rain', True), ('rain-km', True)]
        assert pub(neuron, 'rain-km')['privacy'] == 'private'

    def test_the_announced_prediction_stream_of_the_source_is_not_taken_down_twice(self, client, neuron):
        self._public_rain_output(client, neuron)
        neuron.networkDB.add_publication('rain_pred', source_stream_name='rain', source_provider_pubkey=ME)
        self._source(client, 'private')
        assert sorted(neuron.calls) == [('rain', True), ('rain-km', True), ('rain_pred', True)]

    def test_what_reads_the_output_comes_down_as_well(self, client, neuron):
        self._public_rain_output(client, neuron)
        make(client, name='rain-km-again', inputs=[{'stream_name': 'rain-km', 'nostr_pubkey': ME}])
        neuron.calls.clear()
        self._source(client, 'private')
        assert sorted(neuron.calls) == [('rain', True), ('rain-km', True), ('rain-km-again', True)]

    def test_a_deleted_output_is_not_taken_down_by_a_source_made_private(self, client, neuron):
        self._public_rain_output(client, neuron)
        client.post('/api/network/publication/remove', json={'stream_name': 'rain-km'})
        neuron.calls.clear()
        self._source(client, 'private')
        assert neuron.calls == [('rain', True)]

    def test_a_save_that_changes_no_privacy_takes_down_nothing(self, client, neuron):
        self._public_rain_output(client, neuron)
        self._source(client, 'public')
        self._source(client, 'private')
        neuron.calls.clear()
        self._source(client, 'private')
        client.post('/api/network/data-source', json={'stream_name': 'rain', 'name': 'Rain'})
        assert neuron.calls == []


# ── "Show my code" tells the neuron the person's zone ────────────────

class TestOwnersZone:

    def _show(self, client, **payload):
        return client.post('/api/ingest/code', json=payload)

    def test_a_zone_given_is_kept_and_the_code_is_shown_as_before(self, client, neuron):
        r = self._show(client, tz='Europe/London')
        assert r.status_code == 200 and (r.get_json()['username'], r.get_json()['password']) == (USER, PASSWORD)
        assert derived.owner_tz(neuron.networkDB) == 'Europe/London'
        assert r.get_json()['tz_taken'] is True

    @pytest.mark.parametrize('bad', ['Mars/Olympus', '', '../etc/passwd', 5, ['UTC'], {'a': 1}, True])
    def test_a_value_that_is_no_zone_never_refuses_the_code_it_is_ignored_logged_and_said_so(
            self, client, neuron, bad, caplog):
        """A browser on an old system can send a name this neuron's tzdata lacks: its person still gets the code."""
        sub(neuron)
        make(client)
        derived.set_owner_tz(neuron.networkDB, 'Asia/Kolkata')
        neuron.networkDB.set_derived_params(KM, {}, 'default')
        neuron.derivedWakeSync.reset_mock()
        with caplog.at_level('WARNING'):
            r = self._show(client, tz=bad)
        assert r.status_code == 200 and (r.get_json()['username'], r.get_json()['password']) == (USER, PASSWORD)
        assert r.get_json()['tz_taken'] is False
        assert 'no time zone' in caplog.text
        neuron.ingestShowCode.assert_called_once_with()
        assert derived.owner_tz(neuron.networkDB) == 'Asia/Kolkata'
        row = neuron.networkDB.get_derived(KM)
        assert (row['params'], row['tz_from']) == ({}, 'default')
        neuron.derivedWakeSync.assert_not_called()

    @pytest.mark.parametrize('payload', [{}, {'tz': None}, {'other': 1}])
    def test_none_given_changes_nothing_and_the_answer_says_nothing_of_a_zone(self, client, neuron, payload):
        derived.set_owner_tz(neuron.networkDB, 'Asia/Kolkata')
        r = client.post('/api/ingest/code', json=payload)
        assert r.status_code == 200 and 'tz_taken' not in r.get_json()
        assert derived.owner_tz(neuron.networkDB) == 'Asia/Kolkata'

    def test_no_body_and_a_body_that_is_no_object_give_none(self, client, neuron):
        assert client.post('/api/ingest/code').status_code == 200
        assert client.post('/api/ingest/code', json=['Europe/London']).status_code == 200
        assert client.post('/api/ingest/code', data='not json', content_type='text/plain').status_code == 200
        assert derived.owner_tz(neuron.networkDB) is None

    def test_a_stream_still_on_the_default_zone_follows_it_from_its_next_window_and_wakes_the_loop(self, client, made):
        made.networkDB.set_derived_cursor(KM, 1765065600)
        self._show(client, tz='Asia/Kolkata')
        row = made.networkDB.get_derived(KM)
        assert (row['params'], row['tz_from'], row['cursor']) == ({'tz': 'Asia/Kolkata'}, 'set', 1765065600)
        made.derivedWakeSync.assert_called_once_with()

    def test_a_stream_whose_zone_the_person_set_keeps_it(self, client, neuron):
        sub(neuron)
        make(client, params={'tz': 'Asia/Kolkata'})
        neuron.derivedWakeSync.reset_mock()
        self._show(client, tz='Europe/London')
        assert neuron.networkDB.get_derived(KM)['params'] == {'tz': 'Asia/Kolkata'}
        neuron.derivedWakeSync.assert_not_called()

    def test_once_it_follows_it_is_the_persons_and_a_later_zone_does_not_move_it(self, client, made):
        self._show(client, tz='Asia/Kolkata')
        made.derivedWakeSync.reset_mock()
        self._show(client, tz='Europe/London')
        assert made.networkDB.get_derived(KM)['params'] == {'tz': 'Asia/Kolkata'}
        assert derived.owner_tz(made.networkDB) == 'Europe/London'
        made.derivedWakeSync.assert_not_called()

    def test_a_zone_of_utc_is_a_zone_the_person_has(self, client, made):
        self._show(client, tz='UTC')
        row = made.networkDB.get_derived(KM)
        assert (row['params'], row['tz_from']) == ({}, 'set')

    def test_a_deleted_stream_is_left_as_it_was(self, client, made):
        client.post('/api/network/publication/remove', json={'stream_name': KM})
        made.derivedWakeSync.reset_mock()
        self._show(client, tz='Asia/Kolkata')
        assert made.networkDB.get_derived(KM)['tz_from'] == 'default'
        made.derivedWakeSync.assert_not_called()

    def test_no_stream_to_move_wakes_nothing(self, client, neuron):
        self._show(client, tz='Asia/Kolkata')
        neuron.derivedWakeSync.assert_not_called()

    def test_a_stream_made_after_the_zone_is_known_takes_it(self, client, neuron):
        self._show(client, tz='Asia/Kolkata')
        sub(neuron)
        make(client)
        row = neuron.networkDB.get_derived(KM)
        assert (row['params'], row['tz_from']) == ({'tz': 'Asia/Kolkata'}, 'set')

    def test_a_new_code_does_not_take_a_zone(self, client, neuron):
        assert client.post('/api/ingest/code/new', json={'tz': 'Asia/Kolkata'}).status_code == 200
        assert derived.owner_tz(neuron.networkDB) is None
