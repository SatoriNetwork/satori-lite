"""Direct links between neurons: a WebRTC data channel, speaking the NIP-01 the app speaks to relays. A port of the app's
src/neuron/direct.js, with its names and its numbers (docs/plans/market.md, "Direct links between neurons"; the Lite side:
/tmp/owner-satori/lite-direct-design.md, section 4). This is the core: no aiortc and no nostr-sdk is imported here, both
are handed in (the peer connection, the four crypto functions) and the defaults reach nostr-sdk only when they are called.

    d = Direct(key=Key(secret, pubkey), central=..., RTCPeerConnection=..., publish=..., now=..., onChange=...,
               relay=..., withheld=...)
    await d.iceServers()            central's STUN and TURN servers (central().ice()), or None: no new link this pass
    await d.dial(pubkey)            an offer through the relays -> the open data channel "nostr"
    d.filters()                     the REQ filter that brings the setup messages: kind 25050 with #p = us, since now
    await d.onSignal(event)         a setup message from a relay: a verified offer is answered, an answer joins its dial
    d.record(event)                 an event of ours published: kept (bounded) and pushed live to the links that asked for it
    d.incoming() / d.kept()         the links others made to us; what we keep to serve
    d.stop()                        every link closed

Setup: kind 25050 (ephemeral), content NIP-04 encrypted to the other side's pubkey: {v: 1, type: 'offer' | 'answer', sid, sdp},
tagged ["p", recipient]; the session id pairs them. Vanilla ICE: the whole sdp goes once gathering is complete (gatherMs at
most), no trickle. The relay half answers REQ and CLOSE as a relay would from what we published of our own streams, and
refuses an EVENT: a link carries the publisher's own streams.

The relay half has two modes, and the second adds to the first, never replaces it. The ring (`record`, `kept`) answers every REQ,
history and live pushes, as it always did. While the neuron's own relay runs (`relay()` gives its ws URL) the REQ also goes to it,
narrowed to our own key and the two kinds, over a websocket of the link's own (`_Pipe`); what it sends comes back to the follower
past the reply guards and never as a copy of what the ring sent on that subscription. The follower's EOSE waits for the relay's
EOSE, its drop, or `pipeS`. The relay may hold none of our events (the neuron need not be connected to it): the ring answers all
the same. What a link carries, from either, is one rule: `_carried` (what never changes) and not `withheld(stream)` (checked when
it goes out, off the loop; failing to tell is withheld).

What a stranger's link may cost: a message of up to MAX_MESSAGE characters (past it the link is ended), a REQ of up to MAX_FILTERS filters
(past it, CLOSED), `subsPerLink` subscriptions, and no more than MAX_BUFFERED bytes unsent to it (past it the link is ended); a filter's
lists are sets while it is applied. A link past maxIn is refused where its offer comes, counting the offers still being answered.

What is handed in (the shape of aiortc's, which direct_rtc.py gives; the tests' fake is tests/fake_direct.py):
    RTCPeerConnection(config)   config {'iceServers': [...]}; createDataChannel(label), async createOffer / createAnswer /
                                setLocalDescription(d) / setRemoteDescription(d) with d.type and d.sdp, iceGatheringState,
                                connectionState, localDescription, events through .on(name, fn) ('icegatheringstatechange',
                                'connectionstatechange', 'datachannel') and .remove_listener(name, fn), and a synchronous close()
    a data channel              label, readyState, bufferedAmount, send(str), close(), events 'open', 'message', 'close' through .on(name, fn)
    central()                   an object with an async ice() -> {'ice_servers': [...], 'ttl': seconds}
    signEvent(template, secret) -> a signed event dict; verifyEvent(event) -> bool;
    nip04Encrypt(secret, peer, text) -> str; nip04Decrypt(secret, peer, text) -> str (raises when it cannot)
"""
import asyncio
import hashlib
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
MAX_MESSAGE = 128 * 1024  # characters a link may send in one message: strfry takes 128 KB. A link that sends more is ended.
MAX_FILTERS = 20  # a REQ's filters: the follower asks one for each 200 streams of the one publisher it follows (strfry takes 200)
MAX_BUFFERED = 1024 * 1024  # bytes a link may have unsent, queued for a peer that does not read: past it the link is ended
REFUSAL_LOG_S = 60  # a refused setup message is told in the log once in this many seconds for each reason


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


