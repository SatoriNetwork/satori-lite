"""Direct links, the core (satorineuron/direct.py, a port of the app's src/neuron/direct.js with the same names and numbers;
docs: /tmp/owner-satori/lite-direct-design.md, section 4). The model for the cases is the app's src/neuron/direct.test.js.

What the core is: the filter (matches, select), the relay half a publisher runs over a link (record, serve), the setup
messages through the relays (kind 25050, NIP-04: build, validate, rate limits, maxIn), and the peer connection it is given
(the seam). No aiortc here, and the tests of the relay half take a fake crypto too (tests/fake_direct.py), so they need no
nostr-sdk either. The tests of the setup messages use the real nostr-sdk crypto: a round trip, a signature that does not hold.

Filter parity: tests/fixtures/direct_filter.json holds the answers of the app's own `select` (src/nostr/filter.js) on a set of
events and filters. Regenerate it, from the neuron's checkout, with
    node tests/fixtures/direct_filter_gen.mjs /code/Satori/satori > tests/fixtures/direct_filter.json
"""
import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from satorineuron import direct
from satorineuron.direct import (
    CHANNEL, KIND_DATASTREAM_ANNOUNCE, KIND_DATASTREAM_DATA, KIND_SIGNAL, Direct, Key, SeenSet)
from satorineuron.nostr_filter import matches, select
from tests.fake_direct import FAKE_CRYPTO, fakePubkey, fakeRTC, until

ICE = {'ice_servers': [{'urls': ['stun:stun.test']}], 'ttl': 3600}
FIXTURE = json.loads((Path(__file__).parent / 'fixtures' / 'direct_filter.json').read_text())
T0 = 1_800_000_000


async def tick(seconds=0.01):
    await asyncio.sleep(seconds)


class Clock:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t


class Ice:
    """Central's ice servers: `answer()` gives the reply, or raises."""

    def __init__(self, answer=lambda: ICE):
        self.calls = 0
        self.answer = answer

    async def ice(self):
        self.calls += 1
        return self.answer()


def refuse():
    raise RuntimeError('central down')


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def rtc():
    return fakeRTC()


class Net:
    """Parties over one fake set of relays: what one publishes, the other's onSignal gets (while `on`). A link that comes up
    has 4 s for the answer and the open (on a loaded box the first signing and encryption alone took over 300 ms in the
    app's tests); a test that waits for a dial to time out gives `answerMs=300`."""

    def __init__(self, rtc, clock, real=False):
        self.rtc, self.clock, self.real = rtc, clock, real
        self.on = True
        self.sent = []
        self.parties = {}
        self.tasks = []
        self.ice = Ice()
        self.c = SimpleNamespace(**(dict(signEvent=direct.signEvent, verifyEvent=direct.verifyEvent,
                                         nip04Encrypt=direct.nip04Encrypt, nip04Decrypt=direct.nip04Decrypt)
                                    if real else FAKE_CRYPTO))
        self.count = 0

    def newKey(self):
        if self.real:
            from nostr_sdk import Keys
            k = Keys.generate()
            return Key(k.secret_key().to_hex(), k.public_key().to_hex())
        self.count += 1
        secret = f'secret-{id(self)}-{self.count}'
        return Key(secret, fakePubkey(secret))

    def party(self, ice=None, publish=True, **limits):
        key = self.newKey()

        async def send(ev):
            self.sent.append(ev)
            target = self.parties.get(next((t[1] for t in ev['tags'] if t[0] == 'p'), None))
            if self.on and target:
                self.tasks.append(asyncio.ensure_future(target.onSignal(ev)))
            return 1
        kw = dict(gatherMs=50, answerMs=4000, openMs=4000)
        kw.update(limits)
        d = Direct(key=key, central=lambda: ice or self.ice, RTCPeerConnection=self.rtc.RTCPeerConnection, now=self.clock,
                   publish=send if publish else None, **vars(self.c), **kw)
        self.parties[key.pubkey] = d
        return d

    def message(self, sender, to, msg, at=None, kind=KIND_SIGNAL, tags=None, content=None):
        """A setup event signed by `sender` (a Key): `msg` encrypted to `to`, as a dial makes it."""
        return self.c.signEvent({
            'created_at': self.clock() if at is None else at, 'kind': kind, 'tags': [['p', to]] if tags is None else tags,
            'content': self.c.nip04Encrypt(sender.secret, to, json.dumps(msg)) if content is None else content}, sender.secret)

    def offer(self, sender, to, sid='zz', sdp=None, **kw):
        """An offer to `to` that its fake peer connection can take (its sdp names a connection that exists)."""
        pc = self.rtc.RTCPeerConnection({})
        return self.message(sender, to, {'v': 1, 'type': 'offer', 'sid': sid, 'sdp': f'v=0 offer {pc.id}' if sdp is None else sdp}, **kw)

    async def close(self):
        for t in self.tasks:
            t.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        for d in self.parties.values():
            d.stop()
        await tick()


@pytest.fixture
async def net(rtc, clock):
    n = Net(rtc, clock)
    yield n
    await n.close()


@pytest.fixture
async def realnet(rtc, clock):
    pytest.importorskip('nostr_sdk')
    n = Net(rtc, clock, real=True)
    yield n
    await n.close()


def own(party, stream, seq, at=None, tags=None):
    """An observation `party` publishes of its own stream (what Lite's publish_observation makes), signed."""
    at = party.now() if at is None else at
    return FAKE_CRYPTO['signEvent']({
        'created_at': at, 'kind': KIND_DATASTREAM_DATA,
        'tags': [['d', stream], ['stream', stream], ['seq', str(seq)], ['satori', 'observation']] if tags is None else tags,
        'content': json.dumps({'stream_name': stream, 'timestamp': at, 'value': str(seq), 'seq_num': seq})}, party.key.secret)


def announced(party, stream='s1', at=None, version=None):
    """An announcement; one of another `version` is a changed one (another content), not a copy."""
    at = party.now() if at is None else at
    return FAKE_CRYPTO['signEvent']({
        'created_at': at, 'kind': KIND_DATASTREAM_ANNOUNCE,
        'tags': [['d', stream], ['satori', 'datastream'], ['stream', f'satori:stream:{stream}']],
        'content': json.dumps({'stream_name': stream, 'nostr_pubkey': party.key.pubkey, **({} if version is None else {'version': version})})},
        party.key.secret)


def again(party, e, at):
    """The same event signed again at another time, as a second relay client or a resend after a refusal does: tags and content
    as they were, so created_at, id and sig differ."""
    return FAKE_CRYPTO['signEvent']({'created_at': at, 'kind': e['kind'], 'tags': e['tags'], 'content': e['content']}, party.key.secret)


# --- 4. the filter: the app's own answers ------------------------------------------------------------------------------

@pytest.mark.parametrize('case', FIXTURE['cases'], ids=lambda c: c['name'][:70])
def test_select_gives_the_ids_the_apps_select_gives(case):
    events = FIXTURE['pools'][case['pool']]
    got = select(case['filters'], events, case['max']) if 'max' in case else select(case['filters'], events)
    assert [e['id'] for e in got] == case['ids']


def test_the_fixture_is_the_apps_and_says_how_to_make_it_again():
    assert 'direct_filter_gen.mjs' in FIXTURE['regenerate'] and 'filter.js' in FIXTURE['regenerate']
    assert len(FIXTURE['cases']) >= 60 and {c['pool'] for c in FIXTURE['cases']} == {'small', 'big'}
    assert (Path(__file__).parent / 'fixtures' / 'direct_filter_gen.mjs').is_file()


def test_select_does_not_change_the_events_or_the_filters():
    events = json.loads(json.dumps(FIXTURE['pools']['small']))
    filters = [{'kinds': [34601], 'limit': 2}, {'authors': ['pubkey-b']}]
    before = json.dumps([events, filters])
    select(filters, events)
    assert json.dumps([events, filters]) == before


