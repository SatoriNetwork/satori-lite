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
import html as htmllib
import json
import re
import shutil
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest import mock

import pytest

from satorilib.satori_nostr import SatoriNostrConfig
from satorineuron.direct import _Link, link_label
from tests.test_direct_links import (  # noqa: F401  (the fixtures: a neuron on the harness, a Direct over fake peer connections)
    direct_links, dial_pass, dialer, follow, keys, neuron, pub, relay, rtc)
from tests.test_network_pipeline import harness  # noqa: F401

# NIP-19's own example: this key and this npub (https://github.com/nostr-protocol/nips/blob/master/19.md)
HEX = '3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d'
NPUB = 'npub180cvv07tjdrrgpa0j7j7tmnyl2yr6yr7l8j4s3evf6u64th6gkwsyjh6w6'
NPUB_OF_7 = 'npub1qurswpc8qurswpc8qurswpc8qurswpc8qurswpc8qurswpc8qursnvjvl7'  # of pub(7), '07' * 32
LABEL = 'webrtc:npub180cvv07'  # 'webrtc:' and the first 12 characters of the npub, as the app names a link (contractflow.js linkName)


class NoRelays(dict):
    """`_networkClients` that fails the test on any read: a link is not a relay, and the page's link block is not read from them."""

    def _no(self, *a, **k):
        raise AssertionError('the links were read from _networkClients')
    __getitem__ = __iter__ = __len__ = __contains__ = get = items = keys = values = _no


def out(peer, state):
    """A link this neuron dialed, as `_networkLinkOpen` keeps it, its bridge in this state."""
    return SimpleNamespace(provider=peer, label=link_label(peer), bridge=SimpleNamespace(state=state), client=None, task=None)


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


# ── One name for a peer ──────────────────────────────────────────────

class TestOneName:
    """The log (`link.label`, in `_networkListen` and the lines about a link) and the page's row name a peer by one function."""

    def test_it_is_webrtc_and_the_first_12_characters_of_the_npub(self):
        assert link_label(HEX) == LABEL
        assert link_label(pub(7)) == 'webrtc:' + NPUB_OF_7[:12]

    async def test_the_label_of_a_link_dialed_is_the_one_of_its_row(self, neuron, dialer):
        follow(neuron, pub(1), 'a')
        neuron._networkClients = {'ws://a': relay(pub(1))}
        await dial_pass(neuron)
        [row] = neuron.networkDirectSnapshot()['links']
        assert neuron._networkLinks[pub(1)].label == row['label'] == link_label(pub(1))
        assert row['label'].startswith('webrtc:npub1')

    async def test_a_drop_is_logged_under_it_too(self, neuron, monkeypatch):
        said = []
        monkeypatch.setattr('satorineuron.logging.info', lambda text, **k: said.append(text))
        neuron._networkLinkEnd = mock.AsyncMock()
        neuron._networkLinkDropped(pub(1))
        assert [t for t in said if 'dropped' in t] == [f'Network: direct link to {link_label(pub(1))} dropped']
        await asyncio.sleep(0)

    async def test_what_the_listener_is_given_is_it_too(self, neuron, dialer):
        follow(neuron, pub(1), 'a')
        neuron._networkClients = {'ws://a': relay(pub(1))}
        listened = []

        async def listen(label, client=None):
            listened.append(label)
            await asyncio.Event().wait()
        neuron._networkListen = listen
        await dial_pass(neuron)
        for _ in range(100):
            if listened:
                break
            await asyncio.sleep(0.01)
        assert listened == [neuron.networkDirectSnapshot()['links'][0]['label']]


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
        yield SimpleNamespace(get=lambda: client.get('/api/network/relays'), app=app,
                              settings=lambda: client.get('/settings').get_data(as_text=True))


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


# ── The settings page ────────────────────────────────────────────────

needs_node = pytest.mark.skipif(shutil.which('node') is None, reason="no node here to run the page's functions")

CALM = 'No direct links yet. They come up with publishers that take them; the relays carry everything meanwhile.'
OFF = {
    'config': "Direct links are off in this neuron's config ('direct links').",
    'no-webrtc': 'This image has no WebRTC (aiortc), so direct links are off. The relays carry everything.',
    'failed': 'Direct links could not start (the log says why).',
    'starting': 'Direct links start with the network connection.',
}
ON = {'on': True, 'off': None}


def row(state, direction='out', label=LABEL, peer=HEX):
    return {'peer': peer, 'label': label, 'direction': direction, 'state': state}


