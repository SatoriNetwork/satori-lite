"""Unstake on the Stake page (POST /api/settings/base-predict) when the node
that answers has not seen the mined unstake yet: the route trusts the receipt.
Where the chain locks staked SATORI (the hub is the token's controller, Base
until its upgrade) the answer says the lock Unstake leaves through the next
round. Lock-free (BasePredictor.lock_free) Unstake leaves none, so the route
adds none: the page shows what the chain says of the wallet's lock."""
from unittest import mock

import pytest

WALLET = '0x7ECAb9668d259057206b2DdfA0D786CD977e9345'
ALIAS = '0x987560CEf66Df36EB5D4B4A11AaD0C46950Fc8a1'
CFG = dict.fromkeys(['rpcUrl', 'engine', 'games', 'hub', 'rewards', 'token'], 'unused')


class LaggingNode:
    """The predictor on a node still at the block before the unstake: the wallet
    reads as staked, and the node reports no lock on it."""

    def __init__(self, lock_free):
        self.lock_free = lock_free

    def ensure_undelegated(self, wallet_key, wallet_address):
        return {'undelegate_tx': '0xtx'}

    def stake_status(self, wallet_address):
        return {'staked': True, 'locked': False, 'indefinite': False,
                'unlock_round': None, 'unlock_ts': None, 'lock_free': self.lock_free}


@pytest.fixture
def unstake():
    """unstake(lock_free) -> what a logged-in neuron UI answers to Unstake."""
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

    def post(lock_free):
        with mock.patch.dict(routes._session_wallets, {'sid': manager}), \
                mock.patch.object(routes, 'get_or_create_session_wallet', return_value=manager), \
                mock.patch('satorineuron.base_predict.BasePredictor', return_value=LaggingNode(lock_free)), \
                mock.patch('satorineuron.base_config.base_config', return_value=CFG), \
                mock.patch.object(routes.time, 'sleep'), \
                mock.patch.object(config, 'add'):
            return client.post('/api/settings/base-predict', json={'enabled': False})
    return post


@pytest.mark.unit
@pytest.mark.parametrize('lock_free,locked', [
    (False, True),   # the chain locks: Unstake always leaves the wallet locked through the next round
    (True, False),   # lock-free: nothing is held, so nothing is added to the chain's answer
    (None, False),   # not read: a lock is said only where the chain is known to lock
])
def test_unstake_says_the_wallet_is_locked_only_where_the_chain_locks(unstake, lock_free, locked):
    r = unstake(lock_free)
    assert r.status_code == 200
    stake = r.get_json()['stake']
    assert stake['staked'] is False  # the receipt: the unstake was mined
    assert stake['locked'] is locked
    assert stake['lock_free'] is lock_free