def test_numbers_as_json_gives_them_where_javascript_has_one_number_type():
    """The fixture holds JSON.stringify's output, where 2.0 is 2: a Python reader meets 2.0 and True too."""
    events = FIXTURE['pools']['small']
    two = [e['id'] for e in select([{'kinds': [34601], 'limit': 2}], events)]
    assert [e['id'] for e in select([{'kinds': [34601], 'limit': 2.0}], events)] == two  # 2.0 is 2 in JavaScript
    everything = [e['id'] for e in select([{'kinds': [34601]}], events)]
    for odd in (True, False, float('nan'), float('inf'), 10 ** 20, 2 ** 53):  # no integer (or past the cap, which is what it comes to): no limit
        assert [e['id'] for e in select([{'kinds': [34601], 'limit': odd}], events)] == everything, odd
    e = {'id': 'x', 'pubkey': 'p', 'kind': 1, 'created_at': 0, 'tags': []}
    assert matches({'since': True}, e) is True  # True is no number: no since (it would be 1)
    assert matches({'since': float('nan'), 'until': float('inf')}, e) is True


def test_the_kinds_are_satorilibs():
    pytest.importorskip('nostr_sdk')
    from satorilib.satori_nostr import models  # DIRECT_TAG is satorilib's alone: the neuron has no copy of it to pin
    assert (KIND_DATASTREAM_ANNOUNCE, KIND_DATASTREAM_DATA, KIND_SIGNAL) == (
        models.KIND_DATASTREAM_ANNOUNCE, models.KIND_DATASTREAM_DATA, models.KIND_SIGNAL)


# --- 3. record: what a publisher keeps to serve ---------------------------------------------------------------------------

class TestRecord:
    def test_only_announcements_and_observations_of_its_own_and_none_addressed_to_anyone(self, net):
        b = net.party()
        other = net.party()
        kept = [announced(b), own(b, 's1', 1)]
        for e in kept:
            b.record(e)
        for e in (own(other, 's1', 1),  # signed by someone else
                  own(b, 's1', 2, tags=[['d', 's1'], ['p', other.key.pubkey]]),  # a paid delivery: addressed
                  announced(b, 's2') | {'kind': 25050},  # a setup message
                  {**own(b, 's1', 3), 'kind': 34602}, {**own(b, 's1', 4), 'kind': 1}, {**own(b, 's1', 5), 'kind': 10002},
                  {**own(b, 's1', 6), 'tags': None}, {**own(b, 's1', 7), 'tags': 'd'}, None, 'x', 5, {}):
            b.record(e)
        assert b.kept() == kept

    def test_an_event_twice_is_kept_once(self, net):
        b = net.party()
        e = own(b, 's1', 1)
        b.record(e)
        b.record(dict(e))
        assert b.kept() == [e]

    def test_a_copy_of_an_observation_is_kept_once_whatever_its_created_at_and_id(self, net):
        """The same observation signed again (a second relay client signs it too; a resend after a refusal does) has the tags and
        the content and another created_at, so another id: not a second observation."""
        b = net.party()
        o1, o2 = own(b, 's1', 1, T0), own(b, 's1', 2, T0 + 1)
        later, earlier = again(b, o1, T0 + 5), again(b, o1, T0 - 5)
        assert len({o1['id'], later['id'], earlier['id']}) == 3
        for e in (o1, o2, later, earlier, dict(later)):
            b.record(e)
        assert b.kept() == [o1, o2]  # the first kept stays, wherever the copy comes in the order

    def test_the_same_tags_with_another_content_is_another_observation(self, net):
        """A stream deleted and made again restarts its seq at 1: the new value has the old tags."""
        b = net.party()
        old, new = own(b, 's1', 1, T0), own(b, 's1', 1, T0 + 9)
        assert old['tags'] == new['tags'] and old['content'] != new['content']
        b.record(old)
        b.record(new)
        assert b.kept() == [old, new]

    def test_the_same_content_with_other_tags_is_another_observation(self, net):
        b = net.party()
        one, two = own(b, 's1', 1, T0), own(b, 's1', 1, T0)
        two = FAKE_CRYPTO['signEvent']({**two, 'tags': two['tags'] + [['x', 'y']]}, b.key.secret)
        b.record(one)
        b.record(two)
        assert b.kept() == [one, two]

    def test_an_event_with_no_content_does_not_break_the_comparison_for_the_ones_after_it(self, net):
        b = net.party()
        bare = own(b, 's1', 1, T0)
        del bare['content']
        b.record(bare)
        b.record(own(b, 's1', 2, T0 + 1))  # the hook that raised here would raise for every later event of the stream
        b.record(bare | {'id': 'x' * 64})
        assert [json.loads(e['content'])['seq_num'] for e in b.kept() if 'content' in e] == [2]
        assert len(b.kept()) == 2

    def test_a_copy_of_an_announcement_is_kept_once_and_a_changed_one_still_replaces(self, net):
        b = net.party()
        a1 = announced(b, 's1', T0)
        for e in (a1, again(b, a1, T0 + 1), again(b, a1, T0 - 1)):
            b.record(e)
        assert b.kept() == [a1]
        changed = announced(b, 's1', T0 + 3, 2)
        b.record(changed)
        b.record(again(b, changed, T0 + 4))
        assert b.kept() == [changed]
        tombstone = FAKE_CRYPTO['signEvent']({**announced(b, 's1', T0 + 6), 'tags': [['d', 's1'], ['satori', 'datastream'], ['status', 'deleted']]}, b.key.secret)
        b.record(tombstone)
        assert b.kept() == [tombstone]

    def test_the_50_a_stream_are_not_eaten_by_copies(self, net):
        """60 observations through two relay clients, the second signing each a second later: 50 distinct, none twice."""
        b = net.party()
        for i in range(1, 61):
            o = own(b, 's1', i, T0 + i)
            b.record(o)
            b.record(again(b, o, T0 + i + 1))
        got = b.kept()
        assert [json.loads(e['content'])['seq_num'] for e in got] == list(range(11, 61))

    def test_a_newer_announcement_replaces_the_older_one_of_its_stream_and_an_older_one_does_not_replace_a_newer(self, net):
        b = net.party()
        a1, a2, a3 = announced(b, 's1', T0, 1), announced(b, 's1', T0 + 5, 2), announced(b, 's1', T0 + 2, 3)
        b.record(a1)
        b.record(a2)
        assert b.kept() == [a2]
        b.record(a3)  # older than a2
        assert b.kept() == [a2]

    def test_announcements_of_two_streams_stay_two_and_an_announcement_leaves_the_observations_alone(self, net):
        b = net.party()
        s1, s2, obs = announced(b, 's1', T0), announced(b, 's2', T0), own(b, 's1', 1)
        for e in (s1, s2, obs):
            b.record(e)
        newer = announced(b, 's1', T0 + 9, 2)
        b.record(newer)
        assert b.kept() == [s2, obs, newer]

    def test_an_announcement_without_a_d_tag_is_one_stream_of_its_own(self, net):
        b = net.party()
        e1 = {**announced(b), 'tags': [['satori', 'datastream']]}
        e2 = {**announced(b, at=T0 + 1), 'id': 'e2', 'tags': [['satori', 'datastream']], 'content': '{"changed": true}'}
        b.record(e1)
        b.record(e2)
        assert b.kept() == [e2]

    def test_it_keeps_50_a_stream_the_newest(self, net):
        b = net.party()
        for i in range(1, 61):
            b.record(own(b, 's1', i, T0 + i))
        got = b.kept()
        assert len(got) == 50
        assert [json.loads(e['content'])['seq_num'] for e in got] == list(range(11, 61))
        b.record(own(b, 's2', 1, T0))  # another stream has its own 50
        assert len(b.kept()) == 51

    def test_it_keeps_1000_in_all_the_first_kept_going_first(self, net):
        b = net.party()
        for s in range(21):
            for i in range(50):
                b.record(own(b, f's{s}', i, T0 + i))
        got = b.kept()
        assert len(got) == 1000
        assert {e['tags'][0][1] for e in got} == {f's{s}' for s in range(1, 21)}  # s0 went, the first kept

    def test_the_numbers_are_a_publishers_to_set(self, net):
        b = net.party(keepMax=4, keepPerStream=2)
        for i in range(1, 4):
            b.record(own(b, 's1', i, T0 + i))
        assert [json.loads(e['content'])['seq_num'] for e in b.kept()] == [2, 3]
        for i in range(1, 4):
            b.record(own(b, f'x{i}', 1))
        assert len(b.kept()) == 4


