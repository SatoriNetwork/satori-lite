"""The web UI's token at central belongs to the neuron's alias: the server
holds one for every request and every browser, and none is in a cookie."""
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

import pytest

CENTRAL = 'http://central.test'


class Answer:
    def __init__(self, status, body):
        self.status_code, self.body, self.text = status, body, str(body)

    def json(self):
        return self.body


class Central:
    """Central's login, refresh and calls: takes the tokens it gave out."""

    def __init__(self):
        self.lock = threading.Lock()
        self.logins, self.refreshes, self.calls, self.good = [], 0, [], set()
        self.up, self.expires_in = True, 3600

    def _token(self, name):
        self.good.add(name)
        return name

    def post(self, url, headers=None, json=None, timeout=None):
        if url.endswith('/auth/login'):
            time.sleep(0.05)                    # the others arrive meanwhile
            with self.lock:
                self.logins.append(headers['alias-pubkey'])
                if not self.up:
                    return Answer(503, {})
                return Answer(200, {
                    'access_token': self._token(f'login{len(self.logins)}'),
                    'refresh_token': 'refresh', 'expires_in': self.expires_in})
        if url.endswith('/auth/refresh'):
            time.sleep(0.05)
            with self.lock:
                self.refreshes += 1
                return Answer(200, {
                    'access_token': self._token(f'refresh{self.refreshes}'), 'expires_in': 3600})
        return self.call(url, headers, json)

    def get(self, url, params=None, headers=None, timeout=None):
        return self.call(url, headers, None)

    def call(self, url, headers, body):
        token = (headers or {}).get('Authorization', '').replace('Bearer ', '')
        with self.lock:
            self.calls.append((url.replace(CENTRAL + '/api/v1', ''), token, body))
            if token not in self.good:
                return Answer(401, {'detail': 'Missing authentication headers'})
        return Answer(200, {'ok': True})


@pytest.fixture
def central():
    import web.routes as routes
    central = Central()
    with mock.patch.dict(routes._session_wallets, {}, clear=True), \
            mock.patch.dict(getattr(routes, '_central_logins', {}), {}, clear=True), \
            mock.patch.object(routes.requests, 'post', central.post), \
            mock.patch.object(routes.requests, 'get', central.get), \
            mock.patch.object(routes.time, 'sleep', time.sleep):
        yield central


@pytest.fixture
def app():
    from web.app import create_app
    app = create_app(testing=True)
    app.config['SATORI_API_URL'] = CENTRAL
    return app


def browser(app, sid, pubkey='02aa'):
    """A browser signed in to the UI, that never asked central for anything."""
    import web.routes as routes
    manager = mock.MagicMock()
    manager.alias.pubkey = pubkey
    routes._session_wallets[sid] = manager
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['wallet_open'], sess['session_id'] = True, sid
    return client


def at_once(app, sid, n=5):
    """n requests of one page, sent together: each carries the same cookie."""
    clients = [browser(app, sid) for _ in range(n)]
    with ThreadPoolExecutor(n) as pool:
        return [r.status_code for r in pool.map(lambda c: c.get('/api/pool/open'), clients)]


def test_a_page_that_asks_for_five_things_at_once_logs_in_once(app, central):
    assert at_once(app, 'sid') == [200] * 5
    assert len(central.logins) == 1
    assert {token for _, token, _ in central.calls} == {'login1'}


def test_another_browser_uses_the_same_login(app, central):
    browser(app, 'one').get('/api/pool/open')
    browser(app, 'two').get('/api/pool/open')
    assert len(central.logins) == 1


def test_a_token_about_to_expire_is_refreshed_once(app, central):
    central.expires_in = 200                    # under the five minutes
    browser(app, 'sid').get('/api/pool/open')
    assert at_once(app, 'sid') == [200] * 5
    assert (len(central.logins), central.refreshes) == (1, 1)


def test_an_expired_token_is_replaced_by_one_login(app, central):
    central.expires_in = -1
    browser(app, 'sid').get('/api/pool/open')
    central.expires_in = 3600
    assert at_once(app, 'sid') == [200] * 5
    assert len(central.logins) == 2


def test_no_token_is_in_the_cookie(app, central):
    client = browser(app, 'sid')
    client.get('/api/pool/open')
    with client.session_transaction() as sess:
        assert not {'access_token', 'refresh_token', 'token_expiry'} & set(sess)


def test_a_new_alias_logs_in_for_itself(app, central):
    browser(app, 'sid', '02aa').get('/api/pool/open')
    browser(app, 'sid', '03bb').get('/api/pool/open')
    assert central.logins == ['02aa', '03bb']


def test_a_token_central_no_longer_takes_is_replaced_and_the_call_sent_again(app, central):
    client = browser(app, 'sid')
    client.get('/api/pool/open')
    central.good.clear()                        # central signs with a new key
    r = client.post('/api/pool/worker', json={'worker': 'w'})
    assert r.status_code == 200
    assert central.calls[1:] == [('/pool/worker', 'login1', {'worker': 'w'}),
                                 ('/pool/worker', 'login2', {'worker': 'w'})]
    central.good.clear()
    assert at_once(app, 'sid') == [200] * 5     # five refused at once: one new login
    assert len(central.logins) == 3


def test_a_call_refused_twice_is_not_sent_a_third_time(app, central):
    client = browser(app, 'sid')
    with mock.patch.object(central, '_token', lambda name: name):    # tokens it never takes
        r = client.get('/api/pool/open')
    assert r.status_code == 401 and len(central.calls) == 2


def test_a_failed_login_is_not_kept(app, central):
    client = browser(app, 'sid')
    central.up = False
    assert client.get('/api/pool/open').status_code == 401
    assert len(central.calls) == 1              # no token to send it again with
    central.up = True
    assert client.get('/api/pool/open').status_code == 200
