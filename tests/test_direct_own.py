"""Direct links and own data's private streams: nothing private crosses a link.

A person's own data (web/own.py, `/api/own/log`; the derived streams made of Ingest's phone points) lives in private streams:
a publication row with privacy 'private', and for each its `_pred`. "Private" has one home, the row (`NetworkDB.is_private_publication`),
and two doors read it: `_networkSend` (what goes to a relay) and the Direct's `withheld` (what goes over a link, start.py's
`_networkDirectInit` wires it). This file runs the real thing on both: a real NetworkDB, the real route for a person's log, the
real `derived.create`, the real `_networkDirectInit`, `_networkSend` and `_networkPublishObservation`, and the neuron's relay
client is satorilib's own SatoriNostr, signing and calling the record hook as it does in `_networkConnect` (only its socket to
a relay is a stub that keeps what it is sent, and the local relay is the fake strfry of test_direct_pipe). A follower is a real
Direct of its own over fake peer connections, with the real crypto.

What each case asks of a Direct, for the ring (the neuron's own client published it), the pipe (the local relay holds it and the
ring does not: the neuron restarted) and both:
- a private stream's event, its `_pred`'s, a derived stream's and its `_pred`'s, one whose row is soft-deleted, one at a level
  this code does not know: not told, in the history of a REQ and live;
- another key's event, held by the relay: not told (nothing but our own is);
- a stream that was public when it was published and is private now: told while it was public, and not after;
- a stream with no publication row: told. The row is the one home, and no row says nothing was ever made private.
Each of them is asked beside a public stream that must be told, so that a test that sees nothing is not a test that is blind.

And the other door: for each private stream, `_networkSend` puts nothing on the relay path, the person's log puts nothing on it
or in the ring, and the announcements of a stream that is private are not made.
"""
import asyncio
import json
import time
from collections import Counter
from types import SimpleNamespace
from unittest import mock

import pytest

pytest.importorskip('aiortc')
pytest.importorskip('nostr_sdk')
from nostr_sdk import Keys  # noqa: E402

from satorilib.satori_nostr import SatoriNostr, SatoriNostrConfig  # noqa: E402
from satorilib.satori_nostr.models import DatastreamObservation  # noqa: E402
from satorineuron import derived, direct_rtc  # noqa: E402
from satorineuron.direct import KIND_DATASTREAM_ANNOUNCE, KIND_DATASTREAM_DATA, KIND_SIGNAL  # noqa: E402
from tests.fake_direct import until  # noqa: E402
from tests.test_direct import Clock, realnet, rtc, tick  # noqa: E402,F401  (fixtures: parties with the real crypto over fake peer connections)
from tests.test_direct_links import keys, neuron  # noqa: E402,F401  (the harness as a neuron with keys)
from tests.test_direct_pipe import Follower, strfry  # noqa: E402,F401  (a relay on a real loopback websocket)
from tests.test_network_pipeline import harness, make_metadata  # noqa: E402,F401
from tests.unit.test_own_routes import agent, app, bearer, browser, folder, token  # noqa: E402,F401  (the real routes, as the agent calls them)

RELAY = 'ws://r'
LOC = 'owntracks-ab-location'
KM = 'owntracks-ab-km-per-day'
INGEST = 'f' * 64
PUBLIC = 'pub'       # a public stream of ours: what must be told
GHOST = 'ghost'      # a stream of ours with no publication row
WAS = 'was-public'   # public when it was published, private after
GONE = 'gone'        # private, then deleted (a soft delete: the row stays)
CIRCLE = 'circle'    # a privacy level this code does not know
PRIVATE = ['lunch', 'lunch_pred', KM, KM + '_pred', GONE, CIRCLE]
TOLD = {PUBLIC, GHOST}  # what a follower may hear of all of them
WHERE = ['ring', 'pipe', 'both']


@pytest.fixture
def clock():
    return Clock(int(time.time()))


