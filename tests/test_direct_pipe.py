"""Direct links, piece 7: the strfry pipe (lite-direct design, Q5 and section 8, piece 7).

The pipe adds to the ring and never replaces it. The ring answers every REQ as it always did (its history, then its live pushes).
While the neuron's own relay runs, the REQ goes to it as well, narrowed to our own streams: each link opens its own websocket and
pipes REQ and CLOSE to it. What the relay sends comes back to the follower past the reply guards, and never as a copy of what the
ring already sent on that subscription (by id, and by `record`'s copy rule). The follower's EOSE waits for the relay's EOSE, or for
its drop, or for `pipeS`. A drop ends that wait and nothing more: the ring was answering all along. An EVENT is refused as ever.
Why not replace: a relay that runs but is not connected to the neuron holds none of our events, and the link would be empty.

The fake relay is a real websocket server on loopback (websockets), holding what a strfry holds and answering REQ by the filter it
is sent. What the link carries is judged twice: by what the relay is sent (the narrowing: the follower's filters are cut down to our
own streams before they leave), and by what comes back (a relay that answers wider than asked, as a bug or a stored stranger's
event would make it, is still not carried).

What a link carries is one rule, for the ring's answer (history and live) and for the pipe's: our own announcements and
observations (kinds 34600 and 34601) of a stream, none addressed to anyone, none of a stream that is private now (`withheld`).
"""
import asyncio
import json
from types import SimpleNamespace

import pytest
from websockets.asyncio.server import serve

from satorineuron import direct
from satorineuron.direct import KIND_DATASTREAM_ANNOUNCE, KIND_DATASTREAM_DATA
from satorineuron.nostr_filter import select
from tests.fake_direct import FAKE_CRYPTO, until
from tests.test_direct_links import keys, neuron  # noqa: F401  (the fixtures: the harness as a neuron with keys)
from tests.test_network_pipeline import harness  # noqa: F401
from tests.test_direct import T0, again, announced, clock, net, own, rtc, tick  # noqa: F401  (the fixtures: parties over fake peer connections)


class FakeRelay:
    """A relay on a real loopback websocket: `events` are what it holds, a REQ is answered oldest first by the filters it was
    sent, then EOSE; `push` is an event arriving live. `frames` is everything it received, in order, with the connection's number.
    `leaky`: it answers every REQ with everything it holds, as a relay does that does not read the filter.
    `hold()`: a relay that is slow, in the test's hands: it reads every frame as it comes (`frames`, its subscriptions) but keeps the
    answers to REQs back, in order, until `release()`, so what a test needs to have happened before the relay answers is what it waits
    for, not a timer."""

    def __init__(self, events=(), leaky=False):
        self.events, self.leaky = list(events), leaky
        self.frames = []
        self.opened = 0
        self.dropAfter = None  # a REQ is answered with this many events, then the connection is dropped, before EOSE
        self._holding, self._held = 0, []  # how many more REQs' answers are kept back (hold); the (connection, REQ) kept so far
        self.refuse = None  # a REQ is answered with CLOSED and this text, no events, no EOSE
        self._live = {}  # connection -> {sub id: filters}
        self._server = None
        self.port = 0

    @property
    def url(self):
        return f'ws://127.0.0.1:{self.port}'

    async def start(self):
        self._server = await serve(self._handle, '127.0.0.1', self.port)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def stop(self):
        """The relay is stopped: nothing listens, the open connections are closed."""
        if self._server:
            self._server.close(close_connections=True)
            await self._server.wait_closed()
            self._server = None

    def drop(self):
        """The relay's connections are cut (it crashed) while it goes on listening."""
        for ws in list(self._live):
            ws.transport.abort()

    @property
    def connections(self):
        return len(self._live)

    def reqs(self):
        return [m for m in self.frames if m[0] == 'REQ']

    def asked(self):
        """What each REQ asked, whatever id it came with (the link makes its own for the relay, one for each REQ)."""
        return [m[2:] for m in self.reqs()]

    def rid(self, n=-1):
        """The id the relay knows the nth REQ it was sent by."""
        return self.reqs()[n][1]

    def hold(self, n=None):
        """The answers to the next `n` REQs (all, if none is given) are kept back until `release()`."""
        self._holding = float('inf') if n is None else n

    async def release(self):
        """The answers kept back are sent, in the order the REQs came (to a connection that has gone, none); REQs from now are
        answered at once."""
        self._holding = 0
        while self._held:
            ws, m = self._held.pop(0)
            try:
                await self._answer(ws, m)
            except Exception:
                pass

    def _to(self, to):
        """The connections a frame goes to: all, or the nth that is up (in the order they were made)."""
        return list(self._live) if to is None else [list(self._live)[to]]

    async def push(self, e, to=None):
        for ws in self._to(to):
            for id_, filters in list(self._live[ws].items()):
                if select(filters, [e]):
                    await ws.send(json.dumps(['EVENT', id_, e]))

    async def say(self, *frame, to=None):
        for ws in self._to(to):
            await ws.send(json.dumps(list(frame)))

    async def _answer(self, ws, m):
        """A REQ's answer; true if the relay dropped the connection with it."""
        if self.refuse is not None:
            await ws.send(json.dumps(['CLOSED', m[1], self.refuse]))
            return False
        hits = list(self.events) if self.leaky else list(reversed(select(m[2:], self.events)))
        if self.dropAfter is not None:
            hits = hits[:self.dropAfter]
        for e in hits:
            await ws.send(json.dumps(['EVENT', m[1], e]))
        if self.dropAfter is not None:
            ws.transport.abort()
            return True
        await ws.send(json.dumps(['EOSE', m[1]]))
        return False

    async def _handle(self, ws):
        self.opened += 1
        subs = self._live[ws] = {}
        try:
            async for raw in ws:
                m = json.loads(raw)
                self.frames.append(m)
                if m[0] == 'REQ':
                    subs[m[1]] = m[2:]
                    if self._holding > 0:
                        self._holding -= 1
                        self._held.append((ws, m))
                    elif await self._answer(ws, m):
                        return
                elif m[0] == 'CLOSE':
                    subs.pop(m[1], None)
        except Exception:
            pass
        finally:
            self._live.pop(ws, None)


