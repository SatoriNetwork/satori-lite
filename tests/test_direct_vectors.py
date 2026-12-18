"""Direct links across the pieces: the seams (a link replaced by a redial, the follow refresh while a link opens, the pipe behind
the bridge's loopback socket with the real SatoriNostr as the follower), each by a run or a test. Real aiortc over the loopback where the seam is the connection's."""
import json

import pytest

pytest.importorskip('aiortc')
pytest.importorskip('nostr_sdk')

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

from satorilib.satori_nostr import SatoriNostr, SatoriNostrConfig  # noqa: E402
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


@pytest.fixture
async def real(peers, strfry):
    """`make(**limits)`: a follower as the neuron makes one for a link (`_networkLinkOpen`: a SatoriNostr of follow_public off on a
    real Bridge, dialing over real aiortc) and the publisher it follows, whose Direct has the relay `strfry` (a loopback websocket).
    Not started: `await r.go()` (the client's start() and a listener), so that the relay can hold what a test wants before the first REQ. `heard`: the
    observations the client yielded; `sent`: every frame the publisher sent down the link, in order."""
    made = []

    async def make(**limits):
        limits.setdefault('pipeS', 30)
        limits.setdefault('relay', lambda: strfry.url)
        follower, publisher = peers.party(), peers.party(**limits)
        sent = []
        original = publisher._reply

        def tap(link, msg):
            sent.append(msg)
            original(link, msg)
        publisher._reply = tap
        fromRelay, take = [], publisher._fromRelay

        def tapRelay(link, pipe, raw):
            fromRelay.append(json.loads(raw))
            take(link, pipe, raw)
        publisher._fromRelay = tapRelay
        bridge = await Bridge.open(publisher.key.pubkey, follower.dial)
        client = SatoriNostr(SatoriNostrConfig(keys=follower.key.secret, relay_urls=[bridge.url], follow_public=False))
        heard = []

        async def listen():
            async for o in client.observations():
                heard.append(o)
        r = SimpleNamespace(follower=follower, publisher=publisher, bridge=bridge, client=client, heard=heard, sent=sent, fromRelay=fromRelay,
                            task=None)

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
        await r.client.set_followed_streams([(you, 'pub'), (you, 'paid-to-me'), (you, 'paid-to-third')])
        await until(lambda: ['EOSE', 'satori-follow'] in r.sent, seconds=10)
        (follow,) = [q for q in strfry.reqs() if '#d' in q[2]]
        assert follow[2] == {'kinds': [34601], 'authors': [you], '#d': ['paid-to-me', 'paid-to-third', 'pub']}
        assert names(r.fromRelay, follows(strfry)) == ['pub', 'paid-to-me', 'paid-to-third', 'EOSE']
        await until(lambda: r.heard)
        await asyncio.sleep(0.3)
        assert [o.stream_name for o in r.heard] == ['pub'] and names(r.sent, 'satori-follow') == ['pub', 'EOSE']


class TestTheFollowRequestSentAgain:
    """On each follow change SatoriNostr closes `satori-follow` and asks for it again with the same id (nostr-sdk: CLOSE, REQ). Both
    go down the one websocket of the link to the relay, and what the relay sent for the first REQ may still be on its way: the
    follower must not be told it as the second's."""

    async def follow(self, r, *streams):
        await r.client.set_followed_streams([(r.publisher.key.pubkey, s) for s in streams])

    async def wait_for_reqs(self, strfry, n):
        await until(lambda: len(follows(strfry)) >= n, seconds=10)

    async def test_the_answer_to_the_first_request_that_comes_after_the_second_is_not_the_seconds(self, real, strfry):
        """The relay is slow with the first (a long history to scan): the follow changes meanwhile, and its answer to the first,
        EVENT and EOSE, comes after the publisher asked for the second."""
        r = await real()
        strfry.events += [obs(r.publisher, 'a', 1), obs(r.publisher, 'b', 2)]
        await r.go()
        strfry.delay = 1.5
        await self.follow(r, 'a')
        await self.wait_for_reqs(strfry, 1)
        strfry.delay = 0
        await self.follow(r, 'b')  # CLOSE, then REQ, held in the relay's socket behind the first's answer
        await until(lambda: names(r.fromRelay, follows(strfry)).count('EOSE') == 2, seconds=10)
        await asyncio.sleep(0.5)
        assert names(r.fromRelay, follows(strfry)) == ['a', 'EOSE', 'b', 'EOSE']  # what the relay sent, in its order
        assert names(r.sent, 'satori-follow') == ['b', 'EOSE']  # the follower is told the second's answer, once, in its order
        assert [o.stream_name for o in r.heard] == ['b']

    async def settled(self, r, strfry):
        """The follow is `a`, then `b`, each answered; the relay's id of the first request, which the follower no longer asks."""
        await r.go()
        await self.follow(r, 'a')
        await until(lambda: r.sent.count(['EOSE', 'satori-follow']) == 1, seconds=10)
        await self.follow(r, 'b')
        await until(lambda: r.sent.count(['EOSE', 'satori-follow']) == 2, seconds=10)
        return follows(strfry)[0]

    async def test_a_closed_the_relay_sends_late_for_the_first_does_not_end_the_seconds_part_of_the_relay(self, real, strfry):
        r = await real()
        first = await self.settled(r, strfry)
        await strfry.say('CLOSED', first, 'error: late')
        await asyncio.sleep(0.3)
        await strfry.push(obs(r.publisher, 'b', 5))  # the relay pushes one of the second's stream: still on the relay
        await until(lambda: [o.stream_name for o in r.heard] == ['b'], seconds=5)

    async def test_an_event_the_relay_sends_late_for_the_first_request_is_not_carried_on_the_second(self, real, strfry):
        r = await real()
        first = await self.settled(r, strfry)
        await strfry.say('EVENT', first, obs(r.publisher, 'a', 7))  # a late one of the first request's answer
        await asyncio.sleep(0.5)
        assert r.heard == []
