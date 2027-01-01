"""Direct links across the pieces: the seams (a link replaced by a redial, the follow refresh while a link opens, the pipe behind
the bridge's loopback socket with the real SatoriNostr as the follower), each by a run or a test. Real aiortc over the loopback where the seam is the connection's."""
import json

import pytest

pytest.importorskip('aiortc')
pytest.importorskip('nostr_sdk')
import aioice.ice  # noqa: E402

from tests.fake_direct import until  # noqa: E402
from tests.test_direct_pipe import strfry  # noqa: E402,F401  (a relay on a real loopback websocket)
from tests.test_direct_rtc import peers, stunPort  # noqa: E402,F401  (two parties over real aiortc, a STUN of the test's own)


class TestAReplacedLink:

    async def test_the_link_a_dialer_replaced_is_ended_whole_and_its_websocket_to_the_relay_with_it(self, peers, strfry):
        """nostr-sdk redials about 13 s after a drop the publisher may not have seen (a NAT rebinding, a neuron that restarted): a
        second offer from one key while its first link still stands. The first is replaced; what ran for it must not stay."""
        follower, publisher = peers.party(), peers.party(relay=lambda: strfry.url)
        first = await follower.dial(publisher.key.pubkey)
        first.send(json.dumps(['REQ', 'f', {'kinds': [34601]}]))
        await until(lambda: strfry.connections == 1)
        old = publisher._incoming[follower.key.pubkey]
        second = await follower.dial(publisher.key.pubkey)
        await until(lambda: publisher._incoming[follower.key.pubkey] is not old and publisher._incoming[follower.key.pubkey].state == 'open')
        await until(lambda: old.state == 'closed')  # its worker, its timers, its websocket to the relay are stopped (_stopLink)
        assert old.pipe is None
        await until(lambda: strfry.connections == 0)
        assert second.readyState == 'open'


# ── the follow refresh while a link opens ──────────────────────────────

import asyncio  # noqa: E402

from tests.test_direct_links import dial_pass, dialer, follow, keys, neuron, pub, relay, rtc, streams  # noqa: E402,F401
from tests.test_network_pipeline import harness  # noqa: E402,F401


class TestAFollowRefreshWhileALinkOpens:

    async def test_a_stream_followed_while_the_link_starts_is_followed_on_it_once_it_is_up(self, neuron, dialer):
        """`_networkRefreshFollowed` finds the link's client the moment it is made, before its start() returns: satorilib's
        set_followed_streams refuses a client that is not running. The open then applies the set it read at the pass's start."""
        follow(neuron, pub(1), 'a')
        neuron._networkClients = {'ws://a': relay(pub(1))}
        gate, applied = asyncio.Event(), []

        async def hold(client):
            await gate.wait()

        async def like_satorilibs(client):  # set_followed_streams: 'Client not running' until start() has returned
            if not client.running:
                raise RuntimeError('Client not running')
            applied.append(client.follows[-1])
        dialer.starting[pub(1)] = hold
        dialer.following[pub(1)] = like_satorilibs
        opening = asyncio.ensure_future(dial_pass(neuron))
        await until(lambda: dialer.made)
        follow(neuron, pub(1), 'b')  # the user subscribes while the link starts
        await neuron._networkRefreshFollowed()
        gate.set()
        await opening
        assert applied and applied[-1] == streams(pub(1), 'a', 'b')


# ── the strfry pipe behind the bridge, with the real SatoriNostr as the follower ───────────────────────────────────

import time  # noqa: E402
from types import SimpleNamespace  # noqa: E402

from satorilib.satori_nostr import LinkFrames, SatoriNostr, SatoriNostrConfig  # noqa: E402
from satorineuron import direct  # noqa: E402
from satorineuron.direct_bridge import Bridge  # noqa: E402

AT = int(time.time())


def obs(party, stream, seq, to=None, at=None):
    """An observation `party` signed, really (the follower's nostr-sdk checks the signature): `to` makes it a delivery addressed to
    that pubkey (a p tag), as a paid stream's is."""
    at = AT + seq if at is None else at
    tags = [['d', stream], ['stream', stream], ['seq', str(seq)], ['satori', 'observation']] + ([['p', to]] if to else [])
    return direct.signEvent({'created_at': at, 'kind': direct.KIND_DATASTREAM_DATA, 'tags': tags, 'content': json.dumps(
        {'stream_name': stream, 'timestamp': at, 'value': f'{stream}-{seq}', 'seq_num': seq})}, party.key.secret)


def tapped(publisher, sentBy=None, fromRelayBy=None):
    """The Direct, with what it sends down each link (`sentBy`: follower -> frames) and what the relay sends it for each
    (`fromRelayBy`) kept as it goes."""
    publisher.sentBy, publisher.fromRelayBy = ({} if sentBy is None else sentBy), ({} if fromRelayBy is None else fromRelayBy)
    original, take = publisher._reply, publisher._fromRelay

    def tap(link, msg):
        publisher.sentBy.setdefault(link.peer, []).append(msg)
        original(link, msg)
    publisher._reply = tap

    def tapRelay(link, pipe, raw):
        publisher.fromRelayBy.setdefault(link.peer, []).append(json.loads(raw))
        take(link, pipe, raw)
    publisher._fromRelay = tapRelay
    return publisher


@pytest.fixture
async def real(peers, strfry):
    """`make(**limits)`: a follower as the neuron makes one for a link (`_networkLinkOpen`: a SatoriNostr of follow_public off on a
    real Bridge, dialing over real aiortc) and the publisher it follows, whose Direct has the relay `strfry` (a loopback websocket).
    `make(publisher=r.publisher)`: another follower of the same publisher; `make(publisher=r.publisher, key=r.follower.key)`: the
    same follower after its neuron restarted (its key is kept, all else is new). Not started: `await r.go()` (the client's start() and a
    listener), so that the relay can hold what a test wants before the first REQ. `heard`: the observations the client yielded;
    `sent`: every frame the publisher sent down this follower's link, in order; `fromRelay`: every frame the relay sent the
    publisher for this follower's link."""
    made = []

    async def make(publisher=None, key=None, **limits):
        follower = peers.party(key=key)
        if publisher is None:
            limits.setdefault('pipeS', 30)
            limits.setdefault('relay', lambda: strfry.url)
            publisher = tapped(peers.party(**limits))
            publisher.limits = limits
        sent = publisher.sentBy.setdefault(follower.key.pubkey, [])
        fromRelay = publisher.fromRelayBy.setdefault(follower.key.pubkey, [])
        frames = LinkFrames('test')
        bridge = await Bridge.open(publisher.key.pubkey, follower.dial, passes=frames)
        client = SatoriNostr(SatoriNostrConfig(keys=follower.key.secret, relay_urls=[bridge.url], follow_public=False, link=True))
        heard = []

        async def listen():
            async for o in client.observations():
                heard.append(o)
        r = SimpleNamespace(follower=follower, publisher=publisher, bridge=bridge, client=client, heard=heard, sent=sent, fromRelay=fromRelay,
                            frames=frames, task=None)

        async def go():
            await client.start()
            r.task = asyncio.ensure_future(listen())  # observations() needs a client that runs
        r.go = go
        made.append(r)
        return r
    yield make
    for r in made:
        if r.task is not None:
            r.task.cancel()
            await asyncio.gather(r.task, return_exceptions=True)
        try:
            await r.client.stop()
        except Exception:
            pass
        await r.bridge.close()