@pytest.fixture
async def strfry():
    r = await FakeRelay().start()
    yield r
    await r.stop()


class Follower:
    """An app's link to the publisher `b`, from the dialer's side: what b sends over it (tests.test_direct.Link, with the
    publisher's relay half given the relay it should use)."""

    def __init__(self, ch):
        self.ch, self.got = ch, []
        ch.on('message', lambda data: self.got.append(json.loads(data)))

    def send(self, msg):
        self.ch.send(json.dumps(msg))

    def frames(self, id_=None):
        return [(m[0], *([m[2]['id']] if m[0] == 'EVENT' else [])) for m in self.got if id_ is None or m[1] == id_]

    def ids(self):
        return [m[2]['id'] for m in self.got if m[0] == 'EVENT']

    def seqs(self):
        return [json.loads(m[2]['content'])['seq_num'] for m in self.got if m[0] == 'EVENT']

    def kinds(self, name):
        return [m[0] for m in self.got if m[0] == name]


async def publisher(net, strfry, **limits):
    """The publisher b, which has `strfry` as its relay (`relay`), and an app a linked to it. `pipeS` is long unless a test gives it:
    a wait that ends within a test's own time ended by what the test is about (EOSE, CLOSED, a drop, the relay moving), not by the
    timer, which a slow machine would let win the race."""
    a = net.party()
    limits.setdefault('pipeS', 30)
    limits.setdefault('relay', lambda: strfry.url if strfry else None)
    b = net.party(**limits)
    ch = await a.dial(b.key.pubkey)
    await until(lambda: [x['state'] for x in b.incoming()] == ['open'])
    return b, Follower(ch)


def stranger(net):
    return net.party()


# ── 1. the relay runs ────────────────────────────────────────────────

