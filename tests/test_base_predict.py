"""base_predict: a named game takes one prediction per 24 clock hours.

The engine reverts the WHOLE batch with DuplicatePrediction when a named game
in it was predicted less than 24 clock hours ago, so the neuron leaves named
games out when its own last submit was too recent, and resends once without
them if the chain still says too soon (a schedule lost to a reinstall).
"""

import importlib.util
from pathlib import Path

import pytest

pytest.importorskip("web3")

_PKG = Path(__file__).parent.parent / "neuron-lite" / "satorineuron"


def _load(name):
    spec = importlib.util.spec_from_file_location(f"_t_{name}", _PKG / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


bp = _load("base_predict")
HOUR = 3600


class ContractCustomError(Exception):
    """Shape of web3's: the raw revert selector as message and `data`."""

    def __init__(self, data):
        super().__init__(data)
        self.data = data


class FakePredictor:
    def __init__(self, refuse_named=False, error=None):
        self.sent = []
        self.refuse_named = refuse_named
        self.error = error

    def predict(self, private_key, requests):
        self.sent.append(list(requests))
        if self.error:
            raise self.error
        if self.refuse_named and any(g in (7, 8) for g, _ in requests):
            raise ContractCustomError(bp.DUPLICATE_PREDICTION)
        return "0xtx"


BATCH = [(3, bp.UP, False), (7, bp.DOWN, True), (8, bp.UP, True)]


def test_selector_is_duplicate_prediction():
    from eth_utils import keccak
    assert bp.DUPLICATE_PREDICTION == "0x" + keccak(text="DuplicatePrediction()")[:4].hex()


@pytest.mark.parametrize("last,now,ok", [
    (0, 100 * HOUR, True),                            # never submitted: unknown, try
    (100 * HOUR + 1800, 124 * HOUR, True),            # 24 clock hours later
    (100 * HOUR + 1800, 124 * HOUR - 1, False),       # one second short of the hour
    (100 * HOUR + 3599, 124 * HOUR + 10, True),       # the loop's +24h lands in hour 124
])
def test_named_allowed_counts_clock_hours(last, now, ok):
    assert bp.named_allowed(last, now) is ok


def test_named_left_out_when_last_submit_too_recent():
    p = FakePredictor()
    assert bp.submit_batch(p, "k", BATCH, named_ok=False) == "0xtx"
    assert p.sent == [[(3, bp.UP)]]


def test_whole_batch_when_named_allowed():
    p = FakePredictor()
    bp.submit_batch(p, "k", BATCH, named_ok=True)
    assert p.sent == [[(3, bp.UP), (7, bp.DOWN), (8, bp.UP)]]


def test_resends_without_named_when_chain_says_too_soon():
    p = FakePredictor(refuse_named=True)
    assert bp.submit_batch(p, "k", BATCH, named_ok=True) == "0xtx"
    assert p.sent == [[(3, bp.UP), (7, bp.DOWN), (8, bp.UP)], [(3, bp.UP)]]


def test_nothing_left_when_every_game_is_named():
    p = FakePredictor()
    assert bp.submit_batch(p, "k", [(7, bp.UP, True)], named_ok=False) is None
    assert p.sent == []


def test_other_errors_are_not_retried():
    p = FakePredictor(error=RuntimeError("transaction reverted: 0xdeadbeef"))
    with pytest.raises(RuntimeError):
        bp.submit_batch(p, "k", BATCH, named_ok=True)
    assert len(p.sent) == 1


def test_duplicate_without_named_games_is_not_retried():
    p = FakePredictor(error=ContractCustomError(bp.DUPLICATE_PREDICTION))
    with pytest.raises(ContractCustomError):
        bp.submit_batch(p, "k", [(3, bp.UP, False)], named_ok=True)
    assert len(p.sent) == 1


def test_registry_without_named_streams_reads_not_named():
    from types import SimpleNamespace

    class Reverting:
        def call(self):
            raise ValueError("execution reverted")

    p = bp.BasePredictor.__new__(bp.BasePredictor)
    p.registry = SimpleNamespace(functions=SimpleNamespace(isNamedStream=lambda sid: Reverting()))
    assert p.is_named(4) is False
    p.registry = None
    assert p.is_named(4) is False


# ── Why the neuron has no prediction power ───────────────────────────────

WALLET_PUBKEY = "026ebe87ebcc56db4ce7423b97718deed6e0e2248a27a063e21ca0ffa4bd4dc3d5"
WALLET = "0x03AbFED741a344C578304040D6CACAc86960e97d"
ALIAS = "0xe8Dfe519a2351b37D662d42D09fb481Baab91FFF"
ZERO = "0x0000000000000000000000000000000000000000"


class DelegateOf:
    def __init__(self, delegate=None, error=None):
        self.delegate, self.error = delegate, error

    def current_delegate(self, address):
        if self.error:
            raise self.error
        return self.delegate


def test_wallet_base_address_from_its_evrmore_pubkey():
    # A real tester wallet: this pubkey's Base address is the one delegating on chain.
    assert bp.evm_address_from_pubkey(WALLET_PUBKEY) == WALLET
    assert bp.evm_address_from_pubkey("0x" + WALLET_PUBKEY) == WALLET


def test_reason_staked_but_no_satori():
    msg = bp.no_power_reason(DelegateOf(ALIAS.lower()), ALIAS, WALLET)
    assert "holds no SATORI" in msg and WALLET in msg


def test_reason_not_staked():
    assert "not staked" in bp.no_power_reason(DelegateOf(ZERO), ALIAS, WALLET)


def test_reason_staked_to_someone_else():
    other = "0x9f505692808622fc1F0fbb53324262162C788762"
    msg = bp.no_power_reason(DelegateOf(other), ALIAS, WALLET)
    assert other in msg and "with this neuron on the Stake page" in msg


def test_reason_generic_without_wallet_or_on_rpc_error():
    generic = bp.no_power_reason(DelegateOf(ALIAS), ALIAS, None)
    assert "no prediction power" in generic
    assert bp.no_power_reason(DelegateOf(error=RuntimeError("rpc")), ALIAS, WALLET) == generic


# -- Stake status: a wallet that delegates is staked --


def _chain(delegate=ZERO):
    """A BasePredictor over a faked chain: the wallet's delegate."""
    from types import SimpleNamespace
    p = bp.BasePredictor.__new__(bp.BasePredictor)
    p.rewards = SimpleNamespace(functions=SimpleNamespace(
        predictionDelegateInfo=lambda address: SimpleNamespace(call=lambda: (delegate, 0))))
    return p


def test_stake_status_says_whether_the_wallet_is_staked():
    assert _chain(delegate=ALIAS).stake_status(WALLET) == {"staked": True}
    assert _chain().stake_status(WALLET) == {"staked": False}


# -- The day's direction: a forecast equal to the latest follows the last move --


@pytest.mark.parametrize("forecast,history,direction", [
    (11, [9, 10], bp.UP),            # above the latest
    (9.5, [9, 10], bp.DOWN),         # below it
    (10, [9, 10], bp.UP),            # equal (a model that falls back to the last value): the last move was up
    (10, [11, 10], bp.DOWN),         # the last move was down
    (10, [9, 10, 10, 10], bp.UP),    # repeats are not a move: the last change counts
    (10, [10, 10, 10], bp.DOWN),     # a stream that never moved
    (10, [10], bp.DOWN),
])
def test_direction_follows_the_last_move_on_a_tie(forecast, history, direction):
    assert bp.direction_for(forecast, history) == direction


@pytest.mark.parametrize("history,earlier,direction", [
    ([10], [9, 10], bp.UP),            # one value of its own (a new neuron): the registry's last move was up
    ([10], [12, 10, 10], bp.DOWN),     # down
    ([10, 10], [8, 9, 10], bp.UP),     # its own values never moved: the registry's did
    ([10], [10], bp.DOWN),             # the registry's never moved either
    ([10], [], bp.DOWN),               # the registry's unread
])
def test_a_tie_its_own_values_do_not_settle_follows_the_registry_history(history, earlier, direction):
    assert bp.direction_for(10, history, lambda: earlier) == direction


def test_the_registry_history_is_read_only_when_its_own_values_do_not_settle_it():
    def unread():
        raise AssertionError("read")
    assert bp.direction_for(10, [11, 10], unread) == bp.DOWN
    assert bp.direction_for(12, [10], unread) == bp.UP


def test_the_registry_history_is_the_whole_ring_oldest_first():
    from types import SimpleNamespace
    asked = {}

    def page(stream_id, offset, limit):
        asked.update(stream_id=stream_id, offset=offset, limit=limit)
        return SimpleNamespace(call=lambda: ([9, 10, 10], [500, 501, 502], 3))
    p = bp.BasePredictor.__new__(bp.BasePredictor)
    p.registry = SimpleNamespace(functions=SimpleNamespace(getHistoryPage=page))
    assert p.history(4) == [9, 10, 10]
    assert asked == {"stream_id": 4, "offset": 0, "limit": bp.HISTORY_SIZE}


class Streams:
    """A predictor over streams' pools: inverted or not, and the registry's ticks."""

    def __init__(self, inverted=False, ticks=()):
        self._inverted, self._ticks, self.asked = inverted, list(ticks), []

    def inverted(self, stream_id):
        self.asked.append(stream_id)
        return self._inverted

    def history(self, stream_id):
        return self._ticks


@pytest.mark.parametrize("forecast,history,ticks,direction", [
    (0.21, [0.20], [], bp.DOWN),            # the price seen goes up: the tick, which the chain scores, goes down
    (0.19, [0.20], [], bp.UP),
    (0.20, [0.21, 0.20], [], bp.UP),        # a tie: the price's last move was down, the tick's up
    (0.20, [0.20], [292046, 292231], bp.UP),  # its own values never moved: the registry's ticks, as they are
])
def test_an_inverted_pools_price_is_played_as_its_tick_moves(forecast, history, ticks, direction):
    assert bp.chain_direction(Streams(inverted=True, ticks=ticks), 2, forecast, history, tick=True) == direction


def test_a_pool_that_reads_its_own_way_and_a_stream_of_no_pool_are_played_as_their_values_move():
    p = Streams(inverted=False)
    assert bp.chain_direction(p, 3, 1381, [1380], tick=True) == bp.UP
    assert p.asked == [3]
    p = Streams(inverted=True)
    assert bp.chain_direction(p, 1, 623000, [622407], tick=False) == bp.UP
    assert p.asked == []  # not a tick: no pool to read


def _pools(registry_provider, pools, decimals):
    """A BasePredictor over a faked chain: the registry's stream -> provider, each pool's tokens, each token's decimals."""
    from types import SimpleNamespace

    def call(v):
        return SimpleNamespace(call=lambda: v)

    def contract(address, abi):
        if address in pools:
            t0, t1 = pools[address]
            return SimpleNamespace(functions=SimpleNamespace(token0=lambda: call(t0), token1=lambda: call(t1)))
        return SimpleNamespace(functions=SimpleNamespace(decimals=lambda: call(decimals[address])))
    p = bp.BasePredictor.__new__(bp.BasePredictor)
    p.registry = SimpleNamespace(functions=SimpleNamespace(
        getDataStreamInfo=lambda sid: call(("SATORI/USDC", registry_provider[sid], 1, 0, 0, True))))
    p.client = SimpleNamespace(contract=contract)
    return p


def test_a_pool_reads_inverted_when_its_token0_has_fewer_decimals():
    # Base's SATORI/USDC: token0 USDC (6), token1 SATORI (18); WETH/USDC: token0 WETH (18), token1 USDC (6)
    p = _pools({2: "0xP2", 3: "0xP3"}, {"0xP2": ("0xUSDC", "0xSATORI"), "0xP3": ("0xWETH", "0xUSDC")},
               {"0xUSDC": 6, "0xSATORI": 18, "0xWETH": 18})
    assert p.inverted(2) is True
    assert p.inverted(3) is False


def test_an_unread_pool_skips_the_stream_rather_than_guess():
    p = _pools({2: "0xP2"}, {"0xP2": ("0xUSDC", "0xSATORI")}, {"0xSATORI": 18})
    with pytest.raises(KeyError):
        p.inverted(2)


def test_the_registry_history_unread_is_empty():
    from types import SimpleNamespace

    def page(*a):
        raise ConnectionError("rpc down")
    p = bp.BasePredictor.__new__(bp.BasePredictor)
    p.registry = None
    assert p.history(4) == []
    p.registry = SimpleNamespace(functions=SimpleNamespace(getHistoryPage=page))
    assert p.history(4) == []


# -- The batch is sent with headroom over its estimate --


def test_the_batch_is_sent_with_the_hook_gas_over_its_estimate():
    from types import SimpleNamespace
    from satorilib.chain.channels import HOOK_GAS
    sent = {}
    p = bp.BasePredictor.__new__(bp.BasePredictor)
    p.engine = SimpleNamespace(functions=SimpleNamespace(predictMultipleWithPayloads=lambda payloads: payloads))
    p.client = SimpleNamespace(send=lambda fn, private_key, gas_pad=0: sent.update(fn=fn, gas_pad=gas_pad) or "0xtx")
    assert p.predict("k", [(3, bp.UP)]) == "0xtx"
    assert sent == {"fn": [(3, b"\x01")], "gas_pad": HOOK_GAS}


# -- A stake the hub would refuse this round is said before anything is sent --

OTHER = "0x9f505692808622fc1F0fbb53324262162C788762"
ROUND = 20438


def _hub(delegate=ZERO, predicted=(), left=ZERO, unstaked_round=0):
    """A BasePredictor over a faked chain: the wallet's delegate, the addresses
    that predicted this round, and the wallet's last unstake (whom, which round)."""
    from types import SimpleNamespace
    call = lambda value: SimpleNamespace(call=lambda: value)
    p = bp.BasePredictor.__new__(bp.BasePredictor)
    p.rewards = SimpleNamespace(functions=SimpleNamespace(
        predictionDelegateInfo=lambda address: call((delegate, 0))))
    p.engine = SimpleNamespace(functions=SimpleNamespace(
        predictedStreamsCount=lambda address, rnd: call(3 if address in predicted and rnd == ROUND else 0)))
    p.hub = SimpleNamespace(functions=SimpleNamespace(
        lastPredictionDelegation=lambda address: call((left, unstaked_round))))
    p.current_round = lambda: ROUND
    return p


def test_a_fresh_wallet_may_stake():
    assert _hub().stake_refusal(WALLET, ALIAS) is None


def test_a_wallet_already_staked_with_the_alias_is_not_refused():
    assert _hub(delegate=ALIAS, predicted=(ALIAS,)).stake_refusal(WALLET, ALIAS) is None


def test_a_wallet_that_predicted_this_round_is_locked():
    assert _hub(predicted=(WALLET,)).stake_refusal(WALLET, ALIAS) == bp.LOCKED


def test_a_wallet_that_unstaked_this_round_is_locked_but_may_return():
    assert _hub(left=OTHER, unstaked_round=ROUND).stake_refusal(WALLET, ALIAS) == bp.LOCKED
    assert _hub(left=ALIAS, unstaked_round=ROUND).stake_refusal(WALLET, ALIAS) is None
    assert _hub(left=OTHER, unstaked_round=ROUND - 1).stake_refusal(WALLET, ALIAS) is None


def test_a_switch_from_an_address_that_predicted_this_round_waits():
    assert _hub(delegate=OTHER, predicted=(OTHER,)).stake_refusal(WALLET, ALIAS) == bp.DELEGATE_ACTIVE
    assert _hub(delegate=OTHER).stake_refusal(WALLET, ALIAS) is None


# -- First stake: the app's setup, each step only when needed --


class Setup(bp.BasePredictor):
    """ensure_delegation over a faked chain: the alias's fee, whom it accepts
    as its delegator, and the wallet's delegate; each send recorded."""

    def __init__(self, fee=500, allowed=ZERO, delegate=ZERO):
        self.fee, self.allowed, self.delegate, self.sent = fee, allowed, delegate, []

    def effective_predictor_fee(self, address):
        return self.fee

    def allowed_delegator(self, address):
        return self.allowed

    def current_delegate(self, address):
        return self.delegate

    def set_predictor_fee_zero(self, key):
        self.sent.append(("setPredictorFee(0)", key))
        return "0xfee"

    def allow_delegator(self, key, wallet):
        self.sent.append(("setAllowedDelegator", key, wallet))
        return "0xallow"

    def delegate_to(self, key, delegate):
        self.sent.append(("delegatePredictionPower", key, delegate))
        return "0xdelegate"


def test_a_first_stake_sets_the_fee_lets_only_the_wallet_in_then_delegates():
    s = Setup()
    s.ensure_delegation(wallet_key="w", wallet_address=WALLET, alias_key="a", alias_address=ALIAS)
    assert s.sent == [("setPredictorFee(0)", "a"), ("setAllowedDelegator", "a", WALLET),
                      ("delegatePredictionPower", "w", ALIAS)]


def test_a_stake_set_up_before_sends_nothing():
    s = Setup(fee=0, allowed=WALLET.lower(), delegate=ALIAS.lower())
    s.ensure_delegation(wallet_key="w", wallet_address=WALLET, alias_key="a", alias_address=ALIAS)
    assert s.sent == []
