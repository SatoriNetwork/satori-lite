"""Direct links on the settings page (lite-direct design, section 6 "The UI", piece 6): what the neuron tells the page.

`StartupDag.networkDirectSnapshot()` is the direct pass's own view of its links, taken when it is asked: whether direct links are
on (and if not, why), and one row for each link this neuron holds, the ones it dialed (`_networkLinks`, each with the state of
its bridge) and the ones others made to it (the Direct's `incoming()`). The relays route adds it to its answer as `links`
and `direct`. Neither ever reads `_networkClients`: a link is not a relay.

The three states the page must tell the truth about (it words them; these tests pin what it is told):
    off: `direct = {on: false, off: <why>}`: 'config' (the flag is off), 'no-webrtc' (this image has no aiortc), 'failed' (the
         Direct could not be made; the log says why), or 'starting' (the network loop has not made it yet);
    on, no links yet: `direct = {on: true, off: null}`, `links = []`;
    on, with links: the same, and `links` a row for each: {peer, label: 'webrtc:<npub start>', direction: 'in' | 'out', state}.
Through the real routes (web/routes.py), the real StartupDag methods on the harness, and the real Direct and Bridge.
"""
import asyncio
import sys
import time
from types import SimpleNamespace
from unittest import mock

import pytest

from satorilib.satori_nostr import SatoriNostrConfig
from satorineuron.direct import _Link
from tests.test_direct_links import (  # noqa: F401  (the fixtures: a neuron on the harness, a Direct over fake peer connections)
    direct_links, dial_pass, dialer, follow, keys, neuron, pub, relay, rtc)
from tests.test_network_pipeline import harness  # noqa: F401

# NIP-19's own example: this key and this npub (https://github.com/nostr-protocol/nips/blob/master/19.md)
HEX = '3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d'
NPUB = 'npub180cvv07tjdrrgpa0j7j7tmnyl2yr6yr7l8j4s3evf6u64th6gkwsyjh6w6'
LABEL = 'webrtc:npub180cvv07'  # 'webrtc:' and the first 12 characters of the npub, as the app names a link (contractflow.js linkName)


class NoRelays(dict):
    """`_networkClients` that fails the test on any read: a link is not a relay, and the page's link block is not read from them."""

    def _no(self, *a, **k):
        raise AssertionError('the links were read from _networkClients')
    __getitem__ = __iter__ = __len__ = __contains__ = get = items = keys = values = _no


def out(peer, state):
    """A link this neuron dialed, as `_networkLinkOpen` keeps it, its bridge in this state."""
    return SimpleNamespace(provider=peer, label=f'webrtc:{peer[:8]}', bridge=SimpleNamespace(state=state), client=None, task=None)


def incoming(neuron, peer, state):
    """A link a peer made to this neuron's Direct, in this state."""
    link = _Link(peer, pc=mock.Mock(), since=int(time.time()))
    link.state = state
    neuron._direct._incoming[peer] = link


# ── The snapshot ─────────────────────────────────────────────────────