class Relay:
    """The socket a SatoriNostr client sends to: it keeps what it is sent. A setup message goes to the party it is for; everything
    else is a public event, which the local relay holds too (`holds`)."""

    def __init__(self, strfry, parties, tasks):
        self.strfry, self.parties, self.tasks = strfry, parties, tasks
        self.sent = []
        self.holds = True

    async def send_event(self, event):
        e = json.loads(event.as_json())
        if e['kind'] == KIND_SIGNAL:
            target = self.parties.get(next((t[1] for t in e['tags'] if t[0] == 'p'), None))
            if target:
                self.tasks.append(asyncio.ensure_future(target.onSignal(e)))
        else:
            self.sent.append(e)
            if self.holds:
                self.strfry.events.append(e)
                await self.strfry.push(e)
        return SimpleNamespace(success=True)


def client_of(keys, socket, **hooks):
    """satorilib's own client, as `_networkConnect` makes one, but for the socket."""
    client = SatoriNostr(SatoriNostrConfig(keys=keys.secret_key().to_hex(), relay_urls=[RELAY], follow_public=False, direct=True))
    client._running, client._client = True, socket
    if hooks:
        client.set_direct_hooks(**hooks)
    return client


class World:
    """A neuron with a real database, its Direct and its relay client, the local relay, and the agent's route."""

    def __init__(self, h, net, strfry, relay, client, agent, token):
        self.h, self.net, self.strfry, self.relay, self.client = h, net, strfry, relay, client
        self.agent, self.token = agent, token
        self.db = h.networkDB
        self.me = h.nostrPubkey
        self.seq = Counter()
        self.hooks = dict(on_signal=h._direct.onSignal, record=h._direct.record)

    # What the person does and what the neuron's own paths do ---------------------------------------------------------------

    async def log(self, stream, value):
        """The person's agent logs a value, through the real route (it runs on this loop, as the network client's does)."""
        r = await asyncio.to_thread(self.agent.post, '/api/own/log', json={'stream': stream, 'value': value},
                                    headers=bearer(self.token))
        assert r.status_code == 200, r.get_json()

    async def phone(self):
        """Ingest's phone points make the km a day, private, and the neuron publishes a day's value of it (the runner's call)."""
        self.db.subscribe({'stream_name': LOC, 'nostr_pubkey': INGEST, 'privacy': 'private'}, RELAY)
        derived.create(self.db, 'km_moved', [{'stream_name': LOC, 'provider_pubkey': INGEST}], self.me, KM)
        await self.h._networkPublishObservation(KM, 4.5, timestamp=int(time.time()), round_num=1)

    async def publish(self, stream):
        """The neuron publishes a public stream's next value by its own path."""
        self.seq[stream] += 1
        return await self.h._networkPublishObservation(stream, str(self.seq[stream]))

    def make_private(self, stream, level='private'):
        """What the routes do when a stream turns private (web/routes.py)."""
        self.db.add_publication(stream, privacy=level)
        self.db.cascade_privacy(stream, self.me, level)

    # What a relay client signs, whether or not the neuron's guard would have let it ----------------------------------------

    async def sign(self, stream, where='both', client=None, kind='value'):
        """satorilib's client signs and publishes `stream`'s next value (`kind` 'announcement' or 'tombstone': its announcement, or
        the one a stream turned private is taken down with) and so records it, as it does for what `_networkSend` lets through; here
        the guard is not asked. Where it ends up: 'ring' (the neuron's Direct has it, the local relay does not), 'pipe' (the relay
        holds it and the Direct does not: the neuron restarted), 'both'."""
        client = client or self.client
        self.relay.holds = where in ('pipe', 'both')
        if client is self.client:
            client.set_direct_hooks(**{**self.hooks, 'record': self.hooks['record'] if where in ('ring', 'both') else None})
        self.seq[stream] += 1
        obs = DatastreamObservation(stream_name=stream, timestamp=int(time.time()), value=self.seq[stream], seq_num=self.seq[stream])
        meta = make_metadata(stream, client.pubkey())
        if kind == 'value':
            return await client.publish_observation(obs, meta)
        return await client.announce_datastream(meta, deleted=kind == 'tombstone')

    # What a follower hears --------------------------------------------------------------------------------------------------

    async def follow(self):
        before = len(self.h._direct.incoming())
        ch = await self.net.party().dial(self.me)
        await until(lambda: len(self.h._direct.incoming()) == before + 1 and {x['state'] for x in self.h._direct.incoming()} == {'open'})
        return Follower(ch)

    @staticmethod
    def told(app, id_='f'):
        """What the follower was told on a subscription, by stream: (kind, stream), in order."""
        return [(m[2]['kind'], next(t[1] for t in m[2]['tags'] if t[0] == 'd')) for m in app.got if m[0] == 'EVENT' and m[1] == id_]

    async def ask(self, app, id_='f', filters=None):
        app.send(['REQ', id_, {} if filters is None else filters])
        await until(lambda: ['EOSE', id_] in app.got)


