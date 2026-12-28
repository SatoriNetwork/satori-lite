"""An agent's access to the neuron (docs/agent-mcp.md): a token the person makes in the unlocked browser, and the
routes under /api/own/ that take only that token: the streams, a stream's history, a stream's predictions and how
they have scored. Through the real routes, on a real NetworkDB.

The wall: no rule outside /api/own/ treats the token as anything, and no /api/own/ rule answers without it, so a
route added later is held to it by the test that walks the url_map.
"""
import asyncio
import hashlib
import itertools
import json
import os
import re
import shutil
import stat
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from satorineuron import ingest
from satorineuron.network_db import NetworkDB
from satorineuron.relay_ids import relay_uuid
from tests.neuron_start import start
from tests.test_network_pipeline import harness  # noqa: F401  (a fixture: StartupDag's real methods, no wallet)
from tests.unit.test_derived_page import function_source

ME = 'pub_me'
INGEST = 'pub_ingest'
OTHER = 'pub_other'
OTHER2 = 'pub_other2'
CENTRAL = 'pub_central'
LOC = 'owntracks-ab-location'
KM = 'owntracks-ab-km-per-day'
RELAY = 'wss://r1'
_seq = itertools.count(1)


@pytest.fixture
def neuron(tmp_path):
    return SimpleNamespace(networkDB=NetworkDB(str(tmp_path / 'data' / 'network.db')),
                           nostrPubkey=ME, aiengine=None, _networkPlan={'publisher': CENTRAL},
                           _numericObservationValue=start.StartupDag._numericObservationValue)    # the engine's own rule


@pytest.fixture
def folder(tmp_path):
    return str(tmp_path / 'config')


@pytest.fixture
def app(neuron, folder):
    from web.app import create_app
    import web.routes as routes
    import web.own as own
    with mock.patch.object(routes, 'get_startup', return_value=neuron), \
            mock.patch.object(own, '_config_folder', return_value=folder), \
            mock.patch.dict(routes._session_wallets, {'sid': mock.MagicMock()}):
        yield create_app(testing=True)


@pytest.fixture
def browser(app):
    """The person, in the unlocked browser."""
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['wallet_open'] = True
        sess['session_id'] = 'sid'
    return client


@pytest.fixture
def agent(app):
    """The agent: no session, no cookie."""
    return app.test_client()


@pytest.fixture
def token(browser):
    return browser.post('/api/agent-token').get_json()['token']


def bearer(token):
    return {'Authorization': f'Bearer {token}'}


def get(agent, token, path, **query):
    return agent.get(path, query_string=query, headers=bearer(token))


# ── The world the reads are made on ─────────────────────────────────

def _obs(db, stream, provider, at, value, envelope=True):
    """An observation as the neuron stores one: the whole observation JSON (a private stream, a relay's), or str(value)
    (a public publication's own)."""
    seq = next(_seq)
    raw = (json.dumps({'stream_name': stream, 'timestamp': at, 'value': value, 'seq_num': seq})
           if envelope else value)
    assert db.save_observation(stream, provider, raw, None, seq, at)


def _world(neuron):
    db = neuron.networkDB
    db.set_meta(ingest.META_PUBKEY, INGEST)
    db.subscribe({'stream_name': LOC, 'nostr_pubkey': INGEST, 'privacy': 'private'}, RELAY)
    db.add_derived(KM, 'km_moved', [{'stream_name': LOC, 'provider_pubkey': INGEST}], {}, 'default', ME)
    db.add_publication('lunch', privacy='private')
    db.add_publication('lunch_pred', source_stream_name='lunch', source_provider_pubkey=ME, privacy='private')
    db.subscribe({'stream_name': 'gold', 'nostr_pubkey': OTHER}, RELAY)
    db.subscribe({'stream_name': 'sat-1', 'nostr_pubkey': CENTRAL}, RELAY)
    for at in (100, 200, 300):
        _obs(db, LOC, INGEST, at, {'lat': 1.0, 'lon': 2.0, 'tst': at})
    for at in (1000, 2000):
        _obs(db, KM, ME, at, 4.5)


# ── The token ───────────────────────────────────────────────────────

def test_the_token_is_shown_once_and_only_its_hash_is_kept(browser, agent, folder, tmp_path):
    from satorineuron import agent_token
    made = browser.post('/api/agent-token')
    assert made.status_code == 200
    token = made.get_json()['token']
    assert token.startswith(agent_token.PREFIX) and len(token) > 40
    assert made.headers['Cache-Control'] == 'no-store'

    path = os.path.join(folder, agent_token.FILE)
    with open(path) as f:
        assert f.read().strip() == hashlib.sha256(token.encode()).hexdigest()
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    # nowhere on disk, the database included
    for here, _, names in os.walk(tmp_path):
        for name in names:
            with open(os.path.join(here, name), 'rb') as f:
                assert token.encode() not in f.read(), os.path.join(here, name)
    # and the panel is told only that there is one
    state = browser.get('/api/agent-token')
    assert state.get_json() == {'issued': True}
    assert get(agent, token, '/api/own/streams').status_code == 200


def test_a_token_is_made_only_in_the_unlocked_browser(agent, folder):
    from satorineuron import agent_token
    import web.routes as routes
    with mock.patch.object(routes, 'check_wallet_file_exists', return_value=True):     # a locked neuron, not a new one
        r = agent.post('/api/agent-token')
        assert r.status_code == 302 and '/login' in r.headers['Location']
        assert not os.path.exists(os.path.join(folder, agent_token.FILE))
        assert agent.get('/api/agent-token').status_code == 302
        assert agent.delete('/api/agent-token').status_code == 302


def test_the_panel_sees_no_token_before_one_is_made(browser):
    assert browser.get('/api/agent-token').get_json() == {'issued': False}


def test_the_token_answer_carries_the_certificate_fingerprint_when_the_neuron_serves_the_page_over_https(browser, folder):
    from web import tls
    cert_path, _ = tls.certificate(folder)                     # the neuron made it at start, in the config folder
    made = browser.post('/api/agent-token', base_url='https://localhost')
    assert made.get_json()['fingerprint'] == tls.fingerprint(cert_path)
    assert re.fullmatch(r'([0-9A-F]{2}:){31}[0-9A-F]{2}', made.get_json()['fingerprint'])   # as the log and openssl show it


def test_the_token_answer_has_no_fingerprint_over_plain_http_though_a_certificate_is_kept(browser, folder):
    from web import tls
    tls.certificate(folder)                                    # the page is not served by it, so it is not this page's
    assert set(browser.post('/api/agent-token').get_json()) == {'token'}


def test_the_token_answer_has_no_fingerprint_over_https_with_no_certificate_of_the_neurons(browser):
    made = browser.post('/api/agent-token', base_url='https://localhost')                    # a proxy's https, say
    assert made.status_code == 200 and set(made.get_json()) == {'token'}


def test_making_a_token_again_replaces_it(browser, agent, token):
    again = browser.post('/api/agent-token').get_json()['token']
    assert again != token
    assert get(agent, token, '/api/own/streams').status_code == 401
    assert get(agent, again, '/api/own/streams').status_code == 200


def test_a_revoked_token_is_refused_and_the_file_is_gone(browser, agent, token, folder):
    from satorineuron import agent_token
    assert get(agent, token, '/api/own/streams').status_code == 200
    assert browser.delete('/api/agent-token').get_json() == {'issued': False}
    assert not os.path.exists(os.path.join(folder, agent_token.FILE))
    assert get(agent, token, '/api/own/streams').status_code == 401
    assert browser.delete('/api/agent-token').status_code == 200      # nothing to revoke is not an error


@pytest.mark.parametrize('header', [None, '', 'Bearer', 'Bearer ', 'Bearer wrong', 'Basic abc', 'abc',
                                    'bearer'])