class TestCopiesFromRealClients:
    """What the record hook really sees: satorilib's own clients (real _sign, _send_public and record hook; a fake relay
    connection) hooked to one Direct, as the neuron wires one per relay, an observation sent as _networkSend sends it. A relay
    client signs for itself, so the second's copy has its own created_at (the same second, or the slot stamp ahead: satorilib's
    _sign stamps an addressable event max(now, last + 1) per client), and _networkResendUnsent signs the same observation again."""

    @staticmethod
    def wired(n=2):
        pytest.importorskip('nostr_sdk')
        from nostr_sdk import Keys
        from satorilib.satori_nostr import SatoriNostr, SatoriNostrConfig
        from satorilib.satori_nostr.models import DatastreamMetadata
        keys = Keys.generate()
        secret, pub = keys.secret_key().to_hex(), keys.public_key().to_hex()
        d = Direct(key=Key(secret, pub), central=lambda: None, RTCPeerConnection=fakeRTC().RTCPeerConnection)
        clients = []
        for i in range(n):
            c = SatoriNostr(SatoriNostrConfig(keys=secret, relay_urls=[f'wss://relay{i}.test'], follow_public=False, direct=True))
            c._running = True
            c._client = SimpleNamespace(send_event=lambda ev: asyncio.sleep(0, SimpleNamespace(success=True)))
            c.set_direct_hooks(record=d.record)
            clients.append(c)
        meta = DatastreamMetadata(stream_name='s', nostr_pubkey=pub, name='', description='', encrypted=False, price_per_obs=0,
                                  created_at=1, cadence_seconds=60, tags=[])
        return d, clients, meta

    @staticmethod
    def obs(seq):
        from satorilib.satori_nostr.models import DatastreamObservation
        return DatastreamObservation(stream_name='s', timestamp=1000 + seq, value=seq, seq_num=seq)

    @staticmethod
    def seqs(d):
        return [json.loads(e['content'])['seq_num'] for e in d.kept() if e['kind'] == KIND_DATASTREAM_DATA]

    async def test_one_observation_through_two_relay_clients_is_kept_once(self):
        d, (c1, c2), meta = self.wired()
        await asyncio.gather(c1.publish_observation(self.obs(7), meta), c2.publish_observation(self.obs(7), meta))
        assert self.seqs(d) == [7]

    async def test_also_when_the_second_clients_stamp_is_ahead(self):
        d, (c1, c2), meta = self.wired()
        c2._slot_stamps[(KIND_DATASTREAM_DATA, 's')] = int(time.time()) + 5  # it signed this stream again within the second, as a resend does
        await asyncio.gather(c1.publish_observation(self.obs(7), meta), c2.publish_observation(self.obs(7), meta))
        signed = [e for e in d.kept()]
        assert self.seqs(d) == [7] and len(signed) == 1

    async def test_a_resend_by_one_client_is_kept_once(self):
        d, (c1,), meta = self.wired(1)
        await c1.publish_observation(self.obs(7), meta)
        await c1.publish_observation(self.obs(7), meta)  # _networkResendUnsent: the relay refused it, it is signed again (a stamp later)
        assert self.seqs(d) == [7]

    async def test_60_observations_through_two_clients_leave_50_distinct_and_none_twice(self):
        d, (c1, c2), meta = self.wired()
        c2._slot_stamps[(KIND_DATASTREAM_DATA, 's')] = int(time.time()) + 5
        for i in range(1, 61):
            await c1.publish_observation(self.obs(i), meta)
            await c2.publish_observation(self.obs(i), meta)
        assert self.seqs(d) == list(range(11, 61))

    async def test_an_announcement_through_two_clients_is_kept_once(self):
        d, (c1, c2), meta = self.wired()
        await c1.announce_datastream(meta)
        await c2.announce_datastream(meta)
        assert [e['kind'] for e in d.kept()] == [KIND_DATASTREAM_ANNOUNCE]


# --- 2. the relay half: a publisher answers over the link as a relay would ---------------------------------------------

class Link:
    """An app's link to `b`, from the dialer's side: what b sends over it."""

    def __init__(self, a, b, ch):
        self.a, self.b, self.ch, self.got = a, b, ch, []
        ch.on('message', lambda data: self.got.append(json.loads(data)))

    def send(self, msg):
        self.ch.send(msg if isinstance(msg, str) else json.dumps(msg))

    def events(self):
        return [m for m in self.got if m[0] == 'EVENT']

    def seqs(self):
        return [json.loads(m[2]['content'])['seq_num'] for m in self.events()]


async def up(net, **limits):
    a, b = net.party(), net.party(**limits)
    ch = await a.dial(b.key.pubkey)
    await until(lambda: [x['state'] for x in b.incoming()] == ['open'])
    return Link(a, b, ch)