@pytest.fixture
async def world(neuron, keys, realnet, rtc, strfry, clock, monkeypatch, agent, token):  # noqa: F811
    """The neuron as start.py makes it: the Direct by the real `_networkDirectInit` (the seam is the fake peer connection), the
    local relay, one relay client of satorilib's, a database with a public stream of ours."""
    h = neuron
    monkeypatch.setattr(direct_rtc, 'seam', lambda relayOnly=False: {'RTCPeerConnection': rtc.RTCPeerConnection, 'now': clock,
                                                                    'gatherMs': 50})
    h.localRelay = SimpleNamespace(local_url=lambda: strfry.url)
    h.aiengine = None  # no engine: a prediction is the echo
    h.market = SimpleNamespace(listing=lambda stream: None, deliver=mock.AsyncMock(return_value=True))
    h._networkLoop = asyncio.get_running_loop()
    h._networkDirectInit()
    assert h._direct is not None and h._direct.supported and h._direct.withheld is not None
    realnet.parties[h.nostrPubkey] = h._direct
    relay = Relay(strfry, realnet.parties, realnet.tasks)
    client = client_of(keys, relay, on_signal=h._direct.onSignal, record=h._direct.record)
    h._networkClients = {RELAY: client}  # (the Direct's setup messages go out on it by `_networkSignal`, as in start.py)
    w = World(h, realnet, strfry, relay, client, agent, token)
    w.db.add_publication(PUBLIC)
    return w


async def built(w):
    """The streams a person's neuron has: the log's `lunch` and its `_pred` (the real route), the phone's km a day and its `_pred`,
    one that was private and was deleted, one at a level this code does not know, a public stream, and one that has no row."""
    await w.log('lunch', 12.5)
    await w.phone()
    w.db.add_publication(GONE, privacy='private')
    w.db.remove_publication(GONE)
    w.db.add_publication(CIRCLE, privacy='circle')
    rows = {p['stream_name']: p['privacy'] for p in w.db.get_all_publications()}
    assert rows == {PUBLIC: 'public', 'lunch': 'private', 'lunch_pred': 'private', KM: 'private', KM + '_pred': 'private',
                    GONE: 'private', CIRCLE: 'circle'}
    assert not any(p['stream_name'] == GHOST for p in w.db.get_all_publications())


# ── the person's log and the neuron's own paths put nothing private on the relay path ──────────────────────────────────

