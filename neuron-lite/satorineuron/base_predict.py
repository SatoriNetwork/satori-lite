"""Submit predictions on-chain to Base — the neuron's on-chain prediction path.

Separate from the central path (which posts to the server) and from the relay
path (which publishes {stream}_pred to Nostr). This one signs, with the wallet
key, a single batched `predictMultipleWithPayloads` on the engine — at most once
per UTC day (the contract enforces one batch per round, globally), gated by a
user toggle because it spends gas.

The on-chain prediction is a DIRECTION, not a value: payload byte 0x01 = UP,
0x02 = DOWN. We derive it from the engine's numeric forecast vs the stream's
latest value, as the chain scores it (chain_direction). You predict on a gameId,
resolved from the stream's on-chain streamId via games.binaryGameByStream.
"""

import logging
import re
from typing import List, Optional, Tuple

from eth_utils import keccak, to_checksum_address

logger = logging.getLogger(__name__)

UP = 1
DOWN = 2

# satori-<chainId>-<streamId>  (e.g. satori-8453-1)
_BASE_STREAM_RE = re.compile(r"^satori-(\d+)-(\d+)$")

ENGINE_ABI = [
    {
        "name": "predictMultipleWithPayloads",
        "type": "function",
        "stateMutability": "nonpayable",
        "inputs": [{
            "name": "requests",
            "type": "tuple[]",
            "components": [
                {"name": "gameId", "type": "uint32"},
                {"name": "payload", "type": "bytes"},
            ],
        }],
        "outputs": [],
    },
    {
        "name": "predictedStreamsCount",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"name": "", "type": "address"}, {"name": "", "type": "uint256"}],
        "outputs": [{"name": "", "type": "uint256"}],
    },
]

GAMES_ABI = [
    {
        "name": "binaryGameByStream",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"name": "", "type": "uint32"}],
        "outputs": [{"name": "", "type": "uint32"}],
    },
]

# Delegation: the wallet delegates its prediction power to the alias
# (on the hub) so the neuron can predict with the always-available alias key
# while rewards still accrue to the wallet. The alias's predictor fee is set
# to 0 (on rewards) so it takes no cut of the wallet's delegated rewards, and
# the alias accepts only this wallet (the hub's allowedDelegator), so no one
# else's stake dilutes the wallet's share of its rewards.
HUB_ABI = [
    {
        "name": "delegatePredictionPower",
        "type": "function",
        "stateMutability": "nonpayable",
        "inputs": [{"name": "delegate", "type": "address"}],
        "outputs": [],
    },
    {
        "name": "setAllowedDelegator",
        "type": "function",
        "stateMutability": "nonpayable",
        "inputs": [{"name": "allowed", "type": "address"}],
        "outputs": [],
    },
    {
        "name": "allowedDelegator",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"name": "", "type": "address"}],
        "outputs": [{"name": "", "type": "address"}],
    },
    {
        "name": "lastPredictionDelegation",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"name": "", "type": "address"}],
        "outputs": [
            {"name": "delegate", "type": "address"},
            {"name": "undelegatedRound", "type": "uint24"},
        ],
    },
]

# A stake the hub refuses this round (SatoriHub _delegatePredictionPower), in
# the Satori app's words (satori src/chain/index.js PLAIN). A round is a UTC day.
LOCKED = ("This wallet predicted or unstaked this round, so it can stake from "
          "the next round (00:00 UTC).")
DELEGATE_ACTIVE = ("The address this wallet stakes with predicted this round, so it "
                   "can move its stake to this neuron from the next round (00:00 UTC).")

ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"

REWARDS_ABI = [
    {
        "name": "setPredictorFee",
        "type": "function",
        "stateMutability": "nonpayable",
        "inputs": [{"name": "bps", "type": "uint16"}],
        "outputs": [],
    },
    {
        "name": "effectivePredictorFee",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"name": "predictor", "type": "address"}],
        "outputs": [{"name": "", "type": "uint16"}],
    },
    {
        "name": "predictionDelegateInfo",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"name": "", "type": "address"}],
        "outputs": [
            {"name": "delegate", "type": "address"},
            {"name": "power", "type": "uint96"},
        ],
    },
]