def says(r, name):
    return [m for m in r.sent if m[0] == name]


def names(frames, ids=None):
    """What a frame list says: an event's stream, else the frame's type; of the subscriptions `ids` if given."""
    return [m[2]['tags'][0][1] if m[0] == 'EVENT' else m[0] for m in frames if ids is None or m[1] in ids]


def follows(strfry):
    """The relay's ids of the REQs that follow streams (the personal one asks for `#p`, these for `#d`)."""
    return [q[1] for q in strfry.reqs() if '#d' in q[2]]


class TestWhatTheLinksRulePasses:
    """A follower's bridge passes its client what an honest link sends and nothing else (satorilib's LinkFrames)."""

    async def signed(self, r, value, tags=()):
        """An observation of stream `a` with `value` and `tags` beside ours, signed by the publisher, its text not escaped."""
        e = direct.signEvent({'created_at': AT, 'kind': direct.KIND_DATASTREAM_DATA,
                              'tags': [['d', 'a'], ['stream', 'a'], ['seq', '1'], ['satori', 'observation'], *tags],
                              'content': json.dumps({'stream_name': 'a', 'timestamp': AT, 'value': value, 'seq_num': 1},
                                                    ensure_ascii=False)}, r.publisher.key.secret)
        r.publisher.record(e)
        await r.go()
        await r.client.set_followed_streams([(r.publisher.key.pubkey, 'a')])
        return e

    async def test_an_event_of_non_ascii_near_the_readers_24_kib_comes_whole(self, real, strfry):
        r = await real(relay=lambda: None)
        e = await self.signed(r, 'é' * 11_800)
        assert 23 * 1024 < len(json.dumps(e, separators=(',', ':'), ensure_ascii=False).encode()) <= 24 * 1024

        await until(lambda: r.heard, seconds=10)

        assert [o.observation.value for o in r.heard] == ['é' * 11_800] and r.frames.dropped == 0

    async def test_an_event_whose_tags_hold_more_values_than_ours_ever_do_does_not_reach_the_client(self, real, strfry):
        r = await real(relay=lambda: None)
        await self.signed(r, 'x', tags=[['t'] * 121])  # 129 in all

        await until(lambda: r.frames.dropped == 1, seconds=10)
        await until(lambda: says(r, 'EOSE'))
        await asyncio.sleep(0.3)

        assert r.heard == []

    async def test_a_subscription_id_holding_half_a_surrogate_pair_is_answered(self, peers, strfry):
        follower, publisher = peers.party(), peers.party()
        channel = await follower.dial(publisher.key.pubkey)
        got = []
        channel.on('message', got.append)

        channel.send(json.dumps(['REQ', 'f\ud800', {'kinds': [34601]}]))

        await until(lambda: got, seconds=10)
        assert [json.loads(m) for m in got] == [['EOSE', 'f\ud800']]


class TestThePersonalFilter:
    """SatoriNostr.start() asks the relay for what is addressed to it: kinds 34601 and three more, `#p` the follower, no author.
    narrow() makes the author the publisher and the kinds the two a link carries, and pipes it. A link carries no event addressed
    to anyone (a paid delivery has a p tag), so what the relay holds for the follower is not carried: it has it from its own relays."""

    async def test_the_relay_is_asked_for_ours_addressed_to_the_follower_and_what_it_sends_is_not_carried(self, real, strfry):
        r = await real()
        me, you, third = r.follower.key.pubkey, r.publisher.key.pubkey, 'ab' * 32
        strfry.events += [obs(r.publisher, 'pub', 1), obs(r.publisher, 'paid-to-me', 2, to=me), obs(r.publisher, 'paid-to-third', 3, to=third)]
        await r.go()
        await until(lambda: says(r, 'EOSE'), seconds=10)
        assert strfry.asked() == [[{'kinds': [34601], '#p': [me], 'authors': [you]}]]  # no other author, no other kind
        assert names(r.fromRelay) == ['paid-to-me', 'EOSE']  # the relay answered it: this is what the guard was given
        await asyncio.sleep(0.3)
        assert r.heard == [] and says(r, 'EOSE') == r.sent and len(r.sent) == 1

    async def test_a_relay_that_ignores_the_filter_gives_the_follower_nothing_addressed_to_anyone(self, real, strfry):
        r = await real()
        me, third = r.follower.key.pubkey, 'ab' * 32
        strfry.leaky = True
        strfry.events += [obs(r.publisher, 'pub', 1), obs(r.publisher, 'paid-to-me', 2, to=me), obs(r.publisher, 'paid-to-third', 3, to=third)]
        await r.go()
        await until(lambda: says(r, 'EOSE'), seconds=10)
        assert names(r.fromRelay) == ['pub', 'paid-to-me', 'paid-to-third', 'EOSE']
        await until(lambda: r.heard)
        await asyncio.sleep(0.3)
        assert [o.stream_name for o in r.heard] == ['pub'] and not any(o.paid for o in r.heard)

    async def test_with_streams_followed_the_relay_sends_the_paid_ones_too_and_the_follower_hears_only_the_public_one(self, real, strfry):
        r = await real()
        me, you, third = r.follower.key.pubkey, r.publisher.key.pubkey, 'ab' * 32
        strfry.events += [obs(r.publisher, 'pub', 1), obs(r.publisher, 'paid-to-me', 2, to=me), obs(r.publisher, 'paid-to-third', 3, to=third)]
        await r.go()
        asked = await follow_streams(r, 'pub', 'paid-to-me', 'paid-to-third')
        await until(lambda: ['EOSE', asked] in r.sent, seconds=10)
        (follow,) = [q for q in strfry.reqs() if '#d' in q[2]]
        assert follow[2] == {'kinds': [34601], 'authors': [you], '#d': ['paid-to-me', 'paid-to-third', 'pub']}
        assert names(r.fromRelay, follows(strfry)) == ['pub', 'paid-to-me', 'paid-to-third', 'EOSE']
        await until(lambda: r.heard)
        await asyncio.sleep(0.3)
        assert [o.stream_name for o in r.heard] == ['pub'] and names(r.sent, [asked]) == ['pub', 'EOSE']


@pytest.fixture(params=[False, True], ids=['a new id', 'the same id'])
def sameId(request):
    """How a follower names the request it asks again: SatoriNostr takes a new id each time; a neuron of an earlier release (and
    any other client of the wire) asks under the same one."""
    return request.param