class TestTheNeuronSendsNone:

    async def test_the_persons_log_and_the_phones_km_leave_nothing_in_the_ring_or_on_a_relay_and_save_and_predict_in_the_neuron(self, world):
        w = world
        await built(w)
        assert w.relay.sent == [] and w.h._direct.kept() == [] and w.strfry.events == []
        assert w.h._networkUnsent == {}
        for stream in ('lunch', KM):
            assert [o['seq_num'] for o in w.db.get_observations(stream, w.me, 10)] == [1]
            assert len(w.db.get_predictions(stream, w.me)) == 1  # and its prediction, kept here, unpublished

    @pytest.mark.parametrize('stream', PRIVATE)
    async def test_networkSend_sends_none_of_a_private_stream(self, world, stream):
        """`_networkSend` is where a value for a relay goes: whatever asks (a value made while it was public, sent again)."""
        w = world
        await built(w)
        obs = DatastreamObservation(stream_name=stream, timestamp=int(time.time()), value='1', seq_num=9)
        assert await w.h._networkSend(obs, make_metadata(stream, w.me)) == 0
        assert w.relay.sent == [] and w.h._direct.kept() == []

    async def test_networkSend_of_a_public_stream_is_sent_and_recorded(self, world):
        """The control: the same call, the same client, a public stream."""
        w = world
        await built(w)
        obs = DatastreamObservation(stream_name=PUBLIC, timestamp=int(time.time()), value='1', seq_num=9)
        assert await w.h._networkSend(obs, make_metadata(PUBLIC, w.me)) == 1
        assert [e['tags'][0] for e in w.relay.sent] == [['d', PUBLIC]] and [_d(e) for e in w.h._direct.kept()] == [PUBLIC]

    async def test_a_value_that_waits_to_be_sent_again_is_not_sent_once_the_stream_is_private(self, world):
        w = world
        assert await w.publish(PUBLIC) == 1
        sent = len(w.relay.sent)
        obs = DatastreamObservation(stream_name=PUBLIC, timestamp=int(time.time()), value='2', seq_num=2)
        w.h._networkUnsent[PUBLIC] = (obs, make_metadata(PUBLIC, w.me))
        w.make_private(PUBLIC)
        await w.h._networkResendUnsent()
        assert len(w.relay.sent) == sent and w.h._networkUnsent == {}

    async def test_the_announcements_are_of_the_public_streams_only(self, world):
        w = world
        await built(w)
        await w.h._networkAnnouncePublications(RELAY)
        assert [(e['kind'], _d(e)) for e in w.relay.sent] == [(KIND_DATASTREAM_ANNOUNCE, PUBLIC)]

    async def test_a_stream_with_no_row_is_not_published_by_the_neuron_either(self, world):
        """`_networkPublishObservation` publishes the active publications only: no row, nothing sent."""
        w = world
        assert await w.h._networkPublishObservation(GHOST, '1') == 0
        assert w.relay.sent == []


# ── a link carries none of it ──────────────────────────────────────────────────────────────────────────────────────────

