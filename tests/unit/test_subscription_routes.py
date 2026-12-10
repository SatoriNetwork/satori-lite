"""Subscribing, unsubscribing and predicting through the real routes, on a real
NetworkDB: what a subscription keeps when it is made again, and that predicting
one provider's stream leaves another provider's stream of the same name alone."""
from types import SimpleNamespace
from unittest import mock

import pytest

from satorineuron.network_db import NetworkDB

GOLD = {'stream_name': 'gold', 'nostr_pubkey': 'pub_a', 'name': 'Gold', 'description': 'spot',
        'cadence_seconds': 3600, 'price_per_obs': 0, 'encrypted': False, 'tags': ['metal']}


@pytest.fixture
def neuron(tmp_path):
    db = NetworkDB(str(tmp_path / 'network.db'))
    calls = []
    startup = SimpleNamespace(
        networkDB=db, networkStreams=[], calls=calls,
        refreshFollowedSync=lambda: None,
        announceNowSync=lambda: None,
        marketBuyingSync=lambda provider, stream: False,
        publishUnsubscribeSync=lambda stream, provider: None,
        tombstonePublicationSync=lambda name: calls.append(('tombstone', name)))
    return startup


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


def _row(neuron, name='gold', provider='pub_a'):
    return next(s for s in neuron.networkDB.get_all()
                if s['stream_name'] == name and s['provider_pubkey'] == provider)


def test_a_resubscribe_that_sends_the_keys_only_keeps_what_the_subscription_held(client, neuron):
    assert client.post('/api/network/subscribe', json={**GOLD, 'relay_url': 'wss://r1'}).status_code == 200
    client.post('/api/network/unsubscribe', json={'stream_name': 'gold', 'nostr_pubkey': 'pub_a'})
    # the Pub/Sub page's Resubscribe
    r = client.post('/api/network/subscribe',
                    json={'stream_name': 'gold', 'nostr_pubkey': 'pub_a', 'relay_url': 'wss://r1'})
    assert r.status_code == 200
    row = _row(neuron)
    assert (row['active'], row['name'], row['description'], row['cadence_seconds'], row['tags'],
            row['relay_url']) == (1, 'Gold', 'spot', 3600, 'metal', 'wss://r1')


def test_what_discovery_lists_stands_over_what_the_page_sent(client, neuron):
    neuron.networkStreams = [{**GOLD, 'cadence_seconds': 600, 'name': 'Gold, listed'}]
    client.post('/api/network/subscribe', json={**GOLD, 'cadence_seconds': 5, 'relay_url': 'wss://r1'})
    row = _row(neuron)
    assert (row['cadence_seconds'], row['name']) == (600, 'Gold, listed')


def test_a_first_subscription_keeps_what_the_page_sent(client, neuron):
    client.post('/api/network/subscribe', json={**GOLD, 'relay_url': 'wss://r1'})
    row = _row(neuron)
    assert (row['name'], row['cadence_seconds'], row['tags'], row['relay_url']) == (
        'Gold', 3600, 'metal', 'wss://r1')


# ── Two providers, one stream name ──────────────────────────────────

def _both(client):
    for provider in ('pub_a', 'pub_b'):
        client.post('/api/network/subscribe',
                    json={**GOLD, 'nostr_pubkey': provider, 'relay_url': 'wss://r1'})
    assert client.post('/api/network/predict',
                       json={'stream_name': 'gold', 'nostr_pubkey': 'pub_a'}).status_code == 200


def test_predicting_another_providers_stream_of_the_same_name_is_refused(client, neuron):
    _both(client)
    r = client.post('/api/network/predict', json={'stream_name': 'gold', 'nostr_pubkey': 'pub_b'})
    assert r.status_code == 400 and 'another provider' in r.get_json()['error']
    assert neuron.networkDB.is_predicting('gold', 'pub_a')


def test_stop_predicting_one_providers_stream_leaves_the_others_prediction(client, neuron):
    _both(client)
    client.post('/api/network/stop-predict', json={'stream_name': 'gold', 'nostr_pubkey': 'pub_b'})
    assert neuron.networkDB.is_predicting('gold', 'pub_a')
    assert (_row(neuron, provider='pub_a')['stopped_predicting'],
            _row(neuron, provider='pub_b')['stopped_predicting']) == (0, 1)
    assert neuron.calls == []                      # nothing tombstoned


def test_unsubscribing_one_providers_stream_leaves_the_others_prediction(client, neuron):
    _both(client)
    client.post('/api/network/unsubscribe', json={'stream_name': 'gold', 'nostr_pubkey': 'pub_b'})
    assert neuron.networkDB.is_predicting('gold', 'pub_a') and neuron.calls == []


def test_stop_predicting_ends_the_prediction_of_the_stream_named(client, neuron):
    _both(client)
    client.post('/api/network/stop-predict', json={'stream_name': 'gold', 'nostr_pubkey': 'pub_a'})
    assert not neuron.networkDB.is_predicting('gold', 'pub_a')
    assert neuron.calls == [('tombstone', 'gold_pred')]
    assert _row(neuron, provider='pub_a')['stopped_predicting'] == 1


def test_stop_predicting_with_no_provider_named_stops_the_one_predicted(client, neuron):
    _both(client)
    client.post('/api/network/stop-predict', json={'stream_name': 'gold'})   # an older page
    assert not neuron.networkDB.is_predicting('gold', 'pub_a')
    assert (_row(neuron, provider='pub_a')['stopped_predicting'],
            _row(neuron, provider='pub_b')['stopped_predicting']) == (1, 0)


# ── Pushing a value to a publication ────────────────────────────────

def test_a_pushed_value_the_neuron_could_not_take_is_not_reported_as_published(client, neuron):
    neuron.networkDB.add_publication('rain')
    neuron.publishObservation = lambda name, value: False     # no network loop yet
    r = client.post('/api/network/publish', json={'stream_name': 'rain', 'value': 3})
    assert r.status_code == 503 and 'not published' in r.get_json()['error']
    neuron.publishObservation = lambda name, value: True
    r = client.post('/api/network/publish', json={'stream_name': 'rain', 'value': 3})
    assert r.status_code == 200 and r.get_json()['success'] is True


# ── A failure with no text ──────────────────────────────────────────

def test_a_failure_with_no_text_is_not_answered_as_an_empty_error(client, neuron):
    """str() of a timeout is empty, and the pages read an empty error as
    success: whatever route answers one, the text is filled in."""
    import concurrent.futures

    def timed_out(name, value):
        raise concurrent.futures.TimeoutError()
    neuron.networkDB.add_publication('rain')
    neuron.publishObservation = timed_out
    r = client.post('/api/network/publish', json={'stream_name': 'rain', 'value': 3})
    body = r.get_json()
    assert r.status_code >= 400 and 'did not finish' in body['error']
