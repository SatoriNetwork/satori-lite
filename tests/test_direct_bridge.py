"""Direct links, the bridge (satorineuron/direct_bridge.py).

What the bridge is: a link dressed as a loopback websocket, `ws://127.0.0.1:<port>/webrtc/<peer>`, the app's peerSocket (src/nostr/peer.js)
for nostr-sdk, which takes it for a relay and redials it about 13 s after it drops. It knows nothing of nostr: every socket that
reaches it makes ONE dial of the peer, and its text frames and the channel's go to each other. The tests run a real `websockets`
client against it and a fake channel (tests/fake_direct.py's Emitter, which has the `.on`, `.send` and `.close` of aiortc's).
"""
import asyncio
import logging

import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from satorineuron.direct import NeverReached, link_label
from satorineuron.direct_bridge import Bridge
from tests.fake_direct import Emitter, until

PEER = 'ab' * 32


async def tick(seconds=0.02):
    await asyncio.sleep(seconds)


class Chan(Emitter):
    """An open data channel: what the bridge sends it is in `sent`; close() ends it (the 'close' event comes a moment later, as
    aiortc's does) and is counted."""

    def __init__(self):
        super().__init__()
        self.sent, self.closed, self.broken = [], 0, False

    def send(self, data):
        if self.broken:
            raise RuntimeError('InvalidStateError')
        self.sent.append(data)

    def close(self):
        self.closed += 1
        if self.closed == 1:
            asyncio.get_running_loop().call_soon(self.emit, 'close')


class Dial:
    """`dial(peer)` of Direct: the open channel, or what `fail` says to raise; `hold` makes it wait (an event)."""

    def __init__(self):
        self.calls, self.channels, self.fail, self.hold, self.cancelled = [], [], None, None, 0

    async def __call__(self, peer):
        self.calls.append(peer)
        try:
            if self.hold is not None:
                await self.hold.wait()
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        if self.fail is not None:
            raise self.fail
        ch = Chan()
        self.channels.append(ch)
        return ch


@pytest.fixture
def dial():
    return Dial()


@pytest.fixture
async def made(dial):
    """Bridges made by the test, closed after it; `made(**kw)` is Bridge.open for PEER with the fixture's dial."""
    bridges = []

    async def make(**kw):
        b = await Bridge.open(PEER, dial, **kw)
        bridges.append(b)
        return b
    yield make
    for b in bridges:
        await b.close()


async def link(bridge, dial, n=1):
    """A client of the bridge, once the dial of it has made its channel number n."""
    ws = await connect(bridge.url)
    await until(lambda: len(dial.channels) >= n)
    await tick()
    return ws


# --- the socket ---------------------------------------------------------------------------------------------------------

async def test_the_url_is_a_loopback_socket_on_a_port_of_its_own_and_the_peers_path(made):
    a, b = await made(), await made()
    assert a.url.startswith('ws://127.0.0.1:') and a.url.endswith('/webrtc/' + PEER)
    assert int(a.url.split(':')[2].split('/')[0]) > 0
    assert a.url != b.url  # port 0: each link has its own


async def test_a_frame_goes_each_way(made, dial):
    ws = await link(await made(), dial)
    [ch] = dial.channels
    await ws.send('["REQ","a",{"kinds":[34601]}]')
    await until(lambda: ch.sent)
    assert ch.sent == ['["REQ","a",{"kinds":[34601]}]']
    ch.emit('message', '["EVENT","a",{"id":"x"}]')
    assert await asyncio.wait_for(ws.recv(), 5) == '["EVENT","a",{"id":"x"}]'
    ch.emit('message', '["EOSE","a"]')
    assert await asyncio.wait_for(ws.recv(), 5) == '["EOSE","a"]'


async def test_frames_keep_their_order(made, dial):
    ws = await link(await made(), dial)
    [ch] = dial.channels
    for i in range(300):
        ch.emit('message', str(i))
        await ws.send(str(i))
    assert [await asyncio.wait_for(ws.recv(), 5) for _ in range(300)] == [str(i) for i in range(300)]
    await until(lambda: len(ch.sent) == 300)
    assert ch.sent == [str(i) for i in range(300)]