class TestALinkCarriesNone:

    @pytest.mark.parametrize('where', WHERE)
    async def test_of_all_of_them_the_follower_is_told_the_public_stream_and_the_one_with_no_row_and_none_else_history_and_live(self, world, where):
        w = world
        await built(w)
        for stream in [PUBLIC, GHOST, *PRIVATE]:
            await w.sign(stream, where)
        # another key's: a stranger's of our private stream's name and Ingest's private location stream, which the relay holds
        stranger, ingest = client_of(Keys.generate(), w.relay), client_of(Keys.generate(), w.relay)
        for client, stream in ((stranger, 'lunch'), (stranger, PUBLIC), (ingest, LOC)):
            await w.sign(stream, 'pipe', client=client)
        app = await w.follow()
        await w.ask(app)
        await tick(0.1)
        assert Counter(s for _, s in w.told(app)) == Counter(TOLD)  # history, each once (the ring's and the relay's copy are one)
        for stream in [PUBLIC, GHOST, *PRIVATE]:  # the next value of each, live
            await w.sign(stream, where)
        await w.sign(LOC, 'pipe', client=ingest)
        await until(lambda: Counter(s for _, s in w.told(app)) == Counter({PUBLIC: 2, GHOST: 2}))
        await tick(0.15)
        assert Counter(s for _, s in w.told(app)) == Counter({PUBLIC: 2, GHOST: 2})

    @pytest.mark.parametrize('where', WHERE)
    @pytest.mark.parametrize('stream', PRIVATE)
    async def test_each_private_stream_alone_is_not_told_beside_a_public_one(self, world, where, stream):
        """One at a time, so that a stream that is told is named by the test that fails."""
        w = world
        await built(w)
        await w.sign(stream, where)
        await w.sign(PUBLIC, where)
        app = await w.follow()
        await w.ask(app)
        assert w.told(app) == [(KIND_DATASTREAM_DATA, PUBLIC)]

    @pytest.mark.parametrize('where', WHERE)
    async def test_the_announcement_and_the_tombstone_of_a_private_stream_are_not_told(self, world, where):
        """A tombstone is sent when a stream turns private (what the relays hold of it comes down): it is of a stream that is private
        by then, and a link does not carry it (a follower of the link keeps the value it had; the relays tell the rest)."""
        w = world
        await built(w)
        for stream in ('lunch', KM):
            await w.sign(stream, where, kind='announcement')
            await w.sign(stream, where, kind='tombstone')
        await w.sign(PUBLIC, where, kind='announcement')
        app = await w.follow()
        await w.ask(app)
        assert w.told(app) == [(KIND_DATASTREAM_ANNOUNCE, PUBLIC)]

    @pytest.mark.parametrize('where', WHERE)
    async def test_a_stream_that_was_public_is_told_while_it_is_and_not_when_it_is_private_history_and_live(self, world, where):
        w = world
        await built(w)
        w.db.add_publication(WAS)  # public
        assert await w.sign(WAS, where)
        first = await w.follow()
        await w.ask(first, 'f')
        assert w.told(first) == [(KIND_DATASTREAM_DATA, WAS)]  # told while it was public: the test sees it
        w.make_private(WAS)
        again = await w.follow()  # another link, asked now: the old value is in the ring and on the relay
        await w.ask(again, 'g')
        await w.sign(WAS, where)  # and a new value, live, on both links
        await w.sign(PUBLIC, where)
        await until(lambda: w.told(again, 'g') == [(KIND_DATASTREAM_DATA, PUBLIC)])
        await tick(0.15)
        assert w.told(again, 'g') == [(KIND_DATASTREAM_DATA, PUBLIC)]
        assert w.told(first, 'f') == [(KIND_DATASTREAM_DATA, WAS), (KIND_DATASTREAM_DATA, PUBLIC)]  # (a subscription is asked each time)

    async def test_a_public_streams_prediction_turns_private_with_it_and_is_withheld_too(self, world):
        """The route's own call, `cascade_privacy`: a public stream and its prediction both turn private, together."""
        w = world
        w.db.add_publication(WAS)
        w.db.add_publication(WAS + '_pred', source_stream_name=WAS, source_provider_pubkey=w.me)
        await w.sign(WAS)
        await w.sign(WAS + '_pred')
        w.make_private(WAS)
        app = await w.follow()
        await w.ask(app)
        assert w.told(app) == []

    async def test_a_stream_with_no_row_is_told_because_no_row_is_not_private(self, world):
        """The row is the one home of "private", and `is_private_publication` answers no for a stream with none. Nothing of the
        neuron's makes such a stream (it publishes its active publications only), and a private stream always has its row (no
        publication is ever deleted from the table, only deactivated: the next test)."""
        w = world
        assert w.db.is_private_publication(GHOST) is False
        await w.sign(GHOST)
        app = await w.follow()
        await w.ask(app)
        assert w.told(app) == [(KIND_DATASTREAM_DATA, GHOST)]

    async def test_a_private_stream_that_is_deleted_keeps_its_row_so_it_is_still_private(self, world):
        w = world
        w.db.add_publication(GONE, privacy='private')
        w.db.remove_publication(GONE)
        assert w.db.is_private_publication(GONE) is True
        w.db.add_publication(GONE)  # (made again with no privacy: the row keeps its own)
        assert w.db.is_private_publication(GONE) is True


def _d(e):
    return next(t[1] for t in e['tags'] if t[0] == 'd')