def test_no_token_or_a_wrong_one_is_a_401_that_names_the_need_and_redirects_nowhere(agent, token, header):
    r = agent.get('/api/own/streams', headers={} if header is None else {'Authorization': header})
    assert r.status_code == 401
    assert 'token' in r.get_json()['error']
    assert 'Location' not in r.headers


def test_a_token_survives_a_restart_of_the_neuron(token):
    from web.app import create_app
    fresh = create_app(testing=True)               # another SECRET_KEY, as after a restart
    assert get(fresh.test_client(), token, '/api/own/streams').status_code == 200


def test_the_token_with_no_stream_to_read_is_a_503_not_a_crash(agent, token):
    import web.routes as routes
    with mock.patch.object(routes, 'get_startup', return_value=None):
        assert get(agent, token, '/api/own/streams').status_code == 503
        assert get(agent, token, '/api/own/history', stream='x').status_code == 503
        assert get(agent, token, '/api/own/predictions', stream='x').status_code == 503


# ── The wall ────────────────────────────────────────────────────────

def _rules(app, inside):
    for rule in sorted(app.url_map.iter_rules(), key=lambda r: r.rule):
        if rule.rule.startswith('/api/own/') == inside:
            for method in sorted(rule.methods - {'OPTIONS'}):
                yield re.sub(r'<[^>]+>', 'x', rule.rule), method


def _outcome(client, method, path, headers):
    try:
        r = client.open(path, method=method, headers=headers)
        return r.status_code, r.headers.get('Location')
    except Exception as e:
        return 'raised', type(e).__name__


def test_no_rule_outside_own_takes_the_token(app, agent, token):
    """A token on any other rule changes nothing: what that rule answers with no session is what it answers with it."""
    rules = list(_rules(app, inside=False))
    assert len(rules) > 100
    taken = [(m, p) for p, m in rules
             if _outcome(agent, m, p, bearer(token)) != _outcome(agent, m, p, {})]
    assert taken == []


def test_no_rule_under_own_answers_without_the_token(app, agent, browser, token):
    rules = list(_rules(app, inside=True))
    assert {p for p, _ in rules} >= {'/api/own/streams', '/api/own/history', '/api/own/predictions', '/api/own/log'}
    for path, method in rules:
        for who, headers in ((agent, {}), (agent, bearer('wrong')), (browser, {}),   # the unlocked session is no token
                             (browser, {'Authorization': 'Basic ' + token})):
            assert _outcome(who, method, path, headers) == (401, None), (method, path, headers)
        assert _outcome(agent, method, path, bearer(token))[0] != 401, (method, path)


def test_the_reads_need_no_unlocked_wallet(neuron, app, agent, token):
    """networkDB and the neuron's own key are loaded at start: no browser has opened the wallet."""
    import web.routes as routes
    _world(neuron)
    with mock.patch.dict(routes._session_wallets, {}, clear=True), \
            mock.patch.object(routes, '_startup_wallet_manager', None):
        assert get(agent, token, '/api/own/streams').status_code == 200
        assert get(agent, token, '/api/own/history', stream=KM).status_code == 200
        assert get(agent, token, '/api/own/predictions', stream=KM).status_code == 200


# ── The streams ─────────────────────────────────────────────────────

def _streams(agent, token, **query):
    r = get(agent, token, '/api/own/streams', **query)
    assert r.status_code == 200
    return {s['stream']: s for s in r.get_json()['streams']}


def test_the_list_names_each_kind_and_leaves_the_satori_networks_streams_out(neuron, agent, token):
    _world(neuron)
    listed = _streams(agent, token)
    assert {name: (s['kind'], s['provider'], s['private']) for name, s in listed.items()} == {
        LOC: ('raw', INGEST, True),
        KM: ('derived', ME, True),
        KM + '_pred': ('prediction', ME, True),
        'lunch': ('mine', ME, True),
        'lunch_pred': ('prediction', ME, True),
        'gold': ('subscribed', OTHER, False),
    }
    assert {name: s['predicting'] for name, s in listed.items()} == {
        LOC: False, KM: True, KM + '_pred': False, 'lunch': True, 'lunch_pred': False, 'gold': False}
    assert listed[KM]['derived_from'] == {'transform': 'km_moved', 'inputs': [{'stream': LOC, 'provider': INGEST}]}
    assert all('derived_from' not in s for name, s in listed.items() if name != KM)


def test_a_public_stream_of_mine_is_listed_as_not_private(neuron, agent, token):
    neuron.networkDB.add_publication('rain', privacy='public')
    assert _streams(agent, token)['rain']['private'] is False


def test_how_many_values_a_stream_holds_and_when_the_last_was_observed(neuron, agent, token):
    _world(neuron)
    listed = _streams(agent, token)
    assert (listed[LOC]['values'], listed[LOC]['last_observed_at']) == (3, 300)
    assert (listed[KM]['values'], listed[KM]['last_observed_at']) == (2, 2000)
    assert (listed['lunch']['values'], listed['lunch']['last_observed_at']) == (0, None)


def test_kind_network_lists_the_satori_networks_streams_and_only_those(neuron, agent, token):
    _world(neuron)
    listed = _streams(agent, token, kind='network')
    assert {name: s['kind'] for name, s in listed.items()} == {'sat-1': 'network'}
    assert listed['sat-1']['provider'] == CENTRAL


def test_a_kind_asked_for_is_the_only_one_listed(neuron, agent, token):
    _world(neuron)
    for kind, names in (('raw', {LOC}), ('derived', {KM}), ('mine', {'lunch'}),
                        ('prediction', {KM + '_pred', 'lunch_pred'}), ('subscribed', {'gold'})):
        assert set(_streams(agent, token, kind=kind)) == names


def test_a_kind_that_is_none_is_refused_with_the_kinds(neuron, agent, token):
    r = get(agent, token, '/api/own/streams', kind='wallet')
    assert r.status_code == 400
    assert all(k in r.get_json()['error'] for k in ('raw', 'derived', 'mine', 'prediction', 'subscribed', 'network'))


def test_an_unsubscribed_or_removed_stream_is_not_listed(neuron, agent, token):
    _world(neuron)
    neuron.networkDB.unsubscribe('gold', OTHER)
    neuron.networkDB.remove_publication('lunch')
    listed = _streams(agent, token)
    assert 'gold' not in listed and 'lunch' not in listed and KM in listed


def test_a_neuron_with_no_streams_lists_none(agent, token):
    assert get(agent, token, '/api/own/streams').get_json() == {'streams': []}


# ── What a stored value is ──────────────────────────────────────────

@pytest.mark.parametrize('raw, value', [
    (json.dumps({'stream_name': 's', 'timestamp': 1, 'value': 12.5, 'seq_num': 1}), 12.5),
    (json.dumps({'stream_name': 's', 'timestamp': 1, 'value': 'a burrito', 'seq_num': 1}), 'a burrito'),
    (json.dumps({'stream_name': 's', 'timestamp': 1, 'value': {'lat': 1, 'tst': 5}, 'seq_num': 1}), {'lat': 1, 'tst': 5}),
    (json.dumps({'stream_name': 's', 'timestamp': 1, 'value': None, 'seq_num': 1}), None),
    ('7.25', 7.25),                          # a public publication's own: str(value)
    ('3', 3),
    ('hello', 'hello'),
    ('true', 'true'),                        # a word, not a flag
    ('{"a": 1}', {'a': 1}),                  # an object that is no observation
    ('[1, 2]', [1, 2]),
    (None, None),
])
def test_a_stored_value_is_read_one_way_whichever_way_it_was_kept(raw, value):
    from satorineuron.network_db import stored_value
    assert stored_value(raw) == value


# ── History ─────────────────────────────────────────────────────────

def _history(agent, token, **query):
    r = get(agent, token, '/api/own/history', **query)
    return r.status_code, r.get_json()


