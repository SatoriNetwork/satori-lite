"""aiortc, in the shape direct.py's seam asks for. direct.py (the core) imports neither aiortc nor nostr-sdk; this module is
the one that imports aiortc, so importing the core still needs none of it.

    d = Direct(key=..., central=..., publish=..., **seam())

`seam()` gives the core the one thing it is handed for aiortc: `RTCPeerConnection`, aiortc's peer connection wrapped. What the
wrapper changes of aiortc's:
    - config {'iceServers': [{'urls': str | [str], 'username', 'credential'}]} is aiortc's RTCConfiguration, with each TURN
      server's tcp url first (below);
    - a description given to setRemoteDescription may be any object with .type and .sdp;
    - close() is synchronous (aiortc's is a coroutine): it starts that one on the loop the connection was made in and returns
      at once, from that loop's thread or another;
    - gathering, which aiortc does inside setLocalDescription, is never cut short: a caller that is cancelled leaves it running,
      and close() waits for its end (cut short, it leaves its TURN allocation refreshed until the process ends);
    - events through .on(name, fn) and .remove_listener(name, fn), as aiortc's pyee does; data channels are aiortc's own.

TURN over tcp, first. aioice (aiortc's ICE) uses one TURN server and takes the first TURN url it is given, and Central lists
`?transport=udp` before `?transport=tcp`: a link would be udp-only, and a Lite behind a network that blocks udp out (or one that
answers it and carries nothing) could make none. So the wrapper always gives aiortc the tcp url first, on both sides of a link
(the one that dials and the one that answers are the same class). It costs a direct path nothing: host and server-reflexive
candidates are udp whatever the TURN url, and only the client-to-TURN leg rides tcp, for small Nostr messages.

DTLS capped at 1.2. aiortc 1.15 reads each outgoing DTLS datagram out of its BIO with `bio_read(1500)`. cryptography 51's
OpenSSL (4.1) offers DTLS 1.3, whose ClientHello is 1656 bytes (DTLS 1.2's is 173): the hello is cut, the peer never answers and
no link opens, on any Python. So each connection of ours gets an aiortc certificate whose SSL context sets the maximum protocol
version to DTLS 1.2, which every browser speaks for WebRTC. It is on our connections alone; aiortc's own classes are not patched.
The one thing it rides is aiortc's `RTCPeerConnection.__certificates` (one RTCCertificate, which RTCDtlsTransport asks for the SSL
context in `start()` through `RTCCertificate._create_ssl_context`): both are private to aiortc, which requirements.txt bounds
below 1.16, and the tests (TestDtls) go red if either moves. Lift the cap when aiortc reads whole datagrams.

Relay-only (`seam(relayOnly=True)`): aiortc has no ICE transport policy, aioice does. It is set on each connection's ICE
connection before gathering starts, so only relayed candidates are made. aioice 0.10 (the image's Python 3.10) still gathers
a server-reflexive candidate under that policy while aioice 0.15 does not, so a strict proof also gives an ICE list that
holds the TURN server alone.

What a peer can make us hold. After each packet from the peer the wrapper looks at what aiortc holds for it, and ends a link,
with one warning, that is past HELD_BYTES of messages not yet whole, past HELD_CHUNKS pieces of them (or as many that came after
one still missing), or past PEER_STREAMS streams or channels.
An honest link stays far under: it has one channel, and a publisher has no more than direct.MAX_BUFFERED unsent to it. It rides
aiortc's private `RTCSctpTransport._handle_data`, `_advertised_rwnd`, `_inbound_streams` and `_sack_misordered`, and the tests
(TestWhatAPeerCanMakeUsHold) go red if they move.

The libraries' log lines: `quietLibraries()`, which start.py calls once at the neuron's own level of logging (not at debug).
"""
import asyncio
import importlib.metadata
import logging
import os
import sys

import aioice
from aiortc import RTCConfiguration, RTCIceServer, RTCPeerConnection, RTCSessionDescription
from aiortc.rtcdtlstransport import RTCCertificate

log = logging.getLogger(__name__)

DTLS_1_2 = 0xFEFD  # OpenSSL's DTLS1_2_VERSION: pyOpenSSL has no name for it
HELD_BYTES = 4 * 1024 * 1024  # of a peer's messages not yet whole (module docstring)
HELD_CHUNKS = 8192  # the pieces they are in: 4 MiB of events of 500 bytes
PEER_STREAMS = 8  # SCTP streams a peer sends on, and channels it opens

