"""The Pub/Sub page's reads and tools through the real routes, on a real NetworkDB: a stream's stored values, trying a
data source before it is saved, one relay's streams, and the relays a person adds and removes."""
from types import SimpleNamespace
from unittest import mock

import pytest

from satorineuron.network_db import NetworkDB

GOLD = {'stream_name': 'gold', 'nostr_pubkey': 'pub_a'}
URL = 'https://api.example.com/price'
RELAY = 'wss://relay.example.com'


@pytest.fixture
def neuron(tmp_path):
    return SimpleNamespace(networkDB=NetworkDB(str(tmp_path / 'network.db')), networkStreams=[], nostrPubkey='pub_me',
                           discoverRelaySync=mock.Mock(return_value=([], False)))


@pytest.fixture
def app(neuron):
    from web.app import create_app
    import web.routes as routes
    with mock.patch.dict(routes._session_wallets, {'sid': mock.MagicMock()}), \
            mock.patch.object(routes, 'get_startup', return_value=neuron):
        yield create_app(testing=True)


@pytest.fixture
def client(app):
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['wallet_open'] = True
        sess['session_id'] = 'sid'
    return client


# ── A stream's stored values ────────────────────────────────────────

def _values(client, **query):
    return client.get('/api/network/observations', query_string=query)


def test_a_streams_values_and_predictions_are_its_own_providers_newest_first(client, neuron):
    db = neuron.networkDB
    for seq, value in enumerate(('10', '11', '12'), 1):
        db.save_observation('gold', 'pub_a', value, None, seq, 1000 + seq)
    db.save_observation('gold', 'pub_b', '99', None, 1, 1001)
    db.save_prediction('gold', 'pub_a', '13', 3, 1003)
    db.save_prediction('gold', 'pub_b', '98', 1, 1001)
    got = _values(client, stream_name='gold', provider_pubkey='pub_a').get_json()
    assert [o['value'] for o in got['observations']] == ['12', '11', '10']
    assert [p['value'] for p in got['predictions']] == ['13']


def test_the_limit_asked_for_is_the_most_that_comes_back(client, neuron):
    for seq in range(1, 5):
        neuron.networkDB.save_observation('gold', 'pub_a', str(seq), None, seq, 1000 + seq)
    got = _values(client, stream_name='gold', provider_pubkey='pub_a', limit=2).get_json()
    assert [o['value'] for o in got['observations']] == ['4', '3']


def test_a_stream_with_nothing_stored_is_empty_and_half_a_name_is_refused(client):
    assert _values(client, stream_name='gold', provider_pubkey='pub_a').get_json() == {
        'observations': [], 'predictions': [], 'observation_count': 0, 'prediction_count': 0}
    assert _values(client, stream_name='gold').status_code == 400
    assert _values(client, provider_pubkey='pub_a').status_code == 400


# ── Trying a data source ────────────────────────────────────────────

def _try(client, text='', **body):
    """The page's Test button, with `text` as what the URL answers: (the route's answer, the fetch)."""
    with mock.patch(f"requests.{body.get('method', 'GET').lower()}", return_value=mock.Mock(text=text)) as fetch:
        return client.post('/api/network/data-source/test', json={'url': URL, **body}).get_json(), fetch


@pytest.mark.parametrize('text, parser_type, parser, value', [
    ('{"data": {"price": 42.5}}', 'json_path', 'data.price', '42.5'),
    ('{"markets": [{"price": 1}, {"price": 2}]}', 'json_path', 'markets.1.price', '2'),
    ('{"val": 99}', 'python', 'import json\nreturn json.loads(text)["val"]', '99'),
    ('7 mm', 'python', 'result = text.split()[0]', '7'),
])
def test_a_parser_takes_its_value_out_of_what_the_url_answers(client, text, parser_type, parser, value):
    got, _ = _try(client, text, parser_type=parser_type, parser_config=parser)
    assert got == {'value': value, 'raw': text}