def test_history_is_newest_first_with_each_value_unwrapped(neuron, agent, token):
    db = neuron.networkDB
    db.add_publication('lunch', privacy='private')
    _obs(db, 'lunch', ME, 100, 'burrito')
    _obs(db, 'lunch', ME, 300, 'pasta')
    _obs(db, 'lunch', ME, 200, 'soup')
    code, body = _history(agent, token, stream='lunch')
    assert code == 200
    assert (body['stream'], body['provider'], body['truncated']) == ('lunch', ME, False)
    assert [(o['observed_at'], o['value']) for o in body['observations']] == [
        (300, 'pasta'), (200, 'soup'), (100, 'burrito')]
    assert set(body['observations'][0]) == {'observed_at', 'received_at', 'seq', 'value'}


def test_history_gives_a_raw_point_as_the_object_it_was_and_a_point_with_no_value_as_none(neuron, agent, token):
    _world(neuron)
    neuron.networkDB.save_observation(LOC, INGEST, None, None, 99, 400)
    _, body = _history(agent, token, stream=LOC, limit=2)
    assert [o['observed_at'] for o in body['observations']] == [400, 300]
    assert body['observations'][0]['value'] is None
    assert body['observations'][1]['value'] == {'lat': 1.0, 'lon': 2.0, 'tst': 300}


def test_a_point_with_no_observed_at_is_not_read(neuron, agent, token):
    db = neuron.networkDB
    db.add_publication('lunch', privacy='private')
    _obs(db, 'lunch', ME, 100, 'burrito')
    db.save_observation('lunch', ME, '"x"', None, 77, None)
    assert [o['value'] for o in _history(agent, token, stream='lunch')[1]['observations']] == ['burrito']


def test_history_pages_with_before_and_limit(neuron, agent, token):
    db = neuron.networkDB
    db.add_publication('lunch', privacy='private')
    for at in (1, 2, 3, 4, 5):
        _obs(db, 'lunch', ME, at, f'v{at}')
    _, first = _history(agent, token, stream='lunch', limit=2)
    assert [o['observed_at'] for o in first['observations']] == [5, 4] and first['truncated'] is True
    _, second = _history(agent, token, stream='lunch', limit=2, before=4)
    assert [o['observed_at'] for o in second['observations']] == [3, 2] and second['truncated'] is True
    _, last = _history(agent, token, stream='lunch', limit=2, before=2)
    assert [o['observed_at'] for o in last['observations']] == [1] and last['truncated'] is False
    assert _history(agent, token, stream='lunch', before=1)[1] == {
        'stream': 'lunch', 'provider': ME, 'observations': [], 'truncated': False}


def test_paging_through_points_that_share_a_second_loses_and_repeats_none(neuron, agent, token):
    db = neuron.networkDB
    db.add_publication('lunch', privacy='private')
    for at in (20, 10, 10, 10, 5, 5, 1):
        _obs(db, 'lunch', ME, at, f'{at}-{next(_seq)}')
    seen, before = [], None
    for _ in range(10):
        query = {'stream': 'lunch', 'limit': 3, **({'before': before} if before is not None else {})}
        _, body = _history(agent, token, **query)
        seen += [o['value'] for o in body['observations']]
        if not body['truncated']:
            break
        before = body['observations'][-1]['observed_at']
    assert len(seen) == 7 and len(set(seen)) == 7


def test_history_is_capped_at_a_thousand_points_and_says_more_remain(neuron, agent, token):
    db = neuron.networkDB
    db.add_publication('lunch', privacy='private')
    for at in range(1, 1003):
        _obs(db, 'lunch', ME, at, at)
    _, body = _history(agent, token, stream='lunch', limit=5000)
    assert len(body['observations']) == 1000 and body['truncated'] is True
    assert body['observations'][0]['observed_at'] == 1002
    assert len(_history(agent, token, stream='lunch')[1]['observations']) == 100     # the default


@pytest.mark.parametrize('query', [{'limit': 0}, {'limit': -1}, {'limit': 'many'}, {'before': 'now'},
                                   {'before': '1.5'}])
def test_a_limit_or_cursor_that_is_no_whole_number_is_refused(neuron, agent, token, query):
    neuron.networkDB.add_publication('lunch', privacy='private')
    code, body = _history(agent, token, stream='lunch', **query)
    assert code == 400 and ('limit' in body['error'] or 'before' in body['error'])


def test_history_of_a_stream_given_no_name_or_a_name_nobody_has_is_refused(agent, token):
    assert _history(agent, token)[0] == 400
    code, body = _history(agent, token, stream='nothing')
    assert code == 404 and 'nothing' in body['error']


def test_history_of_a_subscription_reads_its_provider(neuron, agent, token):
    _world(neuron)
    _obs(neuron.networkDB, 'gold', OTHER, 50, 1900.5, envelope=False)
    code, body = _history(agent, token, stream='gold')
    assert (code, body['provider'], body['observations'][0]['value']) == (200, OTHER, 1900.5)


def test_two_providers_of_one_name_is_an_error_that_lists_them_and_provider_picks_one(neuron, agent, token):
    _world(neuron)
    neuron.networkDB.subscribe({'stream_name': 'gold', 'nostr_pubkey': OTHER2}, RELAY)
    _obs(neuron.networkDB, 'gold', OTHER, 50, 1)
    _obs(neuron.networkDB, 'gold', OTHER2, 60, 2)
    code, body = _history(agent, token, stream='gold')
    assert code == 400 and OTHER in body['error'] and OTHER2 in body['error']
    code, body = _history(agent, token, stream='gold', provider=OTHER2)
    assert (code, [o['value'] for o in body['observations']]) == (200, [2])
    assert get(agent, token, '/api/own/predictions', stream='gold').status_code == 400


def test_my_own_stream_and_a_subscription_of_one_name_are_two_providers(neuron, agent, token):
    _world(neuron)
    neuron.networkDB.add_publication('gold', privacy='private')
    code, body = _history(agent, token, stream='gold')
    assert code == 400 and ME in body['error'] and OTHER in body['error']


# ── Predictions ─────────────────────────────────────────────────────

def _series(db, stream, values, provider=ME, start=1000, step=100):
    db.add_publication(stream, privacy='private')
    times = [start + step * i for i in range(len(values))]
    for at, value in zip(times, values):
        _obs(db, stream, provider, at, value)
    return times


def _predict(db, stream, after, value, provider=ME, horizon=None):
    """A forecast made just after the observation at `after`, aiming `horizon` seconds ahead (None: a row from before
    that was kept)."""
    pid = db.save_prediction(stream, provider, str(value), observation_seq=after, observed_at=after,
                             **({} if horizon is None else {'horizon_seconds': horizon}))
    conn = db._get_conn()
    conn.execute('UPDATE predictions SET created_at = ? WHERE id = ?', (after + 1, pid))
    conn.commit()


def _predictions(agent, token, **query):
    r = get(agent, token, '/api/own/predictions', **query)
    return r.status_code, r.get_json()


def test_each_prediction_is_paired_with_the_next_observation_and_the_open_one_has_none(neuron, agent, token):
    db = neuron.networkDB
    t = _series(db, 'lunch', [10, 12, 11])
    _predict(db, 'lunch', t[0], 13)         # actual 12
    _predict(db, 'lunch', t[1], 12)         # actual 11
    _predict(db, 'lunch', t[2], 9)          # not yet
    code, body = _predictions(agent, token, stream='lunch')
    assert code == 200 and (body['stream'], body['provider']) == ('lunch', ME)
    assert body['predictions'] == [
        {'made_after': t[2], 'value': 9, 'actual': None, 'error': None},
        {'made_after': t[1], 'value': 12, 'actual': 11, 'error': 1},
        {'made_after': t[0], 'value': 13, 'actual': 12, 'error': 1}]


DAY = 86400


