"""The neuron sees the pool that lists it as a worker and can leave it: the stake
page's /api/pool/membership, passed through to Central's /pool/membership."""
from unittest import mock

import pytest


@pytest.fixture
def client():
    from web.app import create_app
    import web.routes as routes
    app = create_app(testing=True)
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['wallet_open'] = True
        sess['session_id'] = 'sid'
    with mock.patch.dict(routes._session_wallets, {'sid': mock.MagicMock()}):
        yield client


@pytest.mark.parametrize('method', ['GET', 'DELETE'])
def test_membership_passes_through_to_central(client, method):
    import web.routes as routes
    seen = {}

    def answer(*a, **k):
        seen['url'] = a[0]
        return mock.MagicMock(status_code=200, **{'json.return_value': {'pool_address': None}})
    with mock.patch.object(routes.requests, method.lower(), side_effect=answer):
        r = client.open('/api/pool/membership', method=method)
    assert r.status_code == 200
    assert seen['url'].endswith('/api/v1/pool/membership')


def test_the_stake_page_shows_the_pool_and_a_leave_button():
    page = open('web/templates/stake.html').read()
    assert "apiCall('/pool/membership')" in page
    assert "apiCall('/pool/membership', 'DELETE')" in page
    assert 'id="workerPoolLeaveBtn"' in page


@pytest.mark.parametrize('method, status, reads', [('DELETE', 200, 1), ('DELETE', 404, 0), ('GET', 200, 0)])
def test_leaving_reads_the_reward_address_again(client, method, status, reads):
    """Central clears a reward address that pays the pool left: the neuron's copy follows."""
    import web.routes as routes
    neuron = mock.MagicMock()
    with mock.patch.object(routes, 'get_startup', return_value=neuron), \
            mock.patch.object(routes.requests, method.lower(), return_value=mock.MagicMock(
                status_code=status, **{'json.return_value': {}})):
        r = client.open('/api/pool/membership', method=method)
    assert r.status_code == status
    assert neuron.setRewardAddress.call_count == reads


def test_leaving_and_unstaking_ask_first():
    page = open('web/templates/stake.html').read()
    for start, sent in (('async function leaveWorkerPool', "apiCall('/pool/membership', 'DELETE')"),
                        ('async function removeStakeFromPool', "apiCall('/lender/lend', 'DELETE')"),
                        ('async function setPoolCommission', "apiCall('/pool/toggle-open'"),
                        ('async function leavePool', "apiCall('/pool/toggle-open'"),
                        ('async function removeWorker', "apiCall(`/pool/worker/${address}`, 'DELETE')")):
        body = page[page.index(start):]
        assert 'if (!confirm(' in body[:body.index(sent)]


def test_the_fee_is_sent_only_by_its_button():
    """A thumb on the slider drafts a fee; stakers pay it, so only Save (or Enter in the box) sends it."""
    page = open('web/templates/stake.html').read()
    assert 'onchange="setPoolCommission()"' not in page
    assert 'id="savePoolFeeBtn" onclick="setPoolCommission()"' in page