class TestTheFollowRequestSentAgain:
    """On each follow change SatoriNostr closes the follow request and asks anew (nostr-sdk: CLOSE, REQ). Both go down the one
    websocket of the link to the relay, and what the relay sent for the first REQ may still be on its way: the follower must not
    be told it as the second's, under whichever id it asked."""

    async def wait_for_reqs(self, strfry, n):
        await until(lambda: len(follows(strfry)) >= n, seconds=10)

    async def test_the_answer_to_the_first_request_that_comes_after_the_second_is_not_the_seconds(self, real, strfry, sameId):
        """The relay is slow with the first (a long history to scan): the follow changes meanwhile, and its answer to the first,
        EVENT and EOSE, comes after the publisher asked for the second."""
        r = await real()
        strfry.events += [obs(r.publisher, 'a', 1), obs(r.publisher, 'b', 2)]
        await r.go()
        strfry.hold()  # the relay answers when the test lets it: after it has been asked for the second
        first = await follow_streams(r, 'a')
        await self.wait_for_reqs(strfry, 1)
        second = await follow_streams(r, 'b', sameId=sameId)  # CLOSE, then REQ, behind the first's answer
        assert (first == second) is sameId
        await self.wait_for_reqs(strfry, 2)
        await strfry.release()
        await until(lambda: names(r.fromRelay, follows(strfry)).count('EOSE') == 2, seconds=10)
        await asyncio.sleep(0.5)
        assert names(r.fromRelay, follows(strfry)) == ['a', 'EOSE', 'b', 'EOSE']  # what the relay sent, in its order
        assert names(r.sent, [first, second]) == ['b', 'EOSE']  # the follower is told the second's answer, once, in its order
        assert [m[1] for m in r.sent if m[1] in (first, second)] == [second, second]
        assert [o.stream_name for o in r.heard] == ['b']

    async def settled(self, r, strfry, sameId):
        """The follow is `a`, then `b`, each answered; the relay's id of the first request, which the follower no longer asks."""
        await r.go()
        first = await follow_streams(r, 'a')
        await until(lambda: r.sent.count(['EOSE', first]) == 1, seconds=10)
        second = await follow_streams(r, 'b', sameId=sameId)
        assert (first == second) is sameId
        await until(lambda: r.sent.count(['EOSE', second]) == (2 if sameId else 1), seconds=10)
        return follows(strfry)[0]

    async def test_a_closed_the_relay_sends_late_for_the_first_does_not_end_the_seconds_part_of_the_relay(self, real, strfry, sameId):
        r = await real()
        first = await self.settled(r, strfry, sameId)
        await strfry.say('CLOSED', first, 'error: late')
        await asyncio.sleep(0.3)
        await strfry.push(obs(r.publisher, 'b', 5))  # the relay pushes one of the second's stream: still on the relay
        await until(lambda: [o.stream_name for o in r.heard] == ['b'], seconds=5)

    async def test_an_event_the_relay_sends_late_for_the_first_request_is_not_carried_on_the_second(self, real, strfry, sameId):
        r = await real()
        first = await self.settled(r, strfry, sameId)
        await strfry.say('EVENT', first, obs(r.publisher, 'a', 7))  # a late one of the first request's answer
        await asyncio.sleep(0.5)
        assert r.heard == []


# ── two followers of one publisher: seam 4 ──────────────────────────────

async def follow_streams(r, *streams, sameId=False):
    """The follower follows these streams of the publisher's; the id its client asks for them under. `sameId`: the one it
    asked under before."""
    if sameId:
        r.client._follows -= 1  # satorilib numbers its follow requests: this one takes the last one's number
    await r.client.set_followed_streams([(r.publisher.key.pubkey, s) for s in streams])
    return r.client._follow_id


def streams_heard(r):
    return [o.stream_name for o in r.heard]


class TestTwoFollowersOfOnePublisher:
    """Two neurons linked to one publisher at once: each its own link, its own websocket to the relay, its own relay ids (`rid`
    counts per link, so both ask the relay for `1`, `2`, ... on websockets of their own)."""

    async def two(self, real, strfry, held=('a', 'b', 'c')):
        a = await real()
        b = await real(publisher=a.publisher)
        strfry.events += [obs(a.publisher, s, i + 1) for i, s in enumerate(held)]
        await a.go()
        await until(lambda: strfry.connections == 1, seconds=10)  # a's link is the first websocket the relay has: strfry.say(to=0)
        await b.go()
        await until(lambda: strfry.connections == 2, seconds=10)
        return a, b

    async def test_each_follower_hears_its_own_streams_over_a_link_pipe_and_ids_of_its_own(self, real, strfry):
        a, b = await self.two(real, strfry)
        ofA = await follow_streams(a, 'a')
        ofB = await follow_streams(b, 'b', 'c')
        await until(lambda: a.sent.count(['EOSE', ofA]) == 1 and b.sent.count(['EOSE', ofB]) == 1, seconds=10)
        await until(lambda: len(b.heard) == 2)
        await asyncio.sleep(0.3)
        assert streams_heard(a) == ['a'] and streams_heard(b) == ['b', 'c']
        assert names(a.sent, [ofA]) == ['a', 'EOSE'] and names(b.sent, [ofB]) == ['b', 'c', 'EOSE']
        la, lb = a.publisher._incoming[a.follower.key.pubkey], b.publisher._incoming[b.follower.key.pubkey]
        assert la is not lb and la.pipe is not None and lb.pipe is not None and la.pipe is not lb.pipe
        assert strfry.connections == 2  # a websocket each
        assert sorted(q[1] for q in strfry.reqs()) == ['1', '1', '2', '2'] and la.rids == lb.rids == 2  # each link counts its own

    async def test_what_is_published_while_both_are_linked_goes_to_the_follower_that_follows_it(self, real, strfry):
        a, b = await self.two(real, strfry)
        ofA = await follow_streams(a, 'a')
        ofB = await follow_streams(b, 'b', 'c')
        await until(lambda: a.sent.count(['EOSE', ofA]) == 1 and b.sent.count(['EOSE', ofB]) == 1, seconds=10)
        await until(lambda: len(b.heard) == 2)
        pub = a.publisher
        pub.record(obs(pub, 'a', 11))  # the ring pushes it to the links that asked
        pub.record(obs(pub, 'c', 12))
        await strfry.push(obs(pub, 'b', 13))  # the relay pushes it to the websockets that asked
        await strfry.push(obs(pub, 'a', 14))
        await until(lambda: len(a.heard) == 3 and len(b.heard) == 4, seconds=10)
        await asyncio.sleep(0.3)
        assert streams_heard(a) == ['a', 'a', 'a'] and sorted(streams_heard(b)) == ['b', 'b', 'c', 'c']

    async def test_both_changing_what_they_follow_while_the_relay_is_slow_each_hears_only_its_second_request(self, real, strfry, sameId):
        """The first requests' answers, EVENT and EOSE, come after both second requests are asked: on ids that are the same count
        on two links (`2` and `3` each), nothing the relay sent for one link's first request is told as its second's, or the other's."""
        a, b = await self.two(real, strfry)
        strfry.hold()  # the relay answers when the test lets it: after both second requests have reached it
        firstA = await follow_streams(a, 'a')
        firstB = await follow_streams(b, 'b')
        await until(lambda: len(follows(strfry)) == 2, seconds=10)
        secondA, secondB = await asyncio.gather(  # CLOSE then REQ, behind the first's answer
            follow_streams(a, 'c', sameId=sameId), follow_streams(b, 'a', sameId=sameId))
        assert (firstA == secondA) is sameId and (firstB == secondB) is sameId
        await until(lambda: len(follows(strfry)) == 4, seconds=10)
        await strfry.release()  # the answers to the first requests, EVENT and EOSE, then the second's
        await until(lambda: ['EOSE', secondA] in a.sent and ['EOSE', secondB] in b.sent, seconds=10)
        await asyncio.sleep(0.5)
        assert names(a.sent, [firstA, secondA]) == ['c', 'EOSE'] and names(b.sent, [firstB, secondB]) == ['a', 'EOSE']
        assert [m[1] for m in a.sent if m[1] in (firstA, secondA)] == [secondA] * 2
        assert [m[1] for m in b.sent if m[1] in (firstB, secondB)] == [secondB] * 2
        assert streams_heard(a) == ['c'] and streams_heard(b) == ['a']

    async def test_a_frame_the_relay_sends_under_an_id_only_the_other_link_made_is_told_to_no_one(self, real, strfry):
        """b asks again twice (its relay ids go to `4`), a once (`2`). The relay says `4` on a's websocket and `2` on b's (a's id, b's
        closed one), as a relay of another connection's would not: neither follower is told it; `4` on b's websocket is b's."""
        a, b = await self.two(real, strfry)
        ofA = await follow_streams(a, 'a')
        for s in ('b', 'c', 'b'):
            ofB = await follow_streams(b, s)
        await until(lambda: len(follows(strfry)) == 4, seconds=10)
        await until(lambda: a.sent.count(['EOSE', ofA]) == 1 and ['EOSE', ofB] in b.sent, seconds=10)
        await asyncio.sleep(0.3)
        la, lb = a.publisher._incoming[a.follower.key.pubkey], b.publisher._incoming[b.follower.key.pubkey]
        assert la.subs[ofA].rid == '2' and lb.subs[ofB].rid == '4'
        assert len(la.subs) == len(lb.subs) == 2  # what is addressed to it, and the follow it asks now: each before was closed
        before = (list(a.sent), list(b.sent))
        stray = obs(a.publisher, 'zz', 21)
        await strfry.say('EVENT', '4', stray, to=0)  # a's websocket
        await strfry.say('CLOSED', '4', 'error: not yours', to=0)
        await strfry.say('EOSE', '4', to=0)
        await strfry.say('EVENT', '2', stray, to=1)  # b's websocket
        await strfry.say('CLOSED', '2', 'error: not yours', to=1)
        await asyncio.sleep(0.4)
        assert (a.sent, b.sent) == before
        assert la.subs[ofA].pipe is la.pipe and lb.subs[ofB].pipe is lb.pipe  # no one's part of the relay ended
        await strfry.say('EVENT', '4', stray, to=1)  # b's own id
        await until(lambda: 'zz' in streams_heard(b), seconds=5)
        assert 'zz' not in streams_heard(a)

    async def test_one_follower_going_away_leaves_the_others_link_pipe_and_follow_as_they_were(self, real, strfry):
        a, b = await self.two(real, strfry)
        await follow_streams(a, 'a')
        await follow_streams(b, 'b')
        await until(lambda: streams_heard(a) == ['a'] and streams_heard(b) == ['b'], seconds=10)
        await b.bridge.close()  # b's link is ended
        await until(lambda: strfry.connections == 1 and list(a.publisher._incoming) == [a.follower.key.pubkey], seconds=10)
        await strfry.push(obs(a.publisher, 'a', 31))
        await until(lambda: streams_heard(a) == ['a', 'a'], seconds=10)
        assert streams_heard(b) == ['b'] and a.publisher._incoming[a.follower.key.pubkey].state == 'open'