def _timed(db, stream, times):
    """A stream whose values are their places in `times`."""
    db.add_publication(stream, privacy='private')
    for i, at in enumerate(times):
        _obs(db, stream, ME, at, i)
    return times


def _paired(agent, token, stream='lunch'):
    body = _predictions(agent, token, stream=stream)[1]
    return {p['made_after']: p['actual'] for p in body['predictions']}, body['track_record']


@pytest.mark.parametrize('step, horizon', [(3600, DAY), (3600, 2 * DAY), (DAY, DAY), (DAY, 2 * DAY)])
def test_a_prediction_with_a_horizon_is_graded_by_the_first_value_from_the_hour_plus_it(
        neuron, agent, token, step, horizon):
    ahead = horizon // step
    # values land a few seconds apart: the answer is earlier in its hour than the value followed was in its own
    t = _timed(neuron.networkDB, 'lunch', [10 * DAY + i * step + (40 if i == 0 else 35) for i in range(ahead + 2)])
    _predict(neuron.networkDB, 'lunch', t[0], 100, horizon=horizon)
    _predict(neuron.networkDB, 'lunch', t[2], 100, horizon=horizon)        # its answer is not in yet
    actuals, record = _paired(agent, token)
    assert actuals == {t[0]: ahead, t[2]: None}
    assert (record['scored'], record['mean_abs_error'], record['last_value_mean_abs_error']) == (1, 100 - ahead, ahead)


@pytest.mark.parametrize('late, actual', [(DAY - 1, 2), (DAY, None), (9 * DAY, None)])
def test_across_a_gap_the_answer_is_the_first_value_after_it_unless_a_day_late(neuron, agent, token, late, actual):
    """The neuron was off when the answer came: a value of days later is not what the forecast aimed at."""
    t = _timed(neuron.networkDB, 'lunch', [3600, 7200, 3600 + DAY + late])
    _predict(neuron.networkDB, 'lunch', t[0], 5, horizon=DAY)
    actuals, record = _paired(agent, token)
    assert actuals == {t[0]: actual}
    assert record['scored'] == (actual is not None)


def test_a_horizon_of_nothing_is_the_next_value_whatever_the_stream_aims_at_today(neuron, agent, token):
    neuron._networkHorizon = lambda stream, provider: DAY
    t = _timed(neuron.networkDB, 'lunch', [3600, 7200, 3600 + DAY])
    _predict(neuron.networkDB, 'lunch', t[0], 5, horizon=0)
    assert _paired(agent, token)[0] == {t[0]: 1}


@pytest.mark.parametrize('today, actual', [(DAY, 2), (None, 1)])
def test_a_row_from_before_is_graded_by_the_streams_horizon_today(neuron, agent, token, today, actual):
    asked = []
    neuron._networkHorizon = lambda stream, provider: asked.append((stream, provider)) or today
    t = _timed(neuron.networkDB, 'lunch', [3600, 7200, 3600 + DAY])
    _predict(neuron.networkDB, 'lunch', t[0], 5)
    assert _paired(agent, token)[0] == {t[0]: actual}
    assert asked == [('lunch', ME)]


def test_the_value_at_the_same_time_is_not_the_one_a_prediction_is_paired_with(neuron, agent, token):
    db = neuron.networkDB
    t = _series(db, 'lunch', [10, 12])
    _obs(db, 'lunch', ME, t[0], 99)         # a second value at the same second
    _predict(db, 'lunch', t[0], 11)
    assert _predictions(agent, token, stream='lunch')[1]['predictions'][0]['actual'] == 12


@pytest.mark.parametrize('values, forecast, mae, last_mae, skill', [
    # steps of 10: the last value is off by 10 every time; a forecast that is the next value is never off
    ([0, 10, 0, 10, 0, 10, 0, 10], lambda i, v: v[i + 1], 0.0, 10.0, 1.0),
    # a rise of 1 a step: the last value is off by 1; a forecast 2 below the last value is off by 3 (error -3)
    ([0, 1, 2, 3, 4, 5, 6, 7], lambda i, v: v[i] - 2, 3.0, 1.0, -2.0),
    # the same rise, a forecast half a step short of the next value: off by 0.5
    ([0, 1, 2, 3, 4, 5, 6, 7], lambda i, v: v[i + 1] - 0.5, 0.5, 1.0, 0.5),
])
def test_skill_is_one_less_the_forecasts_error_over_the_last_values_error(
        neuron, agent, token, values, forecast, mae, last_mae, skill):
    db = neuron.networkDB
    t = _series(db, 'lunch', values)
    for i in range(len(values) - 1):
        _predict(db, 'lunch', t[i], forecast(i, values))
    _predict(db, 'lunch', t[-1], values[-1])          # the open one is not scored
    record = _predictions(agent, token, stream='lunch')[1]['track_record']
    assert record['scored'] == 7
    assert record['mean_abs_error'] == pytest.approx(mae)
    assert record['last_value_mean_abs_error'] == pytest.approx(last_mae)
    assert record['skill'] == pytest.approx(skill)


@pytest.mark.parametrize('pairs, skill_given', [(4, False), (5, True)])
def test_skill_is_none_under_five_scored_pairs_and_the_rest_of_the_record_is_given(
        neuron, agent, token, pairs, skill_given):
    db = neuron.networkDB
    values = [0, 10] * 4
    t = _series(db, 'lunch', values[:pairs + 1])
    for i in range(pairs):
        _predict(db, 'lunch', t[i], values[i + 1])
    record = _predictions(agent, token, stream='lunch')[1]['track_record']
    assert (record['scored'], record['mean_abs_error'], record['last_value_mean_abs_error']) == (pairs, 0.0, 10.0)
    assert (record['skill'] is not None) is skill_given


def test_a_series_the_last_value_gets_exactly_right_gives_no_skill(neuron, agent, token):
    db = neuron.networkDB
    t = _series(db, 'lunch', [5] * 8)
    for i in range(7):
        _predict(db, 'lunch', t[i], 5)
    record = _predictions(agent, token, stream='lunch')[1]['track_record']
    assert (record['scored'], record['mean_abs_error'], record['last_value_mean_abs_error'], record['skill']) == (
        7, 0.0, 0.0, None)


def test_there_is_no_confidence_number_and_the_answer_says_why(neuron, agent, token):
    _series(neuron.networkDB, 'lunch', [1, 2])
    body = _predictions(agent, token, stream='lunch')[1]
    assert body['confidence'] is None
    assert isinstance(body['confidence_note'], str) and 'track_record' in body['confidence_note']


def test_a_stream_with_no_predictions_has_an_empty_record(neuron, agent, token):
    _series(neuron.networkDB, 'lunch', [1, 2])
    body = _predictions(agent, token, stream='lunch')[1]
    assert body['predictions'] == []
    assert body['track_record'] == {'scored': 0, 'mean_abs_error': None, 'last_value_mean_abs_error': None,
                                    'skill': None}


def test_a_word_stream_has_its_forecasts_and_actuals_as_words_and_no_score(neuron, agent, token):
    db = neuron.networkDB
    t = _series(db, 'mood', ['good', 'ok'])
    _predict(db, 'mood', t[0], 'good')
    body = _predictions(agent, token, stream='mood')[1]
    assert body['predictions'] == [{'made_after': t[0], 'value': 'good', 'actual': 'ok', 'error': None}]
    assert body['track_record']['scored'] == 0