REGISTRY_ABI = [
    {
        "name": "isNamedStream",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"name": "", "type": "uint32"}],
        "outputs": [{"name": "", "type": "bool"}],
    },
    {
        "name": "getHistoryPage",
        "type": "function",
        "stateMutability": "view",
        "inputs": [
            {"name": "streamId", "type": "uint32"},
            {"name": "offset", "type": "uint256"},
            {"name": "limit", "type": "uint256"},
        ],
        "outputs": [
            {"name": "values", "type": "int232[]"},
            {"name": "entryHours", "type": "uint24[]"},
            {"name": "total", "type": "uint16"},
        ],
    },
    {
        "name": "getDataStreamInfo",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"name": "streamId", "type": "uint32"}],
        "outputs": [
            {"name": "name", "type": "string"},
            {"name": "provider", "type": "address"},
            {"name": "streamType", "type": "uint8"},
            {"name": "value", "type": "int256"},
            {"name": "valueHour", "type": "uint256"},
            {"name": "exists", "type": "bool"},
        ],
    },
]

# A price stream's provider is its Uniswap pool; the pool's tokens' decimals say which way its price reads.
POOL_ABI = [
    {"name": t, "type": "function", "stateMutability": "view", "inputs": [],
     "outputs": [{"name": "", "type": "address"}]}
    for t in ("token0", "token1")
]
DECIMALS_ABI = [{"name": "decimals", "type": "function", "stateMutability": "view", "inputs": [],
                 "outputs": [{"name": "", "type": "uint8"}]}]

HISTORY_SIZE = 768  # the registry's ring of a stream's values (SatoriRegistry.sol HISTORY_SIZE)

TIME_UNIT_SECONDS = 86400  # on-chain round = 1 UTC day (SatoriToken.TIME_UNIT_SECONDS)

# A named game takes one prediction per 24 CLOCK hours (SatoriEngine, on top of
# once per round), and one too-early named game reverts the whole batch.
NAMED_WAIT_HOURS = 24
DUPLICATE_PREDICTION = "0x" + keccak(text="DuplicatePrediction()")[:4].hex()