class TestSnapshot:

    def test_before_the_network_loop_has_made_the_direct_it_is_off_for_starting(self, neuron):
        assert neuron.networkDirectSnapshot() == {'on': False, 'off': 'starting', 'links': []}

    def test_with_the_flag_off_it_is_off_for_the_config(self, neuron):
        direct_links(False)
        neuron._networkDirectInit()
        assert neuron.networkDirectSnapshot() == {'on': False, 'off': 'config', 'links': []}

    def test_an_image_without_aiortc_is_off_for_no_webrtc(self, neuron, monkeypatch):
        monkeypatch.setitem(sys.modules, 'aiortc', None)  # `import aiortc` raises ImportError
        monkeypatch.delitem(sys.modules, 'satorineuron.direct_rtc', raising=False)
        neuron._networkDirectInit()
        assert neuron.networkDirectSnapshot() == {'on': False, 'off': 'no-webrtc', 'links': []}

    def test_a_direct_that_could_not_be_made_is_off_for_failed(self, neuron, monkeypatch):
        monkeypatch.setattr('satorineuron.direct.Direct', mock.Mock(side_effect=RuntimeError('no')))
        neuron._networkDirectInit()
        assert neuron.networkDirectSnapshot() == {'on': False, 'off': 'failed', 'links': []}

    def test_the_flag_turned_off_after_a_direct_was_made_is_off_for_the_config(self, neuron):
        neuron._networkDirectInit()
        direct_links(False)
        neuron._networkDirectInit()  # the next loop
        assert neuron.networkDirectSnapshot()['off'] == 'config'

    def test_on_with_no_link_yet(self, neuron):
        neuron._networkDirectInit()
        assert neuron.networkDirectSnapshot() == {'on': True, 'off': None, 'links': []}

    def test_a_link_dialed_is_a_row_out_in_the_state_of_its_bridge(self, neuron):
        neuron._networkDirectInit()
        neuron._networkLinks = {HEX: out(HEX, 'open')}
        assert neuron.networkDirectSnapshot()['links'] == [{'peer': HEX, 'label': LABEL, 'direction': 'out', 'state': 'open'}]
        neuron._networkLinks = {HEX: out(HEX, 'connecting')}
        assert neuron.networkDirectSnapshot()['links'][0]['state'] == 'connecting'

    def test_a_link_a_peer_made_is_a_row_in_in_its_state(self, neuron):
        neuron._networkDirectInit()
        incoming(neuron, HEX, 'open')
        assert neuron.networkDirectSnapshot()['links'] == [{'peer': HEX, 'label': LABEL, 'direction': 'in', 'state': 'open'}]
        neuron._direct._incoming[HEX].state = 'connecting'
        assert neuron.networkDirectSnapshot()['links'][0]['state'] == 'connecting'

    def test_a_label_is_webrtc_and_the_start_of_the_npub(self, neuron):
        neuron._networkDirectInit()
        incoming(neuron, pub(7), 'open')
        [row] = neuron.networkDirectSnapshot()['links']
        assert row['label'].startswith('webrtc:npub1') and len(row['label']) == len('webrtc:') + 12
        assert pub(7) not in row['label']

    def test_the_rows_are_the_ones_dialed_first_then_the_ones_made_each_by_key(self, neuron):
        neuron._networkDirectInit()
        incoming(neuron, pub(3), 'open')
        incoming(neuron, pub(1), 'open')
        neuron._networkLinks = {pub(9): out(pub(9), 'open'), pub(4): out(pub(4), 'open')}
        assert [(r['direction'], r['peer']) for r in neuron.networkDirectSnapshot()['links']] == [
            ('out', pub(4)), ('out', pub(9)), ('in', pub(1)), ('in', pub(3))]

    def test_one_peer_linked_both_ways_is_two_rows(self, neuron):
        neuron._networkDirectInit()
        neuron._networkLinks = {HEX: out(HEX, 'open')}
        incoming(neuron, HEX, 'open')
        assert [(r['peer'], r['direction']) for r in neuron.networkDirectSnapshot()['links']] == [(HEX, 'out'), (HEX, 'in')]

    def test_it_is_a_copy_a_later_link_does_not_change(self, neuron):
        neuron._networkDirectInit()
        neuron._networkLinks = {HEX: out(HEX, 'open')}
        snap = neuron.networkDirectSnapshot()
        neuron._networkLinks.clear()
        assert len(snap['links']) == 1

    def test_it_never_reads_the_relay_clients(self, neuron):
        neuron._networkClients = NoRelays()
        neuron._networkDirectInit()
        neuron._networkLinks = {HEX: out(HEX, 'open')}
        incoming(neuron, pub(2), 'open')
        assert len(neuron.networkDirectSnapshot()['links']) == 2

    async def test_a_link_the_pass_opened_is_connecting_until_its_channel_is_up(self, neuron, dialer):
        follow(neuron, pub(1), 'a')
        neuron._networkClients = {'ws://a': relay(pub(1))}
        await dial_pass(neuron)
        assert [(r['peer'], r['direction'], r['state']) for r in neuron.networkDirectSnapshot()['links']] == [
            (pub(1), 'out', 'connecting')]

    async def test_and_open_once_its_bridge_carries_the_channel(self, neuron, dialer):
        follow(neuron, pub(1), 'a')
        neuron._networkClients = {'ws://a': relay(pub(1))}
        await dial_pass(neuron)
        neuron._networkLinks[pub(1)].bridge._piping = object()  # direct_bridge's own tests make a channel carry frames
        assert neuron.networkDirectSnapshot()['links'][0]['state'] == 'open'

    async def test_a_link_ended_is_gone_from_it(self, neuron, dialer):
        follow(neuron, pub(1), 'a')
        neuron._networkClients = {'ws://a': relay(pub(1))}
        await dial_pass(neuron)
        await neuron._networkLinkEnd(pub(1))
        assert neuron.networkDirectSnapshot()['links'] == []