class TestRelayRuns:

    async def test_a_req_is_answered_by_the_ring_and_then_by_the_relay_with_what_the_ring_did_not_send_and_then_eose_once(self, net, strfry):
        b, app = await publisher(net, strfry)
        held = [own(b, 's1', 1, T0 + 1), own(b, 's1', 2, T0 + 2), own(b, 's1', 3, T0 + 3)]
        strfry.events += held
        ring = [held[1], own(b, 's1', 9, T0 + 9)]  # the ring holds one the relay holds too, and one it does not
        for e in ring:
            b.record(e)
        app.send(['REQ', 'f', {'kinds': [34601], '#d': ['s1']}])
        await until(lambda: app.kinds('EOSE'))
        await tick(0.1)
        assert app.ids() == [ring[0]['id'], ring[1]['id'], held[0]['id'], held[2]['id']]  # the ring's, oldest first; the relay's rest
        assert app.got[-1] == ['EOSE', 'f'] and len(app.kinds('EOSE')) == 1  # the end of both, told once

    async def test_the_eose_waits_for_the_relays_while_the_rings_answer_is_already_there(self, net, strfry):
        b, app = await publisher(net, strfry)
        strfry.hold()
        r, h = own(b, 's1', 1, T0 + 1), own(b, 's1', 2, T0 + 2)
        b.record(r)
        strfry.events += [h]
        app.send(['REQ', 'f', {'kinds': [34601]}])
        await until(lambda: app.ids() == [r['id']] and len(strfry.reqs()) == 1)  # the ring's answer does not wait for the relay
        await tick(0.15)
        assert app.kinds('EOSE') == []  # the end does
        await strfry.release()
        await until(lambda: app.kinds('EOSE'))
        assert [m[0] for m in app.got] == ['EVENT', 'EVENT', 'EOSE'] and app.ids() == [r['id'], h['id']]

    async def test_a_relay_that_runs_but_holds_none_of_ours_the_ring_still_answers_history_and_live(self, net, strfry):
        """The neuron need not be connected to its own relay: then the relay holds nothing of ours, and the link is the ring's."""
        b, app = await publisher(net, strfry)
        r = own(b, 's1', 1, T0 + 1)
        b.record(r)
        app.send(['REQ', 'f', {'kinds': [34601]}])
        await until(lambda: app.kinds('EOSE'))
        assert app.ids() == [r['id']] and strfry.reqs()  # asked, and empty
        live = own(b, 's1', 2, T0 + 2)
        b.record(live)  # the relay is never sent it, as the neuron is not connected to it
        await until(lambda: app.ids() == [r['id'], live['id']])

    async def test_a_relay_that_holds_ours_when_the_ring_is_empty_the_neuron_restarted_the_relay_answers(self, net, strfry):
        b, app = await publisher(net, strfry)
        held = [own(b, 's1', 1, T0 + 1), own(b, 's1', 2, T0 + 2)]
        strfry.events += held
        app.send(['REQ', 'f', {'kinds': [34601]}])
        await until(lambda: app.kinds('EOSE'))
        assert app.ids() == [e['id'] for e in held] and app.got[-1] == ['EOSE', 'f']

    async def test_a_copy_the_relay_holds_of_what_the_ring_sent_is_not_carried_though_its_id_and_created_at_differ(self, net, strfry):
        b, app = await publisher(net, strfry)
        o = own(b, 's1', 1, T0 + 1)
        copy = again(b, o, T0 + 2)
        assert copy['id'] != o['id']
        b.record(o)
        strfry.events += [copy, own(b, 's1', 2, T0 + 3)]
        app.send(['REQ', 'f', {'kinds': [34601]}])
        await until(lambda: app.kinds('EOSE'))
        assert app.seqs() == [1, 2]

    async def test_a_copy_of_what_the_ring_pushed_live_is_not_carried_when_the_relay_pushes_it(self, net, strfry):
        b, app = await publisher(net, strfry)
        app.send(['REQ', 'f', {'kinds': [34601]}])
        await until(lambda: app.kinds('EOSE'))
        o = own(b, 's1', 1, T0 + 1)
        b.record(o)
        await until(lambda: app.ids() == [o['id']])
        await strfry.push(again(b, o, T0 + 2))  # a second relay client's copy of it
        await strfry.push(o)  # and the event itself
        await strfry.push(own(b, 's1', 2, T0 + 3))  # one the ring never had
        await until(lambda: app.seqs() == [1, 2])
        await tick(0.1)
        assert app.seqs() == [1, 2]

    async def test_an_event_is_carried_once_on_each_subscription_whichever_of_the_ring_and_the_relay_sent_it_first(self, net, strfry):
        b, app = await publisher(net, strfry)
        o = own(b, 's1', 1, T0 + 1)
        strfry.events += [o]
        app.send(['REQ', 'f', {'kinds': [34601]}])
        await until(lambda: app.ids() == [o['id']])  # the relay's, first
        b.record(o)  # then the neuron's ring gets it: its live push of it to `f` is the same event again
        app.send(['REQ', 'g', {'kinds': [34601]}])  # a second subscription: the ring's history first, then the relay's copy of it
        await until(lambda: len(app.kinds('EOSE')) == 2)
        await tick(0.1)
        assert [m[1] for m in app.got if m[0] == 'EVENT'] == ['f', 'g']

    async def test_the_filters_that_reach_the_relay_are_cut_down_to_our_own_pubkey_and_the_kinds_a_link_carries(self, net, strfry):
        b, app = await publisher(net, strfry)
        app.send(['REQ', 'f', {'#d': ['s1'], 'since': 5, 'until': 90, 'limit': 7, 'ids': ['ab' * 32]}])
        await until(lambda: app.kinds('EOSE'))
        assert strfry.asked() == [[{
            '#d': ['s1'], 'since': 5, 'until': 90, 'limit': 7, 'ids': ['ab' * 32],
            'authors': [b.key.pubkey], 'kinds': [KIND_DATASTREAM_ANNOUNCE, KIND_DATASTREAM_DATA]}]]

    async def test_a_filter_that_already_names_us_is_sent_with_us_alone(self, net, strfry):
        b, app = await publisher(net, strfry)
        s = stranger(net).key.pubkey
        app.send(['REQ', 'f', {'authors': [s, b.key.pubkey, s], 'kinds': [34601]}])
        await until(lambda: app.kinds('EOSE'))
        assert strfry.asked() == [[{'authors': [b.key.pubkey], 'kinds': [34601]}]]

    @pytest.mark.parametrize('authors', [
        'stranger', 'stranger-and-a-prefix-of-ours', 'empty', 'not-a-list', 'null', 'uppercase-of-ours'])
    async def test_a_filter_that_names_other_authors_gets_an_empty_answer_and_is_never_sent(self, net, strfry, authors):
        b, app = await publisher(net, strfry)
        s = stranger(net).key.pubkey
        strfry.events += [own(b, 's1', 1, T0 + 1)]
        named = {'stranger': [s], 'stranger-and-a-prefix-of-ours': [s, b.key.pubkey[:16]], 'empty': [],
                 'not-a-list': s, 'null': None, 'uppercase-of-ours': [b.key.pubkey.upper()]}[authors]
        app.send(['REQ', 'f', {'authors': named, 'kinds': [34601]}])
        await until(lambda: app.kinds('EOSE'))
        assert app.got == [['EOSE', 'f']]
        assert strfry.reqs() == []  # and not widened: nothing was asked of the relay with it

    async def test_of_two_filters_the_one_that_names_a_stranger_is_dropped_and_the_other_answers(self, net, strfry):
        b, app = await publisher(net, strfry)
        s = stranger(net)
        mine, theirs = own(b, 's1', 1, T0 + 1), own(s, 's1', 1, T0 + 1)
        strfry.events += [mine, theirs]
        app.send(['REQ', 'f', {'authors': [s.key.pubkey]}, {'#d': ['s1']}])
        await until(lambda: app.kinds('EOSE'))
        assert strfry.asked() == [[{'#d': ['s1'], 'authors': [b.key.pubkey], 'kinds': [34600, 34601]}]]
        assert app.ids() == [mine['id']]

    @pytest.mark.parametrize('kinds, sent', [
        (None, [34600, 34601]), ([34601], [34601]), ([34600, 34601], [34600, 34601]), ([34601, 10002, 25050], [34601]),
        ([1, 4, 10002, 25050, 34602], 'dropped'), ([], 'dropped'), ('34601', 'dropped'), ([True], 'dropped'),
        ([34601.0], 'dropped'), (34601, 'dropped')])
    async def test_the_kinds_are_cut_down_to_the_two_a_link_carries(self, net, strfry, kinds, sent):
        b, app = await publisher(net, strfry)
        f = {} if kinds is None else {'kinds': kinds}
        app.send(['REQ', 'f', f])
        await until(lambda: app.kinds('EOSE'))
        if sent == 'dropped':
            assert strfry.reqs() == [] and app.got == [['EOSE', 'f']]
        else:
            assert [r[2]['kinds'] for r in strfry.reqs()] == [sent]

    async def test_a_filter_that_is_not_one_is_dropped_and_a_req_with_none_gets_eose(self, net, strfry):
        b, app = await publisher(net, strfry)
        app.send(['REQ', 'f', 'oops', 5, None, ['x']])
        app.send(['REQ', 'g'])
        await until(lambda: len(app.kinds('EOSE')) == 2)
        assert strfry.reqs() == [] and app.got == [['EOSE', 'f'], ['EOSE', 'g']]

    async def test_close_goes_to_the_relay_and_what_it_pushes_after_it_is_not_carried(self, net, strfry):
        b, app = await publisher(net, strfry)
        app.send(['REQ', 'f', {'kinds': [34601]}])
        await until(lambda: app.kinds('EOSE'))
        first = own(b, 's1', 1, T0 + 1)
        await strfry.push(first)
        await until(lambda: app.ids() == [first['id']])
        app.send(['CLOSE', 'f'])
        await until(lambda: ['CLOSE', strfry.rid()] in strfry.frames)
        await strfry.push(own(b, 's1', 2, T0 + 2))  # a relay would have stopped; this one pushes to any it has: it is not carried
        await tick(0.1)
        assert app.ids() == [first['id']]

    async def test_an_event_the_ring_pushes_live_and_the_relay_too_is_carried_once(self, net, strfry):
        b, app = await publisher(net, strfry)
        app.send(['REQ', 'f', {'kinds': [34601], '#d': ['s1']}])
        await until(lambda: app.kinds('EOSE'))
        e = own(b, 's1', 1, T0 + 1)
        b.record(e)  # the neuron publishes it: the ring gets it (and the relay does, as one of the relays it publishes to)
        await strfry.push(e)
        await until(lambda: app.ids())
        await tick(0.1)
        assert app.ids() == [e['id']]

    async def test_an_event_only_the_relay_pushes_live_is_carried_and_one_only_the_ring_pushes_too(self, net, strfry):
        b, app = await publisher(net, strfry)
        app.send(['REQ', 'f', {'kinds': [34601]}])
        await until(lambda: app.kinds('EOSE'))
        viaRelay, viaRing = own(b, 's1', 1, T0 + 1), own(b, 's2', 1, T0 + 2)
        await strfry.push(viaRelay)
        b.record(viaRing)
        await until(lambda: sorted(app.ids()) == sorted([viaRelay['id'], viaRing['id']]))

    async def test_a_req_with_the_same_id_again_is_the_relays_to_answer_again(self, net, strfry):
        b, app = await publisher(net, strfry)
        strfry.events += [own(b, 's1', 1, T0 + 1)]
        app.send(['REQ', 'f', {'kinds': [34601]}])
        await until(lambda: len(app.kinds('EOSE')) == 1)
        app.send(['REQ', 'f', {'kinds': [34601]}])
        await until(lambda: len(app.kinds('EOSE')) == 2)
        assert len(strfry.reqs()) == 2 and strfry.opened == 1  # one websocket for the link
        assert [m[0] for m in app.got] == ['EVENT', 'EOSE', 'EVENT', 'EOSE']  # the second answer is whole: its own sub, nothing seen yet

    async def test_a_req_that_replaces_a_piped_one_with_a_filter_the_relay_is_not_asked_closes_the_relays_subscription(self, net, strfry):
        b, app = await publisher(net, strfry)
        s = stranger(net).key.pubkey
        app.send(['REQ', 'f', {'kinds': [34601]}])
        await until(lambda: app.kinds('EOSE'))
        asked = strfry.rid()
        app.send(['REQ', 'f', {'authors': [s]}])
        await until(lambda: ['CLOSE', asked] in strfry.frames and len(app.kinds('EOSE')) == 2)
        assert len(strfry.reqs()) == 1

    async def test_an_event_is_still_refused_and_never_reaches_the_relay(self, net, strfry):
        b, app = await publisher(net, strfry)
        s = stranger(net)
        e = own(s, 's1', 1)
        app.send(['REQ', 'f', {'kinds': [34601]}])
        await until(lambda: app.kinds('EOSE'))
        app.send(['EVENT', e])
        await until(lambda: any(m[0] == 'OK' for m in app.got))
        assert [m for m in app.got if m[0] == 'OK'] == [['OK', e['id'], False, "blocked: this link carries the publisher's own streams"]]
        assert not [m for m in strfry.frames if m[0] == 'EVENT']

    async def test_what_the_relay_says_that_is_no_answer_to_a_subscription_of_the_link_is_not_carried(self, net, strfry):
        b, app = await publisher(net, strfry)
        app.send(['REQ', 'f', {'kinds': [34601]}])
        await until(lambda: app.kinds('EOSE'))
        e = own(b, 's1', 1)
        await strfry.say('NOTICE', 'ERROR: bad msg')
        await strfry.say('OK', e['id'], True, '')
        await strfry.say('AUTH', 'challenge')
        await strfry.say('EVENT', 'another-sub', e)
        await strfry.say('EOSE', 'another-sub')
        await strfry.say('CLOSED', 'another-sub', 'error')
        await strfry.say('EVENT', 'f')  # no event in it
        await strfry.say('EVENT', 'f', 'not an event')
        await strfry.say('COUNT', 'f', {'count': 3})
        await tick(0.15)
        assert app.got == [['EOSE', 'f']]

    async def test_a_closed_from_the_relay_ends_its_part_of_the_subscription_and_is_not_told_the_ring_goes_on(self, net, strfry):
        b, app = await publisher(net, strfry)
        app.send(['REQ', 'f', {'kinds': [34601]}])
        await until(lambda: app.kinds('EOSE'))
        await strfry.say('CLOSED', strfry.rid(), 'error: shutting down')
        await tick(0.1)
        e = own(b, 's1', 1, T0 + 1)
        b.record(e)
        await until(lambda: app.ids() == [e['id']])
        assert not [m for m in app.got if m[0] == 'CLOSED']
        late = own(b, 's1', 2, T0 + 2)
        await strfry.push(late)  # its part is over: what it pushes on that subscription now is not carried
        await tick(0.1)
        assert app.ids() == [e['id']]

    async def test_a_closed_from_the_relay_in_answer_to_the_req_ends_the_wait_for_its_eose(self, net, strfry):
        b, app = await publisher(net, strfry)
        strfry.refuse = 'error: too many filters'
        r = own(b, 's1', 1, T0 + 1)
        b.record(r)
        app.send(['REQ', 'f', {'kinds': [34601]}])
        await until(lambda: app.kinds('EOSE'))
        assert app.got == [['EVENT', 'f', r], ['EOSE', 'f']]

    async def test_each_link_has_its_own_websocket_and_what_one_asks_the_other_does_not_get(self, net, strfry):
        b, one = await publisher(net, strfry)
        two = Follower(await net.party().dial(b.key.pubkey))
        await until(lambda: len(b.incoming()) == 2)
        one.send(['REQ', 'f', {'kinds': [34601], '#d': ['s1']}])
        two.send(['REQ', 'f', {'kinds': [34601], '#d': ['s2']}])
        await until(lambda: one.kinds('EOSE') and two.kinds('EOSE'))
        assert strfry.opened == 2 and strfry.connections == 2
        e1, e2 = own(b, 's1', 1, T0 + 1), own(b, 's2', 1, T0 + 1)
        await strfry.push(e1)
        await strfry.push(e2)
        await until(lambda: one.ids() and two.ids())
        await tick(0.1)
        assert one.ids() == [e1['id']] and two.ids() == [e2['id']]

    async def test_no_websocket_is_made_before_a_req_and_it_is_closed_with_the_link(self, net, strfry):
        b, app = await publisher(net, strfry)
        assert strfry.opened == 0
        app.send(['REQ', 'f', {'kinds': [34601]}])
        await until(lambda: app.kinds('EOSE') and strfry.connections == 1)
        app.ch.close()
        await until(lambda: strfry.connections == 0)

    async def test_stopping_the_direct_closes_the_websockets(self, net, strfry):
        b, app = await publisher(net, strfry)
        app.send(['REQ', 'f', {'kinds': [34601]}])
        await until(lambda: app.kinds('EOSE') and strfry.connections == 1)
        b.stop()
        await until(lambda: strfry.connections == 0)

    async def test_the_subscriptions_of_a_link_are_limited_as_with_the_ring_the_relays_ones_counting(self, net, strfry):
        b, app = await publisher(net, strfry, subsPerLink=2)
        for i in ('a', 'b', 'c'):
            app.send(['REQ', i, {'kinds': [34601]}])
        await until(lambda: ['CLOSED', 'c', 'error: too many subscriptions'] in app.got and len(app.kinds('EOSE')) == 2)
        assert len(strfry.reqs()) == 2  # a and b; c was refused before it reached the relay
        app.send(['CLOSE', 'a'])
        app.send(['REQ', 'c', {'kinds': [34601]}])
        await until(lambda: len(strfry.reqs()) == 3)

    async def test_a_req_in_the_packet_that_opens_the_channel_is_piped_too(self, net, strfry, rtc, monkeypatch):
        """tests.test_direct's case for the ring: aiortc emits 'datachannel' and, with no turn of the loop between, the dialer's
        first message. The relay half must be listening already (the websocket is made then, behind it)."""
        req = json.dumps(['REQ', 'f', {'kinds': [34601]}])
        emit = rtc.RTCPeerConnection.emit

        def emitThenTheNextMessage(self, name, *args):
            emit(self, name, *args)
            if name == 'datachannel':
                args[0].emit('message', req)
        monkeypatch.setattr(rtc.RTCPeerConnection, 'emit', emitThenTheNextMessage)
        a = net.party()
        b = net.party(relay=lambda: strfry.url)
        strfry.events += [own(b, 's1', 1, T0 + 1)]
        got = []
        ch = await a.dial(b.key.pubkey)
        ch.on('message', lambda data: got.append(json.loads(data)))
        await until(lambda: [m[0] for m in got] == ['EVENT', 'EOSE'])


