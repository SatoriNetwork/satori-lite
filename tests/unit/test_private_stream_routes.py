"""A stream's privacy through the real routes, on a real NetworkDB: the data-source
route makes a private source and its prediction stream and cascades a change, the
subscribe route keeps what it was told and refuses a paid private subscription, and
what the route refuses it writes none of. A private stream is predicted on this
neuron and published nowhere (the gates are in test_network_pipeline.py)."""
from types import SimpleNamespace
from unittest import mock

import pytest

from satorineuron.network_db import NetworkDB

ME = 'pub_me'
GOLD = {'stream_name': 'gold', 'nostr_pubkey': 'pub_a', 'name': 'Gold', 'description': 'spot',
        'cadence_seconds': 3600, 'price_per_obs': 0, 'encrypted': False, 'tags': ['metal']}


@pytest.fixture
def neuron(tmp_path):
    db = NetworkDB(str(tmp_path / 'network.db'))
    calls = []

    def tombstone(name, force=False):
        # what the row says at the moment the route asks: a flip asks before it sets privacy
        calls.append(('tombstone', name, force, db.is_private_publication(name)))

    return SimpleNamespace(
        networkDB=db, networkStreams=[], calls=calls, nostrPubkey=ME,
        refreshFollowedSync=lambda: None,
        announceNowSync=lambda: None,
        publishNowSync=lambda name, value: None,
        triggerNetworkDiscover=lambda: None,
        marketBuyingSync=lambda provider, stream: False,
        marketBuySync=mock.Mock(),
        publishUnsubscribeSync=lambda stream, provider: None,
        tombstonePublicationSync=tombstone)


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


def _create(client, privacy='<absent>', name='rain', **more):
    body = {'stream_name': name, 'name': 'Rain', 'description': 'mm', **more}
    if privacy != '<absent>':
        body['privacy'] = privacy
    return client.post('/api/network/data-source', json=body)


def _pub(neuron, name):
    return next((p for p in neuron.networkDB.get_all_publications() if p['stream_name'] == name), None)


def _written(neuron):
    """Everything the data-source route writes."""
    return (neuron.networkDB.get_all_publications(),
            neuron.networkDB.get_data_source('rain'))


# ── Making a data source ────────────────────────────────────────────

def test_a_private_source_is_made_with_its_private_prediction_stream(client, neuron):
    r = _create(client, 'private')
    assert r.status_code == 200
    assert (_pub(neuron, 'rain')['privacy'], _pub(neuron, 'rain')['active']) == ('private', 1)
    pred = _pub(neuron, 'rain_pred')
    assert (pred['privacy'], pred['active'], pred['source_stream_name'],
            pred['source_provider_pubkey']) == ('private', 1, 'rain', ME)
    assert neuron.networkDB.is_predicting('rain', ME)
    assert neuron.calls == []               # a new private stream was never public: no tombstone


def test_a_public_source_is_public_and_makes_no_prediction_stream(client, neuron):
    assert _create(client, 'public').status_code == 200
    assert _pub(neuron, 'rain')['privacy'] == 'public'
    assert _pub(neuron, 'rain_pred') is None


def test_a_page_that_sends_no_privacy_makes_a_public_source(client, neuron):
    assert _create(client).status_code == 200
    assert _pub(neuron, 'rain')['privacy'] == 'public'


@pytest.mark.parametrize('bad', ['secret', '', 'PRIVATE', 1, True, ['private']])
def test_any_privacy_but_public_or_private_is_refused_and_nothing_is_written(client, neuron, bad):
    r = _create(client, bad)
    assert r.status_code == 400 and 'privacy' in r.get_json()['error']
    assert _written(neuron) == ([], None)


def test_a_private_source_with_a_price_is_refused_and_nothing_is_written(client, neuron):
    r = _create(client, 'private', price_per_obs=5)
    assert r.status_code == 400 and 'price' in r.get_json()['error']
    assert _written(neuron) == ([], None)
    assert neuron.calls == []


def test_a_private_source_with_a_zero_price_is_allowed(client, neuron):
    assert _create(client, 'private', price_per_obs=0).status_code == 200
    assert _create(client, 'private', price_per_obs='0').status_code == 200


def test_a_price_on_a_source_that_is_private_already_is_refused_when_the_page_sends_no_privacy(client, neuron):
    _create(client, 'private')
    r = _create(client, price_per_obs=5)
    assert r.status_code == 400
    assert (_pub(neuron, 'rain')['privacy'], _pub(neuron, 'rain')['price_per_obs']) == ('private', 0)


def test_a_private_source_named_like_a_prediction_stream_makes_no_prediction_of_it(client, neuron):
    assert _create(client, 'private', name='rain_pred').status_code == 200
    assert _pub(neuron, 'rain_pred_pred') is None


