"""Direct links, the aiortc glue (satorineuron/direct_rtc.py).

The core's tests (tests/test_direct.py) run on a fake peer connection. These run the real one: aiortc, in this process, over the
loopback, through the core. A STUN responder of the test's own is on the loopback and aioice (aiortc's ICE) is told to use the
loopback address alone, so no network and no interface is needed and a link comes up in about 0.2 s.
"""
import asyncio
import json
import os
import struct
import threading
import time
from types import SimpleNamespace

import pytest

pytest.importorskip('aiortc')
pytest.importorskip('nostr_sdk')
import aioice.ice  # noqa: E402
from aioice import stun  # noqa: E402
from aiortc import RTCIceServer  # noqa: E402
from aiortc.rtcicetransport import connection_kwargs  # noqa: E402

from satorineuron import direct  # noqa: E402
from satorineuron.direct import Direct, Key  # noqa: E402
from satorineuron.direct_rtc import RtcPeerConnection, _servers, seam, tcpFirst  # noqa: E402
from tests.fake_direct import until  # noqa: E402


def selectedPair(pc):
    """The ICE pair a link runs over, (local, remote), each SimpleNamespace(type, host, port, transport), or None before one is
    chosen. From aioice's nominated pair, which aiortc keeps but does not expose."""
    try:
        pair = pc._pc.sctp.transport.transport._connection._nominated.get(1)
    except AttributeError:
        return None
    if pair is None:
        return None

    def of(c):
        return SimpleNamespace(type=c.type, host=c.host, port=c.port, transport=c.transport)
    return of(pair.local_candidate), of(pair.remote_candidate)

CENTRAL = [{'urls': ['stun:stun.test:19302']},
           {'urls': ['turn:turn.test:3478?transport=udp', 'turn:turn.test:3478?transport=tcp'], 'username': 'u', 'credential': 'c'}]


# --- the servers --------------------------------------------------------------------------------------------------------

class TestServers:
    def test_a_server_in_the_shape_central_gives_is_aiortcs_with_the_tcp_url_first(self):
        servers = _servers({'iceServers': CENTRAL})
        assert [s.urls for s in servers] == [['stun:stun.test:19302'], ['turn:turn.test:3478?transport=tcp', 'turn:turn.test:3478?transport=udp']]
        assert (servers[1].username, servers[1].credential) == ('u', 'c') and servers[0].username is None
        assert _servers({'iceServers': [{'urls': 'stun:one.test'}]})[0].urls == ['stun:one.test']  # a url alone is a list of one

    def test_no_servers_is_none_never_aiortcs_default_of_googles(self):
        assert connection_kwargs(_servers({'iceServers': []})) == {} and connection_kwargs(_servers({})) == {}

    def test_aioice_takes_the_first_turn_url_so_the_order_of_the_urls_decides_udp_or_tcp(self):
        stun = RTCIceServer(urls=CENTRAL[0]['urls'])
        for urls, transport in ((CENTRAL[1]['urls'], 'udp'), (CENTRAL[1]['urls'][::-1], 'tcp')):
            kw = connection_kwargs([stun, RTCIceServer(urls=urls, username='u', credential='c')])
            assert (kw['stun_server'], kw['turn_server'], kw['turn_transport']) == (('stun.test', 19302), ('turn.test', 3478), transport)
            assert (kw['turn_username'], kw['turn_password']) == ('u', 'c')

    def test_aiortc_is_given_the_tcp_url_first_so_the_turn_leg_rides_tcp(self):
        kw = connection_kwargs(_servers({'iceServers': CENTRAL}))  # Central lists udp first
        assert (kw['stun_server'], kw['turn_server'], kw['turn_transport']) == (('stun.test', 19302), ('turn.test', 3478), 'tcp')
        assert (kw['turn_username'], kw['turn_password']) == ('u', 'c')

    async def test_the_connection_hands_aiortc_those_servers_whichever_side_of_a_link_it_is(self):
        make = seam()['RTCPeerConnection']
        dialer, answerer = make({'iceServers': CENTRAL}), make({'iceServers': CENTRAL})  # the core builds both with Central's list
        for pc in (dialer, answerer):
            assert connection_kwargs(pc.iceServers)['turn_transport'] == 'tcp'
            pc.close()

    def test_tcp_first_moves_each_turn_servers_tcp_url_to_the_front_and_keeps_the_rest_as_it_was(self):
        out = tcpFirst(CENTRAL)
        assert out[0] == CENTRAL[0]
        assert out[1] == {**CENTRAL[1], 'urls': ['turn:turn.test:3478?transport=tcp', 'turn:turn.test:3478?transport=udp']}
        assert CENTRAL[1]['urls'][0].endswith('udp')  # the list the core caches is not changed
        many = [{'urls': ['turn:a.test?transport=udp', 'turns:b.test:443?transport=tcp', 'turn:a.test?transport=tcp']}]
        assert tcpFirst(many)[0]['urls'] == ['turns:b.test:443?transport=tcp', 'turn:a.test?transport=tcp', 'turn:a.test?transport=udp']
        assert tcpFirst([{'urls': 'turn:a.test?transport=tcp'}])[0]['urls'] == ['turn:a.test?transport=tcp']  # a url alone
        assert tcpFirst([CENTRAL[0]]) == [CENTRAL[0]]  # no TURN: as it was
        assert tcpFirst(tcpFirst(CENTRAL)) == tcpFirst(CENTRAL)  # tcp already first

    def test_seam_gives_the_core_the_connection_alone(self):
        assert set(seam()) == {'RTCPeerConnection'}


# --- close --------------------------------------------------------------------------------------------------------------