# ── 2. what a link carries is what the ring carries ──────────────────

def kept_events(net, b):
    """What a relay may hold of the neuron's, by who signed it and what it is: one for each reason it must not be carried
    and the one that is."""
    s, ingest = stranger(net), stranger(net)
    return {
        'ours': own(b, 'pub', 1, T0 + 1),
        'announcement': announced(b, 'pub', T0 + 2),
        'a stranger\'s': own(s, 'pub', 2, T0 + 3),
        'Ingest\'s': own(ingest, 'pub', 3, T0 + 4),
        'our relay list': FAKE_CRYPTO['signEvent']({'created_at': T0 + 5, 'kind': 10002, 'tags': [['r', 'wss://relay.example']],
                                                    'content': ''}, b.key.secret),
        'our setup message': FAKE_CRYPTO['signEvent']({'created_at': T0 + 6, 'kind': 25050, 'tags': [['p', s.key.pubkey]],
                                                       'content': 'x'}, b.key.secret),
        'a buyer\'s delivery of a paid stream': own(b, 'paid:buyer', 4, T0 + 7, tags=[
            ['d', 'paid:buyer'], ['p', s.key.pubkey], ['stream', 'paid'], ['seq', '4'], ['satori', 'observation']]),
        'a private stream\'s': own(b, 'secret', 5, T0 + 8),
        'one with no stream': own(b, 'x', 6, T0 + 9, tags=[['seq', '6']]),
    }


