"""The five tools that call the neuron: each makes one request to one /api/own route, with the token, and gives the
agent what the neuron answered, or the neuron's own words when it refused."""
import json

import pytest

from conftest import TOKEN, call


# ── What each tool asks ─────────────────────────────────────────────

def test_list_streams_asks_for_the_streams_with_the_token_as_a_bearer(stub, neuron):
    result = call('list_streams')
    assert result.ok
    assert stub.paths == [('GET', '/api/own/streams')]
    assert stub.requests[0].headers['Authorization'] == 'Bearer ' + TOKEN
    assert stub.requests[0].query == {}


def test_list_streams_gives_the_neurons_answer_whole(stub, neuron):
    result = call('list_streams')
    assert result.data['streams'][0]['stream'] == 'km moved'
    assert result.data['streams'][0]['derived_from']['transform'] == 'km_moved_per_day'
    assert json.loads(result.text) == result.data      # the text an agent reads is the same answer


def test_list_streams_sends_kind_only_when_given(stub, neuron):
    call('list_streams', kind='network')
    assert stub.requests[0].query == {'kind': 'network'}


def test_stream_history_sends_what_it_is_given_and_nothing_else(stub, neuron):
    call('stream_history', stream='lunch')
    call('stream_history', stream='lunch', provider='02ab', limit=5, before=1700000000)
    assert [r.path for r in stub.requests] == ['/api/own/history'] * 2
    assert stub.requests[0].query == {'stream': 'lunch'}
    assert stub.requests[1].query == {'stream': 'lunch', 'provider': '02ab', 'limit': '5', 'before': '1700000000'}


def test_stream_history_gives_the_observations(stub, neuron):
    result = call('stream_history', stream='lunch')
    assert result.data['observations'][0]['value'] == 'a burrito'
    assert result.data['truncated'] is False


def test_stream_predictions_sends_the_stream_provider_and_limit(stub, neuron):
    call('stream_predictions', stream='km moved')
    call('stream_predictions', stream='km moved', provider='02ab', limit=10)
    assert [r.path for r in stub.requests] == ['/api/own/predictions'] * 2
    assert stub.requests[0].query == {'stream': 'km moved'}
    assert stub.requests[1].query == {'stream': 'km moved', 'provider': '02ab', 'limit': '10'}


def test_stream_predictions_gives_how_sure_as_the_neuron_does_with_no_number_made_up(stub, neuron):
    result = call('stream_predictions', stream='km moved')
    assert result.data['confidence'] is None
    assert result.data['track_record']['skill'] is None
    assert result.data['predictions'][0]['actual'] is None


def test_places_asks_for_the_persons_places_and_gives_the_answer_whole(stub, neuron):
    result = call('places')
    call('places', stream='owntracks-ab-location', limit=5, before=1700000000)
    assert [r.path for r in stub.requests] == ['/api/own/places'] * 2
    assert stub.requests[0].query == {}
    assert stub.requests[1].query == {'stream': 'owntracks-ab-location', 'limit': '5', 'before': '1700000000'}
    assert result.data['now']['name'] == 'Home' and result.data['tomorrow'][0]['chance'] == 0.8


def test_log_value_posts_the_stream_and_the_value(stub, neuron):
    result = call('log_value', stream='lunch', value='a burrito')
    assert stub.paths == [('POST', '/api/own/log')]
    assert stub.requests[0].body == {'stream': 'lunch', 'value': 'a burrito'}
    assert stub.requests[0].headers['Authorization'] == 'Bearer ' + TOKEN
    assert result.data == {'stream': 'lunch', 'seq': 1, 'observed_at': 1700000000, 'created': True, 'private': True}


@pytest.mark.parametrize('value', [12, 12.5, 0, -3.25])
def test_log_value_keeps_a_number_a_number(stub, neuron, value):
    call('log_value', stream='spend', value=value)
    sent = stub.requests[0].body['value']
    assert sent == value and type(sent) is type(value)


def test_log_value_keeps_text_that_looks_like_a_number_text(stub, neuron):
    call('log_value', stream='spend', value='12')
    assert stub.requests[0].body['value'] == '12'


def test_log_value_sends_at_only_when_given(stub, neuron):
    call('log_value', stream='lunch', value='soup', at=1700000100)
    call('log_value', stream='lunch', value='soup')
    assert stub.requests[0].body == {'stream': 'lunch', 'value': 'soup', 'at': 1700000100}
    assert 'at' not in stub.requests[1].body


@pytest.mark.parametrize('value', [True, False, None, [1], {'a': 1}])
def test_log_value_asks_for_a_number_or_text_and_sends_nothing_else(stub, neuron, value):
    result = call('log_value', stream='lunch', value=value)
    assert not result.ok
    assert stub.requests == []