# ── two dials of one follower: seam 4 ──────────────────────────────────

from tests.test_direct import clock, net, own, tick  # noqa: E402,F401  (parties over fake peer connections; their rtc is the one imported above)


class TestTwoDialsOfOneFollower:
    """The bridge ends the dial in flight when nostr-sdk's next socket comes, and dials again: the publisher is offered a link twice
    by one key, a moment apart, and keeps the second (its `_incoming[peer]`)."""

    async def test_a_late_answer_to_a_dial_the_follower_ended_does_not_replace_the_link_of_the_dial_after_it(self, net, rtc):
        """The publisher's ICE gathering for the first offer takes longer than for the second's (a TURN allocation that times out):
        the first is answered last. The follower has ended that dial: it is not the link it has, and it must not close it."""
        a, b = net.party(), net.party(gatherMs=60_000)  # a limit the test's own release comes before
        rtc.holding = {'pc2'}  # the publisher's gathering for the first offer (its connection is the second made) ends when the test says
        first = asyncio.ensure_future(a.dial(b.key.pubkey))
        await until(lambda: rtc.held)  # b has made its connection for the offer and is gathering
        first.cancel()  # the bridge's new socket ends the dial
        await asyncio.gather(first, return_exceptions=True)
        second = await a.dial(b.key.pubkey)
        await until(lambda: [x['state'] for x in b.incoming()] == ['open'])
        rtc.release()  # the first offer's gathering ends now
        await until(lambda: rtc.made[1].closed)  # and its answer is not sent: that offer stands down
        assert second.readyState == 'open'
        assert [(x['peer'], x['state']) for x in b.incoming()] == [(a.key.pubkey, 'open')]
        assert [pc.id for pc in rtc.made if not pc.closed] == ['pc3', 'pc4']  # the second dial's two ends; the first dial's are closed

    async def test_the_old_links_answer_that_is_still_coming_is_never_the_new_links_and_nothing_of_the_old_stays(self, peers, strfry):
        """nostr-sdk's next socket while the first still stands: the bridge ends the first and dials again, the publisher replaces
        the link. The relay is slow with the first socket's REQ (id `f`); the second asks `f` too, for another stream."""
        from websockets.asyncio.client import connect as wsconnect
        follower, publisher = peers.party(), peers.party(relay=lambda: strfry.url, pipeS=30)
        bridge = await Bridge.open(publisher.key.pubkey, follower.dial)
        one, two, tasks = [], [], []

        async def listen(ws, into):
            async for raw in ws:
                into.append(json.loads(raw))
        try:
            strfry.events += [obs(publisher, 'a', 1), obs(publisher, 'b', 2)]
            strfry.hold(1)  # the relay answers the first socket's REQ when the test lets it: after that socket is ended
            ws1 = await wsconnect(bridge.url)
            tasks.append(asyncio.ensure_future(listen(ws1, one)))
            await ws1.send(json.dumps(['REQ', 'f', {'kinds': [34601], '#d': ['a']}]))
            await until(lambda: len(strfry.reqs()) == 1, seconds=10)  # the link is up, the relay has the REQ and has not answered
            old = publisher._incoming[follower.key.pubkey]
            oldPipe = old.pipe
            assert oldPipe is not None and strfry.connections == 1
            ws2 = await wsconnect(bridge.url)  # the bridge ends the first socket, dials again; the publisher replaces the link
            tasks.append(asyncio.ensure_future(listen(ws2, two)))
            await ws2.send(json.dumps(['REQ', 'f', {'kinds': [34601], '#d': ['b']}]))
            await until(lambda: ['EOSE', 'f'] in two, seconds=10)
            await until(lambda: old.state == 'closed')
            await strfry.release()  # the old answer, now
            await asyncio.sleep(0.5)
            assert [(m[0], m[2]['tags'][0][1] if m[0] == 'EVENT' else None) for m in two] == [('EVENT', 'b'), ('EOSE', None)]
            assert one == []  # the first socket was told nothing: its answer was still on its way when it was ended
            new = publisher._incoming[follower.key.pubkey]
            assert new is not old and new.state == 'open' and [x['state'] for x in publisher.incoming()] == ['open']
            # the old link is ended whole: its websocket to the relay, its worker, its timers
            assert oldPipe.closed and old.pipe is None and old.runner is not None and old.runner.done()
            assert all(s.timer is None or s.timer.cancelled() for s in old.subs.values())
            assert strfry.connections == 1  # the new link's, not the old one's
            await ws2.close()
            await until(lambda: strfry.connections == 0 and publisher.incoming() == [], seconds=10)
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await bridge.close()

    async def test_a_frame_read_late_from_the_old_pipe_is_told_to_no_one_whichever_link_it_is_handed_to(self, net, strfry):
        """Both links asked the relay for `f` as `1`, each on its own websocket. What the old websocket delivered last, handed to the
        old link (it is closed) or, by a mistake, to the new one (its `1` is another websocket's), is not told to the new link."""
        a, b = net.party(), net.party(relay=lambda: strfry.url, pipeS=30)
        first = await a.dial(b.key.pubkey)
        first.on('message', lambda d: None)
        first.send(json.dumps(['REQ', 'f', {'kinds': [34601], '#d': ['a']}]))
        await until(lambda: len(strfry.reqs()) == 1)
        old = b._incoming[a.key.pubkey]
        oldPipe = old.pipe
        second = await a.dial(b.key.pubkey)
        got = []
        second.on('message', lambda d: got.append(json.loads(d)))
        await until(lambda: b._incoming[a.key.pubkey] is not old and b._incoming[a.key.pubkey].state == 'open')
        second.send(json.dumps(['REQ', 'f', {'kinds': [34601], '#d': ['b']}]))
        await until(lambda: ['EOSE', 'f'] in got)
        new = b._incoming[a.key.pubkey]
        assert new.subs['f'].rid == old.subs['f'].rid == '1' and new.subs['f'].pipe is not oldPipe
        got.clear()
        late = own(b, 'a', 9)
        for link in (old, new):
            for frame in (['EVENT', '1', late], ['EOSE', '1'], ['CLOSED', '1', 'error: late']):
                b._fromRelay(link, oldPipe, json.dumps(frame))
        await tick(0.2)
        assert got == []
        assert new.subs['f'].pipe is not None  # and its part of the relay was not ended by the CLOSED
        await strfry.push(own(b, 'b', 10))
        await until(lambda: [m[0] for m in got] == ['EVENT'] and got[0][2]['tags'][0][1] == 'b')


