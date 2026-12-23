"""A pool owner names their pool: the neuron passes the name to central, which
keeps it and holds the rules, and gives central's answer back as it is."""
from datetime import datetime, timedelta
from unittest import mock

import pytest


class Answer:
    def __init__(self, status, body):
        self.status_code, self.body = status, body

    def json(self):
        return self.body


@pytest.fixture
def client():
    from web.app import create_app
    import web.routes as routes
    app = create_app(testing=True)
    app.config['SATORI_API_URL'] = 'http://central'
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['wallet_open'] = True
        sess['session_id'] = 'sid'
    manager = mock.MagicMock()
    signed_in = {'access_token': 't', 'refresh_token': 'r',      # to central, already
                 'token_expiry': datetime.now() + timedelta(days=1)}
    with mock.patch.dict(routes._session_wallets, {'sid': manager}), \
            mock.patch.dict(routes._central_logins, {('http://central', manager.alias.pubkey): signed_in}):
        yield client


def _post(client, body, answer):
    with mock.patch('requests.post', return_value=answer) as sent:
        r = client.post('/api/pool/name', json=body)
    return r, sent


def test_the_name_goes_to_central_signed_in(client):
    r, sent = _post(client, {'name': 'Big Pool'}, Answer(200, {'pool_name': 'Big Pool', 'message': 'Pool named "Big Pool"'}))
    assert r.status_code == 200 and r.get_json()['pool_name'] == 'Big Pool'
    (url,), kwargs = sent.call_args
    assert url == 'http://central/api/v1/pool/name'
    assert kwargs['json'] == {'name': 'Big Pool'}
    assert kwargs['headers'] == {'Authorization': 'Bearer t'}


def test_centrals_refusal_reaches_the_page_as_it_is(client):
    r, _ = _post(client, {'name': 'Namaste Club'}, Answer(409, {'detail': 'Another open pool already shows this name'}))
    assert r.status_code == 409
    assert r.get_json() == {'detail': 'Another open pool already shows this name'}


def test_a_peer_central_does_not_know_is_told_so(client):
    r, _ = _post(client, {'name': 'Big Pool'}, Answer(404, {'detail': 'Peer not found'}))
    assert r.get_json() == {'detail': 'Peer not found'}


@pytest.mark.parametrize('status, detail', [(404, 'Not Found'), (405, 'Method Not Allowed')])
def test_a_central_without_the_endpoint_is_named_plainly(client, status, detail):
    r, _ = _post(client, {'name': 'Big Pool'}, Answer(status, {'detail': detail}))
    assert r.status_code == status
    assert r.get_json() == {'detail': 'This central does not take pool names yet.'}


def test_naming_a_pool_needs_a_login():
    from web.app import create_app
    r = create_app(testing=True).test_client().post('/api/pool/name', json={'name': 'Big Pool'})
    assert r.status_code in (302, 401)
