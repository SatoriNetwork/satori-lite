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
