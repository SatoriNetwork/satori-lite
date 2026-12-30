"""The dashboard's Rewards row says why a neuron is not paid and when it last was:
it asks the neuron's /api/balance/get, passed through to Central's /balance/get."""
from datetime import datetime, timedelta
from unittest import mock


def test_the_rewards_row_asks_central_why_it_is_not_paid():
    from web.app import create_app
    import web.routes as routes
    app = create_app(testing=True)
    app.config['SATORI_API_URL'] = 'http://central'
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['wallet_open'] = True
        sess['session_id'] = 'sid'
    manager = mock.MagicMock()
    signed_in = {'access_token': 't', 'refresh_token': 'r',
                 'token_expiry': datetime.now() + timedelta(days=1)}
    said = {'balance': 180.0, 'stake': 180.0, 'peer_id': 1, 'required': 250, 'short': True, 'last_paid': None}
    with mock.patch.dict(routes._session_wallets, {'sid': manager}), \
            mock.patch.dict(routes._central_logins, {('http://central', manager.alias.pubkey): signed_in}), \
            mock.patch.object(routes.requests, 'get',
                              return_value=mock.MagicMock(status_code=200, **{'json.return_value': said})) as sent:
        r = client.get('/api/balance/get')
    assert r.status_code == 200 and r.get_json() == said
    assert sent.call_args.args[0] == 'http://central/api/v1/balance/get'
    assert sent.call_args.kwargs['headers'] == {'Authorization': 'Bearer t'}
    page = open('web/templates/dashboard.html').read()
    assert "apiCall('/balance/get')" in page
    assert 'id="claimShort"' in page and 'id="claimLastPaid"' in page