# ── The relays route ─────────────────────────────────────────────────

@pytest.fixture
def page(neuron):
    """The settings page's request, in the unlocked browser, to the real route: `get()` is /api/network/relays' answer."""
    from web.app import create_app
    import web.routes as routes
    neuron.server.getRelays.return_value = []
    neuron.networkDB.upsert_relay('wss://relay.example')
    neuron._networkClients = NoRelays()
    with mock.patch.object(routes, 'get_startup', return_value=neuron), \
            mock.patch.dict(routes._session_wallets, {'sid': mock.MagicMock()}):
        app = create_app(testing=True)
        client = app.test_client()
        with client.session_transaction() as sess:
            sess['wallet_open'] = True
            sess['session_id'] = 'sid'
        yield SimpleNamespace(get=lambda: client.get('/api/network/relays'), app=app)


class TestRoute:

    def test_the_relays_are_what_they_were_and_the_links_are_apart_from_them(self, neuron, page):
        neuron._networkDirectInit()
        neuron._networkLinks = {HEX: out(HEX, 'open')}
        body = page.get().get_json()
        assert [r['relay_url'] for r in body['relays']] == ['wss://relay.example']
        assert [r['peer'] for r in body['links']] == [HEX]

    def test_off_for_the_config(self, neuron, page):
        direct_links(False)
        neuron._networkDirectInit()
        body = page.get().get_json()
        assert body['direct'] == {'on': False, 'off': 'config'} and body['links'] == []

    def test_off_for_an_image_without_webrtc(self, neuron, page, monkeypatch):
        monkeypatch.setitem(sys.modules, 'aiortc', None)
        monkeypatch.delitem(sys.modules, 'satorineuron.direct_rtc', raising=False)
        neuron._networkDirectInit()
        body = page.get().get_json()
        assert body['direct'] == {'on': False, 'off': 'no-webrtc'} and body['links'] == []

    def test_off_for_a_direct_that_could_not_be_made(self, neuron, page, monkeypatch):
        monkeypatch.setattr('satorineuron.direct.Direct', mock.Mock(side_effect=RuntimeError('no')))
        neuron._networkDirectInit()
        assert page.get().get_json()['direct'] == {'on': False, 'off': 'failed'}

    def test_off_for_starting_before_the_loop_has_made_it(self, neuron, page):
        assert page.get().get_json()['direct'] == {'on': False, 'off': 'starting'}

    def test_on_with_no_links_yet(self, neuron, page):
        neuron._networkDirectInit()
        body = page.get().get_json()
        assert body['direct'] == {'on': True, 'off': None} and body['links'] == []

    def test_on_with_links_each_with_its_peer_its_direction_and_its_state(self, neuron, page):
        neuron._networkDirectInit()
        neuron._networkLinks = {HEX: out(HEX, 'open')}
        incoming(neuron, pub(2), 'connecting')
        body = page.get().get_json()
        assert body['direct'] == {'on': True, 'off': None}
        assert [(r['peer'], r['label'], r['direction'], r['state']) for r in body['links']] == [
            (HEX, LABEL, 'out', 'open'), (pub(2), body['links'][1]['label'], 'in', 'connecting')]
        assert set(body['links'][0]) == {'peer', 'label', 'direction', 'state'}

    async def test_on_with_a_link_the_pass_opened(self, neuron, page, dialer):
        follow(neuron, pub(1), 'a')
        relays = {'ws://a': relay(pub(1))}
        neuron._networkClients = relays
        await dial_pass(neuron)
        neuron._networkClients = NoRelays()  # the pass is done: from here the page must not read them
        [row] = page.get().get_json()['links']
        assert (row['peer'], row['direction'], row['state']) == (pub(1), 'out', 'connecting')
        assert not any('127.0.0.1' in r['relay_url'] for r in neuron.networkDB.get_relays())  # no loopback url reached the table
        assert {r['relay_url'] for r in page.get().get_json()['relays']} == {'ws://relay-a', 'wss://relay.example'}

    def test_the_route_still_wants_the_login(self, neuron, page):
        r = page.app.test_client().get('/api/network/relays')
        assert r.status_code in (302, 401)