def parse_base_stream(stream_name: str) -> Optional[Tuple[int, int]]:
    """(chainId, streamId) if the name is a base stream (satori-<chainId>-<streamId>), else None."""
    m = _BASE_STREAM_RE.match(stream_name or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


def _last_move(values) -> Optional[int]:
    """UP or DOWN by the most recent change in `values` (oldest first), None if none."""
    for i in range(len(values) - 1, 0, -1):
        if values[i] != values[i - 1]:
            return UP if values[i] > values[i - 1] else DOWN
    return None


def direction_for(forecast, history, earlier=lambda: ()) -> int:
    """The forecast's direction from the stream's values (oldest first): UP above
    the latest, DOWN below it. A forecast equal to the latest (most models fall
    back to the last value) follows the stream's last move; where the neuron's
    own values hold none (a new neuron holds one), `earlier()`'s, the registry's
    history; a stream that never moved is DOWN: the Satori app's rule (satori
    src/neuron/base.js directionFor)."""
    values = [float(v) for v in history]
    if float(forecast) != values[-1]:
        return UP if float(forecast) > values[-1] else DOWN
    return _last_move(values) or _last_move(list(earlier())) or DOWN


def chain_direction(predictor, stream_id: int, forecast, history, tick: bool = False) -> int:
    """The day's direction for a stream's game as the chain scores it: on the
    value the registry stores. A price stream stores its pool's tick, and the
    neuron forecasts the bridge's readable price, which on an inverted pool runs
    against the tick (satori src/chain/streamOrientation.js): there the price is
    negated, so it moves as the tick does, before direction_for. A pool that
    cannot be read raises: the stream is left out, never guessed."""
    s = -1 if tick and predictor.inverted(stream_id) else 1
    return direction_for(s * float(forecast), [s * float(v) for v in history],
                         lambda: predictor.history(stream_id))


def named_allowed(last_submit_ts: int, now: float) -> bool:
    """Whether named games may go in a batch sent at `now`, given our last
    submit time (0 = unknown: try, and let `submit_batch` recover)."""
    return last_submit_ts <= 0 or int(now) // 3600 >= int(last_submit_ts) // 3600 + NAMED_WAIT_HOURS


def _is_duplicate_prediction(err) -> bool:
    text = f"{getattr(err, 'data', '') or ''} {err}".lower()
    return DUPLICATE_PREDICTION in text


def submit_batch(predictor, private_key: str, requests, named_ok: bool) -> Optional[str]:
    """Send `requests` = [(gameId, direction, named)] as one batch. Named games
    are left out unless `named_ok`; if the chain still refuses the batch as too
    soon (our schedule was lost, e.g. a reinstall), it is resent once without
    them so the day's other predictions land. None when nothing is left."""
    batch = [(g, d) for g, d, named in requests if named_ok or not named]
    if not batch:
        return None
    try:
        return predictor.predict(private_key, batch)
    except Exception as e:
        rest = [(g, d) for g, d, named in requests if not named]
        if len(rest) == len(batch) or not _is_duplicate_prediction(e):
            raise
        logger.info("base predict: a named game was predicted under 24h ago; sending without named games")
        if not rest:
            return None
        return predictor.predict(private_key, rest)


def evm_address_from_pubkey(pubkey_hex: str) -> str:
    """Base address of a secp256k1 public key. The wallet's Evrmore pubkey is
    stored unencrypted in its file, and it is the same key on Base, so this
    gives the wallet's Base address without unlocking it."""
    from eth_keys import keys
    raw = bytes.fromhex(pubkey_hex.removeprefix("0x"))
    if len(raw) == 33:
        return keys.PublicKey.from_compressed_bytes(raw).to_checksum_address()
    return keys.PublicKey(raw[-64:]).to_checksum_address()


def no_power_reason(predictor, alias: str, wallet: Optional[str] = None) -> str:
    """Why the alias has no prediction power: the wallet is not staked, is
    staked to someone else, or is staked but holds no SATORI on Base."""
    generic = "no prediction power (wallet not staked, or it holds no SATORI on Base)"
    if not wallet:
        return generic
    try:
        delegate = predictor.current_delegate(wallet)
    except Exception:
        return generic
    if int(delegate, 16) == 0:
        return f"wallet {wallet} is not staked; stake it on the Stake page"
    if delegate.lower() != alias.lower():
        return (f"wallet {wallet} is staked with {delegate}, not this neuron; "
                "stake it with this neuron on the Stake page")
    return f"wallet {wallet} is staked but holds no SATORI on Base; send SATORI to the wallet"


def build_requests(directions: dict, predictor) -> List[Tuple[int, int]]:
    """Turn {streamId: direction} into [(gameId, direction)] for the batched
    predict, resolving each stream's binary gameId and skipping streams with no
    game (gameId 0) or a resolution error."""
    requests = []
    for stream_id, direction in directions.items():
        try:
            game_id = predictor.game_for_stream(stream_id)
        except Exception as e:
            logger.warning("base predict: could not resolve game for stream %s: %s", stream_id, e)
            continue
        if game_id and int(game_id) != 0:
            requests.append((int(game_id), int(direction)))
    return requests


class BasePredictor:
    """Reads round/game state and submits the batched on-chain prediction."""

    def __init__(self, rpc_url: str, engine_address: str, games_address: str,
                 hub_address: str = None, rewards_address: str = None,
                 registry_address: str = None):
        from satorilib.chain.evm import EvmClient
        self.client = EvmClient(rpc_url)
        self.engine = self.client.contract(engine_address, ENGINE_ABI)
        self.games = self.client.contract(games_address, GAMES_ABI)
        # hub/rewards only needed for delegation setup + stake status.
        self.hub = self.client.contract(hub_address, HUB_ABI) if hub_address else None
        self.rewards = self.client.contract(rewards_address, REWARDS_ABI) if rewards_address else None
        self.registry = self.client.contract(registry_address, REGISTRY_ABI) if registry_address else None

    def current_round(self) -> int:
        """UTC-day round index (matches SatoriToken.getCurrentRound = block.timestamp/86400)."""
        return self.client.latest_timestamp() // TIME_UNIT_SECONDS

    def already_predicted(self, address: str) -> bool:
        """True if this address has already submitted its one batch this round."""
        count = self.engine.functions.predictedStreamsCount(
            to_checksum_address(address), self.current_round()).call()
        return int(count) != 0

    def game_for_stream(self, stream_id: int) -> int:
        """The stream's default binary gameId (0 = none exists → not predictable)."""
        return int(self.games.functions.binaryGameByStream(int(stream_id)).call())

    def is_named(self, stream_id: int) -> bool:
        """A named stream's game waits 24 clock hours between predictions."""
        if self.registry is None:
            return False
        try:
            return bool(self.registry.functions.isNamedStream(int(stream_id)).call())
        except Exception:
            return False  # a registry from before named streams has no such view

    def inverted(self, stream_id: int) -> bool:
        """Whether a price stream's readable price runs against its tick: its
        pool's token0 has fewer decimals than its token1 (the bridge's
        is_inverted, satori-nostr-bridge values.py, which makes the price the
        neuron is given; the app's orientationOf). Raises when unread."""
        provider = self.registry.functions.getDataStreamInfo(int(stream_id)).call()[1]
        pool = self.client.contract(provider, POOL_ABI).functions
        d0, d1 = (self.client.contract(token, DECIMALS_ABI).functions.decimals().call()
                  for token in (pool.token0().call(), pool.token1().call()))
        return d0 < d1

    def history(self, stream_id: int) -> list:
        """The stream's values on the registry, oldest first (the whole ring, as
        the app's chain.history); [] when unread."""
        if self.registry is None:
            return []
        try:
            values, _hours, _total = self.registry.functions.getHistoryPage(
                int(stream_id), 0, HISTORY_SIZE).call()
            return [int(v) for v in values]
        except Exception as e:
            logger.warning("base predict: could not read stream %s's history: %s", stream_id, e)
            return []

    def predict(self, private_key: str, requests: List[Tuple[int, int]]) -> str:
        """Submit ONE batch. `requests` = [(gameId, direction 1|2), ...]. Signs
        with the wallet key. Returns the 0x tx hash. Raises on send/revert."""
        if not requests:
            raise ValueError("no predictions to submit")
        from satorilib.chain.channels import HOOK_GAS
        payloads = [(int(game_id), bytes([int(direction)])) for game_id, direction in requests]
        # The bare estimate starves the batch (out of gas at the 63/64 mark on a
        # fork of Base, tree/neuron-onchain.md): HOOK_GAS over it, as the app
        # sends every write. Unused gas is not charged.
        return self.client.send(
            self.engine.functions.predictMultipleWithPayloads(payloads),
            private_key=private_key, gas_pad=HOOK_GAS)

    # ---- Delegation setup (one-time) ---------------------------------------
    def incoming_delegated_power(self, address: str) -> int:
        """Prediction power delegated TO `address` by others (the wallet's power,
        once set up). 0 means no delegation yet — predicting would earn nothing."""
        _delegate, power = self.rewards.functions.predictionDelegateInfo(
            to_checksum_address(address)).call()
        return int(power)

    def current_delegate(self, address: str) -> str:
        """Whom `address` has delegated its prediction power TO (0x0 if none)."""
        delegate, _power = self.rewards.functions.predictionDelegateInfo(
            to_checksum_address(address)).call()
        return delegate

    def effective_predictor_fee(self, address: str) -> int:
        """`address`'s effective predictor-fee bps (its cut as a delegate)."""
        return int(self.rewards.functions.effectivePredictorFee(
            to_checksum_address(address)).call())

    def set_predictor_fee_zero(self, private_key: str) -> str:
        """Set the caller's predictor fee to 0% (setPredictorFee(0) — the sentinel
        that decodes to 0). Set-once on the contract."""
        return self.client.send(
            self.rewards.functions.setPredictorFee(0), private_key=private_key)

    def allowed_delegator(self, address: str) -> str:
        """The one address that may delegate to `address` (0x0: anyone)."""
        return self.hub.functions.allowedDelegator(to_checksum_address(address)).call()

    def allow_delegator(self, private_key: str, wallet_address: str) -> str:
        """The signer (the alias) accepts only `wallet_address` as its delegator."""
        return self.client.send(
            self.hub.functions.setAllowedDelegator(to_checksum_address(wallet_address)),
            private_key=private_key)

    def delegate_to(self, private_key: str, delegate_address: str) -> str:
        """Delegate the signer's prediction power to `delegate_address` (hub)."""
        return self.client.send(
            self.hub.functions.delegatePredictionPower(to_checksum_address(delegate_address)),
            private_key=private_key)

    def ensure_delegation(self, wallet_key: str, wallet_address: str,
                          alias_key: str, alias_address: str) -> dict:
        """Idempotent one-time setup, the Satori app's (satori src/chain/index.js
        delegate): the alias's cut → 0% and the alias accepts only this wallet
        (alias signs), THEN the wallet delegates its prediction power to the
        alias (wallet signs). Reads on-chain state first so we never spend gas
        re-doing a step that's already in place. Signing keys are only needed
        here (setup)."""
        result = {}
        # 1. alias predictor fee -> 0 (before delegation)
        if self.effective_predictor_fee(alias_address) != 0:
            result["fee_tx"] = self.set_predictor_fee_zero(alias_key)
        else:
            result["fee"] = "already 0"
        # 2. the alias accepts only this wallet
        if self.allowed_delegator(alias_address).lower() != wallet_address.lower():
            result["allowed_tx"] = self.allow_delegator(alias_key, wallet_address)
        else:
            result["allowed"] = "already this wallet"
        # 3. wallet delegates to alias
        if self.current_delegate(wallet_address).lower() != alias_address.lower():
            result["delegate_tx"] = self.delegate_to(wallet_key, alias_address)
        else:
            result["delegate"] = "already delegated"
        return result

    def stake_refusal(self, wallet_address: str, alias_address: str) -> Optional[str]:
        """Why the hub would refuse the wallet's stake with the alias this round,
        in plain words (LOCKED, DELEGATE_ACTIVE), or None: read before anything
        is sent, as the app's stakeRefusal (satori src/chain/index.js)."""
        current = self.current_delegate(wallet_address)
        if current.lower() == alias_address.lower():
            return None
        rnd = self.current_round()
        predicted = lambda address: int(self.engine.functions.predictedStreamsCount(
            to_checksum_address(address), rnd).call()) != 0
        if int(current, 16) != 0:
            return DELEGATE_ACTIVE if predicted(current) else None
        left, unstaked_round = self.hub.functions.lastPredictionDelegation(
            to_checksum_address(wallet_address)).call()
        unstaked_now = int(unstaked_round) == rnd
        if (unstaked_now or predicted(wallet_address)) and not (
                unstaked_now and left.lower() == alias_address.lower()):
            return LOCKED
        return None

    def undelegate(self, wallet_key: str) -> str:
        """Undelegate (delegate to address(0)). Frees the wallet's prediction
        power."""
        return self.delegate_to(wallet_key, ZERO_ADDRESS)

    def ensure_undelegated(self, wallet_key: str, wallet_address: str) -> dict:
        """Idempotent: undelegate the wallet if it's currently delegated."""
        if int(self.current_delegate(wallet_address), 16) == 0:
            return {"delegate": "already undelegated"}
        return {"undelegate_tx": self.undelegate(wallet_key)}

    def stake_status(self, wallet_address: str) -> dict:
        """Current staking state for the wallet: delegated?"""
        delegate = self.current_delegate(wallet_address)
        return {"staked": int(delegate, 16) != 0}