async def test_a_message_passes_says_false_to_is_not_sent_to_the_socket(made, dial):
    asked = []

    def passes(message):
        asked.append(message)
        return message != 'no'
    ws = await link(await made(passes=passes), dial)
    [ch] = dial.channels
    for message in ('one', 'no', b'bytes', 'two'):
        ch.emit('message', message)
    assert [await asyncio.wait_for(ws.recv(), 5) for _ in range(2)] == ['one', 'two']
    await ws.send('no')  # what the socket sends is not asked of it
    await until(lambda: ch.sent == ['no'])
    assert asked == ['one', 'no', 'two']


async def test_only_text_crosses_in_either_direction(made, dial):
    """NIP-01 is text. A binary frame from the channel is not sent on, one from the socket not sent to the channel; the link stays."""
    ws = await link(await made(), dial)
    [ch] = dial.channels
    ch.emit('message', b'\x00\x01')
    await ws.send(b'\x00\x02')
    ch.emit('message', 'text')
    assert await asyncio.wait_for(ws.recv(), 5) == 'text'
    await ws.send('x')
    await until(lambda: ch.sent)
    assert ch.sent == ['x'] and ch.closed == 0


async def test_the_channel_closing_closes_the_socket(made, dial):
    ws = await link(await made(), dial)
    [ch] = dial.channels
    ch.emit('close')
    with pytest.raises(ConnectionClosed):
        await asyncio.wait_for(ws.recv(), 5)


async def test_the_socket_closing_closes_the_channel(made, dial):
    ws = await link(await made(), dial)
    [ch] = dial.channels
    await ws.close()
    await until(lambda: ch.closed)
    assert ch.closed == 1


async def test_a_channel_that_cannot_send_ends_the_link(made, dial):
    ws = await link(await made(), dial)
    [ch] = dial.channels
    ch.broken = True
    await ws.send('x')
    with pytest.raises(ConnectionClosed):
        await asyncio.wait_for(ws.recv(), 5)
    await until(lambda: ch.closed)


# --- one dial per connection --------------------------------------------------------------------------------------------

async def test_each_socket_makes_one_dial_of_the_peer_and_a_new_one_ends_the_earlier_link(made, dial):
    bridge = await made()
    first = await link(bridge, dial)
    assert dial.calls == [PEER]
    second = await link(bridge, dial, 2)  # nostr-sdk dials again while the first end still thinks it is up
    assert dial.calls == [PEER, PEER]
    with pytest.raises(ConnectionClosed):
        await asyncio.wait_for(first.recv(), 5)
    await until(lambda: dial.channels[0].closed)
    assert dial.channels[1].closed == 0
    dial.channels[1].emit('message', 'on the second')
    assert await asyncio.wait_for(second.recv(), 5) == 'on the second'


async def test_a_redial_after_the_socket_dropped_dials_again(made, dial):
    bridge = await made()
    first = await link(bridge, dial)
    await first.close()
    await until(lambda: dial.channels[0].closed)
    second = await link(bridge, dial, 2)
    assert len(dial.calls) == 2
    dial.channels[1].emit('message', 'again')
    assert await asyncio.wait_for(second.recv(), 5) == 'again'


@pytest.mark.parametrize('path', ['/', '/webrtc/', '/webrtc/' + 'cd' * 32, '/webrtc/' + PEER + '/x', '/webrtc/' + PEER + '?a=1', '/relay/' + PEER])
async def test_a_socket_on_another_path_is_closed_and_makes_no_dial(made, dial, path):
    bridge = await made()
    base = bridge.url.rsplit('/webrtc/', 1)[0]
    try:
        ws = await connect(base + path)
    except InvalidStatus:  # refused at the handshake is as good
        ws = None
    if ws is not None:
        with pytest.raises(ConnectionClosed):
            await asyncio.wait_for(ws.recv(), 5)
    await tick()
    assert dial.calls == []


async def test_a_socket_closed_while_the_dial_is_out_does_not_keep_the_link(made, dial):
    dial.hold = asyncio.Event()
    ws = await connect((await made()).url)
    await until(lambda: dial.calls)
    await ws.close()
    await tick()
    dial.hold.set()
    await until(lambda: dial.channels)
    await until(lambda: dial.channels[0].closed)
    assert dial.channels[0].closed == 1


