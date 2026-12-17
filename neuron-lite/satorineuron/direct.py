"""Direct links between neurons: a WebRTC data channel, speaking the NIP-01 the app speaks to relays. A port of the app's
src/neuron/direct.js, with its names and its numbers (docs/plans/market.md, "Direct links between neurons"; the Lite side:
/tmp/owner-satori/lite-direct-design.md, section 4). This is the core: no aiortc and no nostr-sdk is imported here, both
are handed in (the peer connection, the four crypto functions) and the defaults reach nostr-sdk only when they are called.

    d = Direct(key=Key(secret, pubkey), central=..., RTCPeerConnection=..., publish=..., now=..., onChange=...)
    d.supported                     a peer connection was given
    await d.iceServers()            central's STUN and TURN servers (central().ice()), or None: no new link this pass
    await d.dial(pubkey)            an offer through the relays -> the open data channel "nostr"
    d.filters()                     the REQ filter that brings the setup messages: kind 25050 with #p = us, since now
    await d.onSignal(event)         a setup message from a relay: a verified offer is answered, an answer joins its dial
    d.record(event)                 an event of ours published: kept (bounded) and pushed live to the links that asked for it
    d.incoming() / d.kept()         the links others made to us; what we keep to serve
    d.use(publish=...)              where the setup messages go out (an async function: the relays we write to -> how many)
    d.stop()                        every link closed

Setup: kind 25050 (ephemeral), content NIP-04 encrypted to the other side's pubkey: {v: 1, type: 'offer' | 'answer', sid, sdp},
tagged ["p", recipient]; the session id pairs them. Vanilla ICE: the whole sdp goes once gathering is complete (gatherMs at
most), no trickle. The relay half answers REQ and CLOSE as a relay would from what we published of our own streams, and
refuses an EVENT: a link carries the publisher's own streams.

What is handed in (the shape of aiortc's, which direct_rtc.py gives; the tests' fake is tests/fake_direct.py):
    RTCPeerConnection(config)   config {'iceServers': [...]}; createDataChannel(label), async createOffer / createAnswer /
                                setLocalDescription(d) / setRemoteDescription(d) with d.type and d.sdp, iceGatheringState,
                                connectionState, localDescription, events through .on(name, fn) ('icegatheringstatechange',
                                'connectionstatechange', 'datachannel'), and a synchronous close()
    a data channel              label, readyState, send(str), close(), events 'open', 'message', 'close' through .on(name, fn)
    central()                   an object with an async ice() -> {'ice_servers': [...], 'ttl': seconds}
    signEvent(template, secret) -> a signed event dict; verifyEvent(event) -> bool;
    nip04Encrypt(secret, peer, text) -> str; nip04Decrypt(secret, peer, text) -> str (raises when it cannot)
"""
import asyncio
import json
import logging
import math
import re
import secrets
import time
from collections import OrderedDict
from types import SimpleNamespace
from typing import NamedTuple

log = logging.getLogger(__name__)

CHANNEL = 'nostr'
KIND_DATASTREAM_ANNOUNCE = 34600  # satorilib.satori_nostr.models, as the app's KIND.ANNOUNCE and KIND.OBSERVATION
KIND_DATASTREAM_DATA = 34601
KIND_SIGNAL = 25050
SERVED = [KIND_DATASTREAM_ANNOUNCE, KIND_DATASTREAM_DATA]
HEX64 = re.compile(r'[0-9a-f]{64}')  # used with fullmatch: `$` would let a trailing newline through
MAX_SAFE = 2 ** 53 - 1  # JavaScript's Number.MAX_SAFE_INTEGER


class Key(NamedTuple):
    secret: str  # hex
    pubkey: str  # hex


# --- the crypto, nostr-sdk's, imported when called -----------------------------------------------------------------------