_closing = set()  # the close tasks, held so that the loop's weak reference does not drop one half done


def _urls(server):
    urls = server.get('urls') or []
    return [urls] if isinstance(urls, str) else list(urls)


def tcpFirst(servers):
    """The servers with each one's turn urls reordered, `transport=tcp` first (the others in the order they came). A new list:
    the one given, which the core caches, is left as it is."""
    def isTcp(url):
        return url.startswith('turn') and 'transport=tcp' in url
    out = []
    for s in servers:
        urls = _urls(s)
        out.append({**s, 'urls': [u for u in urls if isTcp(u)] + [u for u in urls if not isTcp(u)]})
    return out


class _Certificate(RTCCertificate):
    """aiortc's certificate, whose SSL context (the one RTCDtlsTransport.start() asks it for) goes no higher than DTLS 1.2."""

    def _create_ssl_context(self, *args, **kwargs):
        ctx = super()._create_ssl_context(*args, **kwargs)
        ctx.set_max_proto_version(DTLS_1_2)
        return ctx


def _servers(config):
    """aiortc's RTCIceServer list from a config {'iceServers': [...]}, each TURN server's tcp url first."""
    return [RTCIceServer(urls=s['urls'], username=s.get('username'), credential=s.get('credential'))
            for s in tcpFirst((config or {}).get('iceServers', []))]