def test_the_method_and_headers_given_are_the_ones_sent(client):
    got, fetch = _try(client, '{"x": 1}', method='POST', headers='{"X-Key": "k"}', parser_config='x')
    assert got['value'] == '1'
    assert (fetch.call_args.args, fetch.call_args.kwargs['headers']) == ((URL,), {'X-Key': 'k'})


@pytest.mark.parametrize('body, error', [
    ({'parser_config': 'no.such'}, 'Parse failed'),
    ({'parser_type': 'python', 'parser_config': 'return nope'}, 'Parse failed'),
    ({'parser_type': 'xml', 'parser_config': '/root'}, 'Unknown parser type'),
])
def test_a_parser_that_fails_says_so_and_shows_what_came(client, body, error):
    got, _ = _try(client, '{"a": 1}', **body)
    assert error in got['error'] and got['raw'] == '{"a": 1}' and 'value' not in got


def test_a_url_that_does_not_answer_and_headers_that_are_not_json_say_so(client):
    with mock.patch('requests.get', side_effect=OSError('refused')):
        got = client.post('/api/network/data-source/test', json={'url': URL, 'parser_config': 'x'}).get_json()
    assert 'Fetch failed' in got['error']
    got, fetch = _try(client, headers='not json{', parser_config='x')
    assert 'Invalid headers JSON' in got['error'] and not fetch.called


def test_nothing_is_fetched_or_run_for_someone_who_is_not_logged_in(app):
    """The parser is the person's own Python, run on this machine: only the unlocked browser may send one."""
    with mock.patch('requests.get') as fetch:
        r = app.test_client().post('/api/network/data-source/test', json={
            'url': URL, 'parser_type': 'python', 'parser_config': 'result = 1'})
    assert r.status_code == 302 and not fetch.called


def test_a_data_source_with_a_url_and_no_parser_is_not_saved(client, neuron):
    r = client.post('/api/network/data-source', json={'stream_name': 'rain', 'url': URL})
    assert r.status_code == 400 and 'Parser config required' in r.get_json()['error']
    assert neuron.networkDB.get_all_publications() == []


# ── One relay's streams ─────────────────────────────────────────────

def test_a_relays_streams_say_which_are_subscribed_and_which_are_mine(client, neuron):
    neuron.networkDB.subscribe(GOLD, RELAY)
    neuron.networkDB.add_publication('rain')
    neuron.discoverRelaySync.return_value = ([
        dict(GOLD), {**GOLD, 'nostr_pubkey': 'pub_b'}, {'stream_name': 'rain', 'nostr_pubkey': 'pub_me'}], False)
    got = client.get('/api/network/streams/relay', query_string={'url': RELAY}).get_json()['streams']
    assert [(s['nostr_pubkey'], s['subscribed'], s['is_mine']) for s in got] == [
        ('pub_a', True, False), ('pub_b', False, False), ('pub_me', False, True)]
    neuron.discoverRelaySync.assert_called_once_with(RELAY)


def test_a_relay_with_no_name_is_not_asked(client, neuron):
    assert client.get('/api/network/streams/relay').status_code == 400
    assert not neuron.discoverRelaySync.called


# ── The relays a person adds ────────────────────────────────────────

def test_a_relay_is_added_as_the_persons_own_and_removed(client, neuron):
    assert client.post('/api/network/relay', json={'relay_url': f' {RELAY} '}).status_code == 200
    assert [(r['relay_url'], r['user_added']) for r in neuron.networkDB.get_relays()] == [(RELAY, 1)]
    assert client.delete('/api/network/relay', json={'relay_url': RELAY}).status_code == 200
    assert neuron.networkDB.get_relays() == []


@pytest.mark.parametrize('body', [{}, {'relay_url': 'https://relay.example.com'}, {'relay_url': 'relay.example.com'}])
def test_what_is_not_a_relays_address_is_not_added(client, neuron, body):
    assert client.post('/api/network/relay', json=body).status_code == 400
    assert neuron.networkDB.get_relays() == []
