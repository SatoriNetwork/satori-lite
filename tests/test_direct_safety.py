"""Direct links, safety: what a stranger can make the neuron do (a review of the whole: the core satorineuron/direct.py, the glue
direct_rtc.py, the bridge, start.py's hooks, the relays route and the settings page). Each test here began red against main
ae997c4; its docstring-less name says what the neuron does now. The numbers of the bounds are direct.py's (MAX_MESSAGE,
MAX_FILTERS, MAX_BUFFERED) and a relay's own: strfry takes 128 KB a message and 200 filters a REQ; a link takes 20 filters, as
the follower's REQ is one filter for each 200 streams of the one publisher it follows."""
import asyncio
import json
import logging
import time
from pathlib import Path

import pytest

from satorineuron import direct
from satorineuron.direct import KIND_DATASTREAM_DATA
from satorineuron.nostr_filter import matches, select
from tests.fake_direct import Emitter, until
from tests.test_direct import Ice, net, own, refuse, rtc, clock, tick, up  # noqa: F401  (the fixtures)


# --- the offers: a stranger's keys are free, the places are 16 ------------------------------------------------------------

class TestOffers:
    async def test_40_offers_at_once_from_40_keys_are_answered_16_times_not_40(self, net, rtc):
        b = net.party(gatherMs=300, openMs=300)
        offers = [net.offer(net.newKey(), b.key.pubkey, sid=f's{i}') for i in range(40)]
        await asyncio.gather(*(b.onSignal(o) for o in offers))
        assert len(net.sent) == 16  # the answers sent: the 17th and the rest were refused where they came

    async def test_offers_that_fail_do_not_keep_their_places(self, net, rtc):
        b = net.party(gatherMs=300, openMs=300)
        bad = [net.offer(net.newKey(), b.key.pubkey, sid=f's{i}', sdp='v=0 offer nobody') for i in range(30)]
        await asyncio.gather(*(b.onSignal(o) for o in bad))
        assert net.sent == []
        await asyncio.gather(*(b.onSignal(net.offer(net.newKey(), b.key.pubkey, sid=f'g{i}')) for i in range(16)))
        assert len(net.sent) == 16  # all 16 places were free

    async def test_one_sender_offering_again_while_its_first_gathers_is_one_place(self, net, rtc):
        b = net.party(gatherMs=300, openMs=300)
        a = net.newKey()
        others = [net.offer(net.newKey(), b.key.pubkey, sid=f'o{i}') for i in range(15)]
        again = [net.offer(a, b.key.pubkey, sid=f'a{i}') for i in range(3)]
        await asyncio.gather(*(b.onSignal(o) for o in others + again))
        assert len(net.sent) == 18  # 15 others and 3 of the one (its own place each time: 16 keys, not 18)


# --- a refusal is said: the dialer waits in vain, so the publisher's log is where the reason can be read --------------------------