class TestClose:
    async def test_close_is_synchronous_and_the_connection_closes(self):
        pc = RtcPeerConnection({'iceServers': []})
        pc.createDataChannel('x')
        assert pc.close() is None  # aiortc's close() is a coroutine: this one is not
        await until(lambda: pc.connectionState == 'closed')
        pc.close()  # twice: no error, nothing more

    async def test_close_from_another_thread_closes_it_on_its_loop(self):
        pc = RtcPeerConnection({'iceServers': []})
        pc.createDataChannel('x')
        t = threading.Thread(target=pc.close)
        t.start()
        t.join()
        await until(lambda: pc.connectionState == 'closed')

    async def test_close_with_the_loop_gone_is_no_error_from_a_loop_or_a_thread(self):
        def gone():
            pc = RtcPeerConnection({'iceServers': []})
            pc._loop = asyncio.new_event_loop()
            pc._loop.close()
            return pc
        gone().close()  # from another loop (this test's): no error
        errors = []

        def inThread():
            try:
                gone_.close()
            except BaseException as err:  # a thread's error is otherwise only a warning
                errors.append(err)
        gone_ = gone()
        t = threading.Thread(target=inThread)
        t.start()
        t.join()
        assert errors == []


class TestGivenUpWhileGathering:
    """A dial given up, or a link replaced, while its connection still gathers. aioice left to itself keeps the TURN allocation it
    was making, refreshed for as long as the process runs."""

    @pytest.mark.parametrize('givenUp', ['closed', 'cancelled and closed'])
    async def test_no_allocation_is_left_on_the_turn_server(self, stunPort, givenUp):
        turn = FakeTurn(allocateDelay=0.3)
        await turn.start()
        party = Peers(stunPort, turn=turn)
        pc = party.rtc({'iceServers': (await party.ice())['ice_servers']})
        pc.createDataChannel('x')
        gathering = asyncio.ensure_future(pc.setLocalDescription(await pc.createOffer()))
        await until(lambda: turn.allocated == 1)  # the server holds it, its answer on the way
        if givenUp != 'closed':
            gathering.cancel()
        pc.close()
        await until(lambda: turn.deleted == 1 and pc.connectionState == 'closed')
        await asyncio.gather(gathering, return_exceptions=True)
        turn.stop()


# --- the libraries' own log lines ---------------------------------------------------------------------------------------

import gc  # noqa: E402
import logging  # noqa: E402

import satorineuron.direct_rtc as direct_rtc  # noqa: E402


AIOICE = os.path.dirname(aioice.__file__)  # the directory aioice is installed in


def inAioice(src):
    """What `src` defines, run in a module named as aioice's are (`aioice.turn`) and from a file where aioice's is: its frames, and
    its coroutines' code, are what the filter reads."""
    scope = {'__name__': 'aioice.turn'}
    exec(compile(src, os.path.join(AIOICE, 'turn.py'), 'exec'), scope)
    return scope


WRITE = '''
def write(transport, times):
    for _ in range(times):
        transport.write(b'x')
'''
RAISE = '''
async def timeout():
    raise TransactionTimeout()
'''
LATE = '''
def late(future):
    future.set_exception(TransactionTimeout())
'''
WAITS = '''
async def waits(future):
    await future
'''


async def fires(callback):
    """A timer of the loop's that runs `callback(future)` on a future that is already done (cancelled: the close of the transaction that
    owned it), as aioice 0.10's Transaction.__retry does when it fires late. asyncio writes what it raises, as it does of any callback."""
    loop = asyncio.get_running_loop()
    future = loop.create_future()
    future.cancel()
    loop.call_later(0, callback, future)
    await asyncio.sleep(0.05)


async def abandoned(make, close=False):
    """A task of the coroutine `make(future)` that is still pending when it is collected, as aioice 0.10's TURN send tasks are (nothing
    holds them): asyncio writes its 'Task was destroyed but it is pending!'. The garbage collector may close the coroutine before it
    gets to the task, and asyncio then names a coroutine without a frame; `close` makes it so."""
    task = asyncio.ensure_future(make(asyncio.get_running_loop().create_future()))
    await asyncio.sleep(0)  # to its wait
    if close:
        task.get_coro().close()
    del task
    gc.collect()


@pytest.fixture
def quiet(monkeypatch):
    """`quietLibraries()` as an image with aioice 0.10 (the leak's) runs it: the test venv's aioice is 0.15, which does not leak. The
    loggers it touches are put back."""
    asyncio_log, aioice_log = logging.getLogger('asyncio'), logging.getLogger('aioice')
    filters, level = list(asyncio_log.filters), aioice_log.level
    monkeypatch.setattr('importlib.metadata.version', lambda name: '0.10.2')
    yield lambda: direct_rtc.quietLibraries()  # (looked up when called: a test of it is red alone, not the whole file)
    asyncio_log.filters[:] = filters
    aioice_log.setLevel(level)


async def closedTcp():
    """An asyncio TCP transport that has been closed: each write to it is a write after the close."""
    server = await asyncio.start_server(lambda r, w: None, '127.0.0.1', 0)
    port = server.sockets[0].getsockname()[1]
    transport, _ = await asyncio.get_running_loop().create_connection(asyncio.Protocol, '127.0.0.1', port)
    transport.close()
    server.close()
    return transport


def said(caplog, text):
    return [r for r in caplog.records if r.name == 'asyncio' and r.getMessage().startswith(text)]