def function_source(page, name):
    """`function name(...) {...}` as the page has it, cut by its braces."""
    start = re.search(rf'^[ \t]*(async )?function {name}\(', page, re.M).start()
    depth, i = 0, page.index('{', start)
    for j in range(i, len(page)):
        depth += {'{': 1, '}': -1}.get(page[j], 0)
        if depth == 0:
            return page[start:j + 1]
    raise AssertionError(name)


def run(page, names, code):
    """Run `code` in node beside the page's own functions `names`; the one JSON it logs comes back."""
    script = '\n'.join([*(function_source(page, n) for n in ('esc', *names)), code])
    done = subprocess.run(['node', '-e', script], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def shown(page, direct, links):
    """What the page's functions make of this answer of the route: {line, html}."""
    return run(page, ['directLinksLine', 'directLinksHtml'],
               f'const d = {json.dumps(direct)}, l = {json.dumps(links)};'
               'console.log(JSON.stringify({line: directLinksLine(d, l), html: directLinksHtml(d, l)}));')


@pytest.fixture
def text(neuron, page):
    """The settings page, as the neuron serves it."""
    return page.settings()


@needs_node
class TestPageWords:
    """What the block says, in each state of the route's answer. It never says a link is up when none is open."""

    @pytest.mark.parametrize('why', sorted(OFF))
    def test_off_says_why(self, text, why):
        got = shown(text, {'on': False, 'off': why}, [])
        assert got['line'] == OFF[why]
        assert OFF[why] in htmllib.unescape(got['html']) and 'set-direct-row' not in got['html']  # as the browser reads the markup

    def test_off_for_a_reason_it_does_not_know_still_says_it_is_off(self, text):
        assert shown(text, {'on': False, 'off': 'a-new-reason'}, [])['line'] == 'Direct links are off.'
        assert shown(text, {'on': False, 'off': None}, [])['line'] == 'Direct links are off.'

    def test_off_wins_over_any_link_it_is_given(self, text):
        got = shown(text, {'on': False, 'off': 'config'}, [row('open')])
        assert got['line'] == OFF['config'] and 'set-direct-row' not in got['html'] and 'Linked' not in got['html']

    def test_on_with_no_link_is_the_calm_line(self, text):
        got = shown(text, ON, [])
        assert got['line'] == CALM and CALM in got['html'] and 'set-direct-row' not in got['html']

    def test_on_with_links_not_yet_open_is_linking_with_all_of_them(self, text):
        assert shown(text, ON, [row('connecting')])['line'] == 'Linking directly with 1 app or Lite\u2026'
        assert shown(text, ON, [row('connecting', peer=pub(1)), row('connecting', 'in', peer=pub(2))])['line'] == \
            'Linking directly with 2 apps or Lites\u2026'

    def test_on_with_open_links_is_linked_with_the_open_ones(self, text):
        assert shown(text, ON, [row('open')])['line'] == 'Linked directly with 1 app or Lite.'
        assert shown(text, ON, [row('open'), row('open', 'in', peer=pub(2))])['line'] == 'Linked directly with 2 apps or Lites.'

    def test_a_link_still_connecting_is_not_counted_as_linked(self, text):
        got = shown(text, ON, [row('open'), row('connecting', peer=pub(1)), row('connecting', 'in', peer=pub(2))])
        assert got['line'] == 'Linked directly with 1 app or Lite.'

    @pytest.mark.parametrize('state', ['connecting', 'closed', 'OPEN', '', None])
    def test_it_never_says_linked_or_open_when_no_link_is_open(self, text, state):
        got = shown(text, ON, [row(state)])
        assert 'Linked' not in got['html'] and 'Open' not in got['html'] and 'open' not in got['html'].replace('set-direct', '')
        assert got['line'].startswith('Linking directly with 1 app or Lite')

    def test_without_a_direct_in_the_answer_it_says_nothing(self, text):
        got = run(text, ['directLinksLine', 'directLinksHtml'],
                  'console.log(JSON.stringify({a: directLinksHtml(undefined, undefined), b: directLinksHtml(null, [{state: "open"}]),'
                  ' c: directLinksLine(undefined, undefined)}));')
        assert got == {'a': '', 'b': '', 'c': ''}


@needs_node
class TestPageRows:

    def test_a_row_for_each_link_in_the_order_it_is_given_with_its_name_state_and_direction(self, text):
        html = shown(text, ON, [row('open', 'out', 'webrtc:npub1aaaaaaa', pub(1)), row('connecting', 'in', 'webrtc:npub1bbbbbbb', pub(2))])['html']
        rows = re.findall(r'<div class="set-direct-row">(.*?)</div>', html)
        assert len(rows) == 2
        assert re.sub(r'<[^>]+>', ' ', rows[0]).split() == ['webrtc:npub1aaaaaaa', 'Open', 'Outgoing']
        assert re.sub(r'<[^>]+>', ' ', rows[1]).split() == ['webrtc:npub1bbbbbbb', 'Connecting', 'Incoming']
        assert '<span class="mono">webrtc:npub1aaaaaaa</span>' in rows[0]

    def test_a_name_is_made_safe_as_text(self, text):
        html = shown(text, ON, [row('open', label='webrtc:<img src=x onerror=alert(1)>')])['html']
        assert '<img' not in html and '&lt;img' in html

    def test_the_rows_are_not_a_table_row_the_phone_width_would_hide_a_column_of(self, text):
        html = shown(text, ON, [row('open'), row('connecting', 'in', peer=pub(2))])['html']
        assert not re.search(r'<t[dhr]|<table|set-table', html)

    def test_no_row_has_a_button_a_badge_or_a_warning_colour(self, text):
        html = shown(text, ON, [row('open'), row('connecting', 'in', peer=pub(2))])['html']
        for bad in ('<button', 'badge', 'danger', 'warning', 'text-success', '#ef4444', 'onclick'):
            assert bad not in html
        assert not re.search(r'<[^>]+style=', html)  # colours are the page's classes, not made here

    def test_the_line_is_said_once_above_the_rows(self, text):
        html = shown(text, ON, [row('open')])['html']
        assert html.index('Linked directly with 1 app or Lite.') < html.index('set-direct-row')


@needs_node
class TestPageWiring:

    def test_the_block_is_its_own_div_under_the_relays_table_and_not_in_it(self, text):
        card = text[text.index('Connected relays'):text.index('Run your own relay')]
        assert card.count('id="directLinks"') == 1
        assert card.index('id="relaysTable"') < card.index('id="directLinks"')
        table = card[card.index('id="relaysTable"'):card.index('id="directLinks"')]
        assert table.count('<div') == table.count('</div>') and 'id="relaysPagination"' in table  # the table's div is closed before it

    def load(self, text, data, relays_fail=False):
        """`loadRelays()` of the page in node, its fetch answering `data`; the elements it touched, and the relays it kept."""
        return run(text, ['loadRelays', 'renderDirectLinks', 'directLinksLine', 'directLinksHtml'], '''
            const els = {}, el = (id) => (els[id] ||= {id, style: {}, className: '', textContent: '', innerHTML: ''});
            const document = {getElementById: el};
            let relaysAllItems = [], relaysCurrentPage = 1, drawn = 0;
            function renderRelaysPage() { drawn++; }
            globalThis.fetch = async () => { if (%s) throw new Error('down'); return {json: async () => (%s)}; };
            loadRelays().then(() => console.log(JSON.stringify({els, relaysAllItems, drawn})));
        ''' % ('true' if relays_fail else 'false', json.dumps(data)))

    def test_with_no_relay_at_all_the_block_is_still_drawn(self, text):
        got = self.load(text, {'relays': [], 'direct': ON, 'links': [row('open')]})
        assert got['els']['relaysEmpty']['style']['display'] == 'block'
        assert 'Linked directly with 1 app or Lite.' in got['els']['directLinks']['innerHTML']
        assert got['els']['directLinks']['style']['display'] == 'block'

    def test_with_relays_the_block_is_drawn_and_the_relays_are_only_the_relays(self, text):
        relays = [{'relay_url': 'wss://a', 'source': 'local'}]
        got = self.load(text, {'relays': relays, 'direct': ON, 'links': [row('open'), row('connecting', peer=pub(2))]})
        assert got['relaysAllItems'] == relays and got['drawn'] == 1
        assert got['els']['networkStatus']['textContent'] == '1 relay'
        assert 'set-direct-row' in got['els']['directLinks']['innerHTML']

    def test_the_hero_count_is_the_relays_alone(self, text):
        got = run(text, ['loadRelays', 'renderDirectLinks', 'directLinksLine', 'directLinksHtml'], '''
            const els = {}, el = (id) => (els[id] ||= {id, style: {}, className: '', textContent: '', innerHTML: ''});
            const document = {getElementById: el}; el('setHeroRelaysCount');
            let relaysAllItems = [], relaysCurrentPage = 1;
            function renderRelaysPage() {}
            globalThis.fetch = async () => ({json: async () => ({relays: [{relay_url: 'wss://a'}], direct: {on: true, off: null},
                links: [{label: 'x', state: 'open', direction: 'out'}, {label: 'y', state: 'open', direction: 'in'}]})});
            loadRelays().then(() => console.log(JSON.stringify(els.setHeroRelaysCount.textContent)));
        ''')
        assert got == 1

    def test_the_old_answer_without_direct_leaves_the_block_empty_and_hidden(self, text):
        got = self.load(text, {'relays': [{'relay_url': 'wss://a'}]})
        assert got['els']['directLinks']['innerHTML'] == '' and got['els']['directLinks']['style']['display'] == 'none'

    def test_a_failed_load_clears_the_block_rather_than_leave_a_claim_up(self, text):
        got = run(text, ['loadRelays', 'renderDirectLinks', 'directLinksLine', 'directLinksHtml'], '''
            const els = {}, el = (id) => (els[id] ||= {id, style: {}, className: '', textContent: '', innerHTML: ''});
            const document = {getElementById: el};
            let relaysAllItems = [], relaysCurrentPage = 1;
            function renderRelaysPage() {}
            let down = false;
            globalThis.fetch = async () => { if (down) throw new Error('down');
                return {json: async () => ({relays: [], direct: {on: true, off: null}, links: [{label: 'x', state: 'open', direction: 'out'}]})}; };
            loadRelays().then(() => { down = true; return loadRelays(); })
                .then(() => console.log(JSON.stringify({html: els.directLinks.innerHTML, display: els.directLinks.style.display,
                    status: els.networkStatus.textContent})));
        ''')
        assert got == {'html': '', 'display': 'none', 'status': 'Error'}


@needs_node
class TestPageWithTheRoute:
    """The route's own answers (the real StartupDag, Direct and Bridge) through the page's own functions."""

    def say(self, text, page):
        body = page.get().get_json()
        return shown(text, body['direct'], body['links'])['line']

    def test_off_for_the_config(self, neuron, page, text):
        direct_links(False)
        neuron._networkDirectInit()
        assert self.say(text, page) == OFF['config']

    def test_off_for_an_image_without_webrtc(self, neuron, page, text, monkeypatch):
        monkeypatch.setitem(sys.modules, 'aiortc', None)
        monkeypatch.delitem(sys.modules, 'satorineuron.direct_rtc', raising=False)
        neuron._networkDirectInit()
        assert self.say(text, page) == OFF['no-webrtc']

    def test_on_with_none_yet(self, neuron, page, text):
        neuron._networkDirectInit()
        assert self.say(text, page) == CALM

    async def test_on_with_a_link_the_pass_opened_it_is_linking_and_not_linked(self, neuron, page, text, dialer):
        follow(neuron, pub(1), 'a')
        neuron._networkClients = {'ws://a': relay(pub(1))}
        await dial_pass(neuron)
        neuron._networkClients = NoRelays()
        assert self.say(text, page) == 'Linking directly with 1 app or Lite\u2026'
        neuron._networkLinks[pub(1)].bridge._piping = object()  # its channel carries frames
        assert self.say(text, page) == 'Linked directly with 1 app or Lite.'


# ── The Local relay card: the pipe to the neuron's own relay ─────────

LINE = 'Apps and Lites linked directly to this neuron can also read what this relay holds of your own public streams, with no open port.'


def relay_up(neuron, running=True):
    """The neuron's relay manager, as far as the route reads it: `status()` of a relay that runs, or of one that does not."""
    neuron.localRelay = SimpleNamespace(status=lambda: {
        'running': running, 'running_mode': 'public' if running else 'off', 'desired_mode': 'public' if running else 'off',
        'public_port': 7777, 'private_port': 7778, 'last_error': None})


class TestRelayCardRoute:
    """`direct_links` is true when the pipe is in play: direct links are on AND the neuron's own relay runs. That is the whole condition
    (`Direct.relay()` is asked for the relay's address on each REQ, which is only answered while the relay runs)."""

    def get(self, neuron, page):
        client = page.app.test_client()
        with client.session_transaction() as sess:
            sess['wallet_open'] = True
            sess['session_id'] = 'sid'
        return client.get('/api/settings/relay/status').get_json()

    def test_on_and_the_relay_runs_is_a_pipe(self, neuron, page):
        neuron._networkDirectInit()
        relay_up(neuron)
        assert self.get(neuron, page)['direct_links'] is True

    def test_the_relay_off_is_none(self, neuron, page):
        neuron._networkDirectInit()
        relay_up(neuron, running=False)
        assert self.get(neuron, page)['direct_links'] is False

    @pytest.mark.parametrize('how', ['config', 'starting'])
    def test_direct_links_off_is_none_whatever_the_relay_does(self, neuron, page, how):
        if how == 'config':
            direct_links(False)
            neuron._networkDirectInit()
        relay_up(neuron)
        assert self.get(neuron, page)['direct_links'] is False

    def test_a_direct_that_could_not_be_made_is_none(self, neuron, page, monkeypatch):
        monkeypatch.setattr('satorineuron.direct.Direct', mock.Mock(side_effect=RuntimeError('no')))
        neuron._networkDirectInit()
        relay_up(neuron)
        assert self.get(neuron, page)['direct_links'] is False

    def test_without_a_relay_manager_it_is_none_and_the_rest_of_the_answer_is_as_it_was(self, neuron, page):
        neuron._networkDirectInit()  # no localRelay on the neuron
        body = self.get(neuron, page)
        assert body == {'last_error': 'Relay manager is not available in this runtime.', 'desired_mode': 'off',
                        'running_mode': 'off', 'running': False, 'direct_links': False}

    def test_the_rest_of_a_status_is_the_managers_own(self, neuron, page):
        neuron._networkDirectInit()
        relay_up(neuron)
        body = self.get(neuron, page)
        assert body['public_port'] == 7777 and body['running'] is True and body['nostr_pubkey'] == neuron.nostrPubkey

    def test_the_settings_page_gets_the_same_answer(self, neuron, page):
        neuron._networkDirectInit()
        relay_up(neuron)
        assert '"direct_links": true' in page.settings()  # `currentRelayStatus = {{ relay_status|tojson }}`


@needs_node
class TestRelayCardPage:

    def line(self, text, status):
        return run(text, ['relayDirectLine'], f'console.log(JSON.stringify(relayDirectLine({json.dumps(status)})));')

    def test_the_words_say_what_the_pipe_does_and_no_more(self, text):
        assert self.line(text, {'direct_links': True}) == LINE

    @pytest.mark.parametrize('status', [{'direct_links': False}, {}, {'running': True}, {'direct_links': None}])
    def test_otherwise_it_says_nothing(self, text, status):
        assert self.line(text, status) == ''

    def test_the_line_is_an_element_of_the_card_hidden_until_the_status_says_so(self, text):
        card = text[text.index('Local Relay Server'):text.index('id="relayStatusTableBody"')]  # the Local relay card, to its status table
        found = re.findall(r'<div[^>]*id="relayDirectLine"[^>]*>', card)
        assert len(found) == 1 and 'd-none' in found[0]
        assert card.index('id="relayNostrPubkey"') < card.index('id="relayDirectLine"')  # in the card's first section, with the stats

    def test_the_words_live_in_one_place_the_template_does_not_copy_them(self, text):
        assert text.count('with no open port') == 1

    def render(self, text, *statuses):
        """`renderRelayStatus` of the page for each status in turn, the card's line after each: [{hidden, text}]."""
        return run(text, ['renderRelayStatus', 'describeRelayStatus', 'relayDirectLine'], '''
            const els = {};
            const el = (id) => (els[id] ||= {id, style: {}, className: '', textContent: '', innerHTML: '', value: '', disabled: false,
                classes: new Set(id === 'relayDirectLine' ? ['d-none'] : []),
                classList: {add(c) { els[id].classes.add(c); }, remove(c) { els[id].classes.delete(c); },
                    toggle(c, force) { force ? els[id].classes.add(c) : els[id].classes.delete(c); return force; }},
                appendChild() {}});
            const document = {getElementById: el, createElement: () => ({})};
            let currentRelayStatus = null;
            function updateModeCards() {}
            function updateHeroPill() {}
            const out = [];
            for (const s of %s) {
                renderRelayStatus(s);
                out.push({hidden: els.relayDirectLine.classes.has('d-none'), text: els.relayDirectLine.textContent});
            }
            console.log(JSON.stringify(out));
        ''' % json.dumps(list(statuses)))

    def test_rendering_a_status_shows_the_line_and_the_next_one_takes_it_away(self, text):
        got = self.render(text, {'direct_links': True, 'running': True}, {'direct_links': False, 'running': False}, {'direct_links': True})
        assert got == [{'hidden': False, 'text': LINE}, {'hidden': True, 'text': ''}, {'hidden': False, 'text': LINE}]

    def test_an_answer_without_it_leaves_the_card_without_the_line(self, text):
        assert self.render(text, {'running': True}) == [{'hidden': True, 'text': ''}]