def _isInteger(x):
    """A limit's shape: past 2**53 it is no safe integer in JavaScript, but `select` keeps no more than `max` of it either way."""
    return _isFinite(x) and x == int(x)


def _isTag(t):
    return isinstance(t, list) and len(t) > 0


def _tag(e, name):
    """The value of the event's first tag of that name (None when there is none, or it has no value)."""
    for t in e['tags']:
        if _isTag(t) and t[0] == name:
            return t[1] if len(t) > 1 else None
    return None


# --- the filter (src/nostr/filter.js) ---------------------------------------------------------------------------------------

def _key(x):
    """What filter.js's `includes` takes for equal (1 is not True, 2 is 2.0, "1" is not 1), as a key a set can hold: a string is itself,
    a number and a bool are tagged, None is its own; a NaN equals nothing, and a list or a dict (equal only to itself) is no key: None."""
    if isinstance(x, bool):
        return ('bool', x)
    if _isNumber(x):
        return ('number', x) if x == x else None
    if isinstance(x, str):
        return x
    return ('none',) if x is None else None


def _keys(items):
    return {k for k in map(_key, items) if k is not None}


def _compile(f):
    """The filter as a function of an event: its lists are sets, made once, so that a filter costs an event the length of its tags and
    not of its lists (a REQ of 10000 ids over 1000 events took 8 s as lists). The answer is a list's `includes`, as the app's filter.js has it."""
    if not isinstance(f, dict):
        return lambda e: False
    ids, authors, kinds = (_keys(f[k]) if isinstance(f.get(k), list) else None for k in ('ids', 'authors', 'kinds'))
    since = f['since'] if _isFinite(f.get('since')) else None
    until = f['until'] if _isFinite(f.get('until')) else None
    wanted = [(k[1], _keys(want)) for k, want in f.items() if isinstance(k, str) and len(k) == 2 and k[0] == '#' and isinstance(want, list)]

    def test(e):
        if ids is not None and _key(e.get('id')) not in ids:
            return False
        if authors is not None and _key(e.get('pubkey')) not in authors:
            return False
        if kinds is not None and _key(e.get('kind')) not in kinds:
            return False
        if since is not None and e['created_at'] < since:
            return False
        if until is not None and e['created_at'] > until:
            return False
        tags = e.get('tags') if isinstance(e.get('tags'), list) else []
        return all(any(_isTag(t) and len(t) > 1 and t[0] == name and _key(t[1]) in values for t in tags) for name, values in wanted)
    return test


def matches(f, e):
    """A NIP-01 filter against an event, as a relay reads it: ids, authors, kinds, since, until and "#x" tag lists, each field
    AND-ed."""
    return _compile(f)(e)


def select(filters, events, max=500):
    """The events any filter takes (a REQ's filters are OR-ed), newest first, a tie in the order the events came, each filter's
    `limit` kept (a filter without a usable limit, or past `max`, gets `max`). The events and the filters are left as they are."""
    out = {}
    for f in filters:
        test = _compile(f)
        hit = sorted((e for e in events if test(e)), key=lambda e: e['created_at'], reverse=True)
        limit = f['limit'] if isinstance(f, dict) and _isInteger(f.get('limit')) and f['limit'] >= 0 else max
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