class TestRefusalsAreSaid:
    """An offer that is not answered is told in the log at INFO, at most one line a minute for each reason: a publisher at its
    cap, or probed, shows it (the dialer sits until its answerMs and backs off an hour, with nothing to read on its side)."""

    @staticmethod
    def told(caplog):
        return [r.getMessage() for r in caplog.records if r.name == 'satorineuron.direct' and r.levelno == logging.INFO
                and 'refused' in r.getMessage()]

    async def test_a_link_past_the_cap_is_said_once_for_all_that_come_at_once(self, net, rtc, caplog):
        caplog.set_level(logging.INFO, 'satorineuron.direct')
        b = net.party(gatherMs=300, openMs=300, maxIn=1)
        await asyncio.gather(*(b.onSignal(net.offer(net.newKey(), b.key.pubkey, sid=f's{i}')) for i in range(4)))
        [line] = self.told(caplog)  # three refused, one line
        assert 'full' in line

    async def test_the_seventh_offer_of_a_key_in_the_window_is_said_with_its_name(self, net, rtc, caplog):
        caplog.set_level(logging.INFO, 'satorineuron.direct')
        b = net.party(gatherMs=300, openMs=300, offersPer=2)
        a = net.newKey()
        for i in range(3):
            await b.onSignal(net.offer(a, b.key.pubkey, sid=f'a{i}'))
        [line] = self.told(caplog)
        assert 'offers' in line and direct.link_label(a.pubkey) in line

    async def test_each_reason_has_its_own_line_and_the_same_reason_speaks_again_after_a_minute(self, net, rtc, clock, caplog):
        caplog.set_level(logging.INFO, 'satorineuron.direct')
        b = net.party(gatherMs=300, openMs=300, maxIn=1)

        async def full():  # three at once: one takes the place, two are refused
            await asyncio.gather(*(b.onSignal(net.offer(net.newKey(), b.key.pubkey, sid=f's{i}')) for i in range(3)))

        async def forged():
            await b.onSignal({**net.offer(net.newKey(), b.key.pubkey), 'sig': 'f' * 128})
        await full()
        await forged()
        assert len(self.told(caplog)) == 2  # a line for each reason
        await full()
        await forged()
        assert len(self.told(caplog)) == 2  # the same two reasons, in the same minute
        clock.t += 61
        await full()
        await forged()
        assert len(self.told(caplog)) == 4

    async def test_a_bad_signature_is_said(self, net, rtc, caplog):
        caplog.set_level(logging.INFO, 'satorineuron.direct')
        b = net.party(gatherMs=300, openMs=300)
        forged = {**net.offer(net.newKey(), b.key.pubkey), 'sig': 'f' * 128}
        await b.onSignal(forged)
        [line] = self.told(caplog)
        assert 'signature' in line
        assert b.incoming() == [] and net.sent == []

    async def test_no_ice_servers_is_said(self, net, rtc, caplog):
        caplog.set_level(logging.INFO, 'satorineuron.direct')
        b = net.party(ice=Ice(lambda: {'ice_servers': [], 'ttl': 3600}), gatherMs=300, openMs=300)
        await b.onSignal(net.offer(net.newKey(), b.key.pubkey))
        [line] = self.told(caplog)
        assert 'ice servers' in line

    async def test_a_setup_that_is_answered_says_nothing(self, net, rtc, caplog):
        caplog.set_level(logging.INFO, 'satorineuron.direct')
        b = net.party(gatherMs=300, openMs=300)
        await b.onSignal(net.offer(net.newKey(), b.key.pubkey))
        assert len(net.sent) == 1 and self.told(caplog) == []


# --- an ended link is said: nothing else in the log says which peer's link went, or why ---------------------------------------

class TestAnEndedLinkIsSaid:
    """`_gone` writes one INFO line with the link's label (the log's and the settings page's name of it) and the reason, once
    however many ways a link has of ending at the same time (the neuron ends it, then its channel's close comes)."""

    @staticmethod
    def told(caplog):
        return [r.getMessage() for r in caplog.records if r.name == 'satorineuron.direct' and r.levelno == logging.INFO
                and 'ended' in r.getMessage()]

    async def test_a_channel_the_peer_closed_is_said_with_the_peers_label(self, net, caplog):
        link = await up(net)
        caplog.set_level(logging.INFO, 'satorineuron.direct')
        link.ch.close()
        await until(lambda: link.b.incoming() == [])
        [line] = self.told(caplog)
        assert direct.link_label(link.a.key.pubkey) in line and 'channel closed' in line

    async def test_a_peer_that_stopped_answering_is_said_so(self, net, caplog):
        link = await up(net)
        caplog.set_level(logging.INFO, 'satorineuron.direct')
        link.b._incoming[link.a.key.pubkey].pc.silent = True  # what the connection says of consent that expired
        link.ch.close()
        await until(lambda: link.b.incoming() == [])
        [line] = self.told(caplog)
        assert direct.link_label(link.a.key.pubkey) in line and 'the peer stopped answering' in line

    async def test_a_link_replaced_by_a_newer_dial_is_said_so_once_and_the_new_one_is_not(self, net, caplog):
        link = await up(net)
        caplog.set_level(logging.INFO, 'satorineuron.direct')
        old = link.b._incoming[link.a.key.pubkey]
        await link.a.dial(link.b.key.pubkey)
        await until(lambda: link.b._incoming[link.a.key.pubkey] is not old and [x['state'] for x in link.b.incoming()] == ['open'])
        await tick()  # the old channel's close comes after, to a link that is ended already
        [line] = self.told(caplog)
        assert direct.link_label(link.a.key.pubkey) in line and 'replaced by a newer link from the same key' in line
        assert old.state == 'closed'

    async def test_a_message_over_the_cap_is_said_once(self, net, caplog):
        link = await up(net)
        caplog.set_level(logging.INFO, 'satorineuron.direct')
        link.send('x' * (direct.MAX_MESSAGE + 1))
        await until(lambda: link.b.incoming() == [])
        await tick()  # the channel's close comes after, to a link that is ended already
        [line] = self.told(caplog)
        assert direct.link_label(link.a.key.pubkey) in line and 'over' in line and str(direct.MAX_MESSAGE) in line

    async def test_a_peer_that_does_not_read_is_said_once(self, net, caplog):
        link = await up(net)
        caplog.set_level(logging.INFO, 'satorineuron.direct')
        link.ch.other.bufferedAmount = 4 * 1024 * 1024
        link.send(['REQ', 'x', {'kinds': [KIND_DATASTREAM_DATA]}])
        await until(lambda: link.b.incoming() == [])
        await tick()
        [line] = self.told(caplog)
        assert direct.link_label(link.a.key.pubkey) in line and 'not read' in line

    async def test_stopping_says_each_link_that_it_ended(self, net, caplog):
        link = await up(net)
        caplog.set_level(logging.INFO, 'satorineuron.direct')
        link.b.stop()
        await tick()
        [line] = self.told(caplog)
        assert direct.link_label(link.a.key.pubkey) in line and 'stopped' in line

    async def test_a_link_that_is_still_up_says_nothing(self, net, caplog):
        link = await up(net)
        caplog.set_level(logging.INFO, 'satorineuron.direct')
        link.send(['REQ', 'x', {'kinds': [KIND_DATASTREAM_DATA]}])
        await until(lambda: [m[0] for m in link.got] == ['EOSE'])
        assert self.told(caplog) == []


