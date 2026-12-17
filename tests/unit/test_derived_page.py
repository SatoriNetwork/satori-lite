"""Derived streams, sitting 4b: the Pub/Sub page (docs/derived-streams.md, "Pub/Sub page"). What a derived row says in the
Source cell, the private marks, the nag that counts no private row, the drawer's line and Edit button, and the zone that
Show my code sends.

The page's own functions run in node (skipped where there is none), cut out of the rendered page by name, so what is
tested is the code the browser gets; what draws the table and the drawer is looked at in a browser on seeded data. The
text of the page is pinned only for what node cannot run (the markup, the fetch).
"""
import json
import re
import shutil
import subprocess
from types import SimpleNamespace
from unittest import mock

import pytest

from satorineuron.network_db import NetworkDB

needs_node = pytest.mark.skipif(shutil.which('node') is None, reason='no node here to run the page\'s functions')

KM = 'owntracks-ab-km-per-day'
LOC = 'owntracks-ab-location'


@pytest.fixture
def page(tmp_path):
    from web.app import create_app
    import web.routes as routes
    neuron = SimpleNamespace(networkDB=NetworkDB(str(tmp_path / 'network.db')))
    app = create_app(testing=True)
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['wallet_open'] = True
        sess['session_id'] = 'sid'
    with mock.patch.dict(routes._session_wallets, {'sid': mock.MagicMock()}), \
            mock.patch.object(routes, 'get_startup', return_value=neuron):
        yield client.get('/p2p').get_data(as_text=True)


def function_source(page, name):
    """`function name(...) {...}` as the page has it, cut by its braces."""
    start = re.search(rf'^[ \t]*(async )?function {name}\(', page, re.M).start()
    depth, i = 0, page.index('{', start)
    for j in range(i, len(page)):
        depth += {'{': 1, '}': -1}.get(page[j], 0)
        if depth == 0:
            return page[start:j + 1]
    raise AssertionError(name)


