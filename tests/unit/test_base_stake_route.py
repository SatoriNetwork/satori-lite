"""Stake and unstake on the Stake page (POST /api/settings/base-predict): a stake
the neuron's addresses cannot pay for, or the contract would refuse this round,
is said in a line before anything is sent; an unstake the answering node has not
seen yet trusts its receipt."""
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


class Chain:
    """The predictor on a chain where the wallet delegates to `delegate` and the
    hub would refuse a stake for `refusal` (None: it would not)."""

    def __init__(self, delegate='0x' + '0' * 40, refusal=None):
        self.delegate, self.refusal, self.sent = delegate, refusal, []

    def stake_refusal(self, wallet_address, alias_address):
        return self.refusal

    def current_delegate(self, address):
        return self.delegate

    def ensure_delegation(self, **keys):
        self.sent.append('stake')
        return {'delegate_tx': '0xtx'}

    def stake_status(self, wallet_address):
        return {'staked': True}


class Eth:
    """Each address's Base ETH, in wei."""

    def __init__(self, **wei):
        self.wei = wei

    def eth_balance(self, address):
        return self.wei[{WALLET: 'wallet', ALIAS: 'alias'}[address]]


@pytest.fixture
def stake(monkeypatch):
    """stake(chain, eth) -> what a logged-in neuron UI answers to Stake."""
    monkeypatch.delenv('SATORI_BASE_STAKING', raising=False)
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

    def post(chain, eth):
        with mock.patch.dict(routes._session_wallets, {'sid': manager}), \
                mock.patch.object(routes, 'get_or_create_session_wallet', return_value=manager), \
                mock.patch('satorineuron.base_predict.BasePredictor', return_value=chain), \
                mock.patch.object(routes, '_base_claimer', return_value=eth), \
                mock.patch('satorineuron.base_config.base_config', return_value=CFG), \
                mock.patch.object(routes, 'get_startup', return_value=None), \
                mock.patch.object(routes.time, 'sleep'), \
                mock.patch.object(config, 'add'):
            return client.post('/api/settings/base-predict', json={'enabled': True})
    return post


FUNDED = dict(wallet=10 ** 15, alias=10 ** 15)


@pytest.mark.unit
def test_a_funded_wallet_stakes_with_no_switch_on_the_install(stake):
    chain = Chain()
    r = stake(chain, Eth(**FUNDED))
    assert r.status_code == 200 and r.get_json()['success']
    assert chain.sent == ['stake']


@pytest.mark.unit
def test_a_stake_the_hub_refuses_this_round_is_said_and_not_sent(stake):
    from satorineuron.base_predict import LOCKED
    chain = Chain(refusal=LOCKED)
    r = stake(chain, Eth(**FUNDED))
    assert r.status_code == 400 and r.get_json()['error'] == LOCKED
    assert chain.sent == []


@pytest.mark.unit
def test_an_alias_with_no_eth_is_said_and_nothing_sent(stake):
    chain = Chain()
    r = stake(chain, Eth(wallet=10 ** 15, alias=0))
    assert r.status_code == 400 and ALIAS in r.get_json()['error']
    assert chain.sent == []


@pytest.mark.unit
def test_a_wallet_with_no_eth_is_said_when_it_must_sign(stake):
    chain = Chain()
    r = stake(chain, Eth(wallet=0, alias=10 ** 15))
    assert r.status_code == 400 and WALLET in r.get_json()['error']
    assert chain.sent == []
    already = Chain(delegate=ALIAS)  # staked with this neuron: only the daily loop starts
    assert stake(already, Eth(wallet=0, alias=10 ** 15)).status_code == 200