def signEvent(template, secret):
    """A signed event (a dict: id, pubkey, created_at, kind, tags, content, sig) from {created_at, kind, tags, content}."""
    from nostr_sdk import EventBuilder, Keys, Kind, Tag, Timestamp
    builder = (EventBuilder(Kind(template['kind']), template['content']).tags([Tag.parse(list(t)) for t in template['tags']])
               .custom_created_at(Timestamp.from_secs(int(template['created_at']))))
    return json.loads(builder.finalize(Keys.parse(secret)).as_json())


def verifyEvent(event):
    """Whether the event's id is the hash of it and its signature holds; False for anything that is not an event."""
    from nostr_sdk import Event
    try:
        return bool(Event.from_json(json.dumps(event)).verify())
    except Exception:
        return False


def nip04Encrypt(secret, peer, text):
    from nostr_sdk import Keys, PublicKey
    from satorilib.satori_nostr.encryption import encrypt_json
    return encrypt_json(text, PublicKey.parse(peer), Keys.parse(secret))


def nip04Decrypt(secret, peer, text):
    from nostr_sdk import Keys, PublicKey
    from satorilib.satori_nostr.encryption import decrypt_json
    return decrypt_json(text, PublicKey.parse(peer), Keys.parse(secret))


def npub(pubkey):
    """The NIP-19 npub of a hex key, as the app names a peer; the text itself when it is not a key."""
    from nostr_sdk import PublicKey
    try:
        return PublicKey.parse(pubkey).to_bech32()
    except Exception:
        return pubkey


def link_label(peer):
    """What the log and the settings page call a link: 'webrtc:' and the first 12 characters of the peer's npub (the app's name for it)."""
    return f'webrtc:{npub(peer)[:12]}'


# --- JavaScript's numbers and lists, as filter.js and direct.js read them --------------------------------------------------

def _isNumber(x):
    """A number as JSON has one: a bool is not (Python's True is 1), and an integral float is as good as an int."""
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def _isFinite(x):
    return _isNumber(x) and (isinstance(x, int) or math.isfinite(x))


def _isSafeInteger(x):
    if not _isNumber(x):
        return False
    if isinstance(x, float) and not (math.isfinite(x) and x == int(x)):
        return False
    return abs(x) <= MAX_SAFE


def _same(a, b):
    """JavaScript's `includes` equality: 1 is not True, 2 is 2.0, "1" is not 1."""
    if isinstance(a, bool) or isinstance(b, bool):
        return a is b
    if _isNumber(a) and _isNumber(b):
        return a == b
    return a is b or (isinstance(a, str) and isinstance(b, str) and a == b)


def _includes(items, x):
    return any(_same(y, x) for y in items)


def _isTag(t):
    return isinstance(t, list) and len(t) > 0


def _tag(e, name):
    """The value of the event's first tag of that name (None when there is none, or it has no value)."""
    for t in e['tags']:
        if _isTag(t) and t[0] == name:
            return t[1] if len(t) > 1 else None
    return None


# --- the filter (src/nostr/filter.js) ---------------------------------------------------------------------------------------

def matches(f, e):
    """A NIP-01 filter against an event, as a relay reads it: ids, authors, kinds, since, until and "#x" tag lists, each field
    AND-ed."""
    if not isinstance(f, dict):
        return False
    if isinstance(f.get('ids'), list) and not _includes(f['ids'], e.get('id')):
        return False
    if isinstance(f.get('authors'), list) and not _includes(f['authors'], e.get('pubkey')):
        return False
    if isinstance(f.get('kinds'), list) and not _includes(f['kinds'], e.get('kind')):
        return False
    if _isFinite(f.get('since')) and e['created_at'] < f['since']:
        return False
    if _isFinite(f.get('until')) and e['created_at'] > f['until']:
        return False
    tags = e.get('tags') if isinstance(e.get('tags'), list) else []
    for k, want in f.items():
        if not (isinstance(k, str) and len(k) == 2 and k[0] == '#' and isinstance(want, list)):
            continue
        if not any(_isTag(t) and len(t) > 1 and t[0] == k[1] and _includes(want, t[1]) for t in tags):
            return False
    return True