class TestQuietLibraries:
    """aioice 0.10 (the image's Python 3.10 cannot take the 0.15 that fixes it) leaves its TURN send tasks running when a connection
    closes: asyncio writes 'socket.send() raised exception.' for each task, then 'Task exception was never retrieved' ~60 s later; and a
    transaction's timer that fires after its future was cancelled by the close ends in 'Exception in callback Transaction.__retry()' with
    an InvalidStateError traceback; and those send tasks, still pending when nothing holds them any more, are collected with asyncio's
    'Task was destroyed but it is pending!' (8 at once, live, after concurrent dials of one key). All four are the library's, and say
    nothing of a link."""

    async def test_aioice_says_only_warnings(self, quiet):
        logging.getLogger('aioice').setLevel(logging.NOTSET)
        quiet()
        assert logging.getLogger('aioice').level == logging.WARNING

    async def test_the_write_to_a_closed_socket_that_aioice_makes_is_not_said(self, quiet, caplog):
        transport = await closedTcp()
        quiet()
        inAioice(WRITE)['write'](transport, 8)
        assert said(caplog, 'socket.send()') == []

    async def test_the_same_write_from_anything_else_is_said(self, quiet, caplog):  # also the control: the test does see asyncio's log
        transport = await closedTcp()
        quiet()
        scope = {'__name__': 'something.else'}
        exec(compile(WRITE, 'else.py', 'exec'), scope)
        scope['write'](transport, 8)
        assert len(said(caplog, 'socket.send()')) >= 1

    async def test_a_task_of_aioice_that_ends_in_an_error_nobody_read_is_not_said(self, quiet, caplog):
        quiet()
        scope = inAioice(RAISE)
        scope['TransactionTimeout'] = stun.TransactionTimeout
        task = asyncio.ensure_future(scope['timeout']())
        await asyncio.sleep(0)
        del task
        gc.collect()
        assert said(caplog, 'Task exception was never retrieved') == []

    async def test_a_task_of_ours_that_ends_in_an_error_nobody_read_is_said(self, quiet, caplog):
        quiet()

        async def fails():
            raise ValueError('ours')
        task = asyncio.ensure_future(fails())
        await asyncio.sleep(0)
        del task
        gc.collect()
        assert len(said(caplog, 'Task exception was never retrieved')) == 1

    async def test_a_timer_of_aioice_that_ends_in_an_error_on_a_future_already_done_is_not_said(self, quiet, caplog):
        quiet()
        scope = inAioice(LATE)
        scope['TransactionTimeout'] = stun.TransactionTimeout
        await fires(scope['late'])
        assert said(caplog, 'Exception in callback') == []

    async def test_the_same_timer_of_anything_else_is_said(self, quiet, caplog):  # also the control: the test does see the record
        quiet()
        scope = {'__name__': 'something.else', 'TransactionTimeout': stun.TransactionTimeout}
        exec(compile(LATE, 'else.py', 'exec'), scope)
        await fires(scope['late'])
        [record] = said(caplog, 'Exception in callback')
        assert record.exc_info[0] is asyncio.InvalidStateError

    async def test_a_callback_of_ours_that_fails_in_a_call_into_aioice_is_said(self, quiet, caplog):
        """An aioice frame is in its traceback, but the callback is ours: it is our error."""
        quiet()
        scope = inAioice(LATE)
        scope['TransactionTimeout'] = stun.TransactionTimeout
        ours = {'__name__': 'something.else', 'late': scope['late']}
        exec(compile('def callback(future):\n    late(future)\n', 'else.py', 'exec'), ours)
        await fires(ours['callback'])
        assert len(said(caplog, 'Exception in callback')) == 1

    async def test_another_error_of_a_timer_of_aioice_is_said(self, quiet, caplog):
        quiet()
        scope = inAioice('def tick(future):\n    raise ValueError("a bug")\n')
        await fires(scope['tick'])
        assert len(said(caplog, 'Exception in callback')) == 1

    async def test_every_other_record_of_asyncio_is_said_aioice_frame_and_error_or_not(self, quiet, caplog):
        quiet()
        loop = asyncio.get_running_loop()
        loop.call_exception_handler({'message': 'Exception in callback', 'exception': stun.TransactionTimeout()})
        loop.call_exception_handler({'message': 'Task was destroyed but it is pending!', 'exception': stun.TransactionTimeout()})
        scope = inAioice('import logging\ndef say():\n    logging.getLogger("asyncio").warning("Executing <Task> took 0.3 seconds")\n'
                         '    logging.getLogger("asyncio").error("Task exception was never retrieved")\n')
        scope['say']()  # an aioice frame, and the unread task's words, but no error of aioice's in the record
        assert [len(said(caplog, t)) for t in ('Exception in callback', 'Task was destroyed', 'Executing', 'Task exception was never')] == [1, 1, 1, 1]

    @pytest.mark.parametrize('close', [False, True], ids=['coroutine alive', 'coroutine closed first'])
    async def test_a_pending_task_of_aioice_that_is_destroyed_is_not_said(self, quiet, caplog, close):
        quiet()
        await abandoned(inAioice(WAITS)['waits'], close)
        assert said(caplog, 'Task was destroyed') == []

    @pytest.mark.parametrize('close', [False, True], ids=['coroutine alive', 'coroutine closed first'])
    async def test_a_pending_task_of_ours_that_is_destroyed_is_said(self, quiet, caplog, close):  # also the control: the test does see the record
        quiet()
        scope = {'__name__': 'something.else'}
        exec(compile(WAITS, 'else.py', 'exec'), scope)
        await abandoned(scope['waits'], close)
        [record] = said(caplog, 'Task was destroyed')
        assert record.levelno == logging.ERROR and 'waits' in record.getMessage()

    @pytest.mark.parametrize('where', [os.path.join(os.path.dirname(AIOICE), 'aiortc', 'rtcsctptransport.py'), AIOICE + '_extras/turn.py'],
                             ids=['another library', 'a directory named as aioice'])
    async def test_a_pending_task_of_another_library_that_is_destroyed_is_said(self, quiet, caplog, where):
        quiet()
        scope = {'__name__': 'aiortc.rtcsctptransport'}
        exec(compile(WAITS, where, 'exec'), scope)
        await abandoned(scope['waits'])
        assert len(said(caplog, 'Task was destroyed')) == 1

    async def test_a_pending_task_of_ours_that_waits_on_aioice_and_is_destroyed_is_said(self, quiet, caplog):
        """aioice's coroutine is what the task awaits, not what the task is: it is our task."""
        quiet()
        ours = {'__name__': 'something.else', 'theirs': inAioice(WAITS)['waits']}
        exec(compile('async def ours(future):\n    await theirs(future)\n', 'else.py', 'exec'), ours)
        await abandoned(ours['ours'])
        assert len(said(caplog, 'Task was destroyed')) == 1

    async def test_aioice_0_15_and_after_are_left_as_they_are(self, quiet, caplog, monkeypatch):
        """The leak is fixed there (and Python 3.11 is its floor): the filter is not even put on."""
        for current in ('0.15.0', '0.15.1', '0.16', '1.0'):
            monkeypatch.setattr('importlib.metadata.version', lambda name, current=current: current)
            logging.getLogger('asyncio').filters[:] = []
            direct_rtc.quietLibraries()
            assert logging.getLogger('asyncio').filters == [], current
            assert logging.getLogger('aioice').level == logging.WARNING  # what start.py always did

    async def test_before_0_15_it_is_put_on_and_a_version_it_cannot_read_leaves_asyncio_alone(self, quiet, monkeypatch):
        for current, filtered in (('0.10.2', True), ('0.14.9', True), ('0.9', True), ('unreadable', False)):
            monkeypatch.setattr('importlib.metadata.version', lambda name, current=current: current)
            logging.getLogger('asyncio').filters[:] = []
            direct_rtc.quietLibraries()
            assert bool(logging.getLogger('asyncio').filters) is filtered, current

    async def test_called_again_it_is_one_filter(self, quiet):
        quiet()
        quiet()
        assert len(logging.getLogger('asyncio').filters) == 1