# ── a neuron restart with links up: seam 5 ──────────────────────────────

async def stop_publisher(peers, r):
    """The publisher's neuron stops: its Direct ends every link (`stop`, as the loop's finally does), and a setup message sent to it
    meanwhile reaches no one (the relays have no subscriber of its)."""
    r.publisher.stop()
    peers.parties.pop(r.publisher.key.pubkey)


def start_publisher(peers, r):
    """...and starts again: a new Direct of the same key and limits (a ring that is empty: it was in memory), its taps and r.sent as
    they were, r.publisher the new one."""
    old = r.publisher
    r.publisher = tapped(peers.party(key=old.key, **old.limits), old.sentBy, old.fromRelayBy)
    r.publisher.limits = old.limits
    return r.publisher


def closes_after(channel):
    """The seconds from now to the channel's close, once it has closed (a list that is empty until then): the time is the channel's
    own event's, so a test reads how long the channel stood and not whether it stood at a moment a slow box may have passed."""
    now, took = asyncio.get_running_loop().time, []
    start = now()
    channel.on('close', lambda: took.append(now() - start))
    return took


def ended_by_consent(took):
    """The channel closed, and not at the kill: consent expiry (six checks of 0.24 s at the least) ended it, which the test shortened
    (CONSENT_INTERVAL); nothing said, so until then the channel was open."""
    assert took and took[0] >= 1.0, took


async def kill_publisher(peers, r, channel):
    """The publisher's neuron is killed (`docker restart` is a hard kill): its sockets are gone and nothing was said (no DTLS alert,
    no SCTP abort), then everything it ran ends, as the process's end does. The follower can only find out by ICE consent (RFC 7675)
    expiring, which the test shortens (CONSENT_INTERVAL, below): until then its channel is open. Returns `closes_after(channel)`."""
    took = closes_after(channel)
    for link in list(r.publisher._incoming.values()):
        connection = link.pc._pc.sctp.transport.transport._connection
        connection._query_consent_task.cancel()  # a killed process runs nothing: left to run, it sends on the closed socket and dies of it, unread
        for protocol in connection._protocols:
            protocol.transport.close()
    await stop_publisher(peers, r)
    assert channel.readyState == 'open'
    return took


def channels_of(bridge):
    """The channels the bridge's dials made, in order (the follower's end of each link)."""
    made, dial = [], bridge._dial

    async def recording(peer):
        made.append(await dial(peer))
        return made[-1]
    bridge._dial = recording
    return made


class TestThePublisherRestarts:
    """Its Direct stops (each link closed: channel, pipe) or its neuron is killed (nothing said: the follower's connection ends by
    consent expiry), the follower's Bridge ends the socket, and nostr-sdk dials again about 13 s after. The new Direct has the relay,
    an empty ring and a link to make."""

    @pytest.mark.parametrize('how', ['stops', 'is killed'])
    async def test_the_follower_hears_what_the_relay_holds_and_what_comes_live_once_the_link_is_back(self, real, strfry, peers, monkeypatch, how):
        if how == 'is killed':
            monkeypatch.setattr(aioice.ice, 'CONSENT_INTERVAL', 0.3)
        r = await real()
        channels = channels_of(r.bridge)
        strfry.events += [obs(r.publisher, 'a', 1), obs(r.publisher, 'b', 2)]
        await r.go()
        await follow_streams(r, 'a', 'b')
        await until(lambda: sorted(streams_heard(r)) == ['a', 'b'], seconds=10)
        first = r.publisher._incoming[r.follower.key.pubkey]
        if how == 'stops':
            await stop_publisher(peers, r)
        else:
            took = await kill_publisher(peers, r, channels[0])
        await until(lambda: first.state == 'closed' and strfry.connections == 0, seconds=10)
        await until(lambda: channels[0].readyState == 'closed' and r.bridge.state == 'connecting' and not r.bridge._tasks, seconds=30)  # its end ends the socket
        if how == 'is killed':
            ended_by_consent(took)
        await until(lambda: all(pc.connectionState == 'closed' for pc in peers.pcs), seconds=10)  # and the follower's connection is closed
        strfry.events.append(obs(r.publisher, 'a', 3))  # published meanwhile: the relay holds it
        start_publisher(peers, r)
        await until(lambda: strfry.connections == 1 and len(r.heard) == 3, seconds=40)  # the redial is nostr-sdk's, about 13 s
        await strfry.push(obs(r.publisher, 'b', 4))
        await until(lambda: len(r.heard) == 4, seconds=10)
        await asyncio.sleep(0.5)
        assert sorted((o.stream_name, o.observation.seq_num) for o in r.heard) == [('a', 1), ('a', 3), ('b', 2), ('b', 4)]



REQ_ALL = json.dumps(['REQ', 'x', {'kinds': [34601]}])


