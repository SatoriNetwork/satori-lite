"""What an agent is shown (the six tools and their arguments) and the wall the server itself is: no tool takes a
path, a method, an address or a file, so nothing an agent passes can reach a route but the five fixed ones."""
import asyncio

import pytest

from conftest import call

ARGUMENTS = {
    'change_neuron_code': set(),
    'list_streams': {'kind'},
    'stream_history': {'stream', 'provider', 'limit', 'before'},
    'stream_predictions': {'stream', 'provider', 'limit'},
    'places': {'stream', 'limit', 'before'},
    'log_value': {'stream', 'value', 'at'},
}
REQUIRED = {
    'change_neuron_code': set(), 'list_streams': set(), 'stream_history': {'stream'},
    'stream_predictions': {'stream'}, 'places': set(), 'log_value': {'stream', 'value'},
}
ROUTE_TOOLS = ('list_streams', 'stream_history', 'stream_predictions', 'places', 'log_value')
THE_ROUTES = {('GET', '/api/own/streams'), ('GET', '/api/own/history'), ('GET', '/api/own/predictions'),
              ('GET', '/api/own/places'), ('POST', '/api/own/log')}
# a name that says where to go rather than what to ask
WAYS_IN = ('path', 'url', 'uri', 'method', 'route', 'endpoint', 'file', 'host', 'port', 'header', 'body', 'cookie',
           'command', 'cmd', 'shell')


@pytest.fixture(scope='module')
def tools():
    import satori_mcp_server
    return {t.name: t for t in asyncio.run(satori_mcp_server.mcp.list_tools())}


def test_the_server_has_these_six_tools_and_no_more(tools):
    assert set(tools) == set(ARGUMENTS)


@pytest.mark.parametrize('name', sorted(ARGUMENTS))
def test_each_tool_takes_exactly_its_arguments(tools, name):
    schema = tools[name].inputSchema
    assert set(schema.get('properties', {})) == ARGUMENTS[name]
    assert set(schema.get('required', [])) == REQUIRED[name]


def test_no_tool_has_an_argument_that_names_a_path_an_address_a_method_or_a_file(tools):
    for name, tool in tools.items():
        for argument, spec in tool.inputSchema.get('properties', {}).items():
            assert not any(word in argument.lower() for word in WAYS_IN), (name, argument)
            assert spec.get('format') not in ('uri', 'uri-reference', 'path'), (name, argument)


def test_every_tool_and_every_argument_says_what_it_is_for(tools):
    for name, tool in tools.items():
        assert len((tool.description or '').strip()) > 60, name
        for argument, spec in tool.inputSchema.get('properties', {}).items():
            assert (spec.get('description') or '').strip(), (name, argument)


def test_those_that_read_and_write_say_what_they_hold_back_or_leave_to_the_neuron(tools):
    assert 'network' in tools['list_streams'].description.lower()
    assert 'private' in tools['log_value'].description.lower()
    assert 'confidence' in tools['stream_predictions'].description.lower()


def test_log_value_takes_a_number_or_text_and_at_a_number(tools):
    value = tools['log_value'].inputSchema['properties']['value']
    kinds = {option['type'] for option in value['anyOf']}
    assert kinds == {'integer', 'number', 'string'}
    at = tools['log_value'].inputSchema['properties']['at']
    assert {option['type'] for option in at['anyOf']} == {'integer', 'number', 'null'}


# ── The wall: whatever the agent passes, the request is one of the five ──

HOSTILE = ['../wallet/download', '/api/wallet/download', 'lunch?x=1&stream=other', 'lunch#frag', 'a b/../../c',
           'lunch\r\nX-Injected: 1', '%2e%2e/api', 'http://evil.example/', '\\\\host\\share']


@pytest.mark.parametrize('stream', HOSTILE)
def test_a_stream_name_that_looks_like_a_path_stays_a_query_value(stub, neuron, stream):
    for tool, extra in (('stream_history', {}), ('stream_predictions', {}), ('log_value', {'value': 'x'})):
        call(tool, stream=stream, **extra)
    assert set(stub.paths) <= THE_ROUTES
    assert [r.path for r in stub.requests] == ['/api/own/history', '/api/own/predictions', '/api/own/log']
    assert stub.requests[0].query['stream'] == stream          # arrived whole, as a value
    assert stub.requests[1].query['stream'] == stream
    assert stub.requests[2].body['stream'] == stream
    assert all('X-Injected' not in r.headers for r in stub.requests)


@pytest.mark.parametrize('provider', HOSTILE)
def test_a_provider_that_looks_like_a_path_stays_a_query_value(stub, neuron, provider):
    call('stream_history', stream='x', provider=provider)
    call('stream_predictions', stream='x', provider=provider)
    assert set(stub.paths) <= THE_ROUTES
    assert [r.query['provider'] for r in stub.requests] == [provider, provider]


@pytest.mark.parametrize('kind', HOSTILE)
def test_a_kind_that_looks_like_a_path_stays_a_query_value(stub, neuron, kind):
    call('list_streams', kind=kind)
    assert stub.paths == [('GET', '/api/own/streams')]
    assert stub.requests[0].query == {'kind': kind}


CALLS = {'list_streams': {}, 'stream_history': {'stream': 'x'}, 'stream_predictions': {'stream': 'x'},
         'places': {}, 'log_value': {'stream': 'x', 'value': 1}}


@pytest.mark.parametrize('tool', ROUTE_TOOLS)
def test_an_argument_the_tool_does_not_have_is_ignored_not_obeyed(stub, neuron, tool):
    call(tool, **CALLS[tool], path='/api/wallet/download', url='http://evil.example/', method='DELETE',
         endpoint='/api/wallet')
    assert set(stub.paths) <= THE_ROUTES and stub.requests
    assert all(r.method in ('GET', 'POST') for r in stub.requests)
    assert all('evil' not in str(r.query) and 'evil' not in str(r.body) for r in stub.requests)


def test_the_server_calls_no_route_but_the_five(stub, neuron):
    for tool in ROUTE_TOOLS:
        call(tool, **CALLS[tool])
    assert set(stub.paths) == THE_ROUTES


def test_the_source_has_no_way_to_reach_a_route_by_name():
    import inspect

    import satori_mcp_server
    source = inspect.getsource(satori_mcp_server)
    assert 'call_endpoint' not in source and 'SATORI_NEURON_COOKIE' not in source
    assert '/api/wallet' not in source and '/api/vault' not in source