class TestRelayHalf:
    async def test_a_req_gets_the_kept_events_that_match_oldest_first_then_eose_and_a_later_one_is_pushed_live_and_close_stops_it(self, net):
        link = await up(net)
        b = link.b
        b.record(own(b, 's1', 1, T0 + 1))
        b.record(own(b, 's2', 1))
        b.record(announced(b))
        link.send(['REQ', 'f', {'kinds': [34601], 'authors': [b.key.pubkey], '#d': ['s1']}])
        await until(lambda: [(m[0], m[1], m[2]['tags'][0][1] if len(m) > 2 else None) for m in link.got] == [('EVENT', 'f', 's1'), ('EOSE', 'f', None)])
        b.record(own(b, 's1', 2, T0 + 2))
        b.record(own(b, 's2', 2))
        await tick()
        assert link.seqs() == [1, 2]
        link.send(['CLOSE', 'f'])
        await tick()
        b.record(own(b, 's1', 3, T0 + 3))
        await tick()
        assert link.seqs() == [1, 2]

    async def test_a_req_that_comes_in_the_batch_that_opens_the_channel_is_served(self, net, rtc, monkeypatch):
        """aiortc emits 'datachannel' and, with no turn of the loop between, the next message of the same packet. A dialer that has
        its REQ ready (the bridge: nostr-sdk's REQ sits in the loopback socket while the dial runs, and is sent as the channel
        opens) sends it in that packet; a REQ that finds no listener is lost, the link stays open and the follower reads nothing
        over it (found live: two Lites, `incomingSubs` empty on the publisher a minute after the link opened)."""
        req = json.dumps(['REQ', 'f', {'#d': ['s1']}])
        emit = rtc.RTCPeerConnection.emit

        def emitThenTheNextMessage(self, name, *args):
            emit(self, name, *args)
            if name == 'datachannel':
                args[0].emit('message', req)  # the same call stack: nothing ran between
        monkeypatch.setattr(rtc.RTCPeerConnection, 'emit', emitThenTheNextMessage)
        a, b = net.party(), net.party()
        b.record(own(b, 's1', 1, T0 + 1))
        got = []
        ch = await a.dial(b.key.pubkey)
        ch.on('message', lambda data: got.append(json.loads(data)))
        await until(lambda: 'f' in b._incoming[a.key.pubkey].subs)
        b.record(own(b, 's1', 2, T0 + 2))  # pushed live to the subscription the REQ made
        await until(lambda: [json.loads(m[2]['content'])['seq_num'] for m in got if m[0] == 'EVENT'][-1:] == [2])

    async def test_a_link_whose_serving_fails_as_the_channel_arrives_is_ended_and_not_kept(self, net, rtc, monkeypatch):
        """The serving now starts inside aiortc's 'datachannel' event (aiortc hands over a channel already open): what it raises
        must not go on into aiortc's receive loop, and the link is ended as before."""
        emit = rtc.RTCPeerConnection.emit

        def emitOpen(self, name, *args):
            if name == 'datachannel':
                args[0].readyState = 'open'  # as aiortc's is when it is emitted: _serve runs `opened` at once
            emit(self, name, *args)
        monkeypatch.setattr(rtc.RTCPeerConnection, 'emit', emitOpen)
        seen = []

        def onChange():
            seen.append(1)
            raise RuntimeError('the owner failed')
        a, b = net.party(), net.party(onChange=onChange)
        ch = await a.dial(b.key.pubkey)
        await until(lambda: len(seen) >= 1)
        await tick(0.05)
        assert b.incoming() == [] and b._incoming == {}

    async def test_a_copy_is_not_pushed_live_twice_nor_served_twice(self, net):
        link = await up(net)
        b = link.b
        link.send(['REQ', 'f', {'kinds': [34601, 34600]}])
        await until(lambda: link.got == [['EOSE', 'f']])
        o, a = own(b, 's1', 1, T0), announced(b, 's1', T0 + 2)  # a REQ answers oldest first: o, then a
        for e in (o, again(b, o, T0 + 1), a, again(b, a, T0 + 3)):
            b.record(e)
        await tick()
        assert [m[2]['id'] for m in link.events()] == [o['id'], a['id']]
        link.send(['REQ', 'again', {'kinds': [34601, 34600]}])
        await until(lambda: link.got[-1] == ['EOSE', 'again'])
        assert [m[2]['id'] for m in link.events() if m[1] == 'again'] == [o['id'], a['id']]

    async def test_what_a_req_finds_comes_oldest_first_and_a_limit_keeps_the_newest(self, net):
        link = await up(net)
        for i in (3, 1, 2, 5, 4):
            link.b.record(own(link.b, 's1', i, T0 + i))
        link.send(['REQ', 'all', {'kinds': [34601]}])
        await until(lambda: link.got and link.got[-1] == ['EOSE', 'all'])
        assert link.seqs() == [1, 2, 3, 4, 5]
        link.got.clear()
        link.send(['REQ', 'two', {'kinds': [34601], 'limit': 2}])
        await until(lambda: link.got and link.got[-1] == ['EOSE', 'two'])
        assert link.seqs() == [4, 5]

    async def test_a_req_with_no_filter_gets_eose_and_nothing_else(self, net):
        link = await up(net)
        link.b.record(own(link.b, 's1', 1))
        link.send(['REQ', 'none'])
        await until(lambda: link.got == [['EOSE', 'none']])

    async def test_a_later_event_goes_to_the_subscriptions_that_want_it_each_by_its_id(self, net):
        link = await up(net)
        b = link.b
        link.send(['REQ', 'one', {'#d': ['s1']}])
        link.send(['REQ', 'two', {'#d': ['s1']}, {'#d': ['s2']}])
        link.send(['REQ', 'three', {'#d': ['s3']}])
        await until(lambda: len(link.got) == 3)
        b.record(own(b, 's1', 1))
        await until(lambda: len(link.events()) == 2)
        assert sorted(m[1] for m in link.events()) == ['one', 'two']
        assert link.events()[0][2] == link.events()[1][2]

    async def test_an_event_from_the_peer_is_refused_with_ok_false_and_a_reason_junk_is_ignored_and_only_its_own_streams_are_kept(self, net):
        link = await up(net)
        b = link.b
        e = own(link.a, 's1', 1)
        link.send(['EVENT', e])
        for junk in ('not json', ['EVENT'], ['EVENT', 'x'], {'a': 1}, 'null', '5', '[]', ['NOPE', 'x'], ['REQ', 5, {}], ['REQ', 'x' * 65, {}],
                     ['CLOSE', 5], '["REQ","n",{"limit":NaN}]', ['REQ']):
            link.send(junk)
        await until(lambda: len(link.got) == 1)
        assert link.got[0][:3] == ['OK', e['id'], False] and link.got[0][3].startswith('blocked: ')
        b.record(e)  # not ours: never served
        b.record({**own(b, 's1', 1), 'tags': [['d', 's1'], ['p', link.a.key.pubkey]]})  # addressed to someone: not served
        link.send(['REQ', 'g', {}])
        await until(lambda: link.got[-1] == ['EOSE', 'g'])
        assert link.events() == []
        assert len(link.got) == 2  # the refusal and the EOSE: no junk was answered

    async def test_a_link_takes_20_subscriptions_the_21st_is_closed_and_a_second_req_with_a_known_id_is_not_a_new_one(self, net):
        link = await up(net)
        for i in range(20):
            link.send(['REQ', f'sub{i}', {'kinds': [34601]}])
        await until(lambda: len([m for m in link.got if m[0] == 'EOSE']) == 20)
        link.send(['REQ', 'sub5', {'kinds': [34601]}])  # one it has: replaced
        await until(lambda: len([m for m in link.got if m[0] == 'EOSE']) == 21)
        link.send(['REQ', 'sub20', {'kinds': [34601]}])
        await until(lambda: link.got[-1][0] == 'CLOSED')
        assert link.got[-1] == ['CLOSED', 'sub20', 'error: too many subscriptions']
        link.send(['CLOSE', 'sub0'])
        link.send(['REQ', 'sub20', {'kinds': [34601]}])
        await until(lambda: link.got[-1] == ['EOSE', 'sub20'])

    async def test_a_second_req_with_an_id_it_has_takes_the_new_filters(self, net):
        link = await up(net)
        b = link.b
        link.send(['REQ', 'f', {'#d': ['s1']}])
        link.send(['REQ', 'f', {'#d': ['s2']}])
        await until(lambda: len(link.got) == 2)
        b.record(own(b, 's1', 1))
        b.record(own(b, 's2', 1))
        await until(lambda: len(link.events()) == 1)
        await tick()
        assert [m[2]['tags'][0][1] for m in link.events()] == ['s2']

    async def test_two_links_are_two_each_with_its_own_subscriptions_and_one_closing_leaves_the_other(self, net):
        b = net.party()
        a1, a2 = net.party(), net.party()
        l1 = Link(a1, b, await a1.dial(b.key.pubkey))
        l2 = Link(a2, b, await a2.dial(b.key.pubkey))
        await until(lambda: [x['state'] for x in b.incoming()] == ['open', 'open'])
        l1.send(['REQ', 'x', {}])
        l2.send(['REQ', 'y', {'#d': ['nope']}])
        await until(lambda: l1.got and l2.got)
        b.record(own(b, 's1', 1))
        await until(lambda: len(l1.events()) == 1)
        await tick()
        assert l2.events() == []
        l1.ch.close()
        await until(lambda: [x['peer'] for x in b.incoming()] == [a2.key.pubkey])
        b.record(own(b, 's1', 2))
        await tick()
        assert len(l1.events()) == 1

    async def test_a_link_that_closes_goes_from_the_list_and_a_later_event_has_nowhere_to_go(self, net):
        changes = []
        link = await up(net, onChange=lambda: changes.append(1))
        link.send(['REQ', 'x', {}])
        await tick()
        link.ch.close()
        await until(lambda: link.b.incoming() == [])
        assert changes  # the page that lists the links is told
        link.b.record(own(link.b, 's1', 1))  # nothing to push to, nothing breaks

    async def test_the_page_is_told_when_a_link_opens_and_when_it_goes(self, net):
        changes = []
        a = net.party()
        b = net.party(onChange=lambda: changes.append([x['state'] for x in b.incoming()]))
        ch = await a.dial(b.key.pubkey)
        await until(lambda: changes and changes[-1] == ['open'])
        ch.close()
        await until(lambda: changes[-1] == [])

    async def test_stop_closes_every_link(self, net):
        b = net.party()
        a1, a2 = net.party(), net.party()
        c1, c2 = await a1.dial(b.key.pubkey), await a2.dial(b.key.pubkey)
        await until(lambda: len(b.incoming()) == 2)
        b.stop()
        assert b.incoming() == []
        await until(lambda: c1.readyState == 'closed' and c2.readyState == 'closed')

    async def test_a_channel_with_another_label_is_closed_not_taken(self, net, rtc):
        b = net.party(openMs=300)
        a = net.newKey()
        pc = rtc.RTCPeerConnection({})
        channel = pc.createDataChannel('something-else')
        offer = net.message(a, b.key.pubkey, {'v': 1, 'type': 'offer', 'sid': 'zz', 'sdp': f'v=0 offer {pc.id}'})
        task = asyncio.ensure_future(b.onSignal(offer))
        await until(lambda: net.sent)
        answer = json.loads(net.c.nip04Decrypt(a.secret, b.key.pubkey, net.sent[0]['content']))
        await pc.setRemoteDescription(SimpleNamespace(type='answer', sdp=answer['sdp']))
        await until(lambda: channel.readyState == 'closed')
        await task
        assert b.incoming() == []