class TestAClosedLinkServesNothing:
    """`stop()` ends a link (`_stopLink`: its worker, its timers, its websocket to the relay) and starts the connection's close, which
    aiortc runs in a task: until it ends, the channel is open, its message listener is on, and a REQ can still be read from it."""

    async def test_a_request_read_after_stop_makes_no_subscription_and_no_websocket_to_the_relay(self, peers, strfry):
        follower, publisher = peers.party(), peers.party(relay=lambda: strfry.url)
        await follower.dial(publisher.key.pubkey)
        await until(lambda: [x['state'] for x in publisher.incoming()] == ['open'])
        link = publisher._incoming[follower.key.pubkey]
        publisher.stop()
        assert link.state == 'closed' and link.channel.readyState == 'open'
        assert link.channel.listeners('message')  # the listener is still on: the test reaches onMessage
        link.channel.emit('message', REQ_ALL)  # what aiortc does for a packet that is read in that time
        assert link.pipe is None and link.subs == {}
        await asyncio.sleep(0.3)
        assert strfry.opened == 0 and link.runner is None

    async def test_one_the_follower_sends_while_the_close_is_late_opens_no_websocket_that_nothing_closes(self, peers, strfry):
        """The close held (the connection stays up, the channel never closes): the websocket the REQ made would be the link's alone and
        nothing would end it. With aiortc's own close it is ended when the channel closes, within a few turns of the loop."""
        follower, publisher = peers.party(), peers.party(relay=lambda: strfry.url)
        channel = await follower.dial(publisher.key.pubkey)
        await until(lambda: [x['state'] for x in publisher.incoming()] == ['open'])
        link = publisher._incoming[follower.key.pubkey]
        close = link.pc.close
        link.pc.close = lambda: None
        try:
            publisher.stop()
            channel.send(REQ_ALL)  # over the real connection, which is up
            await asyncio.sleep(0.5)
            assert link.state == 'closed' and link.channel.readyState == 'open'  # the REQ had its time to arrive
            assert link.pipe is None and link.subs == {}
            assert strfry.opened == 0 and strfry.connections == 0
        finally:
            del link.pc.close
            close()


# ── seam 5, the publisher is down when the follower dials ──────────────

from websockets.asyncio.client import connect as wsconnect  # noqa: E402


def a_publisher_that_is_down(peers):
    """The key of a neuron that is not running: a setup message sent to it reaches no one."""
    down = peers.party()
    peers.parties.pop(down.key.pubkey)
    return down.key


async def knock(bridge, to=10):
    """One socket of nostr-sdk's redial to the bridge, read to its end (the dial fails and the bridge closes it)."""
    ws = await wsconnect(bridge.url)
    await asyncio.wait_for(ws.wait_closed(), to)


class TestThePublisherIsDownWhileTheFollowerRedials:
    """nostr-sdk dials the bridge again about 13 s after each drop, and each socket makes one dial. A neuron that was restarted (or is
    off) answers none: each dial fails after `answerMs`, and `maxFails` of them in a row end the bridge, once."""

    async def test_each_failed_dial_closes_its_connection_and_leaves_nothing_pending_and_the_bridge_is_ended_once(self, peers):
        follower = peers.party(answerMs=300)
        key = a_publisher_that_is_down(peers)
        drops, opens = [], []
        bridge = await Bridge.open(key.pubkey, follower.dial, onDrop=lambda: drops.append(1), onOpen=lambda: opens.append(1), maxFails=3)
        try:
            for n in range(1, 6):
                await knock(bridge)
                await until(lambda: len(peers.pcs) == n and all(pc.connectionState == 'closed' for pc in peers.pcs))  # one connection each, closed
                assert follower._pending == {} and bridge._tasks == set() and bridge.state == 'connecting'
                assert len(drops) == (1 if n >= 3 else 0)  # the third knock ends the bridge, and no later one does it again
            assert opens == [] and len([e for e in peers.sent if e['kind'] == direct.KIND_SIGNAL]) == 5  # an offer for each knock, no answer to any
        finally:
            await bridge.close()

    async def test_the_publisher_back_before_the_third_knock_opens_the_link_and_the_count_starts_again(self, peers):
        follower = peers.party(answerMs=300)
        key = a_publisher_that_is_down(peers)
        drops, opens = [], []
        bridge = await Bridge.open(key.pubkey, follower.dial, onDrop=lambda: drops.append(1), onOpen=lambda: opens.append(1), maxFails=3)
        try:
            await knock(bridge)
            await knock(bridge)
            assert drops == [] and opens == []
            publisher = peers.party(key=key)  # the neuron is back
            follower.answerMs = 8000
            ws = await wsconnect(bridge.url)
            await ws.send(REQ_ALL)
            assert json.loads(await asyncio.wait_for(ws.recv(), 10)) == ['EOSE', 'x']  # the link is up and serves
            assert opens == [1] and drops == [] and bridge.state == 'open'
            await ws.close()
            await until(lambda: bridge.state == 'connecting' and publisher.incoming() == [])
            peers.parties.pop(key.pubkey)  # down again
            publisher.stop()
            follower.answerMs = 300
            await knock(bridge)
            await knock(bridge)
            assert drops == []  # two in a row since the link that opened: not three
            await knock(bridge)
            assert drops == [1]
            assert follower._pending == {}
        finally:
            await bridge.close()


# ── seam 5, our relays are down while the follower redials ──

def a_router(party):
    """The party's relays as a router restart leaves them: while `.down` no relay takes a setup message of the party's (its publish
    counts 0, as `_networkSignal` does for relays that took none), else they all do."""
    taken = party._send
    router = SimpleNamespace(down=False)

    async def send(ev):
        return 0 if router.down else await taken(ev)
    party._send = send
    return router


def offers_of(peers, party):
    """The offers the party sent (to relays that took them)."""
    return [e for e in peers.sent if e['kind'] == direct.KIND_SIGNAL and e['pubkey'] == party.key.pubkey]


class TestOurRelaysAreDownWhileTheFollowerRedials:
    """A network outage of ours (a router restart of about two minutes): nostr-sdk dials the bridge again about 13 s after each drop,
    so a link that stood has about eight dials in it, and no relay of ours takes the offer of any. Nothing reaches the publisher, so
    nothing is the link's fault: the bridge goes on, and the link is up at the first dial after the relays are back."""

    async def test_no_dial_of_the_outage_ends_the_bridge_and_none_sends_an_offer(self, peers):
        follower, publisher = peers.party(answerMs=300), peers.party()
        router = a_router(follower)
        router.down = True
        drops, opens = [], []
        bridge = await Bridge.open(publisher.key.pubkey, follower.dial, onDrop=lambda: drops.append(1), onOpen=lambda: opens.append(1), maxFails=3)
        try:
            for n in range(1, 9):
                await knock(bridge)
                await until(lambda: len(peers.pcs) == n and all(pc.connectionState == 'closed' for pc in peers.pcs))  # one connection each, closed
                assert follower._pending == {} and bridge._tasks == set() and bridge.state == 'connecting'
                assert drops == [], n  # the third dial that no relay took does not end it, nor any after
            assert opens == [] and offers_of(peers, follower) == [] and publisher._offers == {}  # the publisher was asked nothing
        finally:
            await bridge.close()

    async def test_the_link_opens_at_the_first_dial_after_the_relays_are_back_with_one_offer_of_the_6_in_10_minutes(self, peers):
        follower, publisher = peers.party(answerMs=300), peers.party()
        router = a_router(follower)
        router.down = True
        drops, opens = [], []
        bridge = await Bridge.open(publisher.key.pubkey, follower.dial, onDrop=lambda: drops.append(1), onOpen=lambda: opens.append(1), maxFails=3)
        try:
            for _ in range(5):
                await knock(bridge)
            router.down = False
            follower.answerMs = 8000
            ws = await wsconnect(bridge.url)
            await ws.send(REQ_ALL)
            assert json.loads(await asyncio.wait_for(ws.recv(), 10)) == ['EOSE', 'x']  # the link is up and serves
            assert opens == [1] and drops == [] and bridge.state == 'open'
            assert len(offers_of(peers, follower)) == 1 and len(publisher._offers[follower.key.pubkey]) == 1  # the outage drew none
            await ws.close()
        finally:
            await bridge.close()

    async def test_a_publisher_that_is_down_is_given_up_at_its_third_failed_dial_whatever_the_outage_between(self, peers):
        """What a dead peer costs is as it was: an offer for each dial that a relay took, and the third ends the bridge. The dials of
        an outage between them are no offers and neither add to the count nor clear it."""
        follower = peers.party(answerMs=300)
        key = a_publisher_that_is_down(peers)
        router = a_router(follower)
        drops = []
        bridge = await Bridge.open(key.pubkey, follower.dial, onDrop=lambda: drops.append(1), maxFails=3)
        try:
            await knock(bridge)  # an offer, no answer: the first
            router.down = True
            for _ in range(4):
                await knock(bridge)
            router.down = False
            assert drops == [] and len(offers_of(peers, follower)) == 1
            await knock(bridge)  # the second
            assert drops == []
            router.down = True
            await knock(bridge)
            router.down = False
            assert drops == [] and len(offers_of(peers, follower)) == 2
            await knock(bridge)  # the third
            assert drops == [1] and len(offers_of(peers, follower)) == 3 <= 6
        finally:
            await bridge.close()