# --- failures ---------------------------------------------------------------------------------------------------------

async def test_a_dial_that_fails_closes_the_socket(made, dial):
    dial.fail = RuntimeError('No answer came through the relays.')
    ws = await connect((await made()).url)
    with pytest.raises(ConnectionClosed):
        await asyncio.wait_for(ws.recv(), 5)


async def test_its_log_names_the_peer_as_the_log_and_the_settings_page_do(made, dial, caplog):
    dial.fail = RuntimeError('No answer came through the relays.')
    with caplog.at_level('INFO', logger='satorineuron.direct_bridge'):
        ws = await connect((await made()).url)
        with pytest.raises(ConnectionClosed):
            await asyncio.wait_for(ws.recv(), 5)
    [line] = [r.getMessage() for r in caplog.records if r.name == 'satorineuron.direct_bridge']
    assert link_label(PEER) in line and PEER[:8] not in line


# --- the log of its socket: the link's own lines say what happened, the websockets library's INFO lines (it names no peer) are noise ---

def infoOf(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]


async def test_the_websockets_library_writes_no_info_line_for_a_links_socket(dial, caplog):
    """Its four lines, 'server listening on ...', 'connection open', 'server closing', 'server closed' (and 'connection closed'
    for each socket that ends), across a link's whole life; the link's own line ('direct link ...: no link') stays."""
    with caplog.at_level(logging.INFO):
        bridge = await Bridge.open(PEER, dial)
        ws = await link(bridge, dial)
        await ws.close()
        await tick()
        dial.fail = RuntimeError('No answer came through the relays.')
        ws = await connect(bridge.url)
        with pytest.raises(ConnectionClosed):
            await asyncio.wait_for(ws.recv(), 5)
        await bridge.close()
    lines = infoOf(caplog)
    assert any('no link' in line for line in lines)  # the test reads the log it means to
    assert not [r.name for r in caplog.records if r.levelno == logging.INFO and r.name.startswith('websockets')], lines
    for noise in ('server listening', 'connection open', 'connection closed', 'server closing', 'server closed'):
        assert not [line for line in lines if noise in line], lines


async def test_a_failure_of_its_socket_handler_is_still_logged_at_error(caplog):
    """WARNING and up stay: a channel that cannot take its listeners raises out of the handler, which websockets logs."""
    async def broken(peer):
        return object()  # no .on
    bridge = await Bridge.open(PEER, broken)
    try:
        with caplog.at_level(logging.INFO):
            ws = await connect(bridge.url)
            with pytest.raises(ConnectionClosed):
                await asyncio.wait_for(ws.recv(), 5)
            await until(lambda: [r for r in caplog.records if r.levelno >= logging.ERROR])
    finally:
        await bridge.close()
    [record] = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert record.getMessage() == 'connection handler failed' and record.exc_info is not None


async def test_only_the_links_servers_are_quiet_another_websockets_server_keeps_its_info_lines(caplog):
    from websockets.asyncio.server import serve

    async def handler(ws):
        pass
    with caplog.at_level(logging.INFO):
        server = await serve(handler, '127.0.0.1', 0)
        server.close()
        await server.wait_closed()
    assert [line for line in infoOf(caplog) if line.startswith('server listening on 127.0.0.1:')], infoOf(caplog)
    assert 'server closed' in infoOf(caplog)


async def test_at_debug_a_links_socket_still_logs_what_websockets_says_at_debug(dial, caplog):
    """Only INFO goes: an operator who asks for debug gets the library's frames and handshake, as before."""
    with caplog.at_level(logging.DEBUG):
        bridge = await Bridge.open(PEER, dial)
        ws = await link(bridge, dial)
        await ws.send('hello')
        # the bridge's records (the test's own client logs the same frame under 'websockets.client')
        await until(lambda: any(r.levelno == logging.DEBUG and r.name.startswith('satorineuron.direct_bridge') and 'hello' in r.getMessage()
                                for r in caplog.records))
        await bridge.close()