CARRIED = ['ours', 'announcement']


class TestWhatALinkCarries:

    async def test_a_relay_that_answers_wider_than_it_was_asked_is_carried_only_as_far_as_the_ring_would(self, net, strfry):
        b, app = await publisher(net, strfry, withheld=lambda stream: stream == 'secret')
        held = kept_events(net, b)
        strfry.leaky = True
        strfry.events += list(held.values())
        app.send(['REQ', 'f', {}])
        await until(lambda: app.kinds('EOSE'))
        assert sorted(app.ids()) == sorted(held[k]['id'] for k in CARRIED)

    @pytest.mark.parametrize('why', [
        "a stranger's", "Ingest's", 'our relay list', 'our setup message', "a buyer's delivery of a paid stream",
        "a private stream's", 'one with no stream'])
    async def test_each_of_these_alone_is_not_carried(self, net, strfry, why):
        b, app = await publisher(net, strfry, withheld=lambda stream: stream == 'secret')
        held = kept_events(net, b)
        strfry.leaky = True
        strfry.events += [held['ours'], held[why]]
        app.send(['REQ', 'f', {}])
        await until(lambda: app.kinds('EOSE'))
        assert app.ids() == [held['ours']['id']]

    @pytest.mark.parametrize('bad', [
        {'kind': 10002}, {'kind': 1}, {'id': 5}, {'id': None}, {'created_at': '1'}, {'created_at': None}, {'created_at': True}])
    async def test_an_event_of_ours_of_a_stream_that_is_not_well_formed_is_not_carried(self, net, strfry, bad):
        """The kind, the id and created_at each alone: the event is ours, has a `d` tag and no `p` tag, and is otherwise whole."""
        b, app = await publisher(net, strfry)
        good = own(b, 's1', 1, T0 + 1)
        strfry.leaky = True
        strfry.events += [good, {**own(b, 's1', 2, T0 + 2), **bad}]
        app.send(['REQ', 'f', {}])
        await until(lambda: app.kinds('EOSE'))
        assert app.ids() == [good['id']]

    @pytest.mark.parametrize('tags', [None, 'dd', {'d': 's1'}, 5])
    async def test_an_event_whose_tags_are_not_a_list_is_not_carried(self, net, strfry, tags):
        """Not told over a link in any case (a `d` tag is read from a list), so the rule is held to directly: `record` keeps by it."""
        b, app = await publisher(net, strfry)
        good = own(b, 's1', 1, T0 + 1)
        assert direct.Direct._carried(b, good) is True
        assert direct.Direct._carried(b, {**good, 'tags': tags}) is False
        assert direct.Direct._carried(b, {k: v for k, v in good.items() if k != 'tags'}) is False

    async def test_the_ring_and_the_pipe_carry_the_same_events(self, net, strfry):
        """One rule: what `record` keeps is what `_carried` says, for each of these (what the pipe and the ring's answer both start
        from); `withheld` is the other half, and the next tests are about it."""
        b, app = await publisher(net, strfry, withheld=lambda stream: False)
        for k, e in kept_events(net, b).items():
            assert direct.Direct._carried(b, e) == (b._kept.get(e['id']) is not None or (b.record(e) or e['id'] in b._kept)), k

    @pytest.mark.parametrize('relay', [False, True])
    async def test_the_rings_answer_withholds_a_stream_that_is_private_now_history_and_live(self, net, strfry, relay):
        """The ring's old gap: a stream turned private keeps its last public value in the ring. Now the ring's answer holds it
        back as the pipe's does, with the relay on or off."""
        private = set()
        b, app = await publisher(net, strfry if relay else None, withheld=lambda stream: stream in private)
        old, other = own(b, 's1', 1, T0 + 1), own(b, 's2', 1, T0 + 2)
        b.record(old)
        b.record(other)
        private.add('s1')  # it was public when it was recorded
        app.send(['REQ', 'f', {'kinds': [34601]}])
        await until(lambda: app.kinds('EOSE'))
        assert app.ids() == [other['id']]
        b.record(own(b, 's1', 2, T0 + 3))  # and a new value of it is not pushed live
        b.record(own(b, 's2', 2, T0 + 4))
        await until(lambda: app.seqs() == [1, 2])
        await tick(0.1)
        assert app.ids()[0] == other['id'] and app.seqs() == [1, 2] and len(app.ids()) == 2

    async def test_the_rings_answer_does_not_carry_what_it_cannot_tell_is_public(self, net, strfry):
        def broken(stream):
            raise RuntimeError('the database is locked')
        b, app = await publisher(net, None, withheld=broken)
        b.record(own(b, 's1', 1, T0 + 1))
        app.send(['REQ', 'f', {}])
        await until(lambda: app.kinds('EOSE'))
        b.record(own(b, 's1', 2, T0 + 2))
        await tick(0.1)
        assert app.ids() == []

    async def test_the_rings_answer_does_not_carry_an_event_with_no_stream_though_the_ring_keeps_it(self, net, strfry):
        """There is no stream to ask `withheld` about: as with the pipe, it is not told."""
        b, app = await publisher(net, None, withheld=lambda stream: False)
        e = own(b, 'x', 6, T0 + 9, tags=[['seq', '6']])
        b.record(e)
        assert b.kept() == [e]
        app.send(['REQ', 'f', {}])
        await until(lambda: app.kinds('EOSE'))
        b.record(own(b, 'x', 7, T0 + 10, tags=[['seq', '7']]))
        await tick(0.1)
        assert app.ids() == []

    async def test_a_stream_is_asked_about_once_for_an_answer_and_away_from_the_loop(self, net, strfry):
        import threading
        asked = []

        def withheld(stream):
            asked.append((stream, threading.get_ident()))
            return False
        b, app = await publisher(net, strfry, withheld=withheld)
        for i in range(1, 6):
            b.record(own(b, 's1', i, T0 + i))
        app.send(['REQ', 'f', {'kinds': [34601]}])
        await until(lambda: app.kinds('EOSE'))
        assert len(app.ids()) == 5
        assert [a[0] for a in asked] == ['s1']  # five events of one stream: one question
        assert all(a[1] != threading.get_ident() for a in asked)  # a database read does not block the loop

    async def test_a_stream_that_is_private_now_is_not_carried_even_if_the_relay_still_holds_its_last_value(self, net, strfry):
        private = set()
        b, app = await publisher(net, strfry, withheld=lambda stream: stream in private)
        e = own(b, 's1', 1, T0 + 1)  # public when it was published, private since
        strfry.events += [e]
        app.send(['REQ', 'f', {'#d': ['s1']}])
        await until(lambda: app.kinds('EOSE'))
        assert app.ids() == [e['id']]
        private.add('s1')
        app.send(['REQ', 'g', {'#d': ['s1']}])
        await until(lambda: len(app.kinds('EOSE')) == 2)
        assert app.ids() == [e['id']]  # only the first time
        await strfry.push(own(b, 's1', 2, T0 + 2))  # and not live either
        await tick(0.1)
        assert app.ids() == [e['id']]

    async def test_if_it_cannot_be_told_whether_a_stream_is_private_it_is_not_carried(self, net, strfry):
        def broken(stream):
            raise RuntimeError('the database is locked')
        b, app = await publisher(net, strfry, withheld=broken)
        strfry.events += [own(b, 's1', 1, T0 + 1)]
        app.send(['REQ', 'f', {}])
        await until(lambda: app.kinds('EOSE'))
        assert app.ids() == []

    async def test_a_direct_without_a_private_check_carries_what_the_ring_does(self, net, strfry):
        b, app = await publisher(net, strfry)  # no `withheld`: the Direct's own tests, with nothing private
        e = own(b, 's1', 1, T0 + 1)
        strfry.events += [e]
        app.send(['REQ', 'f', {}])
        await until(lambda: app.kinds('EOSE'))
        assert app.ids() == [e['id']]


