"""The routes that serve discovered streams: they say when a list is cut short,
and send it a piece at a time."""
import json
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


LIST, ONE_RELAY = ('/api/network/streams',
                   '/api/network/streams/relay?url=wss://relay.example')


def _discovered(neuron, count):
    """That many streams of 1 KB, on both routes; every ask of the DB about
    one is noted."""
    rows = [{**GOLD, 'stream_name': f's{i}', 'description': 'x' * 1000}
            for i in range(count)]
    neuron.networkStreams = rows
    neuron.discoverRelaySync = lambda url: (rows, False)
    asked = []
    is_subscribed = neuron.networkDB.is_subscribed
    neuron.networkDB.is_subscribed = lambda name, pubkey: (
        asked.append(name) or is_subscribed(name, pubkey))
    return asked


@pytest.mark.parametrize('path', [LIST, ONE_RELAY])
def test_a_long_list_is_made_and_sent_a_piece_at_a_time(client, neuron, path):
    """Rows are made and sent as the reply is read."""
    asked = _discovered(neuron, 500)

    got = client.get(path, buffered=False)
    pieces = got.iter_encoded()
    first = next(pieces)

    assert len(first) < 70_000 and len(asked) < 100
    body = json.loads(first + b''.join(pieces))
    assert [s['stream_name'] for s in body['streams']] == [
        f's{i}' for i in range(500)]
    assert len(asked) == 500


@pytest.mark.parametrize('count', [0, 1, 200])
@pytest.mark.parametrize('path', [LIST, ONE_RELAY])
def test_the_body_is_what_jsonify_gives(client, neuron, path, count):
    _discovered(neuron, count)

    got = client.get(path)

    body = got.get_json()
    assert got.data == client.application.json.response(body).get_data()
    assert [s['subscribed'] for s in body['streams']] == [False] * count
    assert set(body) == ({'connected', 'cut', 'discovering', 'satori_network',
                          'streams'} if path == LIST else {'cut', 'streams'})
