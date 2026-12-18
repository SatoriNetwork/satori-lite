"""What the direct links' tests stand on in place of aiortc and nostr-sdk (the app's test/fake-rtc.js, in Python).

fakeRTC(): a fake RTCPeerConnection world, in the shape direct.py's seam asks for (the shape of aiortc's: events through
`.on(name, fn)`, descriptions with `.type` and `.sdp`). Offers and answers carry the id of the connection that made them,
setting the answer joins the two, and their data channels pass strings to each other on the next loop turn.
    rtc = fakeRTC(); rtc.RTCPeerConnection; rtc.made (every connection); rtc.hold = True: gathering never completes.
    rtc.holding = {'pc2'}: the gathering of that connection (its id is its place among those made) ends when the test calls
    rtc.release(), which ends every gathering held (`rtc.held`), in the order they began.

FAKE_CRYPTO: direct.py's four crypto functions without nostr-sdk, for the tests that are not about the crypto: a pubkey is a
hash of its secret, an id a hash of the event, a signature a hash of the id and the pubkey, and the "encryption" a wrapper
only the two sides can open (it fails for any other key, as NIP-04 does). The tests of the setup messages use the real ones.
"""
import asyncio
import hashlib
import json
import time
from types import SimpleNamespace


async def until(check, seconds=3.0):
    """Wait for `check()` to hold (a test's vi.waitFor)."""
    end = time.monotonic() + seconds
    while True:
        try:
            assert check()
            return
        except AssertionError:
            if time.monotonic() > end:
                raise
            await asyncio.sleep(0.005)


class Emitter:
    """The `.on(name, fn)`, `.remove_listener(name, fn)` and `.emit(name, *args)` of aiortc's pyee events."""

    def __init__(self):
        self._listeners = {}

    def on(self, name, fn=None):
        if fn is None:
            return lambda f: self.on(name, f)
        self._listeners.setdefault(name, []).append(fn)
        return fn

    def remove_listener(self, name, fn):
        self._listeners[name] = [f for f in self._listeners.get(name, []) if f is not fn]

    def emit(self, name, *args):
        for f in list(self._listeners.get(name, [])):
            f(*args)


def fakeRTC():
    world = SimpleNamespace(made=[], hold=False, holding=set(), held=[])
    byId = {}

    class Channel(Emitter):
        def __init__(self, label):
            super().__init__()
            self.label = label
            self.readyState = 'connecting'
            self.bufferedAmount = 0  # aiortc's: bytes queued, not yet sent (a test sets it for a peer that does not read)
            self.sent = []
            self.other = None

        def send(self, data):
            if self.readyState != 'open':
                raise RuntimeError('InvalidStateError')
            self.sent.append(data)
            other = self.other
            asyncio.get_running_loop().call_soon(lambda: other.readyState == 'open' and other.emit('message', data))

        def close(self):
            for c in (self, self.other):
                if c is None or c.readyState == 'closed':
                    continue
                c.readyState = 'closed'
                asyncio.get_running_loop().call_soon(c.emit, 'close')

    class RTCPeerConnection(Emitter):
        def __init__(self, config):
            super().__init__()
            self.id = f'pc{len(world.made) + 1}'
            self.config = config
            self.iceGatheringState = 'new'
            self.connectionState = 'new'
            self.localDescription = None
            self.remote = None
            self.peer = None
            self.channel = None
            self.closed = False
            world.made.append(self)
            byId[self.id] = self

        def createDataChannel(self, label):
            self.channel = Channel(label)
            return self.channel

        async def createOffer(self):
            return SimpleNamespace(type='offer', sdp=f'v=0 offer {self.id}')

        async def createAnswer(self):
            return SimpleNamespace(type='answer', sdp=f'v=0 answer {self.id}')

        async def setLocalDescription(self, d):
            self.localDescription = d
            self.iceGatheringState = 'gathering'
            if world.hold:
                return

            def complete():
                self.iceGatheringState = 'complete'
                self.emit('icegatheringstatechange')
            if self.id in world.holding:
                return world.held.append(complete)
            asyncio.get_running_loop().call_later(0, complete)

        async def setRemoteDescription(self, d):
            fromPc = byId.get(str(d.sdp).split(' ')[2]) if len(str(d.sdp).split(' ')) > 2 else None
            if not fromPc:
                raise ValueError('bad sdp')
            self.remote = d
            self.peer = fromPc
            if d.type == 'answer':  # the link is made: the answerer is told of the channel, both ends open
                there = Channel(self.channel.label)
                there.other = self.channel
                self.channel.other = there
                fromPc.channel = there

                def opened():
                    fromPc.emit('datachannel', there)
                    for c in (self.channel, there):
                        if c.readyState != 'closed':  # the answerer may have closed it at once (another label)
                            c.readyState = 'open'
                            c.emit('open')
                asyncio.get_running_loop().call_soon(opened)

        def close(self):
            self.closed = True
            self.connectionState = 'closed'
            if self.channel:
                self.channel.close()

    def release():
        held, world.held[:] = list(world.held), []
        world.holding.clear()
        for complete in held:
            complete()

    world.RTCPeerConnection, world.release = RTCPeerConnection, release
    return world


def _sha(*parts):
    return hashlib.sha256('|'.join(str(p) for p in parts).encode()).hexdigest()


def _pubkey(secret):
    return _sha('pub', secret)


def _signEvent(template, secret):
    e = {'pubkey': _pubkey(secret), 'created_at': template['created_at'], 'kind': template['kind'], 'tags': template['tags'],
         'content': template['content']}
    id_ = _sha(json.dumps([0, e['pubkey'], e['created_at'], e['kind'], e['tags'], e['content']]))
    return {'id': id_, **e, 'sig': _sha(id_, e['pubkey']) * 2}


def _verifyEvent(e):
    try:
        id_ = _sha(json.dumps([0, e['pubkey'], e['created_at'], e['kind'], e['tags'], e['content']]))
        return e['id'] == id_ and e['sig'] == _sha(id_, e['pubkey']) * 2
    except Exception:
        return False


def _nip04Encrypt(secret, peer, text):
    return json.dumps({'from': _pubkey(secret), 'to': peer, 'text': text})


def _nip04Decrypt(secret, peer, text):
    m = json.loads(text)
    if m['to'] != _pubkey(secret) or m['from'] != peer:
        raise ValueError('cannot decrypt')
    return m['text']


FAKE_CRYPTO = dict(signEvent=_signEvent, verifyEvent=_verifyEvent, nip04Encrypt=_nip04Encrypt, nip04Decrypt=_nip04Decrypt)
fakePubkey = _pubkey