class TestOurIceServersAreMissingWhileTheFollowerRedials:
    """Central does not answer for us and the servers it gave are not held (a neuron that starts while Central is down, or an outage
    past the cached servers' ttl): the dial has no ice servers, makes no connection and sends nothing. As with relays that took
    nothing, the peer was never reached: the bridge goes on, and the link opens at the first dial after Central is back."""

    async def test_no_dial_without_ice_servers_ends_the_bridge_and_the_link_opens_at_the_first_dial_after_they_are_back(self, peers):
        later = [0]  # the follower's clock runs ahead by this: a failed ask of Central's servers is not made again for a minute
        follower, publisher = peers.party(answerMs=300, now=lambda: time.time() + later[0]), peers.party()
        central = SimpleNamespace(down=True)

        async def ice():
            if central.down:
                raise ConnectionError('Central does not answer')
            return await peers.ice()
        follower.central = lambda: SimpleNamespace(ice=ice)
        drops, opens = [], []
        bridge = await Bridge.open(publisher.key.pubkey, follower.dial, onDrop=lambda: drops.append(1), onOpen=lambda: opens.append(1), maxFails=3)
        try:
            for n in range(1, 9):
                await knock(bridge)
                assert drops == [], n  # the third dial that had no ice servers does not end it, nor any after
            assert opens == [] and peers.pcs == [] and offers_of(peers, follower) == [] and publisher._offers == {}  # nothing was made or sent
            central.down = False
            later[0] = 60  # the minute has gone by since the last failed ask
            follower.answerMs = 8000
            ws = await wsconnect(bridge.url)
            await ws.send(REQ_ALL)
            assert json.loads(await asyncio.wait_for(ws.recv(), 10)) == ['EOSE', 'x']  # the link is up and serves
            assert opens == [1] and drops == [] and bridge.state == 'open'
            assert len(offers_of(peers, follower)) == 1 and len(publisher._offers[follower.key.pubkey]) == 1  # one of the 6 in 10 minutes
            await ws.close()
        finally:
            await bridge.close()

    async def test_redials_every_10_s_for_5_minutes_ask_central_once_a_minute_not_at_each(self, peers):
        """The servers it had have run out, as the dials of a link do every 10 s or so while Central is down (a dial that never reached the
        peer is not counted, so the bridge goes on): each of the 30 asked Central, and at 8 links, every neuron, once Central is back, a herd."""
        follower, publisher = peers.party(answerMs=300), peers.party()
        later, asked = [0], []

        async def ice():
            asked.append(later[0])
            raise ConnectionError('Central does not answer')
        follower.central = lambda: SimpleNamespace(ice=ice)
        follower.now = lambda: time.time() + later[0]
        bridge = await Bridge.open(publisher.key.pubkey, follower.dial, onDrop=lambda: None, onOpen=lambda: None, maxFails=3)
        try:
            for step in range(30):
                later[0] = step * 10
                await knock(bridge)
            assert asked == [0, 60, 120, 180, 240]
            assert peers.pcs == [] and offers_of(peers, follower) == []
        finally:
            await bridge.close()


# ── seam 5, the follower restarts ──────────────────────────────────────

def tasks_now():
    """The asyncio tasks that have not ended."""
    return {t for t in asyncio.all_tasks() if not t.done()}


def timers_of(link):
    """The timers still waiting that were set for the link (a subscription's pipeS: `_enqueue(link, ...)`)."""
    return [h for h in asyncio.get_running_loop()._scheduled if not h.cancelled() and h._args and h._args[0] is link]


async def stop_follower(r):
    """The follower's neuron ends what it ran for the link: its listener, its client (nostr-sdk), its bridge (the socket, the dial
    and the channel, which it closes)."""
    r.task.cancel()
    await asyncio.gather(r.task, return_exceptions=True)
    await r.client.stop()
    await r.bridge.close()


async def kill_follower(r, channel, link):
    """The follower's neuron is killed: its sockets are gone and nothing was said (no DTLS alert, no SCTP abort), then everything it
    ran ends. The publisher can only find out by ICE consent (RFC 7675) expiring, which a test may shorten (CONSENT_INTERVAL): until
    then its link is open. Returns `closes_after(link.channel)`."""
    took = closes_after(link.channel)
    for protocol in channel.transport.transport.transport._connection._protocols:
        protocol.transport.close()
    await stop_follower(r)
    assert link.state == 'open' and link.channel.readyState == 'open'
    return took


async def is_ended_whole(r, link, pipe, strfry, before):
    """What the publisher keeps for a follower that is gone: nothing. Its link and the connection of it closed, the websocket to the
    relay (the relay has no connection of it), the worker, the timers, and no task left that the link made."""
    await until(lambda: link.state == 'closed' and link.channel.readyState == 'closed', seconds=30)
    assert link.pc.connectionState == 'closed'
    assert link.pipe is None and pipe.closed
    await until(lambda: strfry.connections == 0, seconds=15)
    assert link.runner is None or link.runner.done()
    assert timers_of(link) == [] and all(not sub.live for sub in link.subs.values())
    await until(lambda: pipe._task.done() and tasks_now() <= before, seconds=10)