# ── 3. no relay, a relay that goes ───────────────────────────────────

class TestRelayStoppedOrDropping:

    async def test_with_the_relay_off_the_ring_answers_as_before_and_no_websocket_is_tried(self, net, strfry):
        up = {'on': False}
        b, app = await publisher(net, None, relay=lambda: strfry.url if up['on'] else None)
        e = own(b, 's1', 1, T0 + 1)
        b.record(e)
        strfry.events += [own(b, 's1', 8, T0 + 8)]
        app.send(['REQ', 'f', {'kinds': [34601]}])
        await until(lambda: app.kinds('EOSE'))
        assert app.ids() == [e['id']] and strfry.opened == 0

    async def test_with_the_relay_off_a_live_event_is_pushed_from_the_ring_as_before(self, net, strfry):
        b, app = await publisher(net, None)
        app.send(['REQ', 'f', {'kinds': [34601]}])
        await until(lambda: app.kinds('EOSE'))
        e = own(b, 's1', 1, T0 + 1)
        b.record(e)
        await until(lambda: app.ids() == [e['id']])

    async def test_a_relay_stopped_between_two_reqs_the_second_is_the_rings_alone(self, net, strfry):
        up = {'on': True}
        b, app = await publisher(net, strfry, relay=lambda: strfry.url if up['on'] else None)
        piped, ringed = own(b, 's1', 1, T0 + 1), own(b, 's1', 2, T0 + 2)
        strfry.events += [piped]
        b.record(ringed)
        app.send(['REQ', 'f', {'kinds': [34601]}])
        await until(lambda: app.kinds('EOSE'))
        assert app.ids() == [ringed['id'], piped['id']]  # the ring's, then the relay's
        await strfry.stop()
        up['on'] = False
        app.send(['REQ', 'g', {'kinds': [34601]}])
        await until(lambda: len(app.kinds('EOSE')) == 2)
        assert app.ids() == [ringed['id'], piped['id'], ringed['id']]

    @pytest.mark.parametrize('then', ['stopped', 'moved'])
    async def test_a_relay_that_stops_or_moves_ends_the_wait_of_a_subscription_that_was_on_it(self, net, strfry, then):
        other = await FakeRelay().start()
        try:
            at = {'url': strfry.url}
            b, app = await publisher(net, None, relay=lambda: at['url'])
            strfry.hold()  # never answers the EOSE
            r = own(b, 's1', 1, T0 + 1)
            b.record(r)
            app.send(['REQ', 'f', {'kinds': [34601]}])
            await until(lambda: app.ids() == [r['id']] and len(strfry.reqs()) == 1)
            assert app.kinds('EOSE') == []  # waiting on the relay
            at['url'] = None if then == 'stopped' else other.url
            app.send(['REQ', 'g', {'kinds': [34601]}])  # the next question to the relay's state: it has moved
            await until(lambda: 'f' in [m[1] for m in app.got if m[0] == 'EOSE'])
            await until(lambda: 'g' in [m[1] for m in app.got if m[0] == 'EOSE'])
        finally:
            await other.stop()

    async def test_a_relay_the_neuron_thinks_runs_but_that_refuses_the_connection_the_wait_ends_and_the_ring_answered(self, net, strfry):
        url = strfry.url
        await strfry.stop()  # nothing listens at that port now
        b, app = await publisher(net, None, relay=lambda: url)
        e = own(b, 's1', 1, T0 + 1)
        b.record(e)
        app.send(['REQ', 'f', {'kinds': [34601]}])
        await until(lambda: app.kinds('EOSE'))
        assert app.ids() == [e['id']] and app.got[-1] == ['EOSE', 'f']

    async def test_a_relay_that_takes_the_connection_and_never_answers_the_eose_comes_after_the_wait(self, net, strfry):
        async def mute(ws):
            await asyncio.sleep(30)
        server = await serve(mute, '127.0.0.1', 0, process_request=lambda c, r: None)
        port = server.sockets[0].getsockname()[1]
        try:
            b, app = await publisher(net, None, relay=lambda: f'ws://127.0.0.1:{port}', pipeS=0.3)
            e = own(b, 's1', 1, T0 + 1)
            b.record(e)
            app.send(['REQ', 'f', {'kinds': [34601]}])
            await until(lambda: app.ids() == [e['id']])  # the ring's answer does not wait
            await tick(0.1)
            assert app.kinds('EOSE') == []
            await until(lambda: app.kinds('EOSE'), seconds=3)  # the end does, pipeS
            assert app.ids() == [e['id']] and app.got[-1] == ['EOSE', 'f']
        finally:
            server.close(close_connections=True)

    async def test_the_relay_drops_in_the_middle_of_an_answer_the_drop_ends_the_wait_for_its_eose_and_nothing_more(self, net, strfry):
        b, app = await publisher(net, strfry)
        theirs = [own(b, 's1', 1, T0 + 1), own(b, 's1', 2, T0 + 2)]
        strfry.events += theirs
        strfry.dropAfter = 1  # its answer: the older event, then the connection is cut, no EOSE
        ring = own(b, 's1', 3, T0 + 3)
        b.record(ring)
        app.send(['REQ', 'f', {'kinds': [34601]}])
        await until(lambda: app.kinds('EOSE'))
        await tick(0.1)
        # the ring's answer was never re-sent: it was there all along; what the relay had said is not unsaid; one EOSE, last
        assert app.ids() == [ring['id'], theirs[0]['id']] and app.got[-1] == ['EOSE', 'f'] and len(app.kinds('EOSE')) == 1

    async def test_a_drop_ends_the_wait_of_every_subscription_that_was_waiting(self, net, strfry):
        b, app = await publisher(net, strfry)
        strfry.hold()  # never answers
        r = own(b, 's1', 1, T0 + 1)
        b.record(r)
        app.send(['REQ', 'f', {'kinds': [34601]}])
        app.send(['REQ', 'g', {'kinds': [34601]}])
        await until(lambda: len(strfry.reqs()) >= 1 and app.ids() == [r['id'], r['id']])
        assert app.kinds('EOSE') == []
        strfry.drop()
        await until(lambda: len(app.kinds('EOSE')) == 2)
        assert sorted(m[1] for m in app.got if m[0] == 'EOSE') == ['f', 'g']

    async def test_the_wait_ends_at_pipes_and_a_later_event_of_the_relay_is_carried_with_no_second_eose(self, net, strfry):
        b, app = await publisher(net, strfry, pipeS=0.15)
        strfry.hold()  # the relay answers when the wait has ended, not before
        r, h = own(b, 's1', 1, T0 + 1), own(b, 's1', 2, T0 + 2)
        b.record(r)
        strfry.events += [h]
        app.send(['REQ', 'f', {'kinds': [34601]}])
        await until(lambda: app.kinds('EOSE'), seconds=5)
        assert app.ids() == [r['id']]
        await strfry.release()
        await until(lambda: app.ids() == [r['id'], h['id']])
        await tick(0.1)
        assert app.kinds('EOSE') == ['EOSE']

    async def test_the_relay_drops_after_the_answer_a_later_event_is_pushed_from_the_ring(self, net, strfry):
        b, app = await publisher(net, strfry)
        app.send(['REQ', 'f', {'kinds': [34601], '#d': ['s1']}])
        await until(lambda: app.kinds('EOSE') and strfry.connections == 1)
        strfry.drop()
        await until(lambda: strfry.connections == 0)
        await tick(0.1)
        e = own(b, 's1', 1, T0 + 1)
        b.record(e)
        await until(lambda: app.ids() == [e['id']])
        assert app.kinds('EOSE') == ['EOSE']  # told once: the answer was over before the drop

    async def test_the_link_stays_open_when_the_relay_drops_and_the_next_req_tries_the_relay_again(self, net, strfry):
        b, app = await publisher(net, strfry)
        app.send(['REQ', 'f', {'kinds': [34601]}])
        await until(lambda: app.kinds('EOSE') and strfry.connections == 1)
        strfry.drop()
        # until the publisher has seen it, a REQ still goes on the dead pipe and the relay is not dialled again
        await until(lambda: all(link.pipe is None for link in b._incoming.values()))
        assert [x['state'] for x in b.incoming()] == ['open']
        e = own(b, 's1', 1, T0 + 1)
        strfry.events += [e]
        app.send(['REQ', 'g', {'kinds': [34601]}])
        await until(lambda: len(app.kinds('EOSE')) == 2)
        assert strfry.opened == 2 and app.ids() == [e['id']]

    async def test_the_relay_that_is_off_is_not_asked_the_neurons_state_again_for_each_frame(self, net, strfry):
        asked = []

        def relay():
            asked.append(1)
            return strfry.url
        b, app = await publisher(net, None, relay=relay)
        app.send(['REQ', 'f', {'kinds': [34601]}])
        await until(lambda: app.kinds('EOSE'))
        app.send(['CLOSE', 'f'])
        app.send(['EVENT', own(b, 's1', 1)])
        await until(lambda: any(m[0] == 'OK' for m in app.got))
        assert len(asked) == 1  # one for the REQ

    async def test_a_relay_function_that_raises_is_a_relay_that_is_off(self, net, strfry):
        def boom():
            raise RuntimeError('no manager')
        b, app = await publisher(net, None, relay=boom)
        e = own(b, 's1', 1, T0 + 1)
        b.record(e)
        app.send(['REQ', 'f', {'kinds': [34601]}])
        await until(lambda: app.kinds('EOSE'))
        assert app.ids() == [e['id']]

    async def test_a_direct_made_without_a_relay_is_what_it_was(self, net, strfry):
        a, b = net.party(), net.party()
        ch = await a.dial(b.key.pubkey)
        app = Follower(ch)
        await until(lambda: [x['state'] for x in b.incoming()] == ['open'])
        e = own(b, 's1', 1, T0 + 1)
        b.record(e)
        app.send(['REQ', 'f', {'kinds': [34601]}])
        await until(lambda: app.kinds('EOSE'))
        assert app.ids() == [e['id']]