class RtcPeerConnection:
    """aiortc's RTCPeerConnection in the core's shape (the module's docstring says what differs)."""

    def __init__(self, config, relayOnly=False):
        self.iceServers = _servers(config)  # what aiortc was given
        self._pc = RTCPeerConnection(RTCConfiguration(iceServers=self.iceServers))
        self._pc._RTCPeerConnection__certificates[0] = _Certificate.generateCertificate()  # the DTLS cap (module docstring)
        self._loop = asyncio.get_running_loop()
        self._relayOnly = relayOnly
        self._closed = False
        self._gathering = None  # setLocalDescription's task, in which aiortc gathers
        self._opened = 0  # channels the peer has opened
        self._pc.on('datachannel', self._peerOpened)

    # -- what the core reads ------------------------------------------------------------------------------------------------

    iceGatheringState = property(lambda self: self._pc.iceGatheringState)
    connectionState = property(lambda self: self._pc.connectionState)
    localDescription = property(lambda self: self._pc.localDescription)

    @property
    def silent(self):
        """Whether the peer stopped answering: aioice's consent check (RFC 7675, a request every few seconds and six lost in a row) failed
        and closed the ICE connection, which this side had not. Read when the data channel closes. A peer that closes the channel or the
        connection, even with only its DTLS close and no word over SCTP, has not closed the ICE connection when the channel closes.

        What it reads is the consent check's own mark, not the connection's `_closed`. aioice's `query_consent` sets the connection's
        `_query_consent_task` to None before it calls `close()` (aioice 0.10.2, ice.py; unchanged in 0.15), and every other close
        leaves the task it cancelled: a consent task that is gone from a connection that did connect (a pair was nominated, which
        stays in the check list) is the consent's end. `_closed` is the last thing `close()` sets, after each protocol has closed,
        and a TURN allocation's close is a round trip to the server that deletes it; in 0.10 the channel closes as the first protocol
        is lost, so with TURN in the ICE list `_closed` was still False when this was read, and a link of a peer that had gone was
        said to be closed by it."""
        sctp = self._pc.sctp
        if self._closed or sctp is None:
            return False
        connection = sctp.transport.transport.iceGatherer._connection
        return connection._query_consent_task is None and any(pair.nominated for pair in connection._check_list)

    def on(self, name, fn=None):
        return self._pc.on(name, fn) if fn else self._pc.on(name)

    def remove_listener(self, name, fn):
        self._pc.remove_listener(name, fn)

    # -- what the core calls ------------------------------------------------------------------------------------------------

    def createDataChannel(self, label):
        channel = self._pc.createDataChannel(label)
        self._policy()
        return channel

    async def createOffer(self):
        return await self._pc.createOffer()

    async def createAnswer(self):
        return await self._pc.createAnswer()

    async def setLocalDescription(self, description):
        """aiortc gathers in this. A gathering cancelled, or closed under, leaves the TURN allocation it was making refreshed for as
        long as the process runs (aioice 0.10 and 0.15): so it is a task of its own, which the caller's cancel does not reach."""
        self._gathering = self._loop.create_task(self._pc.setLocalDescription(description))
        self._gathering.add_done_callback(lambda t: t.cancelled() or t.exception())  # a caller that gave up reads no error
        await asyncio.shield(self._gathering)

    async def setRemoteDescription(self, description):
        await self._pc.setRemoteDescription(RTCSessionDescription(sdp=description.sdp, type=description.type))
        self._policy()
        self._limit()

    def close(self):
        """Closes the connection, which aiortc does in a coroutine: started on the loop this one was made in."""
        if self._closed:
            return
        self._closed = True
        try:
            here = asyncio.get_running_loop()
        except RuntimeError:
            here = None
        if here is self._loop:
            task = self._loop.create_task(self._close())
            _closing.add(task)
            task.add_done_callback(_closing.discard)
        else:
            coro = self._close()
            try:
                asyncio.run_coroutine_threadsafe(coro, self._loop)
            except RuntimeError:  # its loop is closed: so is everything it held
                coro.close()

    async def _close(self):
        try:
            if self._gathering is not None:
                await asyncio.wait([self._gathering])  # its end, however it ends
            await self._pc.close()
        except Exception as err:
            log.info('direct link: closing a peer connection failed: %s', err)

    # -- what the peer can make us hold -------------------------------------------------------------------------------------

    def _limit(self):
        """Looks at what aiortc holds for the peer after each packet of its (module docstring). Set on when the peer's
        description is, on either side of a link: aiortc has its SCTP transport then, and nothing can have come over it."""
        sctp = self._pc.sctp
        if sctp is None:  # a description with no data channel
            return
        handle = sctp._handle_data
        window = sctp._advertised_rwnd  # aiortc takes from it each byte it holds, and gives it back with the whole message

        async def handled(data):
            if self._closed:
                return  # nothing more is taken in while the close runs
            await handle(data)
            streams = sctp._inbound_streams
            if (window - sctp._advertised_rwnd > HELD_BYTES or len(streams) > PEER_STREAMS
                    or sum(len(stream.reassembly) for stream in streams.values()) > HELD_CHUNKS
                    or len(sctp._sack_misordered) > HELD_CHUNKS):
                self._refuse()

        sctp._handle_data = handled

    def _peerOpened(self, _channel):
        self._opened += 1
        if self._opened > PEER_STREAMS:
            self._refuse()

    def _refuse(self):
        """Ends a link whose peer had us hold more than an honest one does, and says so once."""
        if not self._closed:
            log.warning('direct link: ended: its peer had us hold more for it than an honest link does')
            self.close()

    # -- relay-only ---------------------------------------------------------------------------------------------------------

    def _policy(self):
        """Relay-only is aioice's policy, set before gathering (which setLocalDescription starts) on the connection of each ICE
        gatherer aiortc has made so far."""
        if not self._relayOnly:
            return
        from aioice.ice import TransportPolicy
        sctp = self._pc.sctp
        if sctp is not None:
            sctp.transport.transport.iceGatherer._connection._transport_policy = TransportPolicy.RELAY


# -- the libraries' own log lines --------------------------------------------------------------------------------------------

LEAK_FIXED_IN = (0, 15)  # aioice, which needs Python 3.11 from there: the image's Python 3.10 cannot take it


def _aioiceVersion():
    """aioice's (major, minor), or None when it cannot be read."""
    try:
        return tuple(int(part) for part in importlib.metadata.version('aioice').split('.')[:2])
    except (importlib.metadata.PackageNotFoundError, ValueError):
        return None


def _isAioice(module):
    return module == 'aioice' or module.startswith('aioice.')


def _fromAioice(frame):
    """Whether a frame of aioice is on the stack that `frame` ends."""
    while frame is not None:
        if _isAioice(frame.f_globals.get('__name__', '')):
            return True
        frame = frame.f_back
    return False


def _taskOfRecord(frame):
    """The task of the 'Task was destroyed but it is pending!' that asyncio is writing, from the stack `frame` ends, or None: its record
    holds the task's repr and no more, and the task is in the `context` of the default exception handler that writes it."""
    while frame is not None:
        if frame.f_code.co_name == 'default_exception_handler' and frame.f_globals.get('__name__') == 'asyncio.base_events':
            context = frame.f_locals.get('context')
            return context.get('task') if isinstance(context, dict) else None
        frame = frame.f_back
    return None


