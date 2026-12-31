"""A direct link dressed as a loopback websocket, for nostr-sdk.

nostr-sdk takes `ws://127.0.0.1:<port>/webrtc/<peer>` for a relay, reads events over it and dials it again about 13 s after it drops.
This is the app's peerSocket (src/nostr/peer.js) the other way round: there the socket class is given a dial, here the socket is
served and the dial is made for each socket that comes. It knows nothing of nostr or of WebRTC: `dial(peer)` (Direct.dial) gives
an open channel with `.on('message' | 'close')`, `.send(str)` and `.close()`.

- Each socket on the right path makes ONE dial of the peer; on any other path it is closed and nothing is dialled.
- Its text frames go to the channel and the channel's text messages to it, in order. Nothing else crosses.
- `passes(message)`, when given, is asked of each of the channel's text messages: one it says False to is not sent to the socket.
- The channel closing closes the socket; the socket closing closes the channel.
- One link at a time: a new socket ends the earlier one (nostr-sdk dials again while the old end may still think it is up).
- A dial that fails closes its socket and counts. `maxFails` in a row, with no link opened between, call `onDrop()` (once for the
  streak: the link is not coming up, and whoever owns the bridge ends it). A link that opens calls `onOpen()` and clears the count.
  A dial that never reached the peer (`NeverReached`: an outage of ours, and the peer was sent nothing) closes its socket and does not
  count, neither adding to the streak nor clearing it: the bridge goes on, and the redial after our side is back opens the link.
- A link that was up and ends calls `onEnd(why)` once, 'the channel closed' or 'its socket closed' (whichever ended it first;
  a newer socket that replaces it is its socket's end), unless a newer link of the bridge is open already (the link is up) or
  `close()` ended it (the owner's own end: `close()` calls no callback).
- `close()` stops the listener, ends the links and a dial in flight.
"""
import asyncio
import logging

from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from satorineuron.direct import NeverReached, link_label

log = logging.getLogger(__name__)


class _NoInfo(logging.Filter):
    def filter(self, record):
        return record.levelno != logging.INFO


# The logger of the links' sockets, given to `serve`: without it the library uses 'websockets.server', every websocket server's of the process,
# and its INFO lines ('server listening on ...', 'connection open', 'connection closed', 'server closing', 'server closed') name no peer,
# which the link's own lines do. Only INFO goes: WARNING and up show, and DEBUG for whoever asks for it.
wsLog = logging.getLogger(__name__ + '.websockets')
wsLog.addFilter(_NoInfo())

PREFIX = '/webrtc/'


class Bridge:
    """One link's loopback socket. Made by `await Bridge.open(peer, dial, ...)`; its `url` is what a nostr client is given."""

    def __init__(self, peer, dial, onDrop=None, onOpen=None, onEnd=None, maxFails=3, passes=None):
        self.peer = peer
        self.url = None
        self._dial, self._onDrop, self._onOpen, self._onEnd, self._maxFails = dial, onDrop, onOpen, onEnd, maxFails
        self._passes = passes
        self._fails = 0
        self._closing = False
        self._server = None
        self._tasks = set()  # the handlers of the sockets that are up or dialling
        self._current = None  # the one of the link that is up
        self._piping = None  # the handler whose channel is open and carrying frames

    @classmethod
    async def open(cls, peer, dial, onDrop=None, onOpen=None, onEnd=None, maxFails=3, passes=None):
        bridge = cls(peer, dial, onDrop, onOpen, onEnd, maxFails, passes)
        # Loopback needs no keepalive (a loop busy for 20 s must not read as a dead link) and no compression.
        bridge._server = await serve(bridge._handle, '127.0.0.1', 0, ping_interval=None, compression=None, logger=wsLog)
        bridge.url = f'ws://127.0.0.1:{bridge._server.sockets[0].getsockname()[1]}{PREFIX}{peer}'
        return bridge

    @property
    def state(self):
        """'open' while a channel is up and carrying frames, else 'connecting': no socket yet, a dial out, or the redial that
        nostr-sdk makes about 13 s after a drop. What the settings page tells of the link."""
        return 'open' if self._piping is not None else 'connecting'

    async def close(self):
        self._closing = True
        for task in list(self._tasks):
            task.cancel()  # each closes its socket and its channel on the way out
        self._server.close()
        await self._server.wait_closed()

    # -- a socket ---------------------------------------------------------------------------------------------------------

    async def _handle(self, ws):
        if ws.request.path != PREFIX + self.peer:
            await ws.close(1008)
            return
        me = asyncio.current_task()
        self._tasks.add(me)
        if self._current is not None:
            self._current.cancel()
        self._current = me
        channel, why = None, None
        try:
            try:
                channel = await self._dial(self.peer)
            except Exception as err:
                log.info('direct link %s: no link: %s', link_label(self.peer), err)
                if not isinstance(err, NeverReached):  # the peer was sent nothing: ours, not the link's
                    self._fails += 1
                    if self._fails == self._maxFails:
                        self._tell(self._onDrop)
                return
            self._fails = 0
            self._piping = me
            self._tell(self._onOpen)
            why = await self._pipe(ws, channel)
        finally:
            if self._piping is me:  # a newer socket's link may be open already: only ours is ended
                self._piping = None
                if not self._closing:
                    self._tell(self._onEnd, why or 'its socket closed')  # no why: cancelled by a newer socket (close() is not told)
            self._tasks.discard(me)
            if self._current is me:
                self._current = None
            if channel is not None:
                try:
                    channel.close()
                except Exception as err:
                    log.info('direct link %s: closing the channel failed: %s', link_label(self.peer), err)
            await ws.close()  # a handler that was cancelled leaves its socket open on websockets 16 (the image's), closes it on 17

    async def _pipe(self, ws, channel):
        """Frames both ways until either end closes, and which one it was first (`onEnd`'s why). The channel's side goes through a
        queue: its events are plain calls, and the frames must reach the socket in the order they came."""
        out = asyncio.Queue()

        def fromChannel(data):
            if isinstance(data, str) and (self._passes is None or self._passes(data)):
                out.put_nowait(data)
        channel.on('message', fromChannel)
        channel.on('close', lambda *_: out.put_nowait(None))

        async def toSocket():
            try:
                while (data := await out.get()) is not None:
                    await ws.send(data)
            except ConnectionClosed:
                return 'its socket closed'
            return 'the channel closed'

        async def toChannel():
            try:
                async for data in ws:
                    if isinstance(data, str):
                        channel.send(data)
            except ConnectionClosed:
                pass
            except Exception as err:  # the channel cannot send: the link is over
                log.info('direct link %s: sending over the link failed: %s', link_label(self.peer), err)
                return 'the channel closed'
            return 'its socket closed'

        tasks = [asyncio.ensure_future(toSocket()), asyncio.ensure_future(toChannel())]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            return next(task.result() for task in tasks if task in done)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    def _tell(self, callback, *args):
        if callback is None:
            return
        try:
            callback(*args)
        except Exception as err:
            log.warning('direct link %s: its owner\'s callback failed: %s', link_label(self.peer), err)