def select(filters, events, max=500):
    """The events any filter takes (a REQ's filters are OR-ed), newest first, a tie in the order the events came, each filter's
    `limit` kept (a filter without a usable limit, or past `max`, gets `max`). The events and the filters are left as they are."""
    out = {}
    for f in filters:
        hit = sorted((e for e in events if matches(f, e)), key=lambda e: e['created_at'], reverse=True)
        limit = f['limit'] if isinstance(f, dict) and _isSafeInteger(f.get('limit')) and f['limit'] >= 0 else max
        for e in hit[:int(min(limit, max))]:
            out[e['id']] = e
    return sorted(out.values(), key=lambda e: e['created_at'], reverse=True)


class SeenSet:
    """The ids seen, the most recently used kept: past `max` the longest unused goes."""

    def __init__(self, max=5000):
        self.max = max
        self._ids = OrderedDict()

    def has(self, key):
        if key not in self._ids:
            return False
        self._ids.move_to_end(key)  # used again: the newest
        return True

    def add(self, key):
        self._ids[key] = None
        self._ids.move_to_end(key)
        while len(self._ids) > self.max:
            self._ids.popitem(last=False)

    def __len__(self):
        return len(self._ids)


def _noConstant(name):
    raise ValueError(name)  # JSON.parse has no NaN or Infinity: a message holding one is no message


class _Link:
    def __init__(self, peer, pc, since):
        self.peer, self.pc, self.since = peer, pc, since
        self.channel = None
        self.subs = {}  # subscription id -> its filters
        self.state = 'connecting'