# ── start.py: what _networkDirectInit hands the Direct ───────────────

class TestNeuronInit:
    """`relay` and `withheld` are the neuron's own, asked when a link needs them (lazy: the harness has no `localRelay`, and a bound
    attribute read in init would have left no Direct)."""

    async def test_the_direct_gets_the_relay_and_withheld_of_the_neuron_and_is_still_made(self, neuron):
        neuron._networkDirectInit()
        assert isinstance(neuron._direct, direct.Direct)  # not 'failed': init read no attribute the harness lacks
        assert neuron._directOff is None
        assert callable(neuron._direct.relay) and callable(neuron._direct.withheld)

    async def test_relay_follows_the_local_relay_manager_when_asked_not_when_made(self, neuron):
        neuron._networkDirectInit()
        neuron.localRelay = SimpleNamespace(local_url=lambda: 'ws://127.0.0.1:7777')  # set after init
        assert neuron._direct.relay() == 'ws://127.0.0.1:7777'
        neuron.localRelay = SimpleNamespace(local_url=lambda: None)
        assert neuron._direct.relay() is None

    async def test_withheld_is_the_network_dbs_private_publication(self, neuron):
        neuron._networkDirectInit()
        neuron.networkDB.add_publication('open-stream', privacy='public')
        neuron.networkDB.add_publication('closed-stream', privacy='private')
        assert neuron._direct.withheld('closed-stream') is True
        assert neuron._direct.withheld('open-stream') is False
        assert neuron._direct.withheld('never-heard-of') is False
        neuron.networkDB.add_publication('open-stream', privacy='private')  # turned private later
        assert neuron._direct.withheld('open-stream') is True