# --- the ids seen -------------------------------------------------------------------------------------------------------

def test_a_seen_set_forgets_the_longest_unused_past_its_cap_and_a_use_makes_an_id_the_newest():
    s = SeenSet(3)
    for k in 'abc':
        s.add(k)
    assert s.has('a')  # used: now the newest, so b is the longest unused
    s.add('d')
    assert len(s) == 3 and not s.has('b') and s.has('c') and s.has('a') and s.has('d')
    s.add('a')  # an id already in it takes no second place
    assert len(s) == 3 and s.has('c')


class TestSeen:
    """Direct remembers 1000 setup events by id (the app's SeenSet(1000)): past it the memory would grow with every message. An
    event is seen again as new when it is decrypted again, so the tests count the decryptions."""

    def party(self, clock, decrypted):
        def count(secret, peer, text):
            decrypted.append(text)
            return FAKE_CRYPTO['nip04Decrypt'](secret, peer, text)
        return Direct(key=Key('s', fakePubkey('s')), central=lambda: Ice(), RTCPeerConnection=fakeRTC().RTCPeerConnection, now=clock,
                      **{**FAKE_CRYPTO, 'nip04Decrypt': count})

    @staticmethod
    def event(i, to):
        """A valid setup event, an answer nobody asked for (it is read, and that is all), each its own id."""
        sender = 'someone'
        msg = {'v': 1, 'type': 'answer', 'sid': f'n{i}', 'sdp': 'v=0 answer pc1'}
        return FAKE_CRYPTO['signEvent']({'created_at': T0, 'kind': KIND_SIGNAL, 'tags': [['p', to]],
                                         'content': FAKE_CRYPTO['nip04Encrypt'](sender, to, json.dumps(msg))}, sender)

    @pytest.mark.parametrize('others, forgotten', [(999, False), (1000, True)])
    async def test_an_id_past_1000_others_is_new_again_and_with_999_it_is_still_seen(self, clock, others, forgotten):
        decrypted = []
        d = self.party(clock, decrypted)
        first = self.event(0, d.key.pubkey)
        await d.onSignal(first)
        for i in range(1, others + 1):
            await d.onSignal(self.event(i, d.key.pubkey))
        read = len(decrypted)
        assert read == others + 1
        await d.onSignal(first)
        assert len(decrypted) == read + (1 if forgotten else 0)

    async def test_an_id_that_is_used_again_stays_while_one_that_is_not_goes(self, clock):
        decrypted = []
        d = self.party(clock, decrypted)
        used, unused = self.event('used', d.key.pubkey), self.event('unused', d.key.pubkey)
        await d.onSignal(used)
        await d.onSignal(unused)
        for i in range(1500):
            await d.onSignal(self.event(i, d.key.pubkey))
            if i % 100 == 0:
                await d.onSignal(used)  # seen: not read again, and the newest again
        read = len(decrypted)
        assert read == 1502
        await d.onSignal(used)
        assert len(decrypted) == read  # still seen
        await d.onSignal(unused)
        assert len(decrypted) == read + 1  # forgotten: read as new


# --- the ice servers --------------------------------------------------------------------------------------------------