_AIOICE_DIR = os.path.join(os.path.dirname(aioice.__file__), '')


def _isAioiceTask(task):
    """Whether the task's coroutine is aioice's: its code is in aioice's directory. Its code, not its frame: the garbage collector that
    collects a pending task may have closed the coroutine first, and a closed one has no frame (some runs have one, some do not)."""
    try:
        return task.get_coro().cr_code.co_filename.startswith(_AIOICE_DIR)
    except AttributeError:  # no task, or a coroutine that is not native (its code is not to read): ours to say
        return False


def _callbackOf(traceback):
    """The module of the callback that a traceback of asyncio's own handle (its `_run`) ends in: the first frame that is not asyncio's."""
    while traceback is not None:
        module = traceback.tb_frame.f_globals.get('__name__', '')
        if module != 'asyncio' and not module.startswith('asyncio.'):
            return module
        traceback = traceback.tb_next
    return ''


class _AioiceLeak(logging.Filter):
    """Drops four of asyncio's records, and only these four and only when they are aioice's: what a closed connection's TURN sends
    and a transaction's timer leave behind. aioice before 0.15 sends to its TURN server in tasks it does not keep (TurnTransport.sendto),
    and a connection closed while one is out (a link replaced by a newer offer, a dial given up) leaves it running: its retransmissions
    write to the closed socket (asyncio's 'socket.send() raised exception.', a WARNING for each write from the sixth, written from
    aioice's own frame), and about a minute later it ends in aioice's TransactionTimeout that nobody reads ('Task exception was never
    retrieved', an ERROR, written when the task is collected, whose error is aioice's). And a transaction's retry timer
    (Transaction.__retry) that fires after the close cancelled its future sets an error on a future that is done: asyncio's 'Exception
    in callback Transaction.__retry()', an ERROR with an InvalidStateError traceback whose callback, the first frame after asyncio's
    own, is aioice's (0.15 returns when the future is done). And the send tasks themselves, which nothing holds, are collected while
    still pending (8 at once, live, after concurrent dials of one key): asyncio's 'Task was destroyed but it is pending!', an ERROR whose
    task's coroutine is aioice's (`TurnClientMixin.send_data`). The same record of a task of ours, or of another library's, is said.
    None of the four says anything of a link."""

    def filter(self, record):
        if record.levelno == logging.WARNING and record.msg == 'socket.send() raised exception.':
            return not _fromAioice(sys._getframe())
        if record.levelno == logging.ERROR and str(record.msg).startswith('Task exception was never retrieved') and record.exc_info:
            return not _isAioice(type(record.exc_info[1]).__module__)
        if record.levelno == logging.ERROR and str(record.msg).startswith('Exception in callback') and record.exc_info:
            _, error, traceback = record.exc_info
            return not (isinstance(error, asyncio.InvalidStateError) and _isAioice(_callbackOf(traceback)))
        if record.levelno == logging.ERROR and str(record.msg).startswith('Task was destroyed but it is pending!'):
            return not _isAioiceTask(_taskOfRecord(sys._getframe()))
        return True


_aioiceLeak = _AioiceLeak()  # one, so that a second call does not stack another (a logger keeps a filter once)


def quietLibraries():
    """What the libraries under a link write that says nothing of one. aioice writes about 19 INFO lines for each link (every
    candidate, every check): its logger says warnings and up. And asyncio's four records of its TURN and timer leaks (`_AioiceLeak`), put on
    only below aioice 0.15, where the leak is fixed: an image with the newer aioice runs this and changes nothing of asyncio's log,
    so this workaround is dead code there and goes with the image's move to Python 3.11. A version that cannot be read is
    taken as the newer."""
    logging.getLogger('aioice').setLevel(logging.WARNING)
    version = _aioiceVersion()
    if version is not None and version < LEAK_FIXED_IN:
        logging.getLogger('asyncio').addFilter(_aioiceLeak)


def seam(relayOnly=False):
    """The keyword arguments direct.py's Direct is given for aiortc: `Direct(key=..., central=..., **seam())`."""
    return {'RTCPeerConnection': lambda config: RtcPeerConnection(config, relayOnly=relayOnly)}