def test_limit_keeps_the_newest_predictions_in_the_list_and_the_record_is_of_every_pair_stored(neuron, agent, token):
    """How sure must not change with how many rows the agent asked to see."""
    db = neuron.networkDB
    values = list(range(0, 12))
    t = _series(db, 'lunch', values)
    for i in range(11):
        _predict(db, 'lunch', t[i], values[i + 1] + (100 if i < 5 else 0))     # the first five are 100 off
    everything = _predictions(agent, token, stream='lunch')[1]
    assert len(everything['predictions']) == 11
    # by hand: 11 pairs, five 100 off and six exact: 500 / 11; the last value is 1 off every time
    assert everything['track_record']['scored'] == 11
    assert everything['track_record']['mean_abs_error'] == pytest.approx(500 / 11)
    assert everything['track_record']['last_value_mean_abs_error'] == pytest.approx(1.0)
    assert everything['track_record']['skill'] == pytest.approx(1 - 500 / 11)
    for limit in (6, 3):                      # the list is the newest `limit`; the five far-off ones are outside it
        body = _predictions(agent, token, stream='lunch', limit=limit)[1]
        assert [p['made_after'] for p in body['predictions']] == t[10:10 - limit:-1]
        assert body['track_record'] == everything['track_record']
        assert body['track_record']['skill'] is not None              # three rows shown must not mean skill null


@pytest.mark.parametrize('limit', [0, -3, 'all', '2.5'])
def test_a_limit_that_is_no_positive_whole_number_is_refused(neuron, agent, token, limit):
    _series(neuron.networkDB, 'lunch', [1, 2])
    assert _predictions(agent, token, stream='lunch', limit=limit)[0] == 400


def test_predictions_of_a_stream_given_no_name_or_nobodys_are_refused(agent, token):
    assert _predictions(agent, token)[0] == 400
    assert _predictions(agent, token, stream='nothing')[0] == 404


@pytest.mark.parametrize('engine, forecasts_with', [
    (None, None),                                                                         # no engine yet
    (SimpleNamespace(streamModels={}), None),                                             # no model of this stream
    (SimpleNamespace(streamModels={relay_uuid('lunch', ME): SimpleNamespace(
        forecastsWith=lambda: 'XgbAdapter')}), 'XgbAdapter'),
    (SimpleNamespace(streamModels={relay_uuid('lunch', ME): SimpleNamespace(
        forecastsWith=lambda: None)}), 'last value'),                                     # it did not beat it
    (SimpleNamespace(streamModels={relay_uuid('lunch', ME): SimpleNamespace()}), None),
])
def test_what_the_stream_is_forecast_with_is_the_adapter_or_the_last_value_or_unknown(
        neuron, agent, token, engine, forecasts_with):
    _series(neuron.networkDB, 'lunch', [1, 2])
    neuron.aiengine = engine
    assert _predictions(agent, token, stream='lunch')[1]['forecasts_with'] == forecasts_with


# A stream of words has no model (the neuron echoes its last value: start.py _networkRunEngine), so the answer says what it
# does, as it does for a stream of numbers that no model beat. The route, the MCP server and My life all read this one.

def _predicted(db, stream, *values):
    """`stream` made by the person, holding `values`, and predicted by the neuron (it has a `_pred` publication)."""
    db.add_publication(stream, privacy='private')
    db.add_publication(stream + '_pred', source_stream_name=stream, source_provider_pubkey=ME, privacy='private')
    for at, value in enumerate(values, 1):
        _obs(db, stream, ME, at * 100, value)


@pytest.mark.parametrize('engine', [None, SimpleNamespace(streamModels={})])
def test_a_stream_of_words_the_neuron_predicts_is_forecast_with_the_last_value(neuron, agent, token, engine):
    neuron.aiengine = engine
    _predicted(neuron.networkDB, 'lunch', 'a salad', 'a burrito')
    assert _predictions(agent, token, stream='lunch')[1]['forecasts_with'] == 'last value'


def test_a_stream_of_words_is_the_last_value_whatever_model_the_engine_holds_of_it(neuron, agent, token):
    neuron.aiengine = SimpleNamespace(streamModels={relay_uuid('lunch', ME): SimpleNamespace(
        forecastsWith=lambda: 'XgbAdapter')})
    _predicted(neuron.networkDB, 'lunch', 'a salad', 'a burrito')
    assert _predictions(agent, token, stream='lunch')[1]['forecasts_with'] == 'last value'


def test_the_newest_value_says_whether_it_is_a_stream_of_words(neuron, agent, token):
    db = neuron.networkDB
    _predicted(db, 'lunch', 1, 2, 'a burrito')
    assert _predictions(agent, token, stream='lunch')[1]['forecasts_with'] == 'last value'
    _obs(db, 'lunch', ME, 900, 3.5)
    assert _predictions(agent, token, stream='lunch')[1]['forecasts_with'] is None     # numbers again: the engine's to say


def test_a_stream_of_numbers_the_engine_knows_nothing_of_is_still_unknown(neuron, agent, token):
    _predicted(neuron.networkDB, 'steps', 4200, 4300)
    assert _predictions(agent, token, stream='steps')[1]['forecasts_with'] is None


# What is a number is the engine's rule (start.py _numericObservationValue), not a second copy of it: the engine models a
# number's string form and a Base bridge stream's object, and echoes only the value it refuses.

BRIDGE = {'chainId': 8453, 'streamId': 1, 'block': 45772737, 'round': 41373, 'raw': '1'}


@pytest.mark.parametrize('value', ['42', '4.5', BRIDGE, dict(BRIDGE, raw='-7', value='540.44', unit='price'), True])
def test_a_value_the_engine_takes_is_not_the_last_value_its_model_is_the_engines_to_say(neuron, agent, token, value):
    _predicted(neuron.networkDB, 'level', 1, value)
    assert _predictions(agent, token, stream='level')[1]['forecasts_with'] is None
    neuron.aiengine = SimpleNamespace(streamModels={relay_uuid('level', ME): SimpleNamespace(
        forecastsWith=lambda: 'XgbAdapter')})
    assert _predictions(agent, token, stream='level')[1]['forecasts_with'] == 'XgbAdapter'


@pytest.mark.parametrize('value', ['a burrito', 'nan', 'inf', '', dict(BRIDGE, raw='1', unit='tick', value=None),
                                   {'raw': '213397', 'unit': 'tick'}, {'lat': 1.0, 'lon': 2.0}, [1, 2]])
def test_a_value_the_engine_refuses_is_the_last_value_and_so_is_a_tick_with_no_value(neuron, agent, token, value):
    neuron.aiengine = SimpleNamespace(streamModels={relay_uuid('level', ME): SimpleNamespace(
        forecastsWith=lambda: 'XgbAdapter')})
    _predicted(neuron.networkDB, 'level', 1, value)
    assert _predictions(agent, token, stream='level')[1]['forecasts_with'] == 'last value'


def test_it_asks_the_neurons_own_function_and_has_no_rule_of_its_own(neuron, agent, token):
    _predicted(neuron.networkDB, 'level', 1, 2)
    asked = []
    neuron._numericObservationValue = lambda value: asked.append(value)           # refuses everything it is given
    assert _predictions(agent, token, stream='level')[1]['forecasts_with'] == 'last value'
    assert asked == [2]


def test_a_stream_the_neuron_does_not_predict_is_forecast_with_nothing_even_when_it_holds_words(neuron, agent, token):
    _world(neuron)
    neuron.networkDB.add_publication('note', privacy='private')
    _obs(neuron.networkDB, 'note', ME, 500, 'hello')
    assert _predictions(agent, token, stream='note')[1]['forecasts_with'] is None
    assert _predictions(agent, token, stream=LOC)[1]['forecasts_with'] is None        # a place is no number either


# ── Log a value ─────────────────────────────────────────────────────
# Through the neuron's own publish path (start.py's StartupDag, built with no wallet and no browser), on a real
# NetworkDB and a real event loop in a thread, as the network client's is.

NOW = 1_800_000_000


@pytest.fixture
def live(harness, app):                                                      # noqa: F811  (harness is a fixture)
    import web.own as own
    import web.routes as routes
    h = harness
    h.nostrPubkey = ME
    h.aiengine = None
    h.server = mock.Mock()                                                   # Central
    h.market = mock.Mock()                                                   # a buyer's delivery
    h._networkSend = mock.AsyncMock(return_value=0)                          # a relay
    h._networkClients = {RELAY: mock.Mock(publish_observation=mock.AsyncMock())}
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    h._networkLoop = loop
    with mock.patch.object(routes, 'get_startup', return_value=h), mock.patch.object(own, '_now', return_value=NOW):
        yield h
    loop.call_soon_threadsafe(loop.stop)
    thread.join(5)
    loop.close()