def run(page, names, code, classifications=('weather',)):
    """Run `code` in node beside the page's functions `names`; what it logs (one JSON) comes back."""
    script = '\n'.join([
        f'const CLASSIFICATIONS = {json.dumps([{"value": c} for c in classifications])}; let pubsAllItems = [];',
        *(function_source(page, n) for n in ('pubDelEscapeHtml', 'esc', *names)),
        code])
    done = subprocess.run(['node', '-e', script], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


DERIVED = {'transform': 'km_moved', 'inputs': [{'stream_name': LOC, 'provider_pubkey': 'p'}], 'tz': 'Europe/London',
           'tz_from': 'set', 'cursor': 1797465600}   # 17 Dec 00:00 UTC: the last window ended there


# ── The Source cell ──────────────────────────────────────────────────

@needs_node
def test_a_derived_row_says_what_it_derives_and_not_original(page):
    got = run(page, ['pubSourceCell'], f'''console.log(JSON.stringify([
        pubSourceCell({{source_stream_name: null, derived: {json.dumps(DERIVED)}}}),
        pubSourceCell({{source_stream_name: null, derived: {{...{json.dumps(DERIVED)}, inputs: [
            {{stream_name: 'a'}}, {{stream_name: 'b'}}]}}}}),
        pubSourceCell({{source_stream_name: '{KM}'}}),
        pubSourceCell({{source_stream_name: null}}),
        pubSourceCell({{source_stream_name: null, derived: {{...{json.dumps(DERIVED)}, transform: '<b>'}}}})]))''')
    assert 'km_moved of owntracks-ab-location' in got[0] and 'Original' not in got[0]
    assert 'km_moved of a, b' in got[1]
    assert KM in got[2] and 'Original' not in got[2]                  # the prediction stream of a stream: as it was
    assert 'badge bg-info">Original' in got[3]                         # a data source: as it was
    assert '<b>' not in got[4] and '&lt;b&gt;' in got[4]               # a name is whatever its maker wrote


# ── The private mark ─────────────────────────────────────────────────

@needs_node
def test_a_private_row_has_the_mark_and_a_public_one_has_none(page):
    got = run(page, ['isPrivateRow', 'privateMark'], '''console.log(JSON.stringify([
        privateMark({privacy: 'private'}, 'why'), privateMark({privacy: 'public'}, 'why'),
        privateMark({}, 'why'), privateMark({privacy: 'friends'}, 'why'), privateMark({privacy: 'private'}, '"x"')]))''')
    assert 'private-mark' in got[0] and 'title="why"' in got[0] and '>lock<' in got[0]
    assert got[1] == '' and got[2] == ''          # public, and a row with no privacy (the column's default)
    assert 'private-mark' in got[3]                # any level but public is private
    assert '&quot;x&quot;' in got[4]               # the text is escaped into the attribute


def test_both_tables_mark_their_private_rows(page):
    """The names of the rows of the publications and of the subscriptions carry it (what draws them is seen in a browser)."""
    assert "privateMark(p, 'Private: kept on this neuron, never published.')" in page
    assert "privateMark(s, 'Private: its data stays on this neuron" in page


# ── The nag ──────────────────────────────────────────────────────────

@needs_node
def test_the_nag_counts_no_private_row_and_no_derived_one(page):
    got = run(page, ['isPrivateRow', 'pubsMissingClassification'], f'''
        pubsAllItems = [
            {{stream_name: 'gold', source_stream_name: null, tags: '', privacy: 'public', active: 1}},      // counts
            {{stream_name: 'silver', source_stream_name: null, tags: [], active: 1}},                        // counts
            {{stream_name: 'private-one', source_stream_name: null, tags: '', privacy: 'private', active: 1}},
            {{stream_name: '{KM}', source_stream_name: null, tags: '', privacy: 'private', active: 1,
              derived: {json.dumps(DERIVED)}}},
            {{stream_name: 'public-km', source_stream_name: null, tags: '', privacy: 'public', active: 1,
              derived: {json.dumps(DERIVED)}}},                                // a derived row: no data source to classify
            {{stream_name: '{KM}_pred', source_stream_name: '{KM}', tags: '', privacy: 'private', active: 1}},
            {{stream_name: 'classed', source_stream_name: null, tags: 'weather', privacy: 'public', active: 1}},
            {{stream_name: 'gone', source_stream_name: null, tags: '', privacy: 'public', active: 0}}];
        console.log(JSON.stringify(pubsMissingClassification().map(p => p.stream_name)))''')
    assert got == ['gold', 'silver']


# ── The drawer ───────────────────────────────────────────────────────

@needs_node
def test_the_drawers_line_has_the_zone_and_the_last_day_done(page):
    got = run(page, ['pubDerivedLine'], f'''
        const d = {json.dumps(DERIVED)};
        const at = (tz, cursor) => pubDerivedLine({{...d, tz, cursor}});
        console.log(JSON.stringify({{
            london: pubDerivedLine(d),
            // the same 16 Dec, whatever the zone's offset: its cursor is its midnight of the 17th
            kolkata: at('Asia/Kolkata', 1797445800), la: at('America/Los_Angeles', 1797494400),
            none: at('Europe/London', null), nozone: pubDerivedLine({{...d, tz: null}}),
            utc: pubDerivedLine({{...d, tz: 'UTC', tz_from: 'default'}}),
            utc_set: pubDerivedLine({{...d, tz: 'UTC', tz_from: 'set'}}),
            nowhere: at('Not/AZone', 1797465600)}}))''')
    assert got['london'] == 'Days in Europe/London, through 16 Dec.'
    assert got['kolkata'] == 'Days in Asia/Kolkata, through 16 Dec.'
    assert got['la'] == 'Days in America/Los_Angeles, through 16 Dec.'
    assert got['none'] == 'Days in Europe/London, none done yet.'
    assert got['nozone'].startswith('Days in UTC, through 16 Dec.')
    assert got['utc'].startswith('Days in UTC, through 16 Dec.') and 'Show my code' in got['utc']   # never known: says how
    assert got['utc_set'] == 'Days in UTC, through 16 Dec.'                                          # UTC chosen: nothing to do
    assert got['nowhere'] == 'Days in Not/AZone.'                                                    # a zone this browser lacks


def test_the_drawer_hides_edit_for_a_derived_row_and_shows_its_line(page):
    assert 'id="pubDrawerEdit"' in page and 'id="pubDrawerNote"' in page
    assert "document.getElementById('pubDrawerEdit').style.display = d ? 'none' : ''" in page
    assert "note.textContent = d ? pubDerivedLine(d) : ''" in page
    opened = function_source(page, 'openPubDrawer')
    assert 'syncPubDrawerHead()' in opened and opened.index('pubDrawerStream = ') < opened.index('syncPubDrawerHead()')
    assert 'syncPubDrawerHead()' in function_source(page, 'loadPublications')   # a reload re-reads the line


def test_a_derived_row_has_no_add_class_link(page):
    assert 'isOriginal && !inactive && !p.derived' in page


# ── Show my code ─────────────────────────────────────────────────────

def test_show_my_code_sends_the_browsers_zone_and_a_new_code_sends_none(page):
    shown = function_source(page, 'showIngestCode')
    assert "const zone = url === '/api/ingest/code' ? browserZone() : undefined" in shown
    assert "headers: {'Content-Type': 'application/json'}, body: JSON.stringify({tz: zone})" in shown
    assert 'Intl.DateTimeFormat().resolvedOptions().timeZone' in function_source(page, 'browserZone')
    assert "showIngestCode('/api/ingest/code/new', btn)" in page


def test_show_my_code_reads_whether_the_zone_was_taken(page):
    shown = function_source(page, 'showIngestCode')
    assert 'data.tz_taken === true' in shown and 'loadPublications()' in shown      # the lines change: read them again
    assert 'data.tz_taken === false' in shown and 'your days stay as they were' in shown


@needs_node
def test_the_browsers_zone_is_what_intl_gives_or_nothing(page):
    got = run(page, ['browserZone'], '''console.log(JSON.stringify([browserZone() === Intl.DateTimeFormat().resolvedOptions().timeZone,
        (() => { const was = Intl.DateTimeFormat; Intl.DateTimeFormat = () => { throw new Error('none'); };
                 try { return browserZone(); } finally { Intl.DateTimeFormat = was; } })() ?? null]))''')
    assert got == [True, None]


# ── The stored value ─────────────────────────────────────────────────
# One reader of what a stored observation holds: the whole observation JSON ({"stream_name","timestamp","value","seq_num"}:
# everything received, every private publication) or what a public publication saves, str(value).

OBS = '{"stream_name": "s", "timestamp": 1797465600, "value": %s, "seq_num": 12}'
POINT = {'_type': 'location', 'lat': 51.5, 'lon': -0.12, 'tst': 1797465600}
READER = ['readStoredValue', 'storedValueText', 'tryParseFloat']


@needs_node
def test_a_number_reads_the_same_stored_bare_or_wrapped(page):
    got = run(page, READER, f'''const wrapped = {json.dumps(OBS % '14.09')}, bare = '14.09';
        console.log(JSON.stringify([tryParseFloat(wrapped), tryParseFloat(bare), storedValueText(wrapped), storedValueText(bare),
            tryParseFloat({json.dumps(OBS % '"14.09"')}), tryParseFloat('4.4e-07'), tryParseFloat({json.dumps(OBS % '0')}),
            tryParseFloat('12 km'), tryParseFloat('rain'), tryParseFloat(null), tryParseFloat('')]))''')
    assert got == [14.09, 14.09, '14.09', '14.09', 14.09, 4.4e-07, 0, 12, None, None, None]


@needs_node
def test_an_object_value_is_its_json_in_a_table_and_no_point_on_a_chart(page):
    point = json.dumps(POINT)
    got = run(page, READER, f'''const wrapped = {json.dumps(OBS % point)}, bare = {json.dumps(point)};
        console.log(JSON.stringify([storedValueText(wrapped), storedValueText(bare), tryParseFloat(wrapped), tryParseFloat(bare),
            storedValueText({json.dumps(OBS % 'null')}), storedValueText({json.dumps(OBS % 'true')}),
            storedValueText({json.dumps(OBS % '"rain"')}), storedValueText('rain'), storedValueText(null), storedValueText(''),
            tryParseFloat({json.dumps(OBS % 'true')}), tryParseFloat({json.dumps(OBS % '[1, 2]')}), tryParseFloat('[1, 2]')]))''')
    assert got[0] == got[1] == point.replace(': ', ':').replace(', ', ',')       # its JSON, compact: not [object Object]
    assert got[2] is None and got[3] is None
    assert got[4:10] == ['', 'true', 'rain', 'rain', '', '']
    assert got[10:] == [None, None, None]


@needs_node
def test_a_long_value_is_cut_for_a_table_and_whole_in_the_csv(page):
    long, quoted = 'x' * 100, OBS % json.dumps('a, "b"')     # a value with a comma and a quote in it
    got = run(page, READER + ['buildObsCsv'], f'''const o = (value, seq) => ({{seq_num: seq, observed_at: 1797465600, received_at: 1797465601, value}});
        console.log(JSON.stringify([storedValueText({json.dumps(long)}, 80), storedValueText('short', 80), buildObsCsv([
            o({json.dumps(OBS % '14.09')}, 1), o('3.5', 2), o({json.dumps(OBS % json.dumps(POINT))}, 3), o({json.dumps(OBS % 'null')}, 4),
            o({json.dumps(quoted)}, 5), o(null, 6)])]))''')
    assert got[0] == 'x' * 80 + '...' and got[1] == 'short'
    point = json.dumps(POINT, separators=(',', ':')).replace('"', '""')
    assert got[2].split('\n') == [
        'seq_num,observed_at,received_at,value', '1,1797465600,1797465601,14.09', '2,1797465600,1797465601,3.5',
        f'3,1797465600,1797465601,"{point}"', '4,1797465600,1797465601,', '5,1797465600,1797465601,"a, ""b"""', '6,1797465600,1797465601,']


@needs_node
def test_a_chart_has_its_points_in_time_order_whatever_order_the_rows_came_in(page):
    """The rows come newest first by when they were saved: no order at all for a derived stream's days, saved in one pass."""
    got = run(page, READER + ['chartPoints'], f'''const wrap = (v) => {json.dumps(OBS)}.replace('%s', v);
        const at = (observed_at, value, received_at = 1797504586) => ({{observed_at, received_at, created_at: received_at, value}});
        console.log(JSON.stringify([
            chartPoints([at(300, wrap('3')), at(100, wrap('1')), at(400, '4'), at(200, wrap('2'))], 'received_at'),
            chartPoints([at(100, wrap({json.dumps(json.dumps(POINT))})), at(200, 'rain'), at(300, null), at(400, wrap('0'))], 'received_at'),
            chartPoints([at(null, '5', 600), at(0, '6', 500)], 'created_at'), chartPoints([], 'received_at')]))''')
    assert got[0] == [{'x': 100000, 'y': 1}, {'x': 200000, 'y': 2}, {'x': 300000, 'y': 3}, {'x': 400000, 'y': 4}]
    assert got[1] == [{'x': 400000, 'y': 0}]                       # an object, a word and none are no point; 0 is
    assert got[2] == [{'x': 500000, 'y': 6}, {'x': 600000, 'y': 5}]   # with no observed time, the time it came in
    assert got[3] == []


def test_every_place_a_stored_value_is_shown_or_drawn_reads_it_through_the_one_reader(page):
    """Two charts, two drawer tables, two exports: none keeps its own copy of the unwrap."""
    obs, pub = function_source(page, 'renderObsChart'), function_source(page, 'renderPubChart')
    assert "chartPoints(obsDrawerData.observations, 'received_at')" in obs and "chartPoints(obsDrawerData.predictions, 'created_at')" in obs
    assert "chartPoints(pubDrawerData.observations, 'received_at')" in pub and "chartPoints(pubDrawerData.predictions, 'created_at')" in pub
    assert 'tryParseFloat(r.value)' in function_source(page, 'chartPoints')
    for name in ('renderObsDrawer', 'renderPubDrawerTable'):
        assert 'storedValueText(' in function_source(page, name)
    assert 'storedValueText(o.value)' in function_source(page, 'buildObsCsv')
    assert 'readStoredValue(' in function_source(page, 'storedValueText') and 'readStoredValue(' in function_source(page, 'tryParseFloat')
    assert 'JSON.parse(val)' not in page and 'JSON.parse(o.value)' not in page
    assert page.count('parsed.value') == 1 and page.count("'stream_name' in parsed") == 1       # unwrapped in one place