def test_log_value_refuses_a_bool_for_at(stub, neuron):
    assert not call('log_value', stream='lunch', value='x', at=True).ok
    assert stub.requests == []


# ── What the neuron says back ───────────────────────────────────────

def test_a_refusal_of_the_neuron_reaches_the_agent_in_the_neurons_words(stub, neuron):
    words = 'Pick another name: lunch is public, and a value logged to it would go to the network.'
    stub.replies[('POST', '/api/own/log')] = (400, {'error': words})
    result = call('log_value', stream='lunch', value='x')
    assert not result.ok
    assert words in result.text


@pytest.mark.parametrize('status', [404, 400, 503, 504, 500])
def test_every_error_status_is_an_error_with_the_neurons_sentence(stub, neuron, status):
    stub.replies[('GET', '/api/own/history')] = (status, {'error': f'sentence {status} of the neuron'})
    result = call('stream_history', stream='x')
    assert not result.ok
    assert f'sentence {status} of the neuron' in result.text


def test_a_timed_out_log_says_it_may_still_land_and_where_to_look(stub, neuron, monkeypatch):
    import satori_mcp_server
    stub.delay = 1.0
    monkeypatch.setattr(satori_mcp_server, 'LOG_TIMEOUT', 0.3)
    result = call('log_value', stream='lunch', value='x')
    assert not result.ok
    assert 'may still land' in result.text and 'stream_history' in result.text


def test_a_log_waits_longer_than_the_neuron_does_for_the_save():
    import satori_mcp_server
    assert satori_mcp_server.LOG_TIMEOUT > 120      # the neuron's LOG_WAIT: the engine may be training


def test_a_slow_read_is_an_error_that_says_how_long_it_waited(stub, neuron):
    neuron(timeout=0.3)
    stub.delay = 1.0
    result = call('list_streams')
    assert not result.ok
    assert '0.3' in result.text


def test_a_bad_timeout_setting_is_said(stub, neuron):
    neuron(timeout='soon')
    result = call('list_streams')
    assert not result.ok and 'SATORI_MCP_TIMEOUT' in result.text
    assert stub.requests == []


# ── The token ───────────────────────────────────────────────────────

def test_a_token_the_neuron_refuses_says_how_to_get_a_new_one_and_never_shows_the_token(stub, neuron):
    neuron(token='satori-agent-a-wrong-one')
    result = call('list_streams')
    assert not result.ok
    assert 'Connect my agent' in result.text and 'SATORI_AGENT_TOKEN' in result.text
    assert 'satori-agent-a-wrong-one' not in result.text


def test_no_token_set_is_said_and_no_request_is_made(stub, neuron):
    neuron(token=None)
    for tool, arguments in (('list_streams', {}), ('stream_history', {'stream': 'x'}),
                            ('stream_predictions', {'stream': 'x'}), ('log_value', {'stream': 'x', 'value': 1})):
        result = call(tool, **arguments)
        assert not result.ok and 'SATORI_AGENT_TOKEN' in result.text, tool
    assert stub.requests == []


def test_a_blank_token_is_no_token(stub, neuron):
    neuron(token='   ')
    assert 'SATORI_AGENT_TOKEN' in call('list_streams').text
    assert stub.requests == []


# ── When the neuron is not as expected ──────────────────────────────

def test_a_neuron_that_is_not_there_is_said_with_its_address(stub, neuron):
    port = stub.port
    stub.stop()
    neuron(url=f'http://127.0.0.1:{port}')
    result = call('list_streams')
    assert not result.ok
    assert f'127.0.0.1:{port}' in result.text and 'could not reach' in result.text.lower()
    assert TOKEN not in result.text


def test_an_answer_that_is_not_json_is_said_and_not_dumped(stub, neuron):
    stub.replies[('GET', '/api/own/streams')] = (502, '<html>' + 'bad gateway ' * 500 + '</html>')
    result = call('list_streams')
    assert not result.ok
    assert '502' in result.text and 'not JSON' in result.text
    assert len(result.text) < 600


def test_a_redirect_is_not_followed_and_the_token_goes_nowhere_else(stub, neuron):
    stub.replies[('GET', '/api/own/streams')] = (302, '', {'Location': '/login'})
    result = call('list_streams')
    assert not result.ok and 'redirect' in result.text.lower()
    assert len(stub.requests) == 1


def test_an_answer_that_is_json_but_not_an_object_is_an_error(stub, neuron):
    stub.replies[('GET', '/api/own/streams')] = (200, '[1, 2]')
    assert not call('list_streams').ok