# --- two aiortc peers in one process, over the loopback, through the core -----------------------------------------------

class _Stun(asyncio.DatagramProtocol):
    """Answers a binding request with the address it came from: the one thing a STUN server does."""

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        request = stun.parse_message(data)
        response = stun.Message(stun.Method.BINDING, stun.Class.RESPONSE, request.transaction_id)
        response.attributes['XOR-MAPPED-ADDRESS'] = addr
        self.transport.sendto(bytes(response), addr)


@pytest.fixture
async def stunPort(monkeypatch):
    """A STUN server on the loopback (its port), and ICE gathering that uses the loopback address alone."""
    monkeypatch.setattr(aioice.ice, 'get_host_addresses', lambda *a, **k: ['127.0.0.1'])
    transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(_Stun, local_addr=('127.0.0.1', 0))
    yield transport.get_extra_info('sockname')[1]
    transport.close()


class Peers:
    """Two parties over fake relays (what one publishes, the other's onSignal gets), real aiortc and real NIP-04 and signatures."""

    def __init__(self, port, turn=None, **seamArgs):
        self.pcs = []
        self.turn = turn  # a FakeTurn, or none
        self.parties = {}
        self.sent = []
        make = seam(**seamArgs)['RTCPeerConnection']

        def made(config):
            pc = make(config)
            self.pcs.append(pc)
            return pc
        self.rtc = made
        self.port = port
        self.tasks = []

    async def ice(self):
        servers = [{'urls': [f'stun:127.0.0.1:{self.port}']}]
        if self.turn is not None:  # as Central lists it: udp first, and the wrapper puts tcp first
            servers.append({'urls': [f'turn:127.0.0.1:{self.turn.port}?transport=udp', f'turn:127.0.0.1:{self.turn.port}?transport=tcp'],
                            'username': 'u', 'credential': 'c'})
        return {'ice_servers': servers, 'ttl': 3600}

    def party(self, key=None, **limits):
        """A party with a key of its own, or `key` (a Key: a neuron that restarted keeps its key; the one it was is `stop()`ped)."""
        from nostr_sdk import Keys
        k = Keys.generate() if key is None else Keys.parse(key.secret)

        async def send(ev):
            self.sent.append(ev)
            target = self.parties.get(next((t[1] for t in ev['tags'] if t[0] == 'p'), None))
            if target:
                self.tasks.append(asyncio.ensure_future(target.onSignal(ev)))
            return 1
        kw = dict(gatherMs=5000, answerMs=8000, openMs=8000)
        kw.update(limits)
        d = Direct(key=Key(k.secret_key().to_hex(), k.public_key().to_hex()), central=lambda: self, publish=send,
                   RTCPeerConnection=self.rtc, **kw)
        self.parties[d.key.pubkey] = d
        return d

    async def close(self):
        for t in self.tasks:
            t.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        for d in self.parties.values():
            d.stop()
        for pc in self.pcs:
            pc.close()
        await until(lambda: all(pc.connectionState == 'closed' for pc in self.pcs), 10)


@pytest.fixture
async def peers(stunPort):
    p = Peers(stunPort)
    yield p
    await p.close()