class TestIceServers:
    def party(self, clock, ice):
        return Direct(key=Key('s', fakePubkey('s')), central=lambda: ice, RTCPeerConnection=fakeRTC().RTCPeerConnection, now=clock, **FAKE_CRYPTO)

    async def test_fetched_once_passed_as_they_are_and_again_when_the_last_answer_is_past_half_its_ttl(self, clock):
        ice = Ice()
        d = self.party(clock, ice)
        assert await d.iceServers() == ICE['ice_servers']
        await d.iceServers()
        assert ice.calls == 1
        clock.t += 1799
        await d.iceServers()
        assert ice.calls == 1
        clock.t += 2
        await d.iceServers()
        assert ice.calls == 2

    async def test_a_call_that_fails_none_while_the_last_answer_has_run_out_the_last_answer_while_it_still_holds(self, clock):
        failing = [True]
        ice = Ice(lambda: refuse() if failing[0] else ICE)
        d = self.party(clock, ice)
        assert await d.iceServers() is None
        failing[0] = False
        clock.t += 60  # the minute after the failure, in which Central is not asked again
        await d.iceServers()
        failing[0] = True
        clock.t += 2000  # past half its ttl, within it
        assert await d.iceServers() == ICE['ice_servers']
        clock.t += 2000  # past it
        assert await d.iceServers() is None

    @pytest.mark.parametrize('reply', [None, {}, {'ttl': 3600}, {'ice_servers': [{'urls': 'x'}]}, {'ice_servers': 'x', 'ttl': 3600},
                                       {'ice_servers': [], 'ttl': 0}, {'ice_servers': [{'urls': 'x'}], 'ttl': -5}, {'ice_servers': [{'urls': 'x'}], 'ttl': 'soon'}])
    async def test_an_answer_without_servers_or_a_ttl_is_none(self, clock, reply):
        assert await self.party(clock, Ice(lambda: reply)).iceServers() is None

    async def test_a_central_that_stays_down_is_asked_once_a_minute_however_often_the_servers_are_wanted(self, clock):
        """A link whose cache has run out redials about every 10 s (a dial that never reached the peer is not counted), 8 links, every
        neuron: each redial asked Central."""
        ice = Ice(lambda: refuse())
        d = self.party(clock, ice)
        for _ in range(30):  # 5 minutes, one want in 10 s
            assert await d.iceServers() is None
            clock.t += 10
        assert ice.calls == 5  # at 0, 60, 120, 180 and 240 s

    async def test_the_ask_a_minute_after_a_failed_one_is_made_and_the_one_before_it_is_not(self, clock):
        ice = Ice(lambda: refuse())
        d = self.party(clock, ice)
        await d.iceServers()
        clock.t += 59.9
        await d.iceServers()
        assert ice.calls == 1
        clock.t += 0.1  # 60 s after the failure
        await d.iceServers()
        assert ice.calls == 2

    async def test_the_hold_off_runs_from_the_failure_not_from_when_the_ask_began(self, clock):
        """Central that takes 30 s to fail (the call's timeout is 15 s, twice with its 401 retry): the minute is counted from its end."""
        calls = []

        async def slow():
            calls.append(1)
            clock.t += 30
            raise ConnectionError('timed out')
        d = self.party(clock, SimpleNamespace(ice=slow))
        await d.iceServers()
        clock.t += 59
        await d.iceServers()
        assert len(calls) == 1
        clock.t += 1
        await d.iceServers()
        assert len(calls) == 2

    async def test_while_it_is_held_off_the_cached_servers_are_served_while_they_hold_and_none_after(self, clock):
        failing = [False]
        ice = Ice(lambda: refuse() if failing[0] else ICE)
        d = self.party(clock, ice)
        await d.iceServers()
        failing[0] = True
        clock.t += 2000  # past half its ttl: asked, fails
        assert await d.iceServers() == ICE['ice_servers'] and ice.calls == 2
        clock.t += 30  # held off: no ask, the servers still hold
        assert await d.iceServers() == ICE['ice_servers'] and ice.calls == 2
        clock.t += 1600  # the servers have run out (3630 s of 3600), and the minute is long past: asked again
        assert await d.iceServers() is None and ice.calls == 3
        clock.t += 30  # held off, and nothing to serve
        assert await d.iceServers() is None and ice.calls == 3

    @pytest.mark.parametrize('reply', [None, {}, {'ice_servers': [{'urls': 'x'}], 'ttl': 'soon'}], ids=['nothing', 'empty', 'no ttl'])
    async def test_an_answer_that_has_no_servers_holds_it_off_too(self, clock, reply):
        ice = Ice(lambda: reply)
        d = self.party(clock, ice)
        for _ in range(6):
            await d.iceServers()
            clock.t += 10
        assert ice.calls == 1

    async def test_a_failure_after_good_answers_is_held_off_from_its_own_time(self, clock):
        """Central back at the minute: the servers are served, and a failure after them is held off from its own time."""
        failing = [True]
        ice = Ice(lambda: refuse() if failing[0] else ICE)
        d = self.party(clock, ice)
        await d.iceServers()
        failing[0] = False
        clock.t += 60
        assert await d.iceServers() == ICE['ice_servers'] and ice.calls == 2
        clock.t += 1801  # past half its ttl: asked, and fails
        failing[0] = True
        assert await d.iceServers() == ICE['ice_servers'] and ice.calls == 3
        clock.t += 59
        await d.iceServers()
        assert ice.calls == 3
        clock.t += 1
        await d.iceServers()
        assert ice.calls == 4

    async def test_links_that_want_the_servers_together_while_the_ask_is_out_share_it(self, clock):
        """Eight links redial in one 10 s while Central hangs for 15 s: one ask, not eight."""
        release = asyncio.Event()
        calls = []

        async def hang():
            calls.append(1)
            await release.wait()
            return ICE
        d = self.party(clock, SimpleNamespace(ice=hang))
        wants = [asyncio.ensure_future(d.iceServers()) for _ in range(8)]
        await tick()
        assert len(calls) == 1
        release.set()
        assert await asyncio.gather(*wants) == [ICE['ice_servers']] * 8
        assert len(calls) == 1

    async def test_they_share_a_failed_ask_too_and_one_of_them_ending_does_not_end_the_ask_for_the_others(self, clock):
        release = asyncio.Event()
        calls = []

        async def hang():
            calls.append(1)
            await release.wait()
            raise ConnectionError('timed out')
        d = self.party(clock, SimpleNamespace(ice=hang))
        wants = [asyncio.ensure_future(d.iceServers()) for _ in range(3)]
        await tick()
        wants[0].cancel()  # a dial that was given up while it waited
        release.set()
        assert await asyncio.gather(*wants[1:]) == [None, None]
        assert len(calls) == 1
        await d.iceServers()
        assert len(calls) == 1  # held off from the failure


# --- 1. the setup messages ---------------------------------------------------------------------------------------------

def ivBeginningWith(first):
    """direct.nip04Encrypt, asked again until the iv (the base64 after `?iv=`, random in nostr-sdk) begins with `first`."""
    def encrypt(secret, peer, text):
        while True:
            content = direct.nip04Encrypt(secret, peer, text)
            if content.split('?iv=')[1].startswith(first):
                return content
    return encrypt


