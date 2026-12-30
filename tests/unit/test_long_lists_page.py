"""A neuron a year in, with a pool of hundreds: a stream's row says its latest value and forecast, a drawer says how much
of a stream it shows and comes into view, the exports write dates a spreadsheet reads, and a pool's long lists can be
narrowed by address.

The pages' own functions run in node, as in test_derived_page.py.
"""
import json
import subprocess
from types import SimpleNamespace
from unittest import mock

import pytest

from satorineuron.network_db import NetworkDB

from tests.unit.test_derived_page import function_source, needs_node

DAY = 1798588800   # 30 Dec 2026 00:00 UTC
KEY, RELAY = 'k' * 64, 'ws://relay'


@pytest.fixture
def client(tmp_path):
    from web.app import create_app
    import web.routes as routes
    db = NetworkDB(str(tmp_path / 'network.db'))
    neuron = SimpleNamespace(networkDB=db, _networkPlan=None)
    app = create_app(testing=True)
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['wallet_open'] = True
        sess['session_id'] = 'sid'
    client.db = db
    with mock.patch.dict(routes._session_wallets, {'sid': mock.MagicMock()}), \
            mock.patch.object(routes, 'get_startup', return_value=neuron):
        yield client


def run(page, names, code):
    """`code` in node beside the page's functions `names`; what it logs (one JSON) comes back."""
    script = '\n'.join([*(function_source(page, n) for n in names), code])
    done = subprocess.run(['node', '-e', script], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def stream(db, name, days, predicted=True):
    db.subscribe({'stream_name': name, 'nostr_pubkey': KEY, 'name': name, 'cadence_seconds': 86400}, RELAY)
    if predicted:
        db.add_publication(f'{name}_pred', source_stream_name=name, source_provider_pubkey=KEY)
    for d in range(days):
        at = DAY - (days - 1 - d) * 86400
        db.save_observation(name, KEY, value=str(d), seq_num=d + 1, observed_at=at, event_id=f'{name}-{d}')
        db.save_prediction(name, KEY, str(d + 0.5), observation_seq=d + 1, observed_at=at)


def test_a_subscription_says_its_latest_value_and_this_neurons_forecast(client):
    stream(client.db, 'river', 3)
    stream(client.db, 'quiet', 0, predicted=False)
    subs = {s['stream_name']: s for s in client.get('/api/network/subscriptions').get_json()['subscriptions']}
    assert (subs['river']['latest'], subs['river']['forecast']) == ('2', '2.5')
    assert (subs['quiet']['latest'], subs['quiet']['forecast']) == (None, None)


def test_a_stream_no_longer_predicted_shows_no_old_forecast(client):
    stream(client.db, 'river', 3, predicted=False)
    sub, = client.get('/api/network/subscriptions').get_json()['subscriptions']
    assert (sub['latest'], sub['forecast']) == ('2', None)


def test_a_drawer_is_told_how_many_the_stream_holds_beyond_the_rows_it_is_sent(client):
    stream(client.db, 'river', 60)
    got = client.get(f'/api/network/observations?stream_name=river&provider_pubkey={KEY}').get_json()
    assert (len(got['observations']), got['observation_count']) == (50, 60)
    assert (len(got['predictions']), got['prediction_count']) == (50, 60)


@pytest.fixture
def p2p(client):
    return client.get('/p2p').get_data(as_text=True)


@needs_node
def test_the_note_says_what_a_drawer_shows_and_where_the_rest_is(p2p):
    got = run(p2p, ['shownNote'], '''console.log(JSON.stringify([shownNote(50, 365, 10000), shownNote(50, 12000, 10000),
        shownNote(50, 365, 0), shownNote(50, 50, 10000), shownNote(0, 0, 10000), shownNote(3, undefined, 10000)]))''')
    assert got == ['Newest 50 of 365. Export CSV has all.', 'Newest 50 of 12,000. Export CSV has the newest 10,000.',
                   'Newest 50 of 365.', '', '', '']


def test_both_drawers_say_it_and_come_into_view(p2p):
    for opener, table, note in (('openObsDrawer', 'renderObsDrawer', 'obsDrawerShown'),
                                ('openPubDrawer', 'renderPubDrawerTable', 'pubDrawerShown')):
        assert "drawer.scrollIntoView({behavior: 'smooth', block: 'nearest'})" in function_source(p2p, opener)
        assert f"getElementById('{note}').textContent = shownNote(" in function_source(p2p, table)
        assert f"getElementById('{note}').textContent = ''" in function_source(p2p, opener)   # not the last stream's
        assert f'id="{note}"' in p2p


@needs_node
def test_an_export_time_is_a_date_in_utc(p2p):
    got = run(p2p, ['csvTime'], f'console.log(JSON.stringify([csvTime(new Date({DAY} * 1000)), csvTime(new Date("x"))]))')
    assert got == ['2026-12-30 00:00:00', '']


@needs_node
def test_the_predictions_export_has_dates_and_rounded_numbers(client):
    page = client.get('/local-predictions').get_data(as_text=True)
    got = run(page, ['parseTimestamp', 'csvTime', 'buildPredictionsCsv'], f'''console.log(JSON.stringify(buildPredictionsCsv([
        {{prediction_ts: '{DAY}', trend: 'up', predicted: 21.300000000000004, matched_observation: 20.947,
          obs_change: 0.10000000000000142, abs_error: 0.35300000000000153}},
        {{prediction_ts: 'soon', trend: 'flat', predicted: 12000, matched_observation: null, obs_change: null,
          abs_error: null}}])))''')
    assert got.split('\n') == [
        'prediction_time_utc,trend,predicted,matched_observation,observation_change,abs_error',
        '2026-12-30 00:00:00,up,21.3,20.947,0.1,0.353', '"soon",flat,12000,,,']


@needs_node
def test_a_pools_long_list_keeps_the_addresses_that_hold_what_is_typed(client):
    page = client.get('/stake').get_data(as_text=True)
    for name in ('workerList', 'lenderList'):
        assert f'id="{name}Filter"' in page and f'id="{name}None"' in page
        assert f"filterAddresses('{name}')" in page
    for loader, name in (('loadWorkers', 'workerList'), ('loadLenders', 'lenderList')):
        assert f"filterAddresses('{name}')" in function_source(page, loader)   # filled again, filtered again
    dom = '''const make = (addresses, typed) => {
            const els = {L: {querySelectorAll: () => rows}, LFilter: {value: typed, hidden: null}, LNone: {hidden: null}};
            const rows = addresses.map(a => ({style: {display: ''}, querySelector: () => ({textContent: a})}));
            globalThis.document = {getElementById: id => els[id]};
            filterAddresses('L');
            return [rows.filter(r => r.style.display !== 'none').length, els.LFilter.hidden, els.LNone.hidden];
        };
        const many = ['0xAbc1', '0xdef2', '0x3', '0x4', '0x5', '0x6'];
        console.log(JSON.stringify([make(many, ' ABC '), make(many, ''), make(many, 'zz'),
                                    make(many.slice(0, 5), 'abc'), make([], '')]))'''
    assert run(page, ['filterAddresses'], dom) == [
        [1, False, True], [6, False, True], [0, False, False], [5, True, True], [0, True, True]]