# --- what a link says: bounded -----------------------------------------------------------------------------------------

def _kept(party, n=1000, streams=20):
    for i in range(n):
        party.record(own(party, f's{i % streams}', i, at=party.now() + i))


class TestWhatALinkSays:
    async def test_a_message_over_128_KiB_ends_the_link(self, net):
        link = await up(net)
        link.send(json.dumps(['REQ', 'x', {'#d': ['a' * 100] * 1500}]))  # about 160 KB
        await until(lambda: link.b.incoming() == [])
        assert [m for m in link.got if m[0] in ('EVENT', 'EOSE')] == []

    async def test_a_message_up_to_128_KiB_is_taken(self, net):
        link = await up(net)
        link.send(json.dumps(['REQ', 'x', {'#d': ['a' * 100] * 1200, 'kinds': [KIND_DATASTREAM_DATA]}]))  # about 120 KB
        await until(lambda: [m[0] for m in link.got] == ['EOSE'])

    async def test_a_req_of_21_filters_is_closed_not_answered_20_are_answered(self, net):
        link = await up(net)
        _kept(link.b, 5)
        link.send(['REQ', 'many', *({'kinds': [KIND_DATASTREAM_DATA]} for _ in range(21))])
        await until(lambda: link.got)
        assert link.got == [['CLOSED', 'many', 'error: too many filters']]
        assert 'many' not in link.b._incoming[link.a.key.pubkey].subs
        link.got.clear()
        link.send(['REQ', 'ok', *({'kinds': [KIND_DATASTREAM_DATA]} for _ in range(20))])
        await until(lambda: any(m[0] == 'EOSE' for m in link.got))

    def test_a_filter_of_10000_ids_against_1000_kept_events_is_no_wait(self):
        pk = 'a' * 64
        events = [{'id': f'{i:064x}', 'pubkey': pk, 'kind': 34601, 'created_at': 1000 + i, 'tags': [['d', f's{i % 20}']], 'content': ''}
                  for i in range(1000)]
        f = {'ids': [f'{i:064x}' for i in range(10_000, 20_000)], '#d': [f'x{i}' for i in range(10_000)]}
        t = time.perf_counter()
        assert select([f], events) == []
        assert time.perf_counter() - t < 0.5  # 8 s on main: the whole network loop waited

    def test_the_sets_answer_as_the_lists_did(self):
        e = {'id': 'a' * 64, 'pubkey': 'b' * 64, 'kind': 34601, 'created_at': 5, 'tags': [['d', 's1']], 'content': ''}
        yes = [{'ids': ['x', 'a' * 64]}, {'authors': ['b' * 64]}, {'kinds': [1, 34601.0]}, {'#d': ['s0', 's1']}, {'kinds': [34601, True, None]}]
        no = [{'ids': ['x', 1]}, {'authors': ['c' * 64, None]}, {'kinds': [True, 34602, '34601']}, {'#d': [1, 's2']}, {'kinds': []},
              {'kinds': [1, True]}]
        assert all(matches(f, e) for f in yes) and not any(matches(f, e) for f in no)