async def fails(bridge, dial, n):
    for _ in range(n):
        ws = await connect(bridge.url)
        with pytest.raises(ConnectionClosed):
            await asyncio.wait_for(ws.recv(), 5)


async def test_maxfails_failed_dials_in_a_row_call_onDrop_once(made, dial):
    drops = []
    bridge = await made(onDrop=lambda: drops.append(1), maxFails=3)
    dial.fail = RuntimeError('x')
    await fails(bridge, dial, 2)
    assert drops == []
    await fails(bridge, dial, 1)
    await until(lambda: drops)
    await fails(bridge, dial, 3)
    assert drops == [1]
    assert len(dial.calls) == 6  # the bridge dials on: whoever got the call closes it


async def test_a_dial_that_never_reached_the_peer_is_not_a_failure_of_the_link(made, dial):
    """An outage of ours (a router restart): our relays take no setup message, so the dial sends nothing to the peer. Each socket is
    closed, as for any failed dial, and none of them counts: no number of them ends the bridge, and the link is dialed again as
    soon as the relays are back."""
    drops, opens = [], []
    bridge = await made(onDrop=lambda: drops.append(1), onOpen=lambda: opens.append(1), maxFails=3)
    dial.fail = NeverReached('No relay took the setup message.')
    await fails(bridge, dial, 10)
    await tick()
    assert drops == [] and len(dial.calls) == 10 and opens == []
    dial.fail = None
    await link(bridge, dial)  # the relays are back: the next socket's dial opens it
    assert opens == [1] and drops == []


@pytest.mark.parametrize('order', ['ooo', 'xxxooo', 'oxoxo', 'xxoxxoxxxo', 'ooxxxxxxxxxxxxo'])
async def test_the_third_failure_that_was_the_links_ends_the_bridge_whatever_came_of_ours_between(made, dial, order):
    """`o` is a dial that sent an offer and got no answer (the link's), `x` one that never reached the peer (ours). An `x` neither adds to the
    count nor clears it: the third `o` ends the bridge, outage or none, so a peer that cannot link is sent 3 offers and no more."""
    drops = []
    bridge = await made(onDrop=lambda: drops.append(1), maxFails=3)
    ours = 0
    for kind in order:
        dial.fail = NeverReached('No relay took the setup message.') if kind == 'x' else RuntimeError('No answer came through the relays.')
        await fails(bridge, dial, 1)
        await tick()
        ours += kind == 'o'
        assert len(drops) == (1 if ours >= 3 else 0), (order, kind)


async def test_an_open_link_resets_the_count(made, dial):
    drops = []
    bridge = await made(onDrop=lambda: drops.append(1), maxFails=3)
    dial.fail = RuntimeError('x')
    await fails(bridge, dial, 2)
    dial.fail = None
    ws = await link(bridge, dial)
    await ws.close()
    await until(lambda: dial.channels[0].closed)
    dial.fail = RuntimeError('x')
    await fails(bridge, dial, 2)
    await tick()
    assert drops == []  # 4 failures, never 3 in a row
    await fails(bridge, dial, 1)
    await until(lambda: drops)


async def test_a_link_that_opened_and_then_dropped_is_not_a_failure(made, dial):
    drops = []
    bridge = await made(onDrop=lambda: drops.append(1), maxFails=1)
    for n in range(1, 4):
        ws = await link(bridge, dial, n)
        dial.channels[-1].emit('close')
        with pytest.raises(ConnectionClosed):
            await asyncio.wait_for(ws.recv(), 5)
    await tick()
    assert drops == []


async def test_onOpen_is_called_for_each_link_that_opened_and_not_for_one_that_failed(made, dial):
    opened = []
    bridge = await made(onOpen=lambda: opened.append(1))
    dial.fail = RuntimeError('x')
    await fails(bridge, dial, 1)
    assert opened == []
    dial.fail = None
    await link(bridge, dial)
    assert opened == [1]


# --- onEnd(why): a link that was up has ended, and which end ended it --------------------------------------------------------

