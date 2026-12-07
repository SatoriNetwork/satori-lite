"""Unstake on the Stake page (POST /api/settings/base-predict) when the node
that answers has not seen the mined unstake yet: the route trusts the receipt."""
from unittest import mock

import pytest

WALLET = '0x7ECAb9668d259057206b2DdfA0D786CD977e9345'
ALIAS = '0x987560CEf66Df36EB5D4B4A11AaD0C46950Fc8a1'
CFG = dict.fromkeys(['rpcUrl', 'engine', 'games', 'hub', 'rewards', 'token'], 'unused')


class LaggingNode:
    """The predictor on a node still at the block before the unstake: the wallet
    reads as staked."""

    def ensure_undelegated(self, wallet_key, wallet_address):
        return {'undelegate_tx': '0xtx'}

    def stake_status(self, wallet_address):
        return {'staked': True}


@pytest.fixture
def unstake():
    """unstake() -> what a logged-in neuron UI answers to Unstake."""
    from web.app import create_app
    import web.routes as routes
    from satorineuron import config
    client = create_app(testing=True).test_client()
    with client.session_transaction() as sess:
        sess['wallet_open'] = True
        sess['session_id'] = 'sid'
    manager = mock.MagicMock()
    manager.wallet.ethAddress = WALLET
    manager.wallet.isDecrypted = True
    manager.onchainAlias.ethAddress = ALIAS

    def post():
        with mock.patch.dict(routes._session_wallets, {'sid': manager}), \
                mock.patch.object(routes, 'get_or_create_session_wallet', return_value=manager), \
                mock.patch('satorineuron.base_predict.BasePredictor', return_value=LaggingNode()), \
                mock.patch('satorineuron.base_config.base_config', return_value=CFG), \
                mock.patch.object(routes.time, 'sleep'), \
                mock.patch.object(config, 'add'):
            return client.post('/api/settings/base-predict', json={'enabled': False})
    return post


@pytest.mark.unit
def test_unstake_trusts_the_receipt_when_the_node_still_shows_the_wallet_staked(unstake):
    r = unstake()
    assert r.status_code == 200
    assert r.get_json()['stake'] == {'staked': False}  # the receipt: the unstake was mined