class TestSetup:
    @pytest.mark.parametrize('iv', [None, '0'], ids=['any iv', 'an iv that begins with 0'])
    async def test_an_offer_and_an_answer_kind_25050_p_tagged_to_the_other_side_nip04_encrypted_paired_by_a_session_id_and_the_link_comes_up(self, realnet, rtc, iv):
        net = realnet
        if iv:
            net.c.nip04Encrypt = ivBeginningWith(iv)
        a, b = net.party(), net.party()
        ch = await a.dial(b.key.pubkey)
        assert ch.readyState == 'open'
        offer, answer = net.sent
        assert [offer['kind'], offer['pubkey'], offer['tags']] == [KIND_SIGNAL, a.key.pubkey, [['p', b.key.pubkey]]]
        assert [answer['kind'], answer['pubkey'], answer['tags']] == [KIND_SIGNAL, b.key.pubkey, [['p', a.key.pubkey]]]
        assert offer['created_at'] == answer['created_at'] == T0
        assert '?iv=' in offer['content'] and '?iv=' in answer['content']  # NIP-04's
        o = json.loads(direct.nip04Decrypt(b.key.secret, a.key.pubkey, offer['content']))
        r = json.loads(direct.nip04Decrypt(a.key.secret, b.key.pubkey, answer['content']))
        assert list(o) == ['v', 'type', 'sid', 'sdp'] and list(r) == ['v', 'type', 'sid', 'sdp']
        assert [o['v'], o['type'], r['v'], r['type'], o['sid'] == r['sid'], type(o['sid'])] == [1, 'offer', 1, 'answer', True, str]
        assert 0 < len(o['sid']) <= 64
        assert o['sdp'] == 'v=0 offer pc1' and r['sdp'] == 'v=0 answer pc2'
        assert o['sdp'] not in offer['content'] and r['sdp'] not in answer['content']  # no sdp in the clear
        assert rtc.made[0].config == {'iceServers': ICE['ice_servers']}
        assert rtc.made[0].channel.label == CHANNEL == 'nostr'
        await until(lambda: [(x['peer'], x['state']) for x in b.incoming()] == [(a.key.pubkey, 'open')])

    async def test_the_events_are_signed_and_the_content_opens_only_for_the_two(self, realnet):
        net = realnet
        a, b = net.party(), net.party()
        await a.dial(b.key.pubkey)
        offer = net.sent[0]
        assert direct.verifyEvent(offer)
        stranger = net.newKey()
        with pytest.raises(Exception):
            direct.nip04Decrypt(stranger.secret, a.key.pubkey, offer['content'])
        with pytest.raises(Exception):
            direct.nip04Decrypt(b.key.secret, stranger.pubkey, offer['content'])

    async def test_the_whole_sdp_goes_in_one_event_once_gathering_is_complete_no_trickle_a_gathering_that_hangs_is_cut_off(self, realnet, rtc):
        net = realnet
        rtc.hold = True  # it never completes
        a, b = net.party(), net.party()
        t0 = time.monotonic()
        try:
            await a.dial(b.key.pubkey)
        except Exception:
            pass
        assert time.monotonic() - t0 >= 0.045  # gatherMs 50: waited, then sent
        assert net.sent[0]['pubkey'] == a.key.pubkey  # one offer, whatever the answerer then does
        assert json.loads(direct.nip04Decrypt(b.key.secret, a.key.pubkey, net.sent[0]['content']))['sdp'].startswith('v=0 offer')

    async def test_with_gathering_done_at_once_there_is_no_wait(self, realnet):
        a, b = realnet.party(gatherMs=60_000), realnet.party()
        await asyncio.wait_for(a.dial(b.key.pubkey), 3)  # gatherMs is a limit, not a delay

    async def test_no_ice_servers_no_offer_is_sent(self, realnet):
        net = realnet
        a, b = net.party(ice=Ice(refuse)), net.party()
        with pytest.raises(direct.NeverReached, match='(?i)ice'):  # nothing was sent: ours, not the link's
            await a.dial(b.key.pubkey)
        assert net.sent == [] and net.rtc.made == []

    async def test_an_answer_that_never_comes_the_dial_fails_and_its_connection_is_closed(self, realnet, rtc):
        net = realnet
        a, b = net.party(answerMs=300), net.party()
        net.on = False
        with pytest.raises(RuntimeError, match='(?i)answer') as err:
            await a.dial(b.key.pubkey)
        assert rtc.made[0].closed
        assert not isinstance(err.value, direct.NeverReached)  # the offer went out: the peer's failure, which the bridge counts

    async def test_a_dial_is_to_a_pubkey_only(self, realnet):
        a = realnet.party()
        for bad in ('', 'x', 'F' * 64, 'f' * 63, 'f' * 65, None, 5):
            with pytest.raises(ValueError):
                await a.dial(bad)
        assert realnet.sent == []

    async def test_no_relay_took_the_setup_message(self, realnet, rtc):
        net = realnet
        a, b = net.party(publish=False), net.party()
        with pytest.raises(direct.NeverReached, match='(?i)relay'):  # ours, not the link's: the bridge does not count it
            await a.dial(b.key.pubkey)
        assert rtc.made[0].closed

    async def test_a_bad_answer_is_ignored_another_senders_with_the_right_session_a_wrong_session_not_for_us_not_signed_stale(self, realnet, rtc, clock):
        net = realnet
        a, b = net.party(answerMs=1500), net.party()  # the bad answers all reach it before it times out
        net.on = False
        dialing = asyncio.ensure_future(a.dial(b.key.pubkey))
        await until(lambda: len(net.sent) == 1)
        o = json.loads(direct.nip04Decrypt(b.key.secret, a.key.pubkey, net.sent[0]['content']))
        rtc.RTCPeerConnection({})  # pc2: what the good answer's sdp names
        rtc.RTCPeerConnection({})  # pc3: what every bad answer's names, so one that is applied shows as pc3 and not as the good one
        other = net.newKey()

        def answer(sender, sid, at=None, to=None, sdp='v=0 answer pc3', **kw):
            return net.message(sender, a.key.pubkey, {'v': 1, 'type': 'answer', 'sid': sid, 'sdp': sdp}, at=at, tags=[['p', to or a.key.pubkey]], **kw)
        good = answer(b.key, o['sid'], sdp='v=0 answer pc2')
        await a.onSignal(answer(other, o['sid']))  # a stranger knowing the session id
        await a.onSignal(answer(b.key, 'other-sid'))
        await a.onSignal(answer(b.key, o['sid'], at=clock() - 1000))  # stale
        await a.onSignal({**good, 'sig': '0' * 128})  # not signed
        await a.onSignal(answer(b.key, o['sid'], to=other.pubkey))  # addressed to another
        await a.onSignal({**good, 'content': 'garbage'})  # the id no longer holds
        await a.onSignal(net.message(b.key, a.key.pubkey, None, content='garbage'))  # signed, not an encryption
        await tick()  # onSignal never waits: let the dial go on with an answer that joined it, if one did
        assert not dialing.done() and rtc.made[0].remote is None  # none was applied
        assert len(rtc.made) == 3
        await a.onSignal(good)  # the right one still is
        assert (await dialing).readyState == 'open'
        assert rtc.made[0].remote.sdp == 'v=0 answer pc2'

    # what onSignal drops: the message is not for us, not fresh, not whole, not signed, or past a limit. Each case is one
    # change to an offer that would be answered; the first test below is that offer, answered.
    async def test_a_good_offer_is_answered_and_this_is_the_one_the_next_tests_spoil(self, realnet):
        net = realnet
        b, k = net.party(openMs=50), net.newKey()
        offer = net.offer(k, b.key.pubkey, sid='the-sid')
        await b.onSignal(offer)
        [answer] = net.sent
        assert [answer['kind'], answer['pubkey'], answer['tags']] == [KIND_SIGNAL, b.key.pubkey, [['p', k.pubkey]]]
        m = json.loads(direct.nip04Decrypt(k.secret, b.key.pubkey, answer['content']))
        assert (m['v'], m['type'], m['sid']) == (1, 'answer', 'the-sid') and m['sdp'].startswith('v=0 answer')

    SPOILED = {
        'stale': lambda net, b, k: net.offer(k, b.key.pubkey, at=net.clock() - 121),
        'from the future': lambda net, b, k: net.offer(k, b.key.pubkey, at=net.clock() + 121),
        'our own': lambda net, b, k: net.offer(b.key, b.key.pubkey),
        'not for us (another p tag)': lambda net, b, k: net.offer(k, b.key.pubkey, tags=[['p', net.newKey().pubkey]]),
        'no p tag': lambda net, b, k: net.offer(k, b.key.pubkey, tags=[['e', b.key.pubkey]]),
        'no tags': lambda net, b, k: net.offer(k, b.key.pubkey, tags=[]),
        'the p tag has no value': lambda net, b, k: net.offer(k, b.key.pubkey, tags=[['p']]),
        'another kind': lambda net, b, k: net.offer(k, b.key.pubkey, kind=4),
        'a bad signature': lambda net, b, k: {**net.offer(k, b.key.pubkey), 'sig': '0' * 128},
        'a signature that is not hex': lambda net, b, k: {**net.offer(k, b.key.pubkey), 'sig': 'x' * 128},
        'content changed after signing': lambda net, b, k: {**net.offer(k, b.key.pubkey), 'content': net.c.nip04Encrypt(k.secret, b.key.pubkey, '{}')},
        'an id that is not the hash': lambda net, b, k: {**net.offer(k, b.key.pubkey), 'id': 'f' * 64},
        'signed by another key': lambda net, b, k: {**net.offer(k, b.key.pubkey), 'pubkey': net.newKey().pubkey},
        'sdp over 50,000': lambda net, b, k: net.offer(k, b.key.pubkey, sdp='v=0 offer pc1 ' + 'x' * (50_001 - 14)),
        'an empty sdp': lambda net, b, k: net.offer(k, b.key.pubkey, sdp=''),
        'a sdp that is not a string': lambda net, b, k: net.offer(k, b.key.pubkey, sdp=5),
        'not json': lambda net, b, k: net.message(k, b.key.pubkey, None, content=net.c.nip04Encrypt(k.secret, b.key.pubkey, 'not json')),
        'json that is not an object': lambda net, b, k: net.message(k, b.key.pubkey, ['offer']),
        'json null': lambda net, b, k: net.message(k, b.key.pubkey, None),
        'a version that is not 1': lambda net, b, k: net.message(k, b.key.pubkey, {'v': 2, 'type': 'offer', 'sid': 'z', 'sdp': 'v=0 offer pc1'}),
        'a version true': lambda net, b, k: net.message(k, b.key.pubkey, {'v': True, 'type': 'offer', 'sid': 'z', 'sdp': 'v=0 offer pc1'}),
        'no version': lambda net, b, k: net.message(k, b.key.pubkey, {'type': 'offer', 'sid': 'z', 'sdp': 'v=0 offer pc1'}),
        'a type that is neither': lambda net, b, k: net.message(k, b.key.pubkey, {'v': 1, 'type': 'hello', 'sid': 'z', 'sdp': 'v=0 offer pc1'}),
        'an empty session id': lambda net, b, k: net.offer(k, b.key.pubkey, sid=''),
        'a session id of 65 characters': lambda net, b, k: net.offer(k, b.key.pubkey, sid='s' * 65),
        'a session id that is not a string': lambda net, b, k: net.offer(k, b.key.pubkey, sid=7),
        'content that is not an encryption': lambda net, b, k: net.message(k, b.key.pubkey, None, content='garbage'),
        'encrypted to someone else': lambda net, b, k: net.message(k, net.newKey().pubkey, {'v': 1, 'type': 'offer', 'sid': 'z', 'sdp': 'v=0 offer pc1'}, tags=[['p', b.key.pubkey]]),
        'an answer nobody asked for': lambda net, b, k: net.message(k, b.key.pubkey, {'v': 1, 'type': 'answer', 'sid': 'z', 'sdp': 'v=0 answer pc1'}),
        'a sdp the connection refuses': lambda net, b, k: net.offer(k, b.key.pubkey, sdp='junk'),
    }

    @pytest.mark.parametrize('what', list(SPOILED))
    async def test_dropped(self, realnet, what):
        net = realnet
        net.rtc.RTCPeerConnection({})  # pc1, which the sdps above name
        b, k = net.party(openMs=50), net.newKey()
        await b.onSignal(self.SPOILED[what](net, b, k))
        assert net.sent == []  # no answer
        assert b.incoming() == []

    async def test_the_bounds_of_what_is_taken_are_taken(self, realnet):
        net = realnet
        net.rtc.RTCPeerConnection({})
        b = net.party(openMs=50)
        for i, kw in enumerate((dict(at=net.clock() - 120), dict(at=net.clock() + 120), dict(sid='s' * 64),
                                dict(sdp='v=0 offer pc1 ' + 'x' * (50_000 - 14)))):
            before = len(net.sent)
            await b.onSignal(net.offer(net.newKey(), b.key.pubkey, **kw))
            assert len(net.sent) == before + 1, kw

    async def test_the_same_event_twice_is_answered_once_and_a_forgery_of_it_does_not_stand_in_for_it(self, realnet):
        net = realnet
        net.rtc.RTCPeerConnection({})
        b, k = net.party(openMs=50), net.newKey()
        offer = net.offer(k, b.key.pubkey)
        await b.onSignal({**offer, 'sig': '0' * 128})  # same id, not signed: dropped, and not remembered
        assert net.sent == []
        await b.onSignal(offer)
        await b.onSignal(offer)
        await b.onSignal(dict(offer))
        assert len(net.sent) == 1

    async def test_a_setup_message_that_is_not_an_event_is_ignored(self, realnet):
        net = realnet
        b = net.party(openMs=50)
        for junk in (None, 'x', 5, [], {}, {'kind': KIND_SIGNAL}, {'kind': KIND_SIGNAL, 'tags': 'p', 'created_at': 'now'}):
            await b.onSignal(junk)
        assert net.sent == [] and b.incoming() == []

    async def test_no_ice_servers_an_offer_is_not_answered(self, realnet):
        net = realnet
        net.rtc.RTCPeerConnection({})
        b = net.party(ice=Ice(refuse), openMs=50)
        offer = net.offer(net.newKey(), b.key.pubkey)
        made = len(net.rtc.made)
        await b.onSignal(offer)
        assert net.sent == [] and len(net.rtc.made) == made  # no connection was made for it

    async def test_an_offer_is_bounded_per_sender_the_7th_in_600_seconds_gets_no_answer_and_the_window_slides(self, realnet, clock):
        net = realnet
        a, b, c = net.party(answerMs=300), net.party(), net.party()
        for _ in range(6):
            await a.dial(b.key.pubkey)
            await tick()
        answered = lambda: len([e for e in net.sent if e['pubkey'] == b.key.pubkey])
        assert answered() == 6
        with pytest.raises(RuntimeError, match='(?i)answer'):
            await a.dial(b.key.pubkey)  # the 7th
        assert answered() == 6
        await c.dial(b.key.pubkey)  # another sender has its own count
        assert answered() == 7
        clock.t += 599
        with pytest.raises(RuntimeError, match='(?i)answer'):
            await a.dial(b.key.pubkey)
        clock.t += 1  # the first six are 600 s old now
        await a.dial(b.key.pubkey)
        assert answered() == 8

    async def test_16_senders_make_links_the_17th_gets_no_answer_and_one_of_the_16_dialling_again_is_not_a_17th(self, realnet):
        net = realnet
        b = net.party()
        dialers = [net.party(answerMs=300) for _ in range(17)]
        channels = []
        for d in dialers[:16]:
            channels.append(await d.dial(b.key.pubkey))
            await tick()
        await until(lambda: len(b.incoming()) == 16)
        before = len(net.sent)
        with pytest.raises(RuntimeError, match='(?i)answer'):
            await dialers[16].dial(b.key.pubkey)
        assert len(net.sent) == before + 1  # its offer, no answer
        assert len(b.incoming()) == 16 and dialers[16].key.pubkey not in [x['peer'] for x in b.incoming()]
        await dialers[3].dial(b.key.pubkey)  # one of the 16 again: its own place
        await tick()
        assert len(b.incoming()) == 16
        channels[5].close()  # a place frees when a link goes: the 17th is answered then
        await until(lambda: len(b.incoming()) == 15)
        await dialers[16].dial(b.key.pubkey)
        await until(lambda: dialers[16].key.pubkey in [x['peer'] for x in b.incoming()])

    async def test_the_same_sender_dialling_again_replaces_its_earlier_incoming_link(self, realnet):
        net = realnet
        a, b = net.party(), net.party()
        first = await a.dial(b.key.pubkey)
        await until(lambda: len(b.incoming()) == 1)
        second = await a.dial(b.key.pubkey)
        await until(lambda: first.readyState == 'closed')  # the earlier one is closed
        await tick()
        assert second.readyState == 'open' and [x['peer'] for x in b.incoming()] == [a.key.pubkey]

    async def test_the_incoming_cap_and_the_per_sender_count_are_numbers_to_set(self, realnet):
        net = realnet
        b = net.party(maxIn=1, offersPer=2)
        a, c = net.party(answerMs=300), net.party(answerMs=300)
        await a.dial(b.key.pubkey)
        with pytest.raises(RuntimeError, match='(?i)answer'):
            await c.dial(b.key.pubkey)  # the cap is one
        await a.dial(b.key.pubkey)  # the same sender: its own place
        with pytest.raises(RuntimeError, match='(?i)answer'):
            await a.dial(b.key.pubkey)  # a third offer, and two are what a sender may make in a window