async def test_onEnd_says_the_channel_closed_when_the_channel_ended_the_link_and_once(made, dial):
    ended = []
    ws = await link(await made(onEnd=ended.append), dial)
    dial.channels[0].emit('close')
    await until(lambda: ended)
    await tick(0.1)
    assert ended == ['the channel closed']
    await ws.wait_closed()


async def test_onEnd_says_its_socket_closed_when_nostr_sdks_socket_ended_the_link(made, dial):
    ended = []
    ws = await link(await made(onEnd=ended.append), dial)
    await ws.close()
    await until(lambda: ended)
    await tick(0.1)
    assert ended == ['its socket closed']


async def test_onEnd_says_the_channel_closed_when_the_channel_cannot_send(made, dial):
    ended = []
    ws = await link(await made(onEnd=ended.append), dial)
    dial.channels[0].broken = True
    await ws.send('x')
    await until(lambda: ended)
    assert ended == ['the channel closed']


async def test_onEnd_says_its_socket_closed_when_a_frame_for_the_socket_finds_it_closed(made, dial, monkeypatch):
    # The channel's frame reaches the bridge as nostr-sdk's socket closes: the send raises ConnectionClosed (a real close race is not
    # deterministic, so the send is made to fail once, as the library's does).
    from websockets.asyncio.server import ServerConnection

    async def closed(self, message):
        raise ConnectionClosed(None, None)
    ended = []
    ws = await link(await made(onEnd=ended.append), dial)
    monkeypatch.setattr(ServerConnection, 'send', closed)
    dial.channels[0].emit('message', 'x')
    await until(lambda: ended)
    await tick(0.1)
    assert ended == ['its socket closed']
    await ws.close()


async def test_onEnd_is_not_called_for_a_dial_that_failed_or_one_that_was_given_up(made, dial):
    ended = []
    bridge = await made(onEnd=ended.append)
    dial.fail = RuntimeError('x')
    await fails(bridge, dial, 2)
    dial.fail, dial.hold = None, asyncio.Event()
    ws = await connect(bridge.url)
    await until(lambda: len(dial.calls) == 3)
    await ws.close()  # the socket goes while the dial is out: no link was up
    await tick(0.1)
    assert ended == []


async def test_onEnd_is_called_for_each_link_that_was_up_and_ended(made, dial):
    ended = []
    bridge = await made(onEnd=ended.append)
    first = await link(bridge, dial)
    await first.close()
    await until(lambda: len(ended) == 1)
    second = await link(bridge, dial, 2)
    dial.channels[1].emit('close')
    await until(lambda: len(ended) == 2)
    assert ended == ['its socket closed', 'the channel closed']
    await second.wait_closed()


async def test_a_new_socket_ends_the_earlier_link_while_its_own_dial_is_out_and_onEnd_says_so_once(made, dial):
    ended, opened = [], []
    bridge = await made(onEnd=ended.append, onOpen=lambda: opened.append(len(ended)))
    await link(bridge, dial)
    dial.hold = asyncio.Event()  # nostr-sdk's dial again: the earlier end goes at once, the new link comes when its dial does
    await connect(bridge.url)
    await until(lambda: ended)
    assert ended == ['its socket closed'] and bridge.state == 'connecting'
    dial.hold.set()
    await until(lambda: bridge.state == 'open')
    await tick(0.1)
    assert ended == ['its socket closed'] and opened == [0, 1]  # the end was told before the return


async def test_onEnd_is_not_called_for_a_link_whose_replacement_is_open_already(made, dial):
    """A dial that answers at once makes the newer link open before the earlier handler has run its end: the link is up, and what
    would be said ('ended') would be the last word on a link that is not."""
    ended = []
    bridge = await made(onEnd=ended.append)
    await link(bridge, dial)
    await link(bridge, dial, 2)
    await tick(0.1)
    assert ended == [] and bridge.state == 'open'


async def test_close_calls_no_onEnd_for_a_live_link(dial):
    ended = []
    bridge = await Bridge.open(PEER, dial, onEnd=ended.append)
    await link(bridge, dial)
    await bridge.close()
    await tick(0.1)
    assert ended == []