def log(agent, token, **body):
    return agent.post('/api/own/log', json=body, headers=bearer(token))


def snapshot(db):
    """Everything the database holds, as SQL: two snapshots equal means nothing was written between them."""
    return list(db._get_conn().iterdump())


def nothing_left_the_neuron(h):
    h._networkSend.assert_not_called()
    h.market.deliver.assert_not_called()
    h._networkClients[RELAY].publish_observation.assert_not_called()
    assert h.server.method_calls == [] and h._networkUnsent == {}


def stored(h, stream):
    return sorted((r['seq_num'], r['observed_at'], json.loads(r['value'])['value'])
                  for r in h.networkDB.get_observations(stream, ME, 50))


def test_a_first_log_makes_a_private_stream_and_its_private_prediction_and_saves_the_value(live, agent, token):
    r = log(agent, token, stream='lunch', value=12.5)
    assert r.status_code == 200
    assert r.get_json() == {'stream': 'lunch', 'seq': 1, 'observed_at': NOW, 'created': True, 'private': True}
    pubs = {p['stream_name']: p for p in live.networkDB.get_all_publications()}
    assert {n: (p['privacy'], p['active'], p['price_per_obs']) for n, p in pubs.items()} == {
        'lunch': ('private', 1, 0), 'lunch_pred': ('private', 1, 0)}
    assert (pubs['lunch_pred']['source_stream_name'], pubs['lunch_pred']['source_provider_pubkey']) == ('lunch', ME)
    assert stored(live, 'lunch') == [(1, NOW, 12.5)]
    assert [p['value'] for p in live.networkDB.get_predictions('lunch', ME)] == ['12.5']   # no engine here: the echo
    nothing_left_the_neuron(live)


def test_the_answer_comes_after_the_save_not_before_it(live, agent, token):
    real = live._networkProcessObservation

    async def slow(*a, **k):
        await asyncio.sleep(0.4)                  # the save is behind this: a route that did not wait answers first
        return await real(*a, **k)
    live._networkProcessObservation = slow
    assert log(agent, token, stream='lunch', value=1).status_code == 200
    assert live.networkDB.observed_extent('lunch', ME) == (1, NOW)


def test_the_value_is_read_back_by_the_history_route(live, agent, token):
    log(agent, token, stream='lunch', value='a burrito')
    log(agent, token, stream='lunch', value=7, at=NOW - 3600)
    got = get(agent, token, '/api/own/history', stream='lunch').get_json()
    assert [(o['observed_at'], o['value']) for o in got['observations']] == [(NOW, 'a burrito'), (NOW - 3600, 7)]


def test_a_second_log_to_the_stream_is_a_second_value_and_makes_nothing(live, agent, token):
    log(agent, token, stream='lunch', value=3)
    made = [p['stream_name'] for p in live.networkDB.get_all_publications()]
    r = log(agent, token, stream='lunch', value=3)                 # the same value again: no dedupe, two lunches
    assert r.get_json() == {'stream': 'lunch', 'seq': 2, 'observed_at': NOW, 'created': False, 'private': True}
    assert [p['stream_name'] for p in live.networkDB.get_all_publications()] == made
    assert [row[2] for row in stored(live, 'lunch')] == [3, 3]
    assert len(live.networkDB.get_predictions('lunch', ME)) == 2


def test_a_stream_the_person_made_private_by_hand_is_logged_to(live, agent, token):
    _world(live)
    live.networkDB.add_data_source('manual', url='')               # the page's "New data source" with no address
    live.networkDB.add_publication('manual', privacy='private')
    for name in ('lunch', 'manual'):
        r = log(agent, token, stream=name, value=1)
        assert (r.status_code, r.get_json()['created']) == (200, False)


def test_text_is_stored_as_text_and_numbers_as_numbers(live, agent, token):
    for value in ('burrito', '12', 0, -4, 2.5, 10 ** 12):
        assert log(agent, token, stream='lunch', value=value).status_code == 200
    assert [row[2] for row in stored(live, 'lunch')] == ['burrito', '12', 0, -4, 2.5, 10 ** 12]


def test_the_stream_name_is_trimmed_as_the_page_trims_it(live, agent, token):
    assert log(agent, token, stream='  lunch ', value=1).get_json()['stream'] == 'lunch'


def test_a_value_dated_at_is_dated_there_and_with_none_is_dated_now(live, agent, token):
    assert log(agent, token, stream='lunch', value=1, at=NOW - 7200).get_json()['observed_at'] == NOW - 7200
    assert log(agent, token, stream='lunch', value=2, at=NOW - 7200.9).get_json()['observed_at'] == NOW - 7201
    assert log(agent, token, stream='lunch', value=3).get_json()['observed_at'] == NOW
    assert [row[1] for row in stored(live, 'lunch')] == [NOW - 7200, NOW - 7201, NOW]


def test_a_value_may_be_dated_a_minute_ahead_and_no_more(live, agent, token):
    assert log(agent, token, stream='lunch', value=1, at=NOW + 60).status_code == 200
    before = snapshot(live.networkDB)
    r = log(agent, token, stream='lunch', value=2, at=NOW + 61)
    assert r.status_code == 400 and 'future' in r.get_json()['error']
    assert snapshot(live.networkDB) == before


def _refusals():
    yield 'no body', None, 'JSON'
    yield 'a list', ['lunch', 1], 'JSON'
    yield 'no stream', {'value': 1}, 'stream'
    yield 'an empty stream', {'stream': '', 'value': 1}, 'stream'
    yield 'a blank stream', {'stream': '   ', 'value': 1}, 'stream'
    yield 'a stream that is no text', {'stream': 5, 'value': 1}, 'stream'
    yield 'a prediction stream', {'stream': 'lunch_pred', 'value': 1}, '_pred'
    yield 'a new prediction stream', {'stream': 'brunch_pred', 'value': 1}, '_pred'
    yield 'no value', {'stream': 'lunch'}, 'value'
    yield 'a null value', {'stream': 'lunch', 'value': None}, 'value'
    yield 'a true', {'stream': 'lunch', 'value': True}, 'value'
    yield 'a list value', {'stream': 'lunch', 'value': [1]}, 'value'
    yield 'an object value', {'stream': 'lunch', 'value': {'a': 1}}, 'value'
    yield 'an empty text', {'stream': 'lunch', 'value': ''}, 'value'
    yield 'a blank text', {'stream': 'lunch', 'value': '  '}, 'value'
    yield 'an at that is text', {'stream': 'lunch', 'value': 1, 'at': 'noon'}, 'at must'
    yield 'an at that is a true', {'stream': 'lunch', 'value': 1, 'at': True}, 'at must'
    yield 'an at in milliseconds', {'stream': 'lunch', 'value': 1, 'at': NOW * 1000}, 'future'
    yield 'a public stream', {'stream': 'pub-stream', 'value': 1}, 'public'
    yield 'a derived stream', {'stream': KM, 'value': 1}, 'derived'
    yield 'a stream that predicts', {'stream': 'predicts-gold', 'value': 1}, 'predict'
    yield 'a stream that fetches from an address', {'stream': 'fetched', 'value': 1}, 'data source'
    yield 'a name of Ingest\'s', {'stream': LOC, 'value': 1}, 'subscri'
    yield 'a name of another provider\'s', {'stream': 'gold', 'value': 1}, 'subscri'
    yield 'a deleted stream', {'stream': 'old-lunch', 'value': 1}, 'deleted'
    yield 'a name whose prediction stream another stream\'s', {'stream': 'ale', 'value': 1}, 'predicts'


