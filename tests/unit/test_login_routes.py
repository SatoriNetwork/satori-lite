"""The login page: reachable from the local network, so only the passphrase
lets anybody in, and a wrong guess leaves nothing behind."""
from unittest import mock

import pytest


class Wallet:
    def __init__(self, opens_with):
        self.opens_with = opens_with
        self.isDecrypted = False


class Manager:
    """Stands for WalletManager: opens with one passphrase only."""
    def __init__(self):
        self.wallet = Wallet('right')
        self.asked = []

    def openWallet(self, password=None, create=False):
        self.asked.append(password)
        self.wallet.isDecrypted = password == self.wallet.opens_with
        return self.wallet


@pytest.fixture
def page():
    from web.app import create_app
    import web.routes as routes
    made = []

    def create():
        made.append(Manager())
        return made[-1]

    app = create_app(testing=True)
    with mock.patch.object(routes, 'check_wallet_file_exists', return_value=True), \
            mock.patch.dict(routes._session_wallets, {}, clear=True), \
            mock.patch('satorineuron.init.wallet.WalletManager.create', side_effect=create), \
            mock.patch.object(routes, 'get_startup', return_value=None):
        client = app.test_client()
        client.made, client.routes = made, routes
        yield client


def test_a_visit_to_the_login_page_unlocks_nothing_though_config_holds_the_passphrase(page):
    with mock.patch('satorineuron.config.walletPassword', return_value='right'):
        r = page.get('/login')
    assert r.status_code == 200 and b'password' in r.data.lower()
    assert page.made == []                                   # no wallet was opened
    assert page.get('/dashboard').status_code == 302         # and nobody is logged in


def test_a_wrong_passphrase_leaves_no_wallet_manager_behind(page):
    r = page.post('/login', data={'password': 'wrong'})
    assert r.status_code == 200 and len(page.made) == 1
    assert page.routes._session_wallets == {}
    # and the right one still lets the owner in
    with mock.patch.object(page.routes, 'ensure_peer_registered', return_value=None), \
            mock.patch.object(page.routes, '_wrong_passphrases', []):
        r = page.post('/login', data={'password': 'right'})
    assert r.status_code == 302 and r.headers['Location'].endswith('/dashboard')
    assert len(page.routes._session_wallets) == 1


def test_after_ten_wrong_passphrases_in_a_minute_the_page_waits(page):
    with mock.patch.object(page.routes, '_wrong_passphrases', []), \
            mock.patch.object(page.routes, 'ensure_peer_registered', return_value=None):
        for _ in range(10):
            assert page.post('/login', data={'password': 'wrong'}).status_code == 200
        r = page.post('/login', data={'password': 'right'})
        assert r.status_code == 429 and b'Too many wrong passphrases' in r.data
        assert len(page.made) == 10                      # the eleventh was not tried
        # a minute on, the owner is let in
        page.routes._wrong_passphrases[:] = [t - 61 for t in page.routes._wrong_passphrases]
        assert page.post('/login', data={'password': 'right'}).status_code == 302


def test_the_session_cookie_is_not_sent_with_another_sites_requests(page):
    with mock.patch.object(page.routes, 'ensure_peer_registered', return_value=None), \
            mock.patch.object(page.routes, '_wrong_passphrases', []):
        r = page.post('/login', data={'password': 'right'})
    cookie = next(h for h in r.headers.getlist('Set-Cookie') if h.startswith('satori_session_'))
    assert 'SameSite=Lax' in cookie and 'HttpOnly' in cookie