class Direct:
    def __init__(self, key, central, RTCPeerConnection=None, now=time.time, publish=None, onChange=lambda: None,
                 signEvent=signEvent, verifyEvent=verifyEvent, nip04Encrypt=nip04Encrypt, nip04Decrypt=nip04Decrypt,
                 gatherMs=5000, answerMs=20_000, openMs=15_000, maxIn=16, offersPer=6, offerWindowS=600, skewS=120,
                 keepMax=1000, keepPerStream=50, subsPerLink=20):
        self.key, self.central, self.RTCPeerConnection, self.now, self.onChange = key, central, RTCPeerConnection, now, onChange
        self.signEvent, self.verifyEvent, self.nip04Encrypt, self.nip04Decrypt = signEvent, verifyEvent, nip04Encrypt, nip04Decrypt
        self.gatherMs, self.answerMs, self.openMs, self.maxIn, self.offersPer = gatherMs, answerMs, openMs, maxIn, offersPer
        self.offerWindowS, self.skewS, self.keepMax, self.keepPerStream, self.subsPerLink = offerWindowS, skewS, keepMax, keepPerStream, subsPerLink
        self._send = publish
        self._ice = None  # (servers, at, ttl)
        self._started = self._t()
        self._seen = SeenSet(1000)
        self._pending = {}  # sid -> (peer, the future an answer resolves)
        self._offers = {}  # sender -> [when each offer arrived]
        self._incoming = {}  # sender -> _Link
        self._kept = {}  # event id -> event: what we published of our own streams, oldest first

    # -- the seam ---------------------------------------------------------------------------------------------------------

    @property
    def supported(self):
        return bool(self.RTCPeerConnection)

    def use(self, publish=None):
        """Where the setup messages go out (the relays we write to; an async function giving how many took it)."""
        if publish:
            self._send = publish

    def filters(self):
        return [{'kinds': [KIND_SIGNAL], '#p': [self.key.pubkey], 'since': self._started}]

    def kept(self):
        return list(self._kept.values())

    def incoming(self):
        """The links others made to us: [{peer, state, since}]. Read from the web thread too: over a copy of the table."""
        return [{'peer': l.peer, 'state': l.state, 'since': l.since} for l in list(self._incoming.values())]

    def stop(self):
        for l in list(self._incoming.values()):
            self._gone(l)

    # -- helpers ----------------------------------------------------------------------------------------------------------

    def _t(self):
        return math.floor(self.now())

    def _fresh(self, e):
        return _isNumber(e.get('created_at')) and abs(self._t() - e['created_at']) <= self.skewS

    async def iceServers(self):
        """Central's servers while the last answer is within half its ttl; fetched again after; the old ones while they hold."""
        if self._ice and self.now() - self._ice[1] < self._ice[2] / 2:
            return self._ice[0]
        try:
            r = await self.central().ice()
            servers = r.get('ice_servers') if isinstance(r, dict) else None
            ttl = r.get('ttl') if isinstance(r, dict) else None
            if isinstance(servers, list) and _isFinite(ttl) and ttl > 0:
                self._ice = (servers, self.now(), ttl)
        except Exception as err:
            log.info('direct links wait for the ice servers: %s', err)
        return self._ice[0] if self._ice and self.now() - self._ice[1] < self._ice[2] else None

    async def _gathered(self, pc):
        """Returns when ICE gathering is complete, or after gatherMs: the whole sdp goes in one event."""
        if pc.iceGatheringState == 'complete':
            return
        done = asyncio.Event()

        def check(*_):
            if pc.iceGatheringState == 'complete':
                done.set()
        pc.on('icegatheringstatechange', check)
        try:
            await asyncio.wait_for(done.wait(), self.gatherMs / 1000)
        except asyncio.TimeoutError:  # not the builtin TimeoutError: that is the same only from Python 3.11
            pass
        finally:
            if hasattr(pc, 'remove_listener'):
                pc.remove_listener('icegatheringstatechange', check)

    @staticmethod
    async def _within(awaitable, ms, what):
        try:
            return await asyncio.wait_for(awaitable, ms / 1000)
        except asyncio.TimeoutError:
            raise RuntimeError(what) from None

    async def _signal(self, peer, message):
        text = json.dumps({'v': 1, **message}, separators=(',', ':'))
        ev = self.signEvent({'created_at': self._t(), 'kind': KIND_SIGNAL, 'tags': [['p', peer]],
                             'content': self.nip04Encrypt(self.key.secret, peer, text)}, self.key.secret)
        if not self._send or not await self._send(ev):
            raise RuntimeError('No relay took the setup message.')

    # -- dialing ----------------------------------------------------------------------------------------------------------

    async def dial(self, peer):
        """An offer through the relays -> the open data channel (a dial that fails closes its connection and raises)."""
        if not self.RTCPeerConnection:
            raise RuntimeError('This system has no WebRTC.')
        if not (isinstance(peer, str) and HEX64.fullmatch(peer)):
            raise ValueError('A link is made to a Nostr pubkey.')
        servers = await self.iceServers()
        if not servers:
            raise RuntimeError('No ice servers yet: direct links wait.')
        pc = self.RTCPeerConnection({'iceServers': servers})
        sid = secrets.token_hex(12)
        try:
            loop = asyncio.get_running_loop()
            channel = pc.createDataChannel(CHANNEL)
            opened = loop.create_future()
            opened.add_done_callback(lambda f: f.cancelled() or f.exception())  # its failure is read where it is waited for

            def onOpen(*_):
                if not opened.done():
                    opened.set_result(channel)

            def onState(*_):
                if pc.connectionState == 'failed' and not opened.done():
                    opened.set_exception(RuntimeError('The link failed.'))
            channel.on('open', onOpen)
            pc.on('connectionstatechange', onState)
            await pc.setLocalDescription(await pc.createOffer())
            await self._gathered(pc)
            answer = loop.create_future()
            self._pending[sid] = (peer, answer)
            await self._signal(peer, {'type': 'offer', 'sid': sid, 'sdp': pc.localDescription.sdp})
            a = await self._within(answer, self.answerMs, 'No answer came through the relays.')
            await pc.setRemoteDescription(SimpleNamespace(type='answer', sdp=a['sdp']))
            await self._within(opened, self.openMs, 'The link did not open.')
            channel.on('close', lambda *_: pc.close())
            return channel
        except BaseException:
            try:
                pc.close()
            except Exception:
                pass
            raise
        finally:
            self._pending.pop(sid, None)

    # -- the setup messages -----------------------------------------------------------------------------------------------

    def _plain(self, e):
        m = json.loads(self.nip04Decrypt(self.key.secret, e['pubkey'], e['content']))
        if (not isinstance(m, dict) or not (_isNumber(m.get('v')) and m['v'] == 1) or m.get('type') not in ('offer', 'answer')
                or not isinstance(m.get('sid'), str) or not m['sid'] or len(m['sid']) > 64
                or not isinstance(m.get('sdp'), str) or not m['sdp'] or len(m['sdp']) > 50_000):
            raise ValueError('not a setup message')
        return m

    async def onSignal(self, e):
        """A setup message from a relay: anything malformed, not for us, stale, repeated or failing verification is dropped."""
        try:
            if (not isinstance(e, dict) or e.get('kind') != KIND_SIGNAL or not self.RTCPeerConnection or e.get('pubkey') == self.key.pubkey
                    or not self._fresh(e) or self._seen.has(e.get('id')) or not isinstance(e.get('tags'), list)
                    or not any(_isTag(x) and len(x) > 1 and x[0] == 'p' and x[1] == self.key.pubkey for x in e['tags'])
                    or not self.verifyEvent(e)):
                return
            self._seen.add(e['id'])
            m = self._plain(e)
            if m['type'] == 'answer':
                p = self._pending.get(m['sid'])
                if p and p[0] == e['pubkey']:
                    del self._pending[m['sid']]
                    if not p[1].done():
                        p[1].set_result(m)
            else:
                await self._onOffer(e['pubkey'], m)
        except Exception:  # not for us, or not a message: ignored
            pass

    async def _onOffer(self, peer, m):
        times = [x for x in self._offers.get(peer, []) if self.now() - x < self.offerWindowS]
        if len(times) >= self.offersPer:
            return
        self._offers[peer] = [*times, self.now()]
        if len(self._offers) > 500:
            del self._offers[next(iter(self._offers))]
        if len([k for k in self._incoming if k != peer]) >= self.maxIn:
            return
        servers = await self.iceServers()
        if not servers:
            return
        pc = self.RTCPeerConnection({'iceServers': servers})
        link = _Link(peer, pc, self._t())
        try:
            adopted = asyncio.get_running_loop().create_future()
            adopted.add_done_callback(lambda f: f.cancelled() or f.exception())

            def onChannel(channel):
                if channel.label != CHANNEL:
                    channel.close()
                elif not adopted.done():
                    # Served here, in the event: aiortc emits 'datachannel' and then the next message of the same packet with no turn
                    # of the loop between, and a dialer with its REQ ready (the bridge's) sends it in that packet. A listener put
                    # on after an `await` would miss it, and the link would stay open with nothing read over it.
                    link.channel = channel
                    try:
                        self._serve(link)
                    except Exception as err:  # as it was when this ran after the await: the link is closed below
                        return adopted.set_exception(err)
                    adopted.set_result(channel)
            pc.on('datachannel', onChannel)
            await pc.setRemoteDescription(SimpleNamespace(type='offer', sdp=m['sdp']))
            await pc.setLocalDescription(await pc.createAnswer())
            await self._gathered(pc)
            earlier = self._incoming.get(peer)
            if earlier:
                earlier.pc.close()  # its earlier link: it dialled again
            self._incoming[peer] = link
            await self._signal(peer, {'type': 'answer', 'sid': m['sid'], 'sdp': pc.localDescription.sdp})
            await self._within(adopted, self.openMs, 'The link did not open.')
        except BaseException as err:
            try:
                pc.close()
            except Exception:
                pass
            if self._incoming.get(peer) is link:
                del self._incoming[peer]
            self.onChange()
            if not isinstance(err, Exception):  # a cancel, an interrupt: not ours to swallow
                raise

    # -- the relay half ---------------------------------------------------------------------------------------------------

    @staticmethod
    def _reply(link, msg):
        if link.channel is not None and link.channel.readyState == 'open':
            link.channel.send(json.dumps(msg, separators=(',', ':')))

    def _gone(self, link):
        if self._incoming.get(link.peer) is link:
            del self._incoming[link.peer]
        try:
            link.pc.close()
        except Exception:
            pass
        link.state = 'closed'
        self.onChange()

    def _serve(self, link):
        """The relay half over one link: REQ, CLOSE, and a refusal of EVENT."""
        ch = link.channel

        def opened(*_):
            link.state = 'open'
            self.onChange()

        def onMessage(data):
            if not isinstance(data, str):
                return
            try:
                m = json.loads(data, parse_constant=_noConstant)
            except ValueError:
                return
            if not isinstance(m, list) or len(m) < 2:
                return
            type_, id_, filters = m[0], m[1], m[2:]
            if type_ == 'REQ' and isinstance(id_, str) and len(id_) <= 64:
                if id_ not in link.subs and len(link.subs) >= self.subsPerLink:
                    return self._reply(link, ['CLOSED', id_, 'error: too many subscriptions'])
                link.subs[id_] = filters
                for e in reversed(select(filters, self.kept())):  # oldest first, as a relay answers
                    self._reply(link, ['EVENT', id_, e])
                self._reply(link, ['EOSE', id_])
            elif type_ == 'CLOSE' and isinstance(id_, str):
                link.subs.pop(id_, None)
            elif type_ == 'EVENT' and isinstance(id_, dict) and isinstance(id_.get('id'), str):
                self._reply(link, ['OK', id_['id'], False, "blocked: this link carries the publisher's own streams"])

        if ch.readyState == 'open':
            opened()
        else:
            ch.on('open', opened)
        ch.on('close', lambda *_: self._gone(link))
        ch.on('message', onMessage)

    def record(self, e):
        """An event of ours that was published: kept to serve (announcements and observations, none addressed to anyone), and
        pushed live to the links that asked for it. A copy of one kept is neither: the same event signed again (a second relay
        client signs it for itself, a resend after a refusal signs it again, each at its own created_at, so with its own id) has
        the kept one's kind, tags and content, and would take up a second place of the stream's 50 and be pushed twice."""
        if (not isinstance(e, dict) or e.get('kind') not in SERVED or e.get('pubkey') != self.key.pubkey
                or not isinstance(e.get('id'), str) or e['id'] in self._kept or not isinstance(e.get('tags'), list)
                or not _isNumber(e.get('created_at')) or any(_isTag(x) and x[0] == 'p' for x in e['tags'])):
            return
        d = _tag(e, 'd')
        same = [x for x in self._kept.values() if x['kind'] == e['kind'] and _tag(x, 'd') == d]
        if any(x['tags'] == e['tags'] and x.get('content') == e.get('content') for x in same):
            return  # the content too: a stream deleted and made again restarts its seq, so a new value has the old tags
        if e['kind'] == KIND_DATASTREAM_ANNOUNCE:  # replaceable: the newest one per stream
            if any(x['created_at'] > e['created_at'] for x in same):
                return
            for x in same:
                del self._kept[x['id']]
        elif len(same) >= self.keepPerStream:
            del self._kept[sorted(same, key=lambda x: x['created_at'])[0]['id']]
        self._kept[e['id']] = e
        while len(self._kept) > self.keepMax:
            del self._kept[next(iter(self._kept))]
        for link in list(self._incoming.values()):
            for id_, filters in list(link.subs.items()):
                if select(filters, [e]):
                    self._reply(link, ['EVENT', id_, e])