def _refusal_world(h):
    _world(h)
    db = h.networkDB
    db.add_publication('pub-stream')                                           # public
    db.add_publication('predicts-gold', source_stream_name='gold', source_provider_pubkey=OTHER, privacy='private')
    db.add_data_source('fetched', url='https://example.test/x', cadence_seconds=900, parser_type='json_path',
                       parser_config='$.x')
    db.add_publication('fetched', privacy='private')
    db.add_publication('old-lunch', privacy='private')
    db.remove_publication('old-lunch')
    db.add_publication('ale_pred', source_stream_name='ale', source_provider_pubkey=OTHER, privacy='private')


@pytest.mark.parametrize('what, body, says', [pytest.param(*r, id=r[0]) for r in _refusals()])
def test_a_refusal_is_a_400_that_writes_nothing_and_publishes_nothing(live, agent, token, what, body, says):
    _refusal_world(live)
    live._networkPublishObservation = mock.AsyncMock()
    before = snapshot(live.networkDB)
    r = agent.post('/api/own/log', headers=bearer(token), **({'json': body} if body is not None else {}))
    assert r.status_code == 400, r.get_data(as_text=True)
    assert says in r.get_json()['error'], r.get_json()
    assert snapshot(live.networkDB) == before
    live._networkPublishObservation.assert_not_called()
    nothing_left_the_neuron(live)


@pytest.mark.parametrize('raw', ['NaN', 'Infinity', '-Infinity'])
def test_a_value_or_an_at_that_is_no_finite_number_is_refused(live, agent, token, raw):
    before = snapshot(live.networkDB)
    for body in ('{"stream": "lunch", "value": %s}' % raw, '{"stream": "lunch", "value": 1, "at": %s}' % raw):
        r = agent.post('/api/own/log', data=body, content_type='application/json', headers=bearer(token))
        assert r.status_code == 400
    assert snapshot(live.networkDB) == before


def test_the_stream_name_rule_is_the_data_source_routes_not_a_new_one(live, agent, token, browser):
    """The neuron has no character rule for a name (the data-source route takes any non-empty one): so any is logged
    to, as that route would make it."""
    for name in ('Lunch @ work', 'café-☕', 'a' * 200, '12', 'lunch/dinner'):
        assert log(agent, token, stream=name, value=1).get_json()['created'] is True


def test_at_the_cap_a_new_stream_is_refused_with_the_data_source_routes_message_and_an_old_one_is_not(
        live, agent, token, browser):
    import satorineuron.network_db as network_db
    _world(live)
    db = live.networkDB
    total = db.count_active_user_publications() + db.count_active_subscriptions()
    with mock.patch.object(network_db, 'getMaxTotalStreams', return_value=total):
        before = snapshot(db)
        r = log(agent, token, stream='brunch', value=1)
        assert r.status_code == 400 and snapshot(db) == before
        asked = browser.post('/api/network/data-source', json={'stream_name': 'brunch'})
        assert asked.status_code == 400
        assert r.get_json()['error'] == asked.get_json()['error'] == (
            f'Combined publication+subscription limit reached ({total}). Remove an existing publication or '
            f'subscription before adding a new one.')
        assert log(agent, token, stream='lunch', value=1).status_code == 200      # one it has is no new stream
    assert log(agent, token, stream='brunch', value=1).status_code == 200          # below the cap again


def test_a_name_whose_prediction_stream_is_the_prediction_of_a_stream_of_another_provider_is_refused(
        live, agent, token, browser):
    live.networkDB.add_publication('ale_pred', source_stream_name='ale', source_provider_pubkey=OTHER, privacy='private')
    asked = browser.post('/api/network/data-source', json={'stream_name': 'ale', 'privacy': 'private'})
    r = log(agent, token, stream='ale', value=1)
    assert r.status_code == 400
    assert r.get_json()['error'] == asked.get_json()['error']
    assert live.networkDB.prediction_source('ale_pred') == OTHER


def test_nothing_is_made_when_the_network_is_not_running(live, agent, token):
    before = snapshot(live.networkDB)
    live._networkLoop = None
    r = log(agent, token, stream='lunch', value=1)
    assert r.status_code == 503 and 'not saved' in r.get_json()['error']
    assert snapshot(live.networkDB) == before
    live._networkLoop = asyncio.new_event_loop()
    live._networkLoop.close()                                       # a loop that has stopped is no loop
    assert log(agent, token, stream='lunch', value=1).status_code == 503
    assert snapshot(live.networkDB) == before


def test_a_neuron_with_no_network_key_makes_nothing(live, agent, token):
    live.nostrPubkey = None
    before = snapshot(live.networkDB)
    assert log(agent, token, stream='lunch', value=1).status_code == 503
    assert snapshot(live.networkDB) == before


def test_a_value_is_logged_on_a_neuron_no_browser_has_unlocked(live, agent, token):
    """The private branch of the publish needs the neuron's database, its nostr key (read from nostr.yaml when it
    starts) and the network loop: no wallet. The harness has no wallet at all, and the session wallets are empty."""
    import web.routes as routes
    assert not hasattr(live, 'wallet') and not hasattr(live, '_networkSecretHex')
    with mock.patch.dict(routes._session_wallets, {}, clear=True), mock.patch.object(routes, '_startup_wallet_manager', None):
        r = log(agent, token, stream='lunch', value=1)
    assert (r.status_code, r.get_json()['seq']) == (200, 1)
    assert stored(live, 'lunch') == [(1, NOW, 1)]


def test_a_publish_that_saved_nothing_is_an_error_and_the_stream_made_is_kept_for_the_next_try(live, agent, token):
    real = live._networkProcessObservation
    live._networkProcessObservation = mock.AsyncMock(side_effect=RuntimeError('disk full'))
    r = log(agent, token, stream='lunch', value=1)
    assert r.status_code == 500 and 'was not saved' in r.get_json()['error'] and 'disk full' not in r.get_data(as_text=True)
    assert live.networkDB.observed_extent('lunch', ME) == (0, None)
    live._networkProcessObservation = real
    r = log(agent, token, stream='lunch', value=1)
    assert (r.status_code, r.get_json()['created']) == (200, False)         # the stream was made by the first try


def test_a_value_that_was_saved_is_an_answer_whatever_the_engine_did_after(live, agent, token):
    live._relayPredict = mock.Mock(side_effect=RuntimeError('the model fell over'))
    r = log(agent, token, stream='lunch', value=1)
    assert r.status_code == 200 and live.networkDB.observed_extent('lunch', ME) == (1, NOW)


def test_a_save_that_outlasts_the_wait_is_a_504_that_says_it_may_still_land(live, agent, token):
    import web.own as own
    real = live._networkProcessObservation

    async def slow(*a, **k):
        await asyncio.sleep(0.5)
        return await real(*a, **k)
    live._networkProcessObservation = slow
    with mock.patch.object(own, 'LOG_WAIT', 0.05):
        r = log(agent, token, stream='lunch', value=1)
    assert r.status_code == 504 and 'history' in r.get_json()['error']
    time.sleep(0.8)                                                           # the neuron went on, as the answer said
    assert live.networkDB.observed_extent('lunch', ME) == (1, NOW)


def test_the_log_answer_carries_only_names_and_numbers(live, agent, token):
    body = log(agent, token, stream='lunch', value='x').get_json()
    assert set(body) == {'stream', 'seq', 'observed_at', 'created', 'private'}


# ── The panel ───────────────────────────────────────────────────────

@pytest.fixture
def page(browser):
    return browser.get('/p2p').get_data(as_text=True)


def test_the_page_has_a_connect_my_agent_button_by_show_my_code(page):
    assert 'Connect my agent' in page
    button = page.index('onclick="toggleAgentPanel()"')
    assert page.index('onclick="toggleIngestPanel()">Show my code') < button < page.index('CSV Template')


