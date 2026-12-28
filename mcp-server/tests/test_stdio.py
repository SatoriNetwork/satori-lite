"""The smoke test: the server as an MCP client runs it, a process speaking JSON-RPC over stdio, through the `mcp`
client library: initialize, list the tools, call some, and see an error come back as an error. Run with `-s` to see
what it prints."""
import asyncio
import json
import os
import sys

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from conftest import PRODUCTION_MOUNTS, TOKEN

SERVER = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'satori_mcp_server.py')


def run(coroutine_function, env):
    """Starts the server as a child with `env` and runs coroutine_function(session) against it."""
    async def go():
        parameters = StdioServerParameters(command=sys.executable, args=[SERVER], env=env)
        async with stdio_client(parameters) as (read, write):
            async with ClientSession(read, write) as session:
                await asyncio.wait_for(session.initialize(), 30)
                return await asyncio.wait_for(coroutine_function(session), 60)
    return asyncio.run(go())


@pytest.fixture
def child_env(stub, docker):
    docker.ps('satori-1')
    docker.inspect(PRODUCTION_MOUNTS)
    return {'PATH': os.environ['PATH'], 'SATORI_NEURON_URL': stub.url(), 'SATORI_AGENT_TOKEN': TOKEN}


def test_the_server_starts_lists_six_tools_and_answers_calls_over_stdio(stub, child_env):
    async def session_work(session):
        tools = await session.list_tools()
        names = sorted(t.name for t in tools.tools)
        streams = await session.call_tool('list_streams', {})
        logged = await session.call_tool('log_value', {'stream': 'lunch', 'value': 'a burrito'})
        code = await session.call_tool('change_neuron_code', {})
        return names, streams, logged, code

    names, streams, logged, code = run(session_work, child_env)
    print('\ntools:', names)
    print('list_streams ->', streams.structuredContent)
    print('log_value ->', logged.structuredContent)
    print('change_neuron_code ->', code.structuredContent['facts'])
    assert names == ['change_neuron_code', 'list_streams', 'log_value', 'places', 'stream_history', 'stream_predictions']
    assert not streams.isError and streams.structuredContent['streams'][0]['stream'] == 'km moved'
    assert json.loads(streams.content[0].text) == streams.structuredContent
    assert not logged.isError and logged.structuredContent['private'] is True
    assert ('POST', '/api/own/log') in stub.paths and ('GET', '/api/own/streams') in stub.paths
    assert all(r.headers['Authorization'] == 'Bearer ' + TOKEN for r in stub.requests)
    assert not code.isError and code.structuredContent['facts']['container'] == 'satori-1'


def test_a_refusal_comes_back_as_an_error_result_with_the_neurons_words(stub, child_env):
    stub.replies[('GET', '/api/own/history')] = (404, {'error': "no stream named 'nope': /api/own/streams lists them"})

    async def session_work(session):
        return await session.call_tool('stream_history', {'stream': 'nope'})

    result = run(session_work, child_env)
    print('\nstream_history(nope) ->', result.isError, result.content[0].text)
    assert result.isError
    assert "no stream named 'nope'" in result.content[0].text


def test_the_tool_schemas_over_the_wire_are_the_ones_the_agent_reads(stub, child_env):
    async def session_work(session):
        return (await session.list_tools()).tools

    tools = {t.name: t for t in run(session_work, child_env)}
    print()
    for name in sorted(tools):
        print(name, sorted(tools[name].inputSchema.get('properties', {})))
    assert set(tools['stream_history'].inputSchema['properties']) == {'stream', 'provider', 'limit', 'before'}
    assert tools['log_value'].inputSchema['required'] == ['stream', 'value']


def test_nothing_but_the_protocol_goes_to_stdout(stub, child_env):
    """stdout is the protocol: a stray print would corrupt it. A tool that logs (the fingerprint skip, a warning)
    goes to stderr: here the client works across a call that does."""
    async def session_work(session):
        return [await session.call_tool('list_streams', {}) for _ in range(3)]

    assert all(not r.isError for r in run(session_work, child_env))
