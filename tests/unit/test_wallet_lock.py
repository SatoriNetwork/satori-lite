"""'Lock the wallet after' (Settings): the minutes of an untouched page after which its wallet locks, kept in the
neuron's config as 'wallet lock minutes': 5, 30 (the default), 60 or 0 (never). The page timer takes it from the
server when a page is rendered."""
import re
from types import SimpleNamespace
from unittest import mock

import pytest


@pytest.fixture
def held():
    return {}


@pytest.fixture
def client(held):
    from web.app import create_app
    import web.routes as routes
    from satorineuron import config
    app = create_app(testing=True)
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['wallet_open'] = True
        sess['session_id'] = 'sid'
    with mock.patch.dict(routes._session_wallets, {'sid': mock.MagicMock()}), \
            mock.patch.object(routes, 'get_startup', return_value=SimpleNamespace()), \
            mock.patch.object(config, 'get', side_effect=lambda: held), \
            mock.patch.object(config, 'add', side_effect=lambda data: held.update(data)):
        yield client


def test_the_default_is_thirty_minutes(client):
    assert client.get('/api/settings/wallet-lock').get_json() == {'minutes': 30}


@pytest.mark.parametrize('minutes', [5, 30, 60, 0])
def test_each_allowed_value_saves_and_reads_back(client, held, minutes):
    resp = client.post('/api/settings/wallet-lock', json={'minutes': minutes})
    assert resp.status_code == 200
    assert held['wallet lock minutes'] == minutes
    assert client.get('/api/settings/wallet-lock').get_json() == {'minutes': minutes}


@pytest.mark.parametrize('bad', [7, -5, 120, '30', None, 'never', 5.5, True])
def test_a_bad_value_is_refused(client, held, bad):
    resp = client.post('/api/settings/wallet-lock', json={'minutes': bad})
    assert resp.status_code == 400
    assert 'wallet lock minutes' not in held


def test_no_value_is_refused(client):
    assert client.post('/api/settings/wallet-lock', json={}).status_code == 400


def test_a_stored_value_not_allowed_reads_as_thirty(client, held):
    held['wallet lock minutes'] = 17
    assert client.get('/api/settings/wallet-lock').get_json() == {'minutes': 30}


def test_the_routes_need_a_login():
    from web.app import create_app
    anon = create_app(testing=True).test_client()
    assert anon.get('/api/settings/wallet-lock').status_code in (301, 302, 401)
    assert anon.post('/api/settings/wallet-lock', json={'minutes': 5}).status_code in (301, 302, 401)


def test_a_page_carries_the_default_seconds(client):
    html = client.get('/settings').get_data(as_text=True)
    assert 'const timeoutSeconds = 1800;' in html
    assert '>30:00<' in html


def test_a_page_carries_the_configured_seconds(client, held):
    held['wallet lock minutes'] = 5
    html = client.get('/settings').get_data(as_text=True)
    assert 'const timeoutSeconds = 300;' in html
    assert '>05:00<' in html


def test_an_hour_carries_3600_seconds(client, held):
    held['wallet lock minutes'] = 60
    html = client.get('/settings').get_data(as_text=True)
    assert 'const timeoutSeconds = 3600;' in html


def test_never_runs_no_timer(client, held):
    held['wallet lock minutes'] = 0
    html = client.get('/settings').get_data(as_text=True)
    assert 'const timeoutSeconds = 0;' in html
    assert '1800' not in html and 'id="sessionCountdown"' not in html


def test_settings_offers_the_choice(client):
    html = client.get('/settings').get_data(as_text=True)
    assert 'Lock the wallet after' in html
    assert 'id="walletLockMinutes"' in html


@pytest.mark.parametrize('minutes', [5, 30, 60, 0])
def test_settings_shows_the_saved_choice_as_drawn(client, held, minutes):
    held['wallet lock minutes'] = minutes
    html = client.get('/settings').get_data(as_text=True)
    chosen = re.findall(r'<option value="(\d+)" selected>', html[html.index('id="walletLockMinutes"'):])
    assert chosen[:1] == [str(minutes)]