def narrow(filters, pubkey):
    """The filters that may go to the relay for a follower's: only our own pubkey as author (a filter that names others, and not
    us, or no list at all, is dropped; one that names us among others keeps us alone) and only the kinds a link carries (a filter
    with none of them is dropped); everything else as it was. [] when no filter is left: the relay is not asked."""
    out = []
    for f in filters:
        if not isinstance(f, dict):
            continue
        g = dict(f)
        if 'authors' in g and not (isinstance(g['authors'], list) and pubkey in g['authors']):
            continue
        g['authors'] = [pubkey]
        if 'kinds' in g:
            if not isinstance(g['kinds'], list):
                continue
            g['kinds'] = list(dict.fromkeys(k for k in g['kinds'] if type(k) is int and k in SERVED))
            if not g['kinds']:
                continue
        else:
            g['kinds'] = list(SERVED)
        out.append(g)
    return out


class _Sub:
    """A follower's subscription on a link: its filters, who still owes it an end (`owed`: 'ring', 'pipe'; its EOSE goes when both
    have given theirs), the pipe that carries its narrowed REQ (None when none does), and, while one does, the id the relay knows it
    by (`rid`: its own for each REQ, never the follower's, which a follower asks for again with each change of what it follows: a
    frame the relay sent for the first REQ may still be coming when the second is asked, and under one id it would be the second's)
    and what has gone out on it (`sent`: ids and the digests of what a copy shares, so that an event goes out once whichever of
    the two has it first)."""

    def __init__(self, id, filters):
        self.id, self.filters = id, filters
        self.live = True  # False once it is closed, or its link is: what is queued for it is not told
        self.owed = {'ring'}
        self.told = False
        self.pipe = None
        self.rid = None
        self.sent = None
        self.timer = None


class _Pipe:
    """A link's websocket to the neuron's own relay. What is sent before it is open waits, in order. What comes back goes to
    `onFrame(pipe, text)`; its end, whatever the cause (it never opened, the relay closed or crashed), to `onDrop(pipe)`, once,
    unless it was closed from here."""

    def __init__(self, url, connectS, onFrame, onDrop):
        self.url, self.connectS, self.onFrame, self.onDrop = url, connectS, onFrame, onDrop
        self.closed = False
        self._out = asyncio.Queue()
        self._task = asyncio.ensure_future(self._run())

    def send(self, frame):
        self._out.put_nowait(json.dumps(frame, separators=(',', ':')))

    def close(self):
        self.closed = True
        self._task.cancel()

    async def _run(self):
        ws = None
        try:
            from websockets.asyncio.client import connect
            ws = await connect(self.url, open_timeout=self.connectS)
            writer = asyncio.ensure_future(self._write(ws))
            try:
                async for raw in ws:
                    self.onFrame(self, raw)
            finally:
                writer.cancel()
        except asyncio.CancelledError:
            raise
        except Exception as err:
            log.info('direct links: the pipe to the relay ended: %s', err)
        finally:
            if ws is not None:
                try:
                    await asyncio.wait_for(ws.close(), 1)
                except Exception:
                    pass
            if not self.closed:
                self.onDrop(self)

    async def _write(self, ws):
        try:
            while True:
                await ws.send(await self._out.get())
        except asyncio.CancelledError:
            raise
        except Exception:  # the reader sees the connection end
            pass


class _Link:
    def __init__(self, peer, pc, n=0):
        self.peer, self.pc = peer, pc
        self.n = n  # its offer's place among the offers taken on (Direct._offered): of two links of one key, the later offer's is the link
        self.channel = None
        self.subs = {}  # subscription id -> _Sub
        self.state = 'connecting'
        self.pipe = None  # the _Pipe to the relay, made by the first REQ that finds it running
        self.rids = 0  # the relay's ids made for this link's REQs so far (_Sub.rid)
        self.work = None  # what is to be done for this link, in order: (function, args); `runner` does it
        self.runner = None