async def test_a_callback_that_raises_does_not_end_the_bridge(made, dial):
    def boom():
        raise RuntimeError('the callback broke')
    bridge = await made(onOpen=boom, onDrop=boom, maxFails=1)
    ws = await link(bridge, dial)
    dial.channels[0].emit('message', 'still works')
    assert await asyncio.wait_for(ws.recv(), 5) == 'still works'
    dial.fail = RuntimeError('x')
    await fails(bridge, dial, 1)
    dial.fail = None
    await link(bridge, dial, 2)


async def test_an_onEnd_that_raises_leaves_the_channel_and_the_socket_closed_and_the_bridge_going(made, dial):
    def boom(why):
        raise RuntimeError('the callback broke')
    bridge = await made(onEnd=boom)
    ws = await link(bridge, dial)
    await ws.close()
    await until(lambda: dial.channels[0].closed)
    again = await link(bridge, dial, 2)
    dial.channels[1].emit('message', 'still works')
    assert await asyncio.wait_for(again.recv(), 5) == 'still works'


# --- its state: what the settings page tells of a link ----------------------------------------------------------------------

async def test_a_bridge_nobody_has_knocked_on_is_connecting(made):
    assert (await made()).state == 'connecting'


async def test_it_is_connecting_while_the_dial_is_out_and_open_once_the_channel_is_up(made, dial):
    dial.hold = asyncio.Event()
    bridge = await made()
    await connect(bridge.url)
    await until(lambda: dial.calls)
    await tick()
    assert bridge.state == 'connecting'
    dial.hold.set()
    await until(lambda: bridge.state == 'open')


async def test_a_channel_that_closes_makes_it_connecting_again_until_the_redial_opens(made, dial):
    bridge = await made()
    await link(bridge, dial)
    assert bridge.state == 'open'
    dial.channels[0].emit('close')
    await until(lambda: bridge.state == 'connecting')
    dial.hold = asyncio.Event()  # nostr-sdk's redial, a dial that waits
    await connect(bridge.url)
    await until(lambda: len(dial.calls) == 2)
    await tick()
    assert bridge.state == 'connecting'
    dial.hold.set()
    await until(lambda: bridge.state == 'open')


async def test_a_dial_that_fails_leaves_it_connecting(made, dial):
    dial.fail = RuntimeError('No answer came through the relays.')
    bridge = await made()
    ws = await connect(bridge.url)
    with pytest.raises(ConnectionClosed):
        await asyncio.wait_for(ws.recv(), 5)
    assert bridge.state == 'connecting'


async def test_a_new_socket_ends_the_earlier_link_without_ending_the_new_ones_state(made, dial):
    bridge = await made()
    await link(bridge, dial)
    await link(bridge, dial, 2)  # its dial answers at once: the earlier handler is cancelled after the new one is open
    await tick(0.1)
    assert bridge.state == 'open'


async def test_close_leaves_it_connecting(dial):
    bridge = await Bridge.open(PEER, dial)
    await link(bridge, dial)
    await bridge.close()
    assert bridge.state == 'connecting'


# --- close ------------------------------------------------------------------------------------------------------------

async def test_close_stops_the_listener_and_closes_a_live_link_and_its_channel(dial):
    bridge = await Bridge.open(PEER, dial)
    ws = await link(bridge, dial)
    [ch] = dial.channels
    await bridge.close()
    assert ch.closed >= 1
    with pytest.raises(ConnectionClosed):
        await asyncio.wait_for(ws.recv(), 5)
    with pytest.raises(OSError):
        await connect(bridge.url)  # refused: nobody listens
    await bridge.close()  # twice is fine


async def test_close_ends_a_dial_in_flight_and_calls_no_callback(dial):
    dial.hold = asyncio.Event()
    calls = []
    bridge = await Bridge.open(PEER, dial, onDrop=lambda: calls.append('drop'), onOpen=lambda: calls.append('open'), maxFails=1)
    ws = await connect(bridge.url)
    await until(lambda: dial.calls)
    await asyncio.wait_for(bridge.close(), 5)  # it does not wait out the dial
    assert dial.cancelled == 1
    with pytest.raises(ConnectionClosed):
        await asyncio.wait_for(ws.recv(), 5)
    await tick()
    assert calls == [] and dial.channels == []
