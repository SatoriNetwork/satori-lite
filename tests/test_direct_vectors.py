"""Direct links across the pieces: the seams (a link replaced by a redial, the follow refresh while a link opens, the pipe behind
the bridge's loopback socket), each by a run or a test. Real aiortc over the loopback where the seam is the connection's."""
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