class FakeTurn:
    """A TURN server (RFC 8656) as far as a link needs one, on the loopback and over tcp (the transport the wrapper puts first):
    it allocates, deletes an allocation, and answers the permissions and channels asked of it. It relays nothing, and answers
    without a login (a real one challenges first). `delay` is how long a REFRESH waits for its answer: the round trip aioice
    makes to delete an allocation (to a TURN server across the internet, not next door). `allocateDelay` is the same for an
    ALLOCATE, which the connection's gathering waits on."""

    def __init__(self, delay=0, allocateDelay=0):
        self.delay = delay
        self.allocateDelay = allocateDelay
        self.allocated = 0
        self.deleted = 0
        self.writers = []

    async def start(self):
        self.server = await asyncio.start_server(self.serve, '127.0.0.1', 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def serve(self, reader, writer):
        self.writers.append(writer)
        try:
            while True:
                head = await reader.readexactly(4)
                kind, length = struct.unpack('!HH', head)
                length += stun.padding_length(length)
                if kind & 0xC000 == 0x4000:  # channel data: nothing is relayed
                    await reader.readexactly(length)
                    continue
                message = stun.parse_message(head + await reader.readexactly(16 + length))
                self.answer(message, writer)
        except (asyncio.IncompleteReadError, ConnectionError):
            pass

    def answer(self, message, writer):
        attributes = {}
        if message.message_method == stun.Method.ALLOCATE:
            self.allocated += 1
            attributes = {'LIFETIME': 600, 'XOR-MAPPED-ADDRESS': writer.get_extra_info('peername'), 'XOR-RELAYED-ADDRESS': ('127.0.0.1', 9)}
        elif message.message_method == stun.Method.REFRESH:
            self.deleted += message.attributes.get('LIFETIME') == 0
            attributes = {'LIFETIME': message.attributes.get('LIFETIME', 600)}
        elif message.message_method not in (stun.Method.CREATE_PERMISSION, stun.Method.CHANNEL_BIND):
            return
        response = stun.Message(message.message_method, stun.Class.RESPONSE, message.transaction_id)
        response.attributes.update(attributes)
        wait = {stun.Method.REFRESH: self.delay, stun.Method.ALLOCATE: self.allocateDelay}.get(message.message_method, 0)
        asyncio.get_running_loop().call_later(wait,
                                              lambda: None if writer.is_closing() else writer.write(bytes(response)))

    def stop(self):
        self.server.close()
        for writer in self.writers:
            writer.close()


@pytest.fixture
async def peersWithTurn(stunPort):
    """Peers whose ICE list has a TURN server too (the test's own, `.turn`): each connection makes an allocation on it."""
    turn = FakeTurn(delay=0.3)
    await turn.start()
    p = Peers(stunPort, turn=turn)
    yield p
    await p.close()
    turn.stop()


@pytest.fixture
def aioice010Close(monkeypatch):
    """How aioice 0.10 (the image's) ends a connection, on the test venv's aioice 0.15: `recv()` ends as soon as any one of the
    connection's protocols is lost, while close() goes on to the others (a TURN allocation's is a round trip to the server, which
    deletes it) and sets `_closed` last: the data channel closes while the connection is not yet `_closed`. 0.15 ends `recv()` after
    the last protocol and sets `_closed` in that same step. On the image's own aioice this does nothing."""
    if (direct_rtc._aioiceVersion() or (0, 15)) >= (0, 15):
        monkeypatch.setattr(aioice.ice.Connection, 'protocol_lost', lambda self, protocol: self._queue.put_nowait(None))


def signed(party, kind, d, content, at):
    tags = [['d', d], ['satori', 'datastream']] if kind == direct.KIND_DATASTREAM_ANNOUNCE else [['d', d], ['stream', d], ['satori', 'observation']]
    return direct.signEvent({'created_at': at, 'kind': kind, 'tags': tags, 'content': json.dumps(content)}, party.key.secret)


class TestLoopback:
    async def test_a_link_comes_up_through_the_core_and_the_publisher_serves_over_it(self, peers):
        follower, publisher = peers.party(), peers.party()
        t = int(time.time())
        announcement = signed(publisher, direct.KIND_DATASTREAM_ANNOUNCE, 's1', {'stream_name': 's1'}, t - 10)
        first = signed(publisher, direct.KIND_DATASTREAM_DATA, 's1', {'seq_num': 1, 'value': '1'}, t - 5)
        publisher.record(announcement)
        publisher.record(first)

        channel = await follower.dial(publisher.key.pubkey)
        assert channel.label == direct.CHANNEL == 'nostr' and channel.readyState == 'open'
        got = []
        channel.on('message', lambda data: got.append(json.loads(data)))
        channel.send(json.dumps(['REQ', 'sub', {'kinds': [34600, 34601], 'authors': [publisher.key.pubkey]}]))
        await until(lambda: [m[0] for m in got] == ['EVENT', 'EVENT', 'EOSE'])
        assert [m[2]['id'] for m in got[:2]] == [announcement['id'], first['id']]  # oldest first, then the end of the stored ones
        assert all(m[1] == 'sub' for m in got)

        later = signed(publisher, direct.KIND_DATASTREAM_DATA, 's1', {'seq_num': 2, 'value': '2'}, t)
        publisher.record(later)  # published after: pushed over the link
        await until(lambda: len(got) == 4)
        assert got[3][0] == 'EVENT' and got[3][2]['id'] == later['id']
        assert [(x['peer'], x['state']) for x in publisher.incoming()] == [(follower.key.pubkey, 'open')]

    async def test_an_event_sent_to_the_publisher_is_refused_over_a_real_link_too(self, peers):
        follower, publisher = peers.party(), peers.party()
        channel = await follower.dial(publisher.key.pubkey)
        got = []
        channel.on('message', lambda data: got.append(json.loads(data)))
        foreign = signed(follower, direct.KIND_DATASTREAM_DATA, 's1', {'seq_num': 1}, int(time.time()))
        channel.send(json.dumps(['EVENT', foreign]))
        await until(lambda: len(got) == 1)
        assert got[0][:3] == ['OK', foreign['id'], False] and got[0][3].startswith('blocked')

    async def test_the_follower_closing_the_link_ends_it_for_the_publisher_and_both_connections_close(self, peers):
        follower, publisher = peers.party(), peers.party()
        channel = await follower.dial(publisher.key.pubkey)
        await until(lambda: [x['state'] for x in publisher.incoming()] == ['open'])
        channel.close()
        await until(lambda: publisher.incoming() == [])
        await until(lambda: [pc.connectionState for pc in peers.pcs] == ['closed', 'closed'])

    async def test_the_selected_pair_is_read_from_aioice(self, peers):
        follower, publisher = peers.party(), peers.party()
        await follower.dial(publisher.key.pubkey)
        for pc in peers.pcs:
            local, remote = selectedPair(pc)
            assert local.type in ('host', 'srflx') and remote.type in ('host', 'srflx')
            assert (local.host, remote.host) == ('127.0.0.1', '127.0.0.1') and local.transport == 'udp'

    async def test_there_is_no_pair_before_a_link_is_up(self, stunPort):
        pc = RtcPeerConnection({'iceServers': []})
        assert selectedPair(pc) is None  # no data channel yet, so no transport
        pc.createDataChannel('x')
        assert selectedPair(pc) is None  # not connected
        pc.close()

    async def test_a_dial_to_a_publisher_that_does_not_answer_fails_and_its_connection_closes(self, peers):
        follower = peers.party(answerMs=300)
        nobody = 'a' * 64
        with pytest.raises(RuntimeError, match='(?i)answer'):
            await follower.dial(nobody)
        await until(lambda: [pc.connectionState for pc in peers.pcs] == ['closed'])


DTLS_1_2 = 0xFEFD  # OpenSSL's DTLS1_2_VERSION (pyOpenSSL has no name for it)


@pytest.fixture
def caps(monkeypatch):
    """Every maximum protocol version set on an OpenSSL context while the test runs, in a list."""
    from OpenSSL import SSL
    seen = []
    real = SSL.Context.set_max_proto_version

    def spy(self, version):
        seen.append(version)
        return real(self, version)
    monkeypatch.setattr(SSL.Context, 'set_max_proto_version', spy)
    return seen



class TestHowALinkEnds:
    """What the publisher's log says of a link that ended (direct.py `_gone`), over real aiortc: the words follow what the connection
    knows. `silent` is the wrapper's: the peer stopped answering."""

    @staticmethod
    def told(caplog):
        return [r.getMessage() for r in caplog.records if r.name == 'satorineuron.direct' and 'ended' in r.getMessage()]

    @staticmethod
    def killed(pc):
        """The peer's process is killed: its sockets are gone, it said nothing, and nothing of it runs on (its consent task too)."""
        connection = pc._pc.sctp.transport.transport.iceGatherer._connection
        connection._query_consent_task.cancel()
        for protocol in connection._protocols:
            protocol.transport.close()

    async def up(self, peers, caplog, monkeypatch):
        monkeypatch.setattr(aioice.ice, 'CONSENT_INTERVAL', 0.3)
        caplog.set_level(logging.INFO, 'satorineuron.direct')
        follower, publisher = peers.party(), peers.party()
        channel = await follower.dial(publisher.key.pubkey)
        await until(lambda: [x['state'] for x in publisher.incoming()] == ['open'])
        link = publisher._incoming[follower.key.pubkey]
        return follower, publisher, channel, link, self.reads(monkeypatch)

    @staticmethod
    def reads(monkeypatch):
        """What `silent` said each time the core read it (as the channel closes): the wrapper's own, recorded."""
        was, reads = RtcPeerConnection.silent, []

        def spy(self):
            reads.append(was.fget(self))
            return reads[-1]
        monkeypatch.setattr(RtcPeerConnection, 'silent', property(spy))
        return reads

    async def test_a_peer_that_stopped_answering_is_said_so_and_is_silent(self, peers, caplog, monkeypatch):
        follower, publisher, channel, link, silent = await self.up(peers, caplog, monkeypatch)
        self.killed(peers.pcs[0])
        await until(lambda: link.state == 'closed', 20)
        [line] = self.told(caplog)
        assert direct.link_label(follower.key.pubkey) in line and 'the peer stopped answering' in line
        assert silent == [True]

    async def test_a_peer_that_stopped_answering_is_said_so_with_a_turn_server_in_the_ice_list_too(self, peersWithTurn, aioice010Close, caplog, monkeypatch):
        """Closing a connection that has a TURN allocation takes a round trip to the server (it deletes the allocation), and the data
        channel closes before that is done: aioice has not set `_closed` yet when the channel's close is read (live, 2026-12-18: with
        TURN in the ICE list the publisher said 'the channel closed' for a follower whose network was cut, without it 'the peer
        stopped answering')."""
        follower, publisher, channel, link, silent = await self.up(peersWithTurn, caplog, monkeypatch)
        assert peersWithTurn.turn.allocated == 2  # both connections made one: this is the TURN case
        self.killed(peersWithTurn.pcs[0])
        await until(lambda: link.state == 'closed', 20)
        [line] = self.told(caplog)
        assert direct.link_label(follower.key.pubkey) in line and 'the peer stopped answering' in line
        assert silent == [True]
        await until(lambda: peersWithTurn.turn.deleted >= 1)  # and the allocation was deleted after: the close ran to its end

    async def test_a_peer_that_closed_the_channel_is_said_so_and_is_not_silent(self, peers, caplog, monkeypatch):
        follower, publisher, channel, link, silent = await self.up(peers, caplog, monkeypatch)
        channel.close()
        await until(lambda: link.state == 'closed')
        [line] = self.told(caplog)
        assert 'the channel closed' in line
        assert silent == [False]

    async def test_a_peer_that_closed_its_connection_is_said_so_and_is_not_silent(self, peers, caplog, monkeypatch):
        follower, publisher, channel, link, silent = await self.up(peers, caplog, monkeypatch)
        peers.pcs[0].close()
        await until(lambda: link.state == 'closed')
        [line] = self.told(caplog)
        assert 'the channel closed' in line
        assert silent == [False]

    async def test_a_peer_that_ended_its_dtls_alone_is_not_silent_either(self, peers, caplog, monkeypatch):
        """A DTLS close_notify with no word over SCTP (another stack's close may come in that order): the peer spoke."""
        follower, publisher, channel, link, silent = await self.up(peers, caplog, monkeypatch)
        await peers.pcs[0]._pc.sctp.transport.stop()
        await until(lambda: link.state == 'closed')
        [line] = self.told(caplog)
        assert 'the channel closed' in line
        assert silent == [False]

    async def test_a_link_this_side_closed_is_not_silent(self, peers, caplog, monkeypatch):
        follower, publisher, channel, link, silent = await self.up(peers, caplog, monkeypatch)
        publisher.stop()
        await until(lambda: link.state == 'closed')
        [line] = self.told(caplog)
        assert 'the node stopped' in line
        assert True not in silent
        await until(lambda: link.pc.connectionState == 'closed')  # its ICE connection too: closed by us, not by silence
        assert link.pc.silent is False

    async def test_a_connection_with_no_channel_yet_is_not_silent(self):
        """Read before aiortc has made its SCTP transport (the core reads it as a channel closes, but it is the wrapper's to answer)."""
        pc = RtcPeerConnection({'iceServers': []})
        assert pc.silent is False
        pc.close()

    async def test_a_connection_that_never_connected_is_not_silent(self):
        """It has a data channel (so an SCTP transport) and no consent check to have failed: aioice has none until ICE completes."""
        pc = RtcPeerConnection({'iceServers': []})
        pc.createDataChannel('x')
        assert pc._pc.sctp is not None and pc.silent is False
        pc.close()

    async def test_a_link_this_side_closed_after_the_consent_failed_is_not_silent_either(self, peers, caplog, monkeypatch):
        """The consent check ended (aioice leaves its task None as it starts to close) and then this side closed: the end is told as ours."""
        follower, publisher, channel, link, silent = await self.up(peers, caplog, monkeypatch)
        connection = link.pc._pc.sctp.transport.transport.iceGatherer._connection
        connection._query_consent_task.cancel()
        connection._query_consent_task = None
        assert link.pc.silent is True  # the control: this is what aioice leaves of a consent that expired
        link.pc.close()
        assert link.pc.silent is False

    async def test_a_link_replaced_by_a_newer_dial_is_said_so(self, peers, caplog, monkeypatch):
        follower, publisher, channel, link, silent = await self.up(peers, caplog, monkeypatch)
        await follower.dial(publisher.key.pubkey)
        await until(lambda: link.state == 'closed')
        await asyncio.sleep(0.3)  # its channel's close, if it comes, comes after
        [line] = self.told(caplog)
        assert direct.link_label(follower.key.pubkey) in line and 'replaced by a newer link from the same key' in line
        assert True not in silent

class TestDtls:
    """cryptography 51 bundles OpenSSL 4.1, which offers DTLS 1.3 with a ClientHello of 1656 bytes; aiortc 1.15 reads each datagram
    out of its BIO with bio_read(1500), so the hello is cut, the peer never answers and no link opens. Our peers cap DTLS at 1.2,
    which every browser speaks for WebRTC. On cryptography 50 (OpenSSL 4.0) DTLS 1.2 is all there is, so only 51's run can fail
    for the missing cap (test_a_link_of_two_plain_peers_opens_at_dtls_1_2); the cap itself is pinned on any version (the other two)."""

    async def test_a_link_of_two_plain_peers_opens_at_dtls_1_2(self, stunPort):
        a, b = RtcPeerConnection({'iceServers': []}), RtcPeerConnection({'iceServers': []})
        try:
            opened = asyncio.get_running_loop().create_future()
            a.createDataChannel('x').on('open', lambda: opened.done() or opened.set_result(True))
            await a.setLocalDescription(await a.createOffer())
            await b.setRemoteDescription(a.localDescription)
            await b.setLocalDescription(await b.createAnswer())
            await a.setRemoteDescription(b.localDescription)
            await asyncio.wait_for(opened, 10)  # aiortc's own two-peer link, as the core's tests make it, with no servers
            assert [pc._pc.sctp.transport._ssl.get_protocol_version_name() for pc in (a, b)] == ['DTLSv1.2', 'DTLSv1.2']
        finally:
            a.close()
            b.close()
            await until(lambda: a.connectionState == b.connectionState == 'closed', 10)

    async def test_each_peer_of_ours_caps_its_dtls_context_at_1_2(self, peers, caps):
        follower, publisher = peers.party(), peers.party()
        await follower.dial(publisher.key.pubkey)
        assert caps == [DTLS_1_2, DTLS_1_2]  # one context a side, made when its DTLS starts

    def test_the_cap_is_ours_alone_aiortcs_own_certificate_makes_an_uncapped_context(self, caps):
        from aiortc.rtcdtlstransport import SRTP_AES128_CM_SHA1_80, RTCCertificate
        RTCCertificate.generateCertificate()._create_ssl_context(srtp_profiles=[SRTP_AES128_CM_SHA1_80])
        assert caps == []  # nothing patched on aiortc's classes: a plain RTCPeerConnection beside ours is as it was


# --- what a peer can make us hold -----------------------------------------------------------------------------------------

from aiortc import rtcsctptransport as rtcsctp  # noqa: E402

PIECE = 19_000  # characters of an event of a stream's past near a reader's limit


@pytest.fixture(params=['the peer dials', 'we dial'])
async def linked(stunPort, request):
    """Two connections of ours with a link's one channel between them: `us`, whose holding is in question, and `peer`, which
    a test makes misbehave. `got` is what reached us, `closes` our channel's end."""
    dialer, answerer = RtcPeerConnection({'iceServers': []}), RtcPeerConnection({'iceServers': []})
    loop = asyncio.get_running_loop()
    opened, there = loop.create_future(), loop.create_future()
    got, closes = [], []

    def listen(channel):
        if channel.label == direct.CHANNEL and request.param == 'the peer dials':
            channel.on('message', got.append)
            channel.on('close', lambda: closes.append(True))
        if not there.done():
            there.set_result(channel)

    channel = dialer.createDataChannel(direct.CHANNEL)
    channel.on('open', lambda: opened.done() or opened.set_result(True))
    if request.param == 'we dial':
        channel.on('message', got.append)
        channel.on('close', lambda: closes.append(True))
    answerer.on('datachannel', listen)
    await dialer.setLocalDescription(await dialer.createOffer())
    await answerer.setRemoteDescription(dialer.localDescription)
    await answerer.setLocalDescription(await answerer.createAnswer())
    await dialer.setRemoteDescription(answerer.localDescription)
    await asyncio.wait_for(asyncio.gather(opened, there), 10)
    ends = [(answerer, there.result()), (dialer, channel)]  # us and our channel, then the peer and its
    (us, ours), (peer, theirs) = ends if request.param == 'the peer dials' else ends[::-1]
    yield SimpleNamespace(us=us, ours=ours, peer=peer, theirs=theirs, got=got, closes=closes, sctp=peer._pc.sctp)
    dialer.close()
    answerer.close()
    await until(lambda: dialer.connectionState == answerer.connectionState == 'closed', 10)


def sends(sctp, change):
    """Each DATA chunk the peer sends goes through `change(chunk)` first, which says whether it goes at all."""
    send = sctp._send_chunk

    async def changed(chunk):
        if not isinstance(chunk, rtcsctp.DataChunk) or change(chunk):
            await send(chunk)
    sctp._send_chunk = changed


def without(flags):
    """A change for `sends`: a chunk goes without these marks."""
    def change(chunk):
        chunk.flags &= ~flags
        return True
    return change


async def paced(linked, message, times):
    """The peer sends `message`, `times` times or till we have ended the link, no faster than its channel takes it: as a
    publisher does, which never has more than MAX_BUFFERED unsent."""
    for _ in range(times):
        if linked.us._closed:
            return
        linked.theirs.send(message)
        await until(lambda: linked.us._closed or linked.theirs.bufferedAmount <= direct.MAX_BUFFERED, 30)


def held(pc):
    """(bytes, chunks) aiortc holds of messages not whole, on a connection of ours."""
    chunks = [c for stream in pc._pc.sctp._inbound_streams.values() for c in stream.reassembly]
    return sum(len(c.user_data) for c in chunks), len(chunks)


class TestWhatAPeerCanMakeUsHold:
    """The wrapper's bounds on what aiortc holds for a peer (direct_rtc.py)."""

    @staticmethod
    def told(caplog):
        return [r.getMessage() for r in caplog.records if r.name == 'satorineuron.direct_rtc' and r.levelno == logging.WARNING]

    async def ended(self, linked, caplog):
        """The link is over: said once, our channel's end told (the core ends the link on it) and the peer's too."""
        await until(lambda: linked.us.connectionState == 'closed' and linked.closes, 30)
        await until(lambda: linked.theirs.readyState == 'closed', 30)
        assert self.told(caplog) == ['direct link: ended: its peer had us hold more for it than an honest link does']

    @pytest.mark.parametrize('lost', [False, True], ids=['all arrives', 'a piece lost on the way'])
    async def test_a_burst_of_a_streams_past_arrives_whole(self, linked, caplog, lost):
        if lost:  # one chunk of the middle of it, and its first retransmission
            seen = {'count': 0, 'tsn': None, 'left': 2}

            def lose(chunk):
                seen['count'] += 1
                if seen['count'] == 3000:
                    seen['tsn'] = chunk.tsn
                if chunk.tsn == seen['tsn'] and seen['left']:
                    seen['left'] -= 1
                    return False
                return True
            sends(linked.sctp, lose)
        past = [f'{n:04d}' + 'p' * (PIECE - 4) for n in range(500)]
        for piece in past:
            await paced(linked, piece, 1)
        await until(lambda: len(linked.got) == len(past), 60)
        assert linked.got == past
        assert linked.us.connectionState == 'connected' and not self.told(caplog)
        if lost:
            assert seen['left'] == 0

    async def test_a_message_never_finished_ends_the_link(self, linked, caplog):
        sends(linked.sctp, without(rtcsctp.SCTP_DATA_LAST_FRAG))
        await paced(linked, 'p' * 65536, 4 * direct_rtc.HELD_BYTES // 65536)
        await self.ended(linked, caplog)
        assert direct_rtc.HELD_BYTES < held(linked.us)[0] <= direct_rtc.HELD_BYTES + 65536 and not linked.got

    async def test_pieces_by_the_thousand_end_the_link_however_small(self, linked, caplog, monkeypatch):
        monkeypatch.setattr(direct_rtc, 'HELD_CHUNKS', 100)
        sends(linked.sctp, without(rtcsctp.SCTP_DATA_FIRST_FRAG | rtcsctp.SCTP_DATA_LAST_FRAG))
        await paced(linked, 'p', 400)
        await self.ended(linked, caplog)
        size, chunks = held(linked.us)
        assert 100 < chunks <= 110 and size == chunks

    async def test_whole_messages_past_a_piece_that_never_comes_end_the_link(self, linked, caplog, monkeypatch):
        """The chunks that came after one still missing count against HELD_CHUNKS too."""
        monkeypatch.setattr(direct_rtc, 'HELD_CHUNKS', 100)
        linked.sctp._local_tsn = rtcsctp.tsn_plus_one(linked.sctp._local_tsn)
        await paced(linked, 'p', 400)
        await self.ended(linked, caplog)
        assert held(linked.us) == (0, 0) and len(linked.got) > 90

    async def test_streams_by_the_dozen_end_the_link(self, linked, caplog):
        for stream in range(101, 101 + 2 * direct_rtc.PEER_STREAMS, 2):
            await linked.sctp._send(stream, rtcsctp.WEBRTC_STRING, b'p')
        await self.ended(linked, caplog)

    async def test_channels_opened_and_closed_again_and_again_end_the_link(self, linked, caplog):
        """A channel that is closed leaves no stream behind, so they are counted as they are opened."""
        for n in range(direct_rtc.PEER_STREAMS + 1):
            channel = linked.peer.createDataChannel(str(n))
            await until(lambda: channel.readyState == 'open' or linked.us._closed, 10)
            if linked.us._closed:
                break
            channel.close()
            await until(lambda: channel.readyState == 'closed' or linked.us._closed, 10)
        await self.ended(linked, caplog)
        assert len(linked.us._pc.sctp._inbound_streams) <= direct_rtc.PEER_STREAMS  # not by the count of streams


class TestRelayOnly:
    @staticmethod
    async def offer(pc):
        pc.createDataChannel('x')
        await pc.setLocalDescription(await pc.createOffer())
        sdp = pc.localDescription.sdp
        pc.close()
        return sdp

    async def test_a_connection_is_given_host_candidates_unless_relay_only(self, stunPort):
        config = {'iceServers': [{'urls': [f'stun:127.0.0.1:{stunPort}']}]}
        assert 'typ host' in await self.offer(RtcPeerConnection(config))
        sdp = await self.offer(RtcPeerConnection(config, relayOnly=True))
        assert 'typ host' not in sdp  # (aioice 0.10 still gathers a server-reflexive one under this policy, 0.15 none)

    async def test_the_relay_only_seam_makes_relay_only_connections(self, stunPort):
        pc = seam(relayOnly=True)['RTCPeerConnection']({'iceServers': [{'urls': [f'stun:127.0.0.1:{stunPort}']}]})
        assert 'typ host' not in await self.offer(pc)

    async def test_an_answerer_is_relay_only_too(self, stunPort):
        config = {'iceServers': [{'urls': [f'stun:127.0.0.1:{stunPort}']}]}
        offer = await self.offer(RtcPeerConnection(config))
        pc = RtcPeerConnection(config, relayOnly=True)
        await pc.setRemoteDescription(SimpleNamespace(type='offer', sdp=offer))
        await pc.setLocalDescription(await pc.createAnswer())
        sdp = pc.localDescription.sdp
        pc.close()
        assert 'typ host' not in sdp