class TestTheFollowerRestarts:
    """A Lite on a user's box restarts often and hard. Its Direct side and its Bridge are gone with it: the publisher must keep nothing
    for a link whose follower is gone, and the follower, back, must get its streams whole."""

    @pytest.mark.parametrize('how', ['stops', 'is killed'])
    async def test_the_publisher_keeps_nothing_for_a_follower_that_is_gone(self, real, strfry, peers, monkeypatch, how):
        if how == 'is killed':
            monkeypatch.setattr(aioice.ice, 'CONSENT_INTERVAL', 0.3)
        r = await real()
        channels = channels_of(r.bridge)
        strfry.events += [obs(r.publisher, 'a', 1), obs(r.publisher, 'b', 2)]
        before = tasks_now()
        await r.go()
        await follow_streams(r, 'a', 'b')
        await until(lambda: sorted(streams_heard(r)) == ['a', 'b'], seconds=10)
        link = r.publisher._incoming[r.follower.key.pubkey]
        pipe = link.pipe
        assert pipe is not None and strfry.connections == 1 and tasks_now() - before  # the link runs something for the follower
        if how == 'stops':
            await stop_follower(r)
        else:
            took = await kill_follower(r, channels[0], link)
        await is_ended_whole(r, link, pipe, strfry, before)
        assert r.publisher.incoming() == [] and r.publisher._incoming == {}
        if how == 'is killed':
            ended_by_consent(took)

    async def test_a_request_the_relay_has_not_answered_when_the_follower_is_killed_leaves_no_timer(self, real, strfry, peers, monkeypatch):
        monkeypatch.setattr(aioice.ice, 'CONSENT_INTERVAL', 0.3)
        r = await real()
        channels = channels_of(r.bridge)
        strfry.events += [obs(r.publisher, 'a', 1)]
        before = tasks_now()
        await r.go()
        await follow_streams(r, 'a')
        await until(lambda: streams_heard(r) == ['a'], seconds=10)
        link = r.publisher._incoming[r.follower.key.pubkey]
        pipe, asked = link.pipe, len(strfry.reqs())
        strfry.hold()  # the relay does not answer the next REQ: its subscription waits for the relay's EOSE, with a timer (pipeS)
        await follow_streams(r, 'a', 'b')
        await until(lambda: len(strfry.reqs()) > asked and timers_of(link), seconds=10)
        took = await kill_follower(r, channels[0], link)
        await is_ended_whole(r, link, pipe, strfry, before)
        ended_by_consent(took)

    async def test_a_follower_that_closes_only_its_channel_leaves_the_publisher_no_connection(self, peers, strfry):
        """Lite's own follower closes the connection with the channel (the dial's hook), which ends the publisher's by itself. One that
        does not (another client of the wire) leaves the publisher's connection up with nothing on it: `_gone` closes it."""
        follower, publisher = peers.party(), peers.party(relay=lambda: strfry.url)
        channel = await follower.dial(publisher.key.pubkey)
        channel.send(REQ_ALL)
        await until(lambda: strfry.connections == 1)
        link = publisher._incoming[follower.key.pubkey]
        channel.remove_all_listeners('close')  # the dial's `pc.close`
        assert [pc.connectionState for pc in peers.pcs] == ['connected', 'connected']
        channel.close()
        await until(lambda: link.state == 'closed' and publisher.incoming() == [])
        await until(lambda: link.pc.connectionState == 'closed' and strfry.connections == 0, seconds=10)

    @pytest.mark.parametrize('how', ['stops', 'is killed'])
    async def test_the_follower_back_is_a_fresh_link_and_hears_each_stream_once(self, real, strfry, peers, monkeypatch, how):
        """Its neuron restarted with the same key: a new client, a new bridge, a new dial. The old link is over (the follower's close, or
        consent expiry), so the new one is the first of its key again: its relay ids start from 1, the history is told again over it (from
        the relay: the ring is empty after a restart too), and what is published after comes live."""
        if how == 'is killed':
            monkeypatch.setattr(aioice.ice, 'CONSENT_INTERVAL', 0.3)
        r = await real()
        channels = channels_of(r.bridge)
        strfry.events += [obs(r.publisher, 'a', 1), obs(r.publisher, 'b', 2)]
        await r.go()
        await follow_streams(r, 'a', 'b')
        await until(lambda: sorted(streams_heard(r)) == ['a', 'b'], seconds=10)
        old = r.publisher._incoming[r.follower.key.pubkey]
        if how == 'stops':
            await stop_follower(r)
        else:
            took = await kill_follower(r, channels[0], old)
        await until(lambda: old.state == 'closed' and r.publisher.incoming() == [], seconds=30)
        if how == 'is killed':
            ended_by_consent(took)
        strfry.events.append(obs(r.publisher, 'a', 3))  # published while the follower was away: the relay holds it
        reqs, told = len(strfry.reqs()), len(r.sent)

        back = await real(publisher=r.publisher, key=r.follower.key)
        await back.go()
        await follow_streams(back, 'a', 'b')
        await until(lambda: len(back.heard) == 3, seconds=10)
        new = r.publisher._incoming[r.follower.key.pubkey]
        assert new is not old and new.n > old.n and new.state == 'open' and old.state == 'closed'
        ids = [q[1] for q in strfry.reqs()[reqs:]]
        assert ids and ids == [str(n) for n in range(1, new.rids + 1)] and strfry.connections == 1  # the relay's ids start from 1 again
        assert new.subs and not set(new.subs.values()) & set(old.subs.values())  # its subscriptions are its own, none of the old link's
        history = [(m[2]['tags'][0][1], m[2]['tags'][2][1]) for m in back.sent[told:] if m[0] == 'EVENT']
        assert sorted(history) == [('a', '1'), ('a', '3'), ('b', '2')]  # told again, whole
        await strfry.push(obs(r.publisher, 'b', 4))
        await until(lambda: len(back.heard) == 4, seconds=10)
        await asyncio.sleep(0.5)
        assert sorted((o.stream_name, o.observation.seq_num) for o in back.heard) == [('a', 1), ('a', 3), ('b', 2), ('b', 4)]  # each once

    async def test_the_follower_back_before_the_dead_links_consent_expires_replaces_it_whole(self, real, strfry, peers):
        """No shortened timer: the killed follower's link still stands (consent expires after about 30 s) when the new dial of its key
        comes. The new link replaces the old: the old one's connection, worker, timers and websocket to the relay are ended."""
        r = await real()
        channels = channels_of(r.bridge)
        strfry.events += [obs(r.publisher, 'a', 1), obs(r.publisher, 'b', 2)]
        before = tasks_now()
        await r.go()
        await follow_streams(r, 'a', 'b')
        await until(lambda: sorted(streams_heard(r)) == ['a', 'b'], seconds=10)
        old = r.publisher._incoming[r.follower.key.pubkey]
        oldPipe = old.pipe
        await kill_follower(r, channels[0], old)  # the publisher's link is still open, it knows nothing
        back = await real(publisher=r.publisher, key=r.follower.key)
        await back.go()
        await follow_streams(back, 'a', 'b')
        await until(lambda: len(back.heard) == 2, seconds=10)
        new = r.publisher._incoming[r.follower.key.pubkey]
        assert new is not old and new.state == 'open' and [x['state'] for x in r.publisher.incoming()] == ['open']
        await until(lambda: old.state == 'closed' and old.channel.readyState == 'closed', seconds=10)  # long before consent could have expired
        assert old.pc.connectionState == 'closed' and new.pc.connectionState != 'closed'
        assert old.pipe is None and oldPipe.closed and new.pipe is not None and new.pipe is not oldPipe
        assert old.runner is None or old.runner.done()
        assert timers_of(old) == [] and all(not sub.live for sub in old.subs.values())
        await until(lambda: oldPipe._task.done() and strfry.connections == 1, seconds=10)  # the new link's alone
        await strfry.push(obs(r.publisher, 'b', 3))
        await until(lambda: len(back.heard) == 3, seconds=10)
        await asyncio.sleep(0.5)
        assert sorted((o.stream_name, o.observation.seq_num) for o in back.heard) == [('a', 1), ('b', 2), ('b', 3)]