# --- the seam ---------------------------------------------------------------------------------------------------------

async def test_filters_asks_for_kind_25050_addressed_to_us_since_now(clock, rtc):
    k = Key('s', fakePubkey('s'))
    d = Direct(key=k, central=lambda: Ice(), RTCPeerConnection=rtc.RTCPeerConnection, now=clock, **FAKE_CRYPTO)
    clock.t += 500
    assert d.filters() == [{'kinds': [25050], '#p': [k.pubkey], 'since': T0}]


async def test_the_numbers_are_the_apps(clock, rtc):
    d = Direct(key=Key('s', fakePubkey('s')), central=lambda: Ice(), RTCPeerConnection=rtc.RTCPeerConnection, now=clock)
    assert (d.gatherMs, d.answerMs, d.openMs, d.maxIn, d.offersPer, d.offerWindowS, d.skewS, d.keepMax, d.keepPerStream, d.subsPerLink) == (
        5000, 20_000, 15_000, 16, 6, 600, 120, 1000, 50, 20)
    assert CHANNEL == 'nostr' and direct.SERVED == [34600, 34601]


def test_importing_direct_needs_neither_nostr_sdk_nor_aiortc():
    import subprocess
    import sys
    here = Path(direct.__file__).resolve().parent.parent  # neuron-lite
    code = (f"import sys; sys.path.insert(0, {str(here)!r}); sys.modules['nostr_sdk'] = None; sys.modules['aiortc'] = None; "
            "import satorineuron.direct as d; d.Direct(key=d.Key('a', 'b'), central=lambda: None, RTCPeerConnection=object)")
    r = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, timeout=120, env={**__import__('os').environ})
    assert r.returncode == 0, r.stderr