# ── Public sources and their prediction streams ─────────────────────

def test_a_public_save_leaves_the_prediction_stream_the_user_made(client, neuron):
    _create(client, 'public')
    neuron.networkDB.add_publication('rain_pred', source_stream_name='rain', source_provider_pubkey=ME)
    assert _create(client, 'public').status_code == 200
    pred = _pub(neuron, 'rain_pred')
    assert (pred['active'], pred['privacy']) == (1, 'public')
    assert neuron.calls == []


# ── Changing privacy ────────────────────────────────────────────────

def test_a_private_source_made_public_makes_its_prediction_stream_public_and_keeps_it(client, neuron):
    _create(client, 'private')
    assert _create(client, 'public').status_code == 200
    assert (_pub(neuron, 'rain')['privacy'], _pub(neuron, 'rain_pred')['privacy'],
            _pub(neuron, 'rain_pred')['active']) == ('public', 'public', 1)
    assert neuron.calls == []               # nothing was on a relay to take down


def test_a_public_source_made_private_is_tombstoned_once_before_it_is_private(client, neuron):
    _create(client, 'public')
    assert _create(client, 'private').status_code == 200
    # asked while the row still said public, and forced because it will be private when it runs
    assert neuron.calls == [('tombstone', 'rain', True, False)]
    assert (_pub(neuron, 'rain')['privacy'], _pub(neuron, 'rain_pred')['privacy'],
            _pub(neuron, 'rain_pred')['active']) == ('private', 'private', 1)


def test_a_public_sources_announced_prediction_stream_is_tombstoned_with_it(client, neuron):
    _create(client, 'public')
    neuron.networkDB.add_publication('rain_pred', source_stream_name='rain', source_provider_pubkey=ME)
    _create(client, 'private')
    assert neuron.calls == [('tombstone', 'rain', True, False), ('tombstone', 'rain_pred', True, False)]
    assert _pub(neuron, 'rain_pred')['privacy'] == 'private'


def test_a_change_of_privacy_that_changes_nothing_tombstones_nothing(client, neuron):
    _create(client, 'public')
    _create(client, 'public')
    _create(client, 'private')
    neuron.calls.clear()
    _create(client, 'private')
    _create(client)
    assert neuron.calls == []


def test_a_deleted_public_source_made_private_has_nothing_to_tombstone(client, neuron):
    _create(client, 'public')
    neuron.networkDB.remove_publication('rain')          # the remove route tombstoned it
    _create(client, 'private')
    assert neuron.calls == []
    assert _pub(neuron, 'rain')['privacy'] == 'private' and _pub(neuron, 'rain')['active'] == 1


def test_a_source_made_private_reactivates_its_deleted_prediction_stream(client, neuron):
    _create(client, 'public')
    neuron.networkDB.add_publication('rain_pred', source_stream_name='rain', source_provider_pubkey=ME)
    neuron.networkDB.remove_publication('rain_pred')
    _create(client, 'private')
    pred = _pub(neuron, 'rain_pred')
    assert (pred['active'], pred['privacy']) == (1, 'private')


def test_a_private_save_makes_the_prediction_stream_again_when_it_was_stopped(client, neuron):
    _create(client, 'private')
    neuron.networkDB.remove_publication('rain_pred')      # stop-predict
    _create(client, 'private')
    assert (_pub(neuron, 'rain_pred')['active'], neuron.networkDB.is_predicting('rain', ME)) == (1, True)


def test_a_page_that_sends_no_privacy_keeps_a_private_source_private(client, neuron):
    _create(client, 'private')
    assert _create(client, description='edited').status_code == 200
    assert (_pub(neuron, 'rain')['privacy'], _pub(neuron, 'rain_pred')['privacy']) == ('private', 'private')
    assert neuron.calls == []


def test_a_prediction_stream_another_provider_holds_refuses_a_private_source_and_nothing_is_written(client, neuron):
    neuron.networkDB.subscribe({**GOLD, 'stream_name': 'rain'}, 'wss://r1')
    neuron.networkDB.add_publication('rain_pred', source_stream_name='rain', source_provider_pubkey='pub_a')
    r = _create(client, 'private')
    assert r.status_code == 400 and 'another provider' in r.get_json()['error']
    assert _pub(neuron, 'rain') is None and neuron.networkDB.get_data_source('rain') is None
    assert _pub(neuron, 'rain_pred')['source_provider_pubkey'] == 'pub_a'


# ── Reading it back ─────────────────────────────────────────────────