def test_the_panel_is_in_the_publications_card_between_show_my_code_and_the_data_source_form(page):
    assert page.index('id="ingestPanel"') < page.index('id="agentPanel"') < page.index('id="dataSourceForm"')
    for part in ('agentState', 'agentMake', 'agentRevoke', 'agentToken', 'agentLine', 'agentError', 'agentShown'):
        assert f'id="{part}"' in page, part


def test_the_panel_makes_sees_and_revokes_through_the_token_routes(page):
    assert page.count("'/api/agent-token'") >= 1
    for method in ("method: 'POST'", "method: 'DELETE'"):
        assert method in page
    assert 'onclick="makeAgentToken(this)"' in page and 'onclick="revokeAgentToken(this)"' in page


def test_the_panel_says_the_token_is_shown_once_and_that_a_new_one_cuts_off_the_agent_holding_the_old(page):
    assert 'shown once' in page.lower()
    assert 'cuts off' in page and 'agent' in page


def test_the_line_for_the_agents_config_names_the_neuron_and_the_token_by_the_names_the_server_reads(page):
    assert 'SATORI_NEURON_URL' in page and 'SATORI_AGENT_TOKEN' in page and 'claude mcp add' in page


def test_closing_the_panel_takes_the_token_off_the_page(page):
    assert 'function toggleAgentPanel' in page
    body = page[page.index('function toggleAgentPanel'):]
    body = body[:body.index('\n    }\n')]
    assert "getElementById('agentToken').value = ''" in body and "getElementById('agentLine').value = ''" in body


# ── The line the panel gives, and the note beside it ────────────────

REPO = Path(__file__).resolve().parents[2]
needs_node = pytest.mark.skipif(shutil.which('node') is None, reason="no node here to run the page's function")


def panel_line(page, origin, token, fingerprint=None):
    """The line the panel builds: the page's own agentLineFor, run in node with this page address, the token and the
    fingerprint the token's answer carried (none when the page is not served over https by the neuron)."""
    script = '\n'.join([f'const location = {{origin: {json.dumps(origin)}}};', function_source(page, 'agentLineFor'),
                        f'console.log(JSON.stringify(agentLineFor({json.dumps(token)}, {json.dumps(fingerprint)})));'])
    done = subprocess.run(['node', '-e', script], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def repo_file(*path):
    file = REPO.joinpath(*path)
    if not file.exists():
        pytest.skip(f'{file.name} is not in this checkout (the image has the code, not the docs)')
    return file.read_text()


FINGERPRINT = ':'.join(['AB'] * 32)


@needs_node
def test_the_line_runs_the_mcp_server_from_the_repo_with_uvx_and_has_nothing_to_edit(page):
    line = panel_line(page, 'https://localhost:24601', 'satori-agent-abc', FINGERPRINT)
    assert line.startswith('claude mcp add satori -e SATORI_NEURON_URL=https://localhost:24601 '
                           f'-e SATORI_NEURON_FINGERPRINT={FINGERPRINT} -e SATORI_AGENT_TOKEN=satori-agent-abc -- uvx --from ')
    assert 'git+https://github.com/SatoriNetwork/satori-lite#subdirectory=mcp-server' in line
    assert line.endswith(' satori-mcp')
    assert '/path/to' not in line and 'python ' not in line and 'satori_mcp_server' not in line


@needs_node
def test_the_line_has_the_fingerprint_at_a_network_address_as_at_localhost_one_shape_pinned_everywhere(page):
    for origin in ('https://localhost:24601', 'https://192.168.1.20:24601', 'https://home.example.com:24601'):
        line = panel_line(page, origin, 'satori-agent-abc', FINGERPRINT)
        assert f'-e SATORI_NEURON_URL={origin} -e SATORI_NEURON_FINGERPRINT={FINGERPRINT} ' in line
        assert line.count('SATORI_NEURON_FINGERPRINT') == 1


@needs_node
def test_the_line_leaves_the_fingerprint_out_when_the_neuron_gave_none_a_page_over_plain_http(page):
    line = panel_line(page, 'http://localhost:24601', 'satori-agent-abc')
    assert 'FINGERPRINT' not in line and line.startswith(
        'claude mcp add satori -e SATORI_NEURON_URL=http://localhost:24601 -e SATORI_AGENT_TOKEN=satori-agent-abc -- uvx ')


def test_the_panel_builds_the_line_from_the_fingerprint_the_token_answer_carried(page):
    assert 'agentLineFor(data.token, data.fingerprint)' in page


def test_the_note_beside_the_line_says_it_needs_uv_and_git_and_has_nothing_to_edit(page):
    shown = page[page.index('id="agentShown"'):page.index('id="agentToken"')]
    note = re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', shown))
    assert re.search(r'\buv\b', note) and re.search(r'\bgit\b', note) and 'nothing to edit' in note
    assert 'put the path' not in page


@needs_node
def test_the_doc_quotes_the_panels_line_once_and_the_readme_the_same_line_by_its_own_names(page):
    line = panel_line(page, '<page origin>', '<token>', '<fingerprint>')
    doc = repo_file('docs', 'agent-mcp.md')
    assert [l for l in doc.splitlines() if l.startswith('claude mcp add')] == [line]
    readme = repo_file('mcp-server', 'README.md')
    assert panel_line(page, "<your neuron's address>", '<the token>', "<its fingerprint>") in readme
    assert line.split(' -- ', 1)[1] in readme


# ── The person's places ─────────────────────────────────────────────

def _phone(neuron, name=LOC):
    """A phone at home, then three hours in town, then home again since noon, 1970-01-02 UTC."""
    db = neuron.networkDB
    db.set_meta(ingest.META_PUBKEY, INGEST)
    db.subscribe({'stream_name': name, 'nostr_pubkey': INGEST, 'privacy': 'private'}, RELAY)
    for hour, lat in ((24, 51.5), (33, 51.6), (36, 51.5)):
        _obs(db, name, INGEST, hour * 3600, {'_type': 'location', 'lat': lat, 'lon': -0.1, 'acc': 10})


def test_an_agent_reads_where_the_person_is_was_and_will_be(neuron, agent, token, monkeypatch):
    _phone(neuron)
    monkeypatch.setattr('web.own._now', lambda: 40 * 3600)
    got = get(agent, token, '/api/own/places').get_json()
    assert set(got) == {'stream', 'tz', 'now', 'today', 'tomorrow', 'skill', 'places', 'visits', 'truncated'}
    assert (got['stream'], got['tz'], got['truncated']) == (LOC, 'UTC', False)
    assert got['now'] == {'at': 'place', 'name': 'Home', 'since': 36 * 3600}
    assert [(v['name'], v['start'], v['end']) for v in got['visits']] == [
        ('Home', 36 * 3600, None), ('Place 2', 33 * 3600, 36 * 3600), ('Home', 24 * 3600, 33 * 3600)]

    first = get(agent, token, '/api/own/places', limit=1).get_json()
    assert first['truncated'] and [v['start'] for v in first['visits']] == [36 * 3600]
    rest = get(agent, token, '/api/own/places', limit=2, before=first['visits'][-1]['start']).get_json()
    assert not rest['truncated'] and [v['start'] for v in rest['visits']] == [33 * 3600, 24 * 3600]


def test_places_with_no_phone_or_several_is_refused_in_words(neuron, agent, token):
    none = get(agent, token, '/api/own/places')
    assert none.status_code == 404 and 'Show my code' in none.get_json()['error']
    _phone(neuron)
    _phone(neuron, 'owntracks-cd-location')
    several = get(agent, token, '/api/own/places')
    assert several.status_code == 400 and LOC in several.get_json()['error']
    assert get(agent, token, '/api/own/places', stream='owntracks-cd-location').status_code == 200
    assert get(agent, token, '/api/own/places', stream='lunch').status_code == 400