# What the neuron's process does with JSON nested deeper than it can read. py_ecc (web3 brings it in, so `import start` does) sets the
# recursion limit to 100000 when it is first imported, and at that limit json.loads of '[' * 60000 overflows the C stack: a segfault,
# the whole neuron gone, not an exception. start.py puts the limit back once its imports are done. Each runs in a process of its own,
# which imports start as the neuron does and then has the limit the neuron has.
SCRIPT = """
import asyncio, json, sys
import start
from tests.fake_direct import fakeRTC
from tests.test_direct import Net, Clock

async def main():
    net = Net(fakeRTC(), Clock(), real={real})
    errors = []
    asyncio.get_running_loop().set_exception_handler(lambda loop, ctx: errors.append(ctx))
    {body}
    await asyncio.sleep(0.1)
    result = ('OK' if not errors and ok() else 'NOT OK', errors[:1])
    await net.close()  # the links end: a line of the log, then the result is the last line
    print(*result)

asyncio.run(main())
"""
CHANNEL = """a, b = net.party(), net.party()
    ch = await a.dial(b.key.pubkey)
    await asyncio.sleep(0.05)
    got = []
    ch.on('message', got.append)
    ch.send('[' * 70000)
    await asyncio.sleep(0.1)
    ch.send(json.dumps(['REQ', 'x', {'kinds': [34601]}]))
    ok = lambda: any('EOSE' in m for m in got)"""
SETUP = """b, a = net.party(), net.newKey()
    for depth in (70000, 5000):
        await b.onSignal(net.message(a, b.key.pubkey, None, content=net.c.nip04Encrypt(a.secret, b.key.pubkey, '[' * depth)))
    await b.onSignal(net.offer(a, b.key.pubkey))
    await asyncio.sleep(0.2)
    ok = lambda: len(net.sent) == 1"""


def _runs(script):
    import os
    import subprocess
    import sys
    root = str(Path(__file__).parent.parent)
    done = subprocess.run([sys.executable, '-c', script], cwd=root, capture_output=True, text=True, timeout=120,
                          env={**os.environ, 'PYTHONPATH': os.pathsep.join(sys.path)})
    return done.returncode, done.stdout.strip(), done.stderr[-300:]


class TestJsonTooDeep:
    def test_importing_start_leaves_the_recursion_limit_where_json_cannot_overflow_the_stack(self):
        code, out, err = _runs("""
import json, sys
import start
print(sys.getrecursionlimit(), 'py_ecc' in sys.modules)
try:
    json.loads('[' * 70000)
except RecursionError:
    print('raised')
""")
        assert (code, out) == (0, '1000 True\nraised'), err  # py_ecc was imported, and its limit of 100000 is not the neuron's

    def test_a_message_over_a_link_nested_70000_deep_is_ignored_and_the_link_goes_on(self):
        code, out, err = _runs(SCRIPT.format(real=False, body=CHANNEL))
        assert (code, out.splitlines()[-1]) == (0, 'OK []'), err

    def test_a_setup_message_nested_70000_deep_is_ignored_and_the_next_offer_is_answered(self):
        pytest.importorskip('nostr_sdk')
        code, out, err = _runs(SCRIPT.format(real=True, body=SETUP))
        assert (code, out.splitlines()[-1]) == (0, 'OK []'), err


# --- what a link is sent: a peer that does not read ------------------------------------------------------------------------

class TestAPeerThatDoesNotRead:
    async def test_a_link_with_over_1_MiB_unsent_is_ended_and_nothing_more_is_queued_for_it(self, net):
        link = await up(net)
        _kept(link.b, 200)
        mine = link.ch.other  # the publisher's end
        mine.bufferedAmount = 4 * 1024 * 1024
        link.send(['REQ', 'x', {'kinds': [KIND_DATASTREAM_DATA]}])
        await until(lambda: link.b.incoming() == [])
        assert mine.sent == []

    async def test_a_link_with_little_unsent_is_served_as_before(self, net):
        link = await up(net)
        _kept(link.b, 3)
        link.ch.other.bufferedAmount = 1000
        link.send(['REQ', 'x', {'kinds': [KIND_DATASTREAM_DATA]}])
        await until(lambda: [m[0] for m in link.got] == ['EVENT', 'EVENT', 'EVENT', 'EOSE'])
        assert len(link.b.incoming()) == 1


# --- one link, one channel ---------------------------------------------------------------------------------------------------

class TestOneChannel:
    async def test_a_second_channel_of_the_same_label_is_closed_not_left_open(self, net):
        link = await up(net)
        pc = link.b._incoming[link.a.key.pubkey].pc
        extra = Emitter()
        extra.label, extra.closed = direct.CHANNEL, False
        extra.close = lambda: setattr(extra, 'closed', True)
        pc.emit('datachannel', extra)
        assert extra.closed
        assert [x['state'] for x in link.b.incoming()] == ['open']  # the first goes on