class Direct:
    def __init__(self, key, central, RTCPeerConnection, now=time.time, publish=None, onChange=lambda: None,
                 signEvent=signEvent, verifyEvent=verifyEvent, nip04Encrypt=nip04Encrypt, nip04Decrypt=nip04Decrypt,
                 gatherMs=5000, answerMs=20_000, openMs=15_000, maxIn=16, offersPer=6, offerWindowS=600, skewS=120,
                 keepMax=1000, keepPerStream=50, subsPerLink=20, relay=lambda: None, withheld=None, pipeS=3):
        self.key, self.central, self.RTCPeerConnection, self.now, self.onChange = key, central, RTCPeerConnection, now, onChange
        self.signEvent, self.verifyEvent, self.nip04Encrypt, self.nip04Decrypt = signEvent, verifyEvent, nip04Encrypt, nip04Decrypt
        self.gatherMs, self.answerMs, self.openMs, self.maxIn, self.offersPer = gatherMs, answerMs, openMs, maxIn, offersPer
        self.offerWindowS, self.skewS, self.keepMax, self.keepPerStream, self.subsPerLink = offerWindowS, skewS, keepMax, keepPerStream, subsPerLink
        self.relay, self.withheld, self.pipeS = relay, withheld, pipeS  # the relay's ws URL or None; stream -> private?; seconds
        self._send = publish
        self._ice = None  # (servers, at, ttl)
        self._started = self._t()
        self._seen = SeenSet(1000)
        self._pending = {}  # sid -> (peer, the future an answer resolves)
        self._offers = {}  # sender -> [when each offer arrived]
        self._offered = 0  # the offers taken on so far (a link's `n`)
        self._incoming = {}  # sender -> _Link
        self._refusedAt = {}  # refusal reason -> when it was last told in the log
        self._answering = {}  # sender -> the offers of it being answered now: they hold a place of maxIn before their link is in _incoming
        self._kept = {}  # event id -> event: what we published of our own streams, oldest first

    # -- the seam ---------------------------------------------------------------------------------------------------------

    def filters(self):
        return [{'kinds': [KIND_SIGNAL], '#p': [self.key.pubkey], 'since': self._started}]

    def kept(self):
        return list(self._kept.values())

    def incoming(self):
        """The links others made to us: [{peer, state}]. Read from the web thread too: over a copy of the table."""
        return [{'peer': l.peer, 'state': l.state} for l in list(self._incoming.values())]

    def stop(self):
        for l in list(self._incoming.values()):
            self._gone(l, 'the neuron stopped')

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
            if (not isinstance(e, dict) or e.get('kind') != KIND_SIGNAL or e.get('pubkey') == self.key.pubkey
                    or not self._fresh(e) or self._seen.has(e.get('id')) or not isinstance(e.get('tags'), list)
                    or not any(_isTag(x) and len(x) > 1 and x[0] == 'p' and x[1] == self.key.pubkey for x in e['tags'])):
                return
            if not self.verifyEvent(e):
                return self._refused('bad signature')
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

    def _refused(self, reason, peer=None):
        """A setup message that is not answered, told in the log at most once a minute for each reason: the dialer only waits for
        its answer, so what a publisher at its cap or being probed has to say is here."""
        now = self.now()
        if now - self._refusedAt.get(reason, -math.inf) >= REFUSAL_LOG_S:
            self._refusedAt[reason] = now
            log.info('direct links: setup message refused: %s%s', reason, f' (from {link_label(peer)})' if peer else '')

    async def _onOffer(self, peer, m):
        times = [x for x in self._offers.get(peer, []) if self.now() - x < self.offerWindowS]
        if len(times) >= self.offersPer:
            return self._refused('too many offers from one key', peer)
        self._offers[peer] = [*times, self.now()]
        if len(self._offers) > 500:
            del self._offers[next(iter(self._offers))]
        if len({*self._incoming, *self._answering} - {peer}) >= self.maxIn:  # a link is in _incoming only once its gathering is done
            return self._refused('the links are full', peer)
        self._answering[peer] = self._answering.get(peer, 0) + 1  # (no await since the check: offers that come at once are counted one by one)
        try:
            await self._answerOffer(peer, m)
        finally:
            if self._answering[peer] > 1:
                self._answering[peer] -= 1
            else:
                del self._answering[peer]

    async def _answerOffer(self, peer, m):
        self._offered += 1
        n = self._offered
        servers = await self.iceServers()
        if not servers:
            return self._refused('no ice servers', peer)
        pc = self.RTCPeerConnection({'iceServers': servers})
        link = _Link(peer, pc, n)
        try:
            adopted = asyncio.get_running_loop().create_future()
            adopted.add_done_callback(lambda f: f.cancelled() or f.exception())

            def onChannel(channel):
                if channel.label != CHANNEL or adopted.done():  # one channel is the link: another, of any label, is closed
                    channel.close()
                else:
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
            if earlier and earlier.n > n:  # gathering took longer for this offer than for the one after it: the dialer has ended this dial
                raise RuntimeError('A later offer from this peer is its link.')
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
            self._stopLink(link)
            self.onChange()
            if not isinstance(err, Exception):  # a cancel, an interrupt: not ours to swallow
                raise

    # -- the relay half ---------------------------------------------------------------------------------------------------

    def _reply(self, link, msg):
        if link.state == 'closed' or link.channel is None or link.channel.readyState != 'open':
            return
        if link.channel.bufferedAmount > MAX_BUFFERED:  # a peer that does not read: what we queue for it is ours to hold, REQ after REQ
            return self._gone(link, f'it does not read: over {MAX_BUFFERED} bytes unsent')
        link.channel.send(json.dumps(msg, separators=(',', ':')))

    def _stopLink(self, link):
        """Whatever runs for a link ends: its worker, its timers, its websocket to the relay."""
        link.state = 'closed'
        if link.runner is not None:
            link.runner.cancel()
        pipe, link.pipe = link.pipe, None
        if pipe is not None:
            pipe.close()
        for sub in list(link.subs.values()):
            sub.live = False
            if sub.timer is not None:
                sub.timer.cancel()

    def _gone(self, link, why):
        """A link ends, and the log says which and why (once: the ways of ending a link may come one after the other)."""
        if link.state != 'closed':
            log.info('direct links: %s ended: %s', link_label(link.peer), why)
        if self._incoming.get(link.peer) is link:
            del self._incoming[link.peer]
        try:
            link.pc.close()
        except Exception:
            pass
        self._stopLink(link)
        self.onChange()

    # What a link is told goes out in order, one thing at a time, from a worker of its own: a question to the database (is this
    # stream private?) waits in it, and nothing that came after is told before it.

    def _enqueue(self, link, fn, *args):
        if link.state == 'closed':
            return
        if link.runner is None:
            link.work = asyncio.Queue()
            link.runner = asyncio.ensure_future(self._run(link))
        link.work.put_nowait((fn, args))

    async def _run(self, link):
        while True:
            fn, args = await link.work.get()
            try:
                await fn(link, *args)
            except asyncio.CancelledError:
                raise
            except Exception as err:
                log.warning('direct links: serving a link failed: %s', err)

    def _carried(self, e):
        """What never changes about an event a link may carry: an announcement or an observation (kinds 34600 and 34601) we
        signed, addressed to no one (a paid stream's delivery to a buyer has a `p` tag). The ring keeps these and only these, and
        what the relay sends is held to the same."""
        return (isinstance(e, dict) and e.get('kind') in SERVED and e.get('pubkey') == self.key.pubkey
                and isinstance(e.get('id'), str) and isinstance(e.get('tags'), list) and _isNumber(e.get('created_at'))
                and not any(_isTag(x) and x[0] == 'p' for x in e['tags']))

    async def _allowed(self, e, asked):
        """The one rule for what a link carries, for the ring's answer (history and live) and for the relay's: `_carried`, of a
        stream (one with no `d` tag has none to ask about), and the stream not private now (it may have been public when it was
        recorded, or be the last value a relay still holds). The question goes to `withheld` off the loop, once for each stream in
        `asked`; failing to tell is private."""
        if not self._carried(e) or not isinstance(_tag(e, 'd'), str):
            return False
        if self.withheld is None:
            return True
        d = _tag(e, 'd')
        if d not in asked:
            try:
                asked[d] = bool(await asyncio.to_thread(self.withheld, d))
            except Exception:
                asked[d] = True
        return not asked[d]

    async def _emit(self, link, sub, e, asked):
        """One event to the follower on one subscription, if it may be carried and, on a subscription the relay is on, if neither
        it nor a copy of it (the same kind, tags and content: `record`'s rule, signed again) went out on it already."""
        if not await self._allowed(e, asked) or not sub.live:
            return
        if sub.sent is not None:
            keys = (e['id'], hashlib.blake2b(json.dumps([e['kind'], e['tags'], e.get('content')], separators=(',', ':')).encode(),
                                             digest_size=16).digest())
            if any(sub.sent.has(k) for k in keys):
                return
            for k in keys:
                sub.sent.add(k)
        self._reply(link, ['EVENT', sub.id, e])

    def _eose(self, link, sub):
        if not sub.owed and not sub.told:
            sub.told = True
            self._reply(link, ['EOSE', sub.id])

    def _pipeEnds(self, link, sub):
        """The relay's part of a subscription is over (its EOSE, a refusal, a drop, `pipeS`): the follower's EOSE no longer waits
        for it."""
        sub.owed.discard('pipe')
        if sub.timer is not None:
            sub.timer.cancel()
        self._eose(link, sub)

    async def _answer(self, link, sub, hits):
        """The ring's history for a REQ, oldest first (`hits`, taken when the REQ came, so that an event recorded after it is the live
        push's and not told twice)."""
        asked = {}
        try:
            for e in hits:
                await self._emit(link, sub, e, asked)
        finally:
            sub.owed.discard('ring')
        if sub.live:
            self._eose(link, sub)

    async def _push(self, link, sub, e):
        await self._emit(link, sub, e, {})

    async def _timedOut(self, link, sub):
        if link.subs.get(sub.id) is sub:
            self._pipeEnds(link, sub)

    def _fromRelay(self, link, pipe, raw):
        """What the relay sent, in the reader's turn: only an EVENT, an EOSE or a CLOSED naming a subscription is taken on, in
        order with the rest of the link's work."""
        if not isinstance(raw, str):
            return
        try:
            m = json.loads(raw, parse_constant=_noConstant)
        except (ValueError, RecursionError):
            return
        if isinstance(m, list) and len(m) >= 2 and isinstance(m[1], str) and (
                (m[0] == 'EVENT' and len(m) == 3) or m[0] in ('EOSE', 'CLOSED')):
            self._enqueue(link, self._fromPipe, pipe, m)

    async def _fromPipe(self, link, pipe, m):
        sub = next((s for s in link.subs.values() if s.rid == m[1] and s.pipe is pipe), None)
        if sub is None:  # not one the relay carries: another id, a closed one, a subscription since replaced (its rid is not the new one's)
            return
        if m[0] == 'EVENT':
            await self._emit(link, sub, m[2], {})
        else:
            self._pipeEnds(link, sub)
            if m[0] == 'CLOSED':  # its part is over, the ring's goes on: the follower is not told, its subscription is open
                sub.pipe = sub.sent = None

    async def _dropped(self, link, pipe):
        """The websocket ended: every subscription it carried stops waiting for it, and the ring goes on with them."""
        if link.pipe is pipe:
            link.pipe = None
        for sub in list(link.subs.values()):
            if sub.pipe is pipe:
                sub.pipe = sub.sent = None
                self._pipeEnds(link, sub)

    def _pipeFor(self, link):
        """The link's pipe to the relay while it runs (asked once for a REQ), made at the first call; None when it does not."""
        try:
            url = self.relay()
        except Exception:
            url = None
        url = url if isinstance(url, str) and url else None
        if link.pipe is not None and link.pipe.url != url:  # the relay stopped, or moved
            pipe, link.pipe = link.pipe, None
            pipe.close()
            for sub in list(link.subs.values()):
                if sub.pipe is pipe:
                    sub.pipe = sub.sent = None
                    self._pipeEnds(link, sub)
        if url is not None and link.pipe is None:
            link.pipe = _Pipe(url, self.pipeS, lambda p, raw: self._fromRelay(link, p, raw),
                              lambda p: self._enqueue(link, self._dropped, p))
        return link.pipe

    def _req(self, link, id_, filters):
        old = link.subs.get(id_)
        if old is not None:  # replaced: what was queued for it is still answered (as a relay answers each REQ), but only by the ring
            old.owed.discard('pipe')
            if old.timer is not None:
                old.timer.cancel()
            if old.pipe is not None:  # the relay's subscription for it ends before the next is asked: what it may still send is no one's
                old.pipe.send(['CLOSE', old.rid])
                old.pipe = old.sent = None
        sub = link.subs[id_] = _Sub(id_, filters)
        narrowed = narrow(filters, self.key.pubkey)
        pipe = self._pipeFor(link) if narrowed else None
        if pipe is not None:
            link.rids += 1
            sub.pipe, sub.rid, sub.sent = pipe, str(link.rids), SeenSet(2 * self.keepMax)
            sub.owed.add('pipe')
            pipe.send(['REQ', sub.rid, *narrowed])
            sub.timer = asyncio.get_running_loop().call_later(self.pipeS, self._enqueue, link, self._timedOut, sub)
        self._enqueue(link, self._answer, sub, list(reversed(select(filters, self.kept()))))  # oldest first, as a relay answers

    @staticmethod
    def _unsub(link, id_):
        sub = link.subs.pop(id_, None)
        if sub is not None:
            sub.live = False
            if sub.timer is not None:
                sub.timer.cancel()
            if sub.pipe is not None:
                sub.pipe.send(['CLOSE', sub.rid])

    def _serve(self, link):
        """The relay half over one link: REQ, CLOSE, and a refusal of EVENT."""
        ch = link.channel

        def opened(*_):
            link.state = 'open'
            self.onChange()

        def onMessage(data):
            if link.state == 'closed' or not isinstance(data, str):  # ended (`_stopLink`): the connection's close is a task, the channel reads till it ends
                return
            if len(data) > MAX_MESSAGE:  # the work a message costs is its length: a peer that sends more than a relay takes is not served
                return self._gone(link, f'a message over {MAX_MESSAGE} characters')
            try:
                m = json.loads(data, parse_constant=_noConstant)
            except (ValueError, RecursionError):  # not JSON, or nested past the limit: a bad message, as any other
                return
            if not isinstance(m, list) or len(m) < 2:
                return
            type_, id_, filters = m[0], m[1], m[2:]
            if type_ == 'REQ' and isinstance(id_, str) and len(id_) <= 64:
                if len(filters) > MAX_FILTERS:
                    self._unsub(link, id_)  # CLOSED ends a subscription of that id, an earlier one too
                    return self._reply(link, ['CLOSED', id_, 'error: too many filters'])
                if id_ not in link.subs and len(link.subs) >= self.subsPerLink:
                    return self._reply(link, ['CLOSED', id_, 'error: too many subscriptions'])
                self._req(link, id_, filters)
            elif type_ == 'CLOSE' and isinstance(id_, str):
                self._unsub(link, id_)
            elif type_ == 'EVENT' and isinstance(id_, dict) and isinstance(id_.get('id'), str):
                self._reply(link, ['OK', id_['id'], False, "blocked: this link carries the publisher's own streams"])

        if ch.readyState == 'open':
            opened()
        else:
            ch.on('open', opened)
        ch.on('close', lambda *_: self._gone(link, 'the channel closed'))
        ch.on('message', onMessage)

    def record(self, e):
        """An event of ours that was published: kept to serve (what `_carried` says), and pushed live to the links that asked for
        it. A copy of one kept is neither: the same event signed again (a second relay client signs it for itself, a resend after
        a refusal signs it again, each at its own created_at, so with its own id) has the kept one's kind, tags and content, and
        would take up a second place of the stream's 50 and be pushed twice."""
        if not self._carried(e) or e['id'] in self._kept:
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
            for sub in list(link.subs.values()):
                if select(sub.filters, [e]):
                    self._enqueue(link, self._push, sub, e)