def test_the_data_source_the_page_loads_says_whether_it_is_private(client, neuron):
    _create(client, 'private')
    _create(client, 'public', name='snow')
    got = lambda name: client.get('/api/network/data-source', query_string={'stream_name': name}).get_json()
    assert got('rain')['data_source']['privacy'] == 'private'
    assert got('snow')['data_source']['privacy'] == 'public'


# ── Subscribing ─────────────────────────────────────────────────────

def _subscribe(client, **more):
    return client.post('/api/network/subscribe', json={**GOLD, 'relay_url': 'wss://r1', **more})


def _sub(neuron, provider='pub_a'):
    return next(s for s in neuron.networkDB.get_all()
                if s['stream_name'] == 'gold' and s['provider_pubkey'] == provider)


def test_a_private_subscription_is_kept_private_and_its_prediction_stream_with_it(client, neuron):
    _subscribe(client)
    client.post('/api/network/predict', json={'stream_name': 'gold', 'nostr_pubkey': 'pub_a'})
    assert _pub(neuron, 'gold_pred')['privacy'] == 'public'
    assert _subscribe(client, privacy='private').status_code == 200
    assert (_sub(neuron)['privacy'], _pub(neuron, 'gold_pred')['privacy']) == ('private', 'private')


def test_a_subscription_with_a_bad_privacy_is_refused_and_nothing_is_written(client, neuron):
    r = _subscribe(client, privacy='secret')
    assert r.status_code == 400 and 'privacy' in r.get_json()['error']
    assert neuron.networkDB.get_all() == []


def test_a_private_subscription_to_a_priced_stream_is_refused_before_anything_is_bought(client, neuron):
    neuron.networkStreams = [{**GOLD, 'price_per_obs': 7}]
    r = _subscribe(client, privacy='private')
    assert r.status_code == 400 and 'price' in r.get_json()['error']
    neuron.marketBuySync.assert_not_called()
    assert neuron.networkDB.get_all() == []


def test_a_priced_stream_is_still_bought_when_the_subscription_is_public(client, neuron):
    neuron.networkStreams = [{**GOLD, 'price_per_obs': 7}]
    assert _subscribe(client, privacy='public').status_code == 200
    neuron.marketBuySync.assert_called_once()
    assert _sub(neuron)['privacy'] == 'public'


def test_a_resubscribe_that_sends_the_keys_only_keeps_a_subscription_private(client, neuron):
    _subscribe(client, privacy='private')
    client.post('/api/network/unsubscribe', json={'stream_name': 'gold', 'nostr_pubkey': 'pub_a'})
    r = client.post('/api/network/subscribe',
                    json={'stream_name': 'gold', 'nostr_pubkey': 'pub_a', 'relay_url': 'wss://r1'})
    assert r.status_code == 200
    assert _sub(neuron)['privacy'] == 'private'


def test_a_resubscribe_to_a_stream_listed_with_a_price_since_does_not_buy_a_private_one(client, neuron):
    _subscribe(client, privacy='private')
    neuron.networkStreams = [{**GOLD, 'price_per_obs': 7}]
    r = client.post('/api/network/subscribe',
                    json={'stream_name': 'gold', 'nostr_pubkey': 'pub_a', 'relay_url': 'wss://r1'})
    assert r.status_code == 400
    neuron.marketBuySync.assert_not_called()


def test_a_discovery_listing_cannot_make_a_private_subscription_public(client, neuron):
    neuron.networkStreams = [{**GOLD, 'privacy': 'public'}]
    _subscribe(client, privacy='private')
    assert _sub(neuron)['privacy'] == 'private'


def test_a_subscription_the_page_says_nothing_of_is_public(client, neuron):
    assert _subscribe(client).status_code == 200
    assert _sub(neuron)['privacy'] == 'public'


def test_a_private_source_is_refused_while_the_neuron_has_no_network_key(client, neuron):
    neuron.nostrPubkey = None           # it could not make the prediction stream it must have
    r = _create(client, 'private')
    assert r.status_code == 400 and 'network key' in r.get_json()['error']
    assert _written(neuron) == ([], None)
    assert _create(client, 'public').status_code == 200


# ── The form ────────────────────────────────────────────────────────

def test_the_data_source_form_has_the_private_box_and_sends_loads_and_resets_it(client):
    page = client.get('/p2p').get_data(as_text=True)
    assert 'id="dsPrivate"' in page and 'never published' in page          # the box and what it means
    assert "privacy: document.getElementById('dsPrivate').checked ? 'private' : 'public'" in page  # sent
    assert "document.getElementById('dsPrivate').checked = (ds.privacy || 'public') !== 'public'" in page  # loaded
    assert "document.getElementById('dsPrivate').checked = false" in page  # reset on new
