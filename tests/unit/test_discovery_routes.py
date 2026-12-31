"""The routes that serve discovered streams say when a list is cut short."""
from types import SimpleNamespace
from unittest import mock

import pytest

from satorineuron.network_db import NetworkDB

GOLD = {'stream_name': 'gold', 'nostr_pubkey': 'pub_a', 'name': 'Gold'}


@pytest.fixture
def neuron(tmp_path):
    return SimpleNamespace(
        networkDB=NetworkDB(str(tmp_path / 'network.db')),
        networkStreams=[dict(GOLD)], networkDiscoveryCut=[],
        _networkClients={})


@pytest.fixture
def client(neuron):
    from web.app import create_app
    import web.routes as routes
    client = create_app(testing=True).test_client()
    with client.session_transaction() as sess:
        sess['wallet_open'] = True
        sess['session_id'] = 'sid'
    with mock.patch.dict(routes._session_wallets, {'sid': mock.MagicMock()}), \
            mock.patch.object(routes, 'get_startup', return_value=neuron):
        yield client


@pytest.mark.parametrize('cut', [[], ['wss://relay.example']])
def test_the_list_names_the_relays_cut_short(client, neuron, cut):
    neuron.networkDiscoveryCut = cut
    assert client.get('/api/network/streams').get_json()['cut'] == cut


@pytest.mark.parametrize('cut', [False, True])
def test_one_relays_list_says_whether_it_is_cut(client, neuron, cut):
    neuron.discoverRelaySync = lambda url: ([dict(GOLD)], cut)
    got = client.get('/api/network/streams/relay?url=wss://relay.example')
    body = got.get_json()
    assert (got.status_code, body['cut'], [s['name'] for s in body['streams']]
            ) == (200, cut, ['Gold'])
