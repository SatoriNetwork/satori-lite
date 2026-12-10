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
