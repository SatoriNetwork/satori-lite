from typing import Union, Optional
import math
import os
import signal
import sys
# `docker stop` (and so `satori stop` and the daily update) sends SIGTERM, which a container's first process
# ignores unless it has a handler: the stop ended in a kill ten seconds later. Set before the slow imports, so
# a stop during a start ends it too. os._exit: a thread that is no daemon could hold a sys.exit past those ten
# seconds, and nothing has to be waited for, as every file that matters is written whole.
if __name__ == '__main__':
    signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
# numpy's OpenBLAS starts a thread per core of the host and they spin on every small call: a
# training turn cost 22 s of the process's CPU for 2.4 s of its own thread (tests/test_thread_pool_env.py).
# OpenBLAS reads this when numpy loads, so it is set before any import below that loads it; the box's own wins.
# Nothing may raise a pool once loaded: the image's scipy OpenBLAS 0.3.28 segfaults going from 1 to 3 or more
# (TimesFM's load is pinned by tests/engine/test_timesfm_seams.py).
os.environ.setdefault('OPENBLAS_NUM_THREADS', '1')
import random
import re
import time
import json
import asyncio
import threading
import hashlib
import yaml
from types import SimpleNamespace
from satorilib.concepts.structs import StreamId, Stream
from satorilib.wallet import EvrmoreWallet
from satorilib.server import SatoriServerClient
from satorineuron import logging
from satorineuron import config
from satorineuron import derived
from satorineuron import ingest
from satorineuron import VERSION
from satorineuron.network_db import PUBLIC, is_private
from satorineuron.relay_manager import LocalRelayManager
from satorineuron.relay_watch import RelayWatch
from satorineuron.init.wallet import WalletManager, readWalletLink
from satorineuron.structs.start import RunMode, StartupDagStruct
# from satorilib.utils.ip import getPublicIpv4UsingCurl  # Removed - not needed
from satoriengine.veda.engine import Engine

# py_ecc (web3 -> eth_account -> eth_keyfile imports it; no path the neuron runs calls it: BLS keystores) sets the recursion limit to
# 100000 on its first import. At that limit json.loads of '[' * 60000, text a stranger sends over a link or a relay, overflows the C stack
# and kills the whole process (a segfault, no exception), and so does any other parse that recurses (satorilib's observation events).
# Python's own limit stops it with a RecursionError long before; py_ecc's deepest call that nothing here makes (BLS signing) needs 647.
# Every import is done above, so its raise is already made and this is the last word on the limit (tests/test_direct_safety.py).
sys.setrecursionlimit(1000)


def _baseAddress(value) -> Optional[str]:
    """The EIP-55 checksummed form of a Base address, or None if `value` is not
    one: 0x and 40 hex digits, all in one case or correctly checksummed (mixed
    case with a wrong checksum is a typo). Same rule as central's."""
    from eth_utils import to_checksum_address
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not re.fullmatch(r'0x[0-9a-fA-F]{40}', value):
        return None
    checksummed = to_checksum_address(value)
    digits = value[2:]
    if digits not in (digits.lower(), digits.upper()) and value != checksummed:
        return None
    return checksummed


def _centralReason(text: str) -> str:
    """Central's error detail from a response body, or ''."""
    try:
        detail = json.loads(text or '').get('detail')
    except Exception:
        return ''
    return detail if isinstance(detail, str) else ''


class _MarketRelays:
    """The paid-stream market's Nostr (satorineuron.market's `send`): every
    connected relay."""

    def __init__(self, startup):
        self.startup = startup

    def _clients(self):
        return list(self.startup._networkClients.items())

    async def subscription(self, provider, stream, payment_channel):
        for url, client in self._clients():
            try:
                await client.subscribe_datastream(
                    stream, provider, payment_channel=payment_channel)
            except Exception as e:
                logging.warning(f'Market: subscribe failed {stream} on {url}: {e}')

    async def keep_subscribed(self, provider, stream, bought, price):
        """A bought stream is among our own subscriptions, with what
        discovery lists for it, else what was listed when it was bought
        (`bought`), else what an earlier subscription holds."""
        db = self.startup.networkDB
        if await asyncio.to_thread(db.is_subscribed, stream, provider):
            return
        earlier = next(
            (s for s in await asyncio.to_thread(db.get_all)
             if s['stream_name'] == stream and s['provider_pubkey'] == provider), {})
        listed = next(
            (s for s in self.startup.networkStreams
             if s.get('stream_name') == stream and s.get('nostr_pubkey') == provider), {})
        known = {k: v for d in (earlier, bought, listed) for k, v in d.items() if v not in (None, '')}
        tags = known.get('tags') or []
        await asyncio.to_thread(db.subscribe, {
            **known, 'stream_name': stream, 'nostr_pubkey': provider,
            'price_per_obs': price,
            'tags': [t for t in tags.split(',') if t] if isinstance(tags, str) else tags,
            'privacy': PUBLIC}, known.get('relay_url') or '')
        await self.startup._networkRefreshFollowed()

    async def unsubscribe(self, provider, stream):
        await self.startup._publishUnsubscribeNow(stream, provider)

    async def payment(self, provider, stream, seq, amount_sats, voucher):
        for url, client in self._clients():
            try:
                await client.send_payment(
                    provider, stream, seq, amount_sats, voucher=voucher)
            except Exception as e:
                logging.warning(f'Market: payment failed {stream} on {url}: {e}')

    async def deliver(self, observation, buyer) -> bool:
        took = False
        for url, client in self._clients():
            try:
                if await client.deliver_observation(observation, buyer):
                    took = True
            except Exception as e:
                logging.warning(
                    f'Market: delivery of {observation.stream_name} failed on {url}: {e}')
        return took


class _IceFromCentral:
    """Direct's `central()`: the ICE servers Central gives this login
    (getIceServers is a blocking call, so it runs off the loop)."""

    def __init__(self, server):
        self.server = server

    async def ice(self):
        return await asyncio.to_thread(self.server.getIceServers)


class SingletonMeta(type):
    _instances = {}

    def __call__(cls, *args, **kwargs):
        if cls not in cls._instances:
            cls._instances[cls] = super(SingletonMeta, cls).__call__(*args, **kwargs)
        return cls._instances[cls]


class StartupDag(StartupDagStruct, metaclass=SingletonMeta):
    """a DAG of startup tasks."""

    # satorineuron.direct.Direct while direct links are on (_networkDirectInit, at the
    # network loop's start), else None: no tag, no hooks, the neuron runs as it did.
    _direct = None
    # Why there is no Direct, once `_networkDirectInit` has run: 'config' (the flag is off), 'no-webrtc' (this image
    # has no aiortc), 'failed' (anything else, in the log); until it has run: 'starting'.
    _directOff = 'starting'

    @classmethod
    def create(
        cls,
        *args,
        env: str = 'prod',
        runMode: str = None,
        isDebug: bool = False,
    ) -> 'StartupDag':
        '''Factory method to create and initialize StartupDag'''
        startupDag = cls(
            *args,
            env=env,
            runMode=runMode,
            isDebug=isDebug)
        startupDag.startFunction()
        return startupDag

    def __init__(
        self,
        *args,
        env: str = 'dev',
        runMode: str = None,
        isDebug: bool = False,
    ):
        super(StartupDag, self).__init__(*args)
        self.env = env
        self.runMode = RunMode.choose(runMode or config.get().get('mode', None))
        self.uiPort = self.getUiPort()
        self.walletManager: WalletManager
        self.isDebug: bool = isDebug
        self.balances: dict = {}
        self.aiengine: Union[Engine, None] = None
        # Guards ensureEngine() so the relay and central paths can both trigger
        # engine construction without racing to build two of them.
        self._engineLock: threading.RLock = threading.RLock()
        # the wallet's Base address the Satori Network pays (its register answer)
        self.linkedWalletAddress: Optional[str] = None
        # The one thread that asks central again (registerAgain), and word to it
        # that there is a new reason to.
        self._registerLock = threading.Lock()
        self._registerThread: Optional[threading.Thread] = None
        self._registerAsked = threading.Event()
        self.nostrPubkey: Optional[str]
        self.nostrSecret: Optional[str]
        self.nostrPubkey, self.nostrSecret = self._initNostrKeys()
        self.localRelay = LocalRelayManager(self)
        self._networkClients: dict = {}  # relay_url -> SatoriNostr client
        self._networkSubscribed: dict = {}  # relay_url -> set of (stream_name, provider_pubkey)
        self._networkRecentSeqs: dict = {}  # (stream_name, provider_pubkey) -> seqs of the values last taken
        self._networkProcessLocks: dict = {}  # (stream_name, provider_pubkey) -> the lock its values are processed under
        self._networkRelayLocks: dict = {}  # event loop -> {relay_url: the lock its client is made and stopped under}
        self._networkPlan: dict = {}  # central's relay plan for this neuron: relays (in order), keep, publisher
        self._centralStreamUuids: dict = {}  # stream name -> central's uuid of it (_backfillCentralHistory)
        self._networkExplored: Optional[dict] = None  # what is known of central's streams as inputs (_networkExploreOnce)
        self._networkInputs: set = set()  # names of central's streams followed as inputs alone
        self._networkHeld: list = []  # the relays of the plan this neuron holds now
        self._networkTaking: set = set()  # relays being taken for the plan: needed too (_neededRelays)
        self._networkWatch = RelayWatch()  # what each held relay delivered, and which to leave
        self._networkUnsent: dict = {}  # stream_name -> (observation, metadata) no relay took yet
        self._networkListeners: dict = {}  # relay_url -> asyncio.Task
        # Direct links this neuron dials (_networkDirectPass), not relays: never in _networkClients.
        self._networkLinks: dict = {}  # publisher pubkey -> its link (client, bridge, task, label)
        self._networkDirectBackoff: dict = {}  # publisher pubkey -> (drops, monotonic time before which it is not dialed)
        self._baseNoGame: dict = {}  # base stream_id -> last time it had no game
        self._basePredictThread = None
        self._accessRequestListeners: dict = {}  # relay_url -> asyncio.Task
        self._marketListeners: dict = {}  # relay_url -> asyncio.Task (paid-stream subscriptions + payments)
        self.market = None  # satorineuron.market.Market, on the network loop
        self._dataSourceTasks: dict = {}  # stream_name -> (asyncio.Task, the settings it fetches with)
        self._networkFirstRun: bool = True
        self.networkStreams: list = []  # All discovered streams across relays
        # The relays that list is not complete for: discovery cut short, or
        # the freshness check failed.
        self.networkDiscoveryCut: list = []
        self._networkDiscovering: bool = False  # a discovery run is under way
        self.networkDB = self._initNetworkDB()
        self.latestObservationTime: float = 0
        self.configRewardAddress: str = None
        self.setupWalletManager()
        # Health check thread: monitors observations and restarts if none received in 24 hours
        self.checkinCheckThread = threading.Thread(
            target=self.checkinCheck,
            daemon=True)
        self.checkinCheckThread.start()
        self.ranOnce = False
        self.startFunction = self.start
        if self.runMode == RunMode.normal:
            self.startFunction = self.start
        elif self.runMode == RunMode.worker:
            self.startFunction = self.startWorker
        elif self.runMode == RunMode.wallet:
            self.startFunction = self.startWalletOnly
        if not config.get().get("disable restart", False):
            self.restartThread = threading.Thread(
                target=self.restartEverythingPeriodic,
                daemon=True)
            self.restartThread.start()

    def _initNostrKeys(self) -> tuple[Optional[str], Optional[str]]:
        """Load or generate Nostr keypair, store in nostr.yaml.

        The one reading of the key: it and its secret come together, so what
        is signed is by the key named, whatever nostr.yaml holds later.

        Returns (public key, secret key) in hex, the public one 64 lowercase
        chars; the secret None when the file holds none, both None on failure.
        """
        nostrPath = config.keysPath('nostr.yaml')
        try:
            if os.path.exists(nostrPath):
                with open(nostrPath, 'r') as f:
                    data = yaml.safe_load(f)
                if data and data.get('pubkey_hex'):
                    pubkey = data['pubkey_hex'].lower()
                    logging.info(f'loaded Nostr pubkey: {pubkey[:16]}...', color='green')
                    return pubkey, data.get('secret_hex') or None
            # Generate new keypair
            from nostr_sdk import Keys
            keys = Keys.generate()
            pubkey = keys.public_key().to_hex().lower()
            secret = keys.secret_key().to_hex().lower()
            os.makedirs(os.path.dirname(nostrPath), exist_ok=True)
            config.put(data={'pubkey_hex': pubkey, 'secret_hex': secret}, path=nostrPath)
            logging.info(f'generated Nostr keypair, pubkey: {pubkey[:16]}...', color='green')
            return pubkey, secret
        except Exception as e:
            # by its type alone: a YAML error's text can quote what it choked on
            logging.error(f'failed to init Nostr keys: {type(e).__name__}')
            return None, None

    def _initNetworkDB(self):
        """Initialize the local network subscriptions database."""
        from satorineuron.network_db import NetworkDB
        db_path = os.path.join(config.dataPath(), 'network.db')
        return NetworkDB(db_path)

    def startNetworkClient(self):
        """Start the network reconciliation thread.

        With the Nostr secret key, a background thread manages relay
        connections and stream subscriptions.
        """
        if not self.nostrPubkey:
            logging.info('Network client not started: missing keys', color='yellow')
            return
        if not self.nostrSecret:
            logging.error('Nostr secret key is empty')
            return
        self._networkSecretHex = self.nostrSecret
        self.networkThread = threading.Thread(
            target=self._runNetworkClient,
            daemon=True)
        self.networkThread.start()
        self._startBasePredictLoop()

    def _runNetworkClient(self):
        """Background thread entry: runs asyncio event loop with crash recovery."""
        import random
        while True:
            crashed = False
            try:
                asyncio.run(self._networkReconcileLoop())
            except Exception as e:
                logging.error(f'Network client thread crashed: {e}')
                crashed = True
            if crashed:
                delay = random.randint(60, 600)
                logging.info(
                    f'Network: restarting in {delay}s', color='yellow')
                time.sleep(delay)

    async def _networkReconcileLoop(self):
        """Reconciliation loop: ensures we are subscribed to all desired streams.

        Every hour:
        1. Reconcile subscriptions (connect, discover, subscribe)
        2. Ask Ingest which private streams are ours (_networkIngestAsk)
        3. Ensure relay connections exist for active publications
        4. The paid-stream market's pass (settle daily, withdraw refunds)

        With no ICE servers from Central at the direct pass (it was down), the pass
        alone is tried again about each minute (_networkSleep), the rest of the hour as before.

        Each data source gets its own asyncio task (managed by
        _networkDataSourceManager) that fires at exactly its cadence.
        """
        from satorilib.satori_nostr import SatoriNostr, SatoriNostrConfig

        # Store the running event loop so sync callers can submit coroutines
        # to it safely via asyncio.run_coroutine_threadsafe().
        self._networkLoop = asyncio.get_running_loop()

        # Clear any stale SatoriNostr clients that were bound to a previous
        # (now-dead) event loop.  Keeping them would cause cross-loop
        # contamination and silent crashes on every await.
        self._networkClients.clear()
        self._networkHeld = []
        self._networkTaking = set()
        self._networkWatch = RelayWatch()
        self._networkPlanLock = asyncio.Lock()
        self._networkProcessLocks = {}  # a lock a value waited on was bound to the previous loop
        self._networkRelayLocks = {}  # the same
        self._derivedWake = None  # the derived loop's (below) was bound to the previous loop
        self._networkListeners.clear()
        self._networkLinks = {}  # the earlier loop's closed its own; these were bound to it
        self._accessRequestListeners.clear()
        self._marketListeners.clear()
        self._networkSubscribed.clear()
        for _sn, (task, _cad) in list(self._dataSourceTasks.items()):
            task.cancel()
        self._dataSourceTasks.clear()
        self._networkFirstRun = True
        self._networkDirectInit()

        try:
            self.market = await asyncio.to_thread(self._networkCreateMarket)
            await self.market.load()
        except Exception as e:
            self.market = None
            logging.error(f'Network: paid-stream market not started: {e}')

        fetch_task = None
        watch_task = None
        explore_task = None
        derived_task = None
        next_relay_publish_at = 0.0
        published_relays = None
        try:
            while True:
                try:
                    async with self._networkPlanLock:
                        await self._networkRefreshPlan()
                        await self._networkFollowAssigned()
                        await self._networkHoldPlan(SatoriNostrConfig)
                except Exception as e:
                    logging.error(f'Network relay plan error: {e}')
                try:
                    await self._networkReconcile(SatoriNostrConfig)
                except Exception as e:
                    logging.error(f'Network reconcile error: {e}')
                try:
                    await self._networkEnsureBaseStreams()
                except Exception as e:
                    logging.error(f'Network base stream subscribe error: {e}')
                try:
                    await self._networkIngestAsk(SatoriNostrConfig)
                except Exception as e:
                    logging.error(f'Ingest ask error: {e}')
                try:
                    await self._networkRefreshFollowed()
                except Exception as e:
                    logging.error(f'Network follow refresh error: {e}')
                try:
                    await self._networkEnsurePublisherConnections(SatoriNostrConfig)
                except Exception as e:
                    logging.error(f'Network publisher connect error: {e}')
                iceWait = False
                try:
                    iceWait = await self._networkDirectPass(SatoriNostrConfig)
                except Exception as e:
                    logging.error(f'Network direct links error: {e}')
                try:
                    async with self._networkPlanLock:
                        await self._networkPrune()
                except Exception as e:
                    logging.error(f'Network relay prune error: {e}')
                if watch_task is None or watch_task.done():
                    watch_task = asyncio.create_task(
                        self._networkWatchLoop(SatoriNostrConfig))
                if explore_task is None or explore_task.done():
                    explore_task = asyncio.create_task(self._networkExploreLoop())
                if derived_task is None or derived_task.done():
                    derived_task = asyncio.create_task(self._networkDerivedLoop())
                if self.market is not None:
                    await self.market.pass_()
                # Start the data source manager after the first reconcile
                # cycle so publisher relay connections exist before the
                # first fetch attempts to publish.
                if fetch_task is None or fetch_task.done():
                    fetch_task = asyncio.create_task(
                        self._networkDataSourceManager())
                # Daily, and whenever the relays listed change: a relay
                # added since the last list is how central finds it.
                listed = await self._networkConnectedRelays()
                own = self.localRelay.public_url()  # not dialed
                if own and own not in listed:
                    listed.append(own)
                if (time.monotonic() >= next_relay_publish_at
                        or set(listed) != published_relays):
                    try:
                        await self._networkPublishRelayList(listed)
                        published_relays = set(listed)
                    except Exception as e:
                        logging.error(f'NIP-65 relay list publish error: {e}')
                    next_relay_publish_at = time.monotonic() + 86400
                # Not exactly an hour: neurons that started together drift
                # apart, so they do not all return to a relay in one moment.
                await self._networkSleep(
                    3600 + random.uniform(0, 300), iceWait, SatoriNostrConfig)
        finally:
            for task in (fetch_task, watch_task, explore_task, derived_task):
                if task is not None and not task.done():
                    task.cancel()
                    try:
                        await task
                    except BaseException:
                        pass
            for _sn, (task, _cad) in list(self._dataSourceTasks.items()):
                task.cancel()
            self._dataSourceTasks.clear()
            for provider in list(self._networkLinks):
                await self._networkLinkEnd(provider)
            if self._direct is not None:
                self._direct.stop()

    # ── Central's relay plan ─────────────────────────────────────────────
    # A neuron does not connect to every relay. Central gives it its own
    # ordered list (/peer/relays?for=<nostr pubkey>) and says how many to hold
    # (`keep` in /peer/relay-config). With no list, relays are used as before.

    PLAN_META_KEY = 'central_relay_plan'

    def _networkPlanRelays(self) -> list:
        """Central's relays for this neuron, in the order to take them.
        Empty when central has no plan for it."""
        return list(self._networkPlan.get('relays') or [])

    def _networkPlanKeep(self) -> int:
        """How many relays of the plan to hold: 2 unless central says 1 or 3."""
        try:
            keep = int(self._networkPlan.get('keep') or 2)
        except (TypeError, ValueError):
            keep = 2
        return min(max(keep, 1), 3)

    async def _networkRefreshPlan(self) -> None:
        """Ask central which relays are this neuron's, how many to hold, and
        which key signs central's streams.

        The answers are kept in the database: when central does not answer,
        also after a restart, the neuron goes on with the last ones.
        Central's plan carries `healthy` on every relay. An older central
        ignores the key and answers with every relay it knows, which is not
        a plan, so relays are then used as before.
        """
        plan = dict(self._networkPlan)
        if not plan:
            try:
                plan = json.loads(await asyncio.to_thread(
                    self.networkDB.get_meta, self.PLAN_META_KEY) or '{}')
            except Exception:
                plan = {}
        try:
            cfg = await asyncio.to_thread(
                self.server.getRelayConfig, self.nostrPubkey)
        except Exception:
            cfg = {}
        if isinstance(cfg, dict) and cfg:
            if 'max_streams' in cfg:
                from satorineuron import network_db as _ndb
                _ndb.setMaxTotalStreams(cfg['max_streams'])
            plan['keep'] = cfg.get('keep')
            plan['publisher'] = cfg.get('stream_publisher_pubkey')
            # The streams of central's to predict; None when central has no
            # list for this neuron (an older central, or not in the rollout).
            plan['streams'] = cfg.get('streams')
            # How many of them to predict; None from an older central: all.
            plan['streams_a_day'] = cfg.get('streams_a_day')
            # The rules of central's games, by game type, and the one to
            # predict a stream by when it names none; None from an older
            # central: the daily game's as known here (_networkGameRules).
            plan['game_types'] = cfg.get('game_types')
            plan['default_game'] = cfg.get('default_game')
        try:
            rows = await asyncio.to_thread(
                self.server.getRelays, self.nostrPubkey)
            planned = isinstance(rows, list) and all(
                isinstance(r, dict) and r.get('relay_url') and 'healthy' in r
                for r in rows)
            plan['relays'] = [r['relay_url'] for r in rows] if planned else []
        except Exception as e:
            logging.warning(
                f'Network: no relay list from central ({e}); '
                f'keeping the last one ({len(plan.get("relays") or [])} relays)')
        self._networkPlan = plan
        await asyncio.to_thread(
            self.networkDB.set_meta, self.PLAN_META_KEY, json.dumps(plan))

    def _networkChooseStreams(self, listed, mine: dict, count) -> list:
        """Which of central's listed streams this neuron predicts: `count` of
        them (`streams_a_day`: central counts a peer's first that many a
        day), all when central gives no count. Not one the user
        unsubscribed from or stopped predicting; first those the user
        subscribed to by hand, then the rest in this neuron's own order, its
        key's (rendezvous hashing: sha256 of key and name), so the network
        spreads evenly over the streams, the choice stays the same from day
        to day while the models learn, and a stream joining or leaving the
        list moves few neurons."""
        import hashlib

        def given_up(name):
            sub = mine.get(name)
            return sub is not None and (
                (not sub['active'] and not sub.get('assigned'))
                or bool(sub.get('stopped_predicting')))

        def order(name):
            sub = mine.get(name)
            hand = sub is not None and sub['active'] and not sub.get('assigned')
            return (not hand, hashlib.sha256(
                f'predict-stream|{self.nostrPubkey}|{name}'.encode()).digest())

        chosen = sorted((n for n in listed if not given_up(n)), key=order)
        if isinstance(count, int) and not isinstance(count, bool) and count > 0:
            chosen = chosen[:count]
        return chosen

    async def _networkFollowAssigned(self) -> None:
        """Subscribe to and predict the streams central rewards that this
        neuron chooses.

        Central lists every stream it rewards (`streams` in
        /peer/relay-config) and how many a neuron predicts (`streams_a_day`);
        which of them is the neuron's own choice
        (_networkChooseStreams). Each chosen is subscribed with its
        prediction stream. One the user unsubscribed from stays so (its row
        is kept, no longer central's) and is not taken up again here; one
        the user stopped predicting stays subscribed and unpredicted; either
        lets the next stream in. One that left central's list or is no longer
        chosen is unsubscribed (its model stays on disk) and taken up again
        when chosen again. A subscription the user made by hand is the
        user's: it is never unsubscribed here, and predicted first while
        central lists it. With no list from central, or no relay plan to
        receive the streams on, nothing is touched.
        """
        streams = self._networkPlan.get('streams')
        publisher = self._networkPlan.get('publisher')
        plan = self._networkPlanRelays()
        if not isinstance(streams, list) or not publisher or not plan:
            return
        listed = {s['name']: s.get('cadence_seconds') for s in streams
                  if isinstance(s, dict) and s.get('name')}
        db = self.networkDB
        mine = {s['stream_name']: s
                for s in await asyncio.to_thread(db.get_all)
                if s['provider_pubkey'] == publisher}
        chosen = self._networkChooseStreams(
            listed, mine, self._networkPlan.get('streams_a_day'))
        added, left = [], []
        for name in chosen:
            cadence = listed[name]
            sub = mine.get(name)
            if sub is None or not sub['active'] or (
                    sub.get('assigned') and sub.get('cadence_seconds') != cadence):
                await asyncio.to_thread(db.subscribe, {
                    'stream_name': name, 'nostr_pubkey': publisher,
                    'name': name, 'cadence_seconds': cadence,
                }, plan[0], True)
                if sub is None or not sub['active']:
                    added.append(name)
            # Not when the neuron predicts another provider's stream of the
            # same name: the user chose that, and there is one `_pred` per name.
            if (not await asyncio.to_thread(db.is_predicting, name, publisher)
                    and await asyncio.to_thread(
                        db.prediction_source, name + '_pred') is None):
                await asyncio.to_thread(
                    db.add_publication,
                    stream_name=name + '_pred',
                    name=f'Predictions for {name}',
                    cadence_seconds=cadence,
                    source_stream_name=name,
                    source_provider_pubkey=publisher)
        for name, sub in mine.items():
            if sub['active'] and sub.get('assigned') and (
                    name not in listed
                    or (name not in chosen and not sub.get('stopped_predicting'))):
                await asyncio.to_thread(db.unsubscribe, name, publisher, True)
                await asyncio.to_thread(
                    db.remove_publication, name + '_pred', publisher)
                left.append(name)
        if added or left:
            logging.info(
                f"Network: central's stream list: {len(listed)} streams, "
                f"{len(chosen)} predicted"
                + (f", new: {', '.join(sorted(added))}" if added else '')
                + (f", left: {', '.join(sorted(left))}" if left else ''),
                color='green')

    async def _networkTake(self, relay_url: str, ConfigClass) -> bool:
        """Connect to a relay of the plan and announce our streams there.
        True when it answers."""
        self._networkTaking.add(relay_url)
        try:
            before = self._networkClients.get(relay_url)
            client = await self._networkConnect(relay_url, ConfigClass)
            if not client:
                return False
            # a client that was being disconnected is not the one held now
            if client is not before:
                await self._networkAnnouncePublications(relay_url)
                if await asyncio.to_thread(self.networkDB.get_active_publications):
                    self._networkEnsureAccessRequestListener(relay_url)
            try:
                return bool(await client.is_connected())
            except Exception:
                return False
        finally:
            self._networkTaking.discard(relay_url)

    async def _networkHoldPlan(self, ConfigClass) -> None:
        """Hold the first `keep` relays of central's list that answer.

        Central lists the healthy relays first, in this neuron's own order,
        so taking them from the top spreads the neurons over the relays. A
        relay that does not answer is passed over for the next one. This
        hourly pass is also when a neuron returns to a relay it had left.
        """
        held = []
        try:
            for relay_url in self._networkPlanRelays():
                if len(held) >= self._networkPlanKeep():
                    break
                if await self._networkTake(relay_url, ConfigClass):
                    held.append(relay_url)
                    # needed while the next is taken, not held yet
                    self._networkTaking.add(relay_url)
            if held != self._networkHeld and (held or self._networkHeld):
                logging.info(
                    f"Network: holding {', '.join(held) or 'no relay'} "
                    f"of central's list", color='green')
            for relay_url in set(self._networkHeld) - set(held):
                self._networkWatch.forget(relay_url)
            self._networkWatch.let_go.clear()  # central's order decides again
            self._networkHeld = held
        finally:
            self._networkTaking.difference_update(held)

    async def _networkWatchLoop(self, ConfigClass) -> None:
        """Between the hourly passes, look at the held relays every few seconds."""
        from satorineuron.relay_watch import WATCH_EVERY
        while True:
            await asyncio.sleep(WATCH_EVERY)
            try:
                async with self._networkPlanLock:
                    await self._networkWatchHeld(ConfigClass)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logging.error(f'Network relay watch error: {e}')

    async def _networkWatchHeld(self, ConfigClass) -> None:
        """Leave a held relay that fails for the next one on central's list
        (satorineuron/relay_watch.py says when), fill an empty place, and
        send again what no relay took."""
        from satorineuron.relay_watch import FILL_EVERY
        plan = self._networkPlanRelays()
        if not plan:
            # No list from central, so no relay to watch; what no relay took
            # is still sent again.
            await self._networkResendUnsent()
            return
        watch = self._networkWatch
        publisher = self._networkPlan.get('publisher')
        followed = {
            s['stream_name']
            for s in await asyncio.to_thread(self.networkDB.get_active)
            if s['provider_pubkey'] == publisher}
        for relay_url in list(self._networkHeld):
            client = self._networkClients.get(relay_url)
            try:
                connected = bool(client) and await client.is_connected()
            except Exception:
                connected = False
            if not connected:
                reason = 'does not answer'
            elif watch.behind(relay_url, self._networkHeld, followed):
                reason = 'is behind the other relay'
            else:
                watch.well(relay_url)
                continue
            if watch.due(relay_url, reason):
                if not await self._networkMove(relay_url, reason, ConfigClass):
                    watch.retry_later(relay_url)
        if (len(self._networkHeld) < self._networkPlanKeep()
                and watch.every('fill', FILL_EVERY)):
            for candidate in watch.candidates(plan, self._networkHeld):
                if await self._networkTake(candidate, ConfigClass):
                    self._networkHeld.append(candidate)
                    logging.info(
                        f'Network: holding {candidate} as well', color='green')
                    break
                await self._networkLetGoUnlessNeeded(candidate)
        await self._networkTryNextIfOverdue(ConfigClass)
        await self._networkResendUnsent()

    async def _networkMove(self, relay_url: str, reason: str, ConfigClass) -> bool:
        """Hold the next relay of the plan that answers in place of this one."""
        watch = self._networkWatch
        for candidate in watch.candidates(
                self._networkPlanRelays(), self._networkHeld):
            if await self._networkTake(candidate, ConfigClass):
                self._networkHeld[self._networkHeld.index(relay_url)] = candidate
                watch.left(relay_url)
                logging.info(
                    f'Network: {relay_url} {reason}; holding {candidate} '
                    f'in its place', color='yellow')
                await self._networkLetGoUnlessNeeded(relay_url)
                return True
            await self._networkLetGoUnlessNeeded(candidate)
        return False

    async def _networkLetGoUnlessNeeded(self, relay_url: str) -> None:
        if (relay_url in self._networkClients
                and relay_url not in self._neededRelays()):
            await self._networkDisconnect(relay_url)

    async def _networkTryNextIfOverdue(self, ConfigClass) -> None:
        """A value of one of central's streams is overdue on every held
        relay: try another relay of the plan. It delivers what it holds like
        any connected relay, so a newer value there is taken at once; the
        relay is then held in place of the last held one. With nothing newer
        the publisher is late, and the relay is let go."""
        from satorineuron.relay_watch import PROBE_EVERY, PROBE_WAIT
        watch = self._networkWatch
        held = self._networkHeld
        if watch.probe:
            relay_url, since = watch.probe
            if watch.now() - since < PROBE_WAIT:
                return
            watch.probe = None
            newer = any(
                at > watch.newest(stream, held)
                for stream, at in watch.values.get(relay_url, {}).items())
            if newer and held and relay_url in self._networkClients:
                leaving = held[-1]
                held[-1] = relay_url
                watch.left(leaving)
                logging.info(
                    f'Network: {leaving} holds no new value and {relay_url} '
                    f'does; holding {relay_url} in its place', color='yellow')
                await self._networkLetGoUnlessNeeded(leaving)
            else:
                watch.forget(relay_url)
                await self._networkLetGoUnlessNeeded(relay_url)
            return
        publisher = self._networkPlan.get('publisher')
        subs = await asyncio.to_thread(self.networkDB.get_active)
        overdue = watch.overdue(
            {s['stream_name']: s.get('cadence_seconds') for s in subs
             if s['provider_pubkey'] == publisher}, held, time.time())
        candidates = watch.candidates(self._networkPlanRelays(), held)
        if not overdue or not candidates or not watch.every('probe', PROBE_EVERY):
            return
        relay_url = candidates[watch.probes % len(candidates)]
        watch.probes += 1
        logging.info(
            f"Network: {', '.join(overdue[:3])} overdue on the held relays; "
            f'trying {relay_url}', color='yellow')
        if await self._networkTake(relay_url, ConfigClass):
            watch.probe = (relay_url, watch.now())
        else:
            await self._networkLetGoUnlessNeeded(relay_url)

    async def _networkPrune(self) -> None:
        """With a plan, let go of every relay that is not needed: not held,
        not the relay of a community subscription, not added in Settings."""
        if not self._networkPlanRelays():
            return
        needed = self._neededRelays()
        for relay_url in list(self._networkClients):
            if relay_url not in needed:
                await self._networkDisconnect(relay_url)

    async def _networkEnsurePublisherConnections(self, ConfigClass):
        """Connect to the relays we publish on, if we have active publications.

        With central's plan these are the needed relays (_neededRelays: the
        held ones and those added in Settings). Without one, every known
        relay. Ensures _networkClients is populated for the fetch loop even
        when there are no active subscriptions keeping connections open.
        """
        pubs = await asyncio.to_thread(self.networkDB.get_active_publications)
        if not pubs:
            return
        if self._networkPlanRelays():
            relays = [{'relay_url': u} for u in sorted(self._neededRelays())]
        else:
            # Sync relay URLs from the server into the DB so we always publish
            # to the canonical relay (avoids stale wss:// vs ws:// mismatches).
            try:
                server_relays = await asyncio.to_thread(self.server.getRelays)
                for r in server_relays:
                    await asyncio.to_thread(
                        self.networkDB.upsert_relay, r['relay_url'])
            except Exception:
                pass
            relays = await asyncio.to_thread(self.networkDB.get_relays)
        for r in relays:
            relay_url = r['relay_url']
            if relay_url not in self._networkClients:
                client = await self._networkConnect(relay_url, ConfigClass)
                if client:
                    await self._networkAnnouncePublications(relay_url)
            # A publisher needs its access request listener on every relay
            # where it publishes, even one the subscription path never
            # touches.
            if relay_url in self._networkClients:
                self._networkEnsureAccessRequestListener(relay_url)

    async def _networkConnectedRelays(self) -> list:
        """The relays that answer. A client exists for every relay tried,
        reachable or not (it keeps retrying), so having one is not enough."""
        urls = []
        for relay_url, client in list(self._networkClients.items()):
            try:
                if await client.is_connected():
                    urls.append(relay_url)
            except Exception:
                pass
        return urls

    async def _networkPublishRelayList(self, relay_urls: list):
        """Publish a NIP-65 relay list (kind 10002) to all connected relays.

        Advertises every relay URL this node is currently connected to.
        The central server subscribes to these events from known neuron
        pubkeys to build its relay directory — replacing the old
        neuron-claims-relay model.
        """
        if not relay_urls:
            return
        for relay_url in relay_urls:
            client = self._networkClients.get(relay_url)
            if not client:
                continue
            try:
                await client.publish_relay_list(relay_urls)
            except Exception as e:
                logging.warning(f'Network: NIP-65 publish failed: {e}')
                continue
        logging.info(
            f'Network: published NIP-65 relay list '
            f'({len(relay_urls)} relays)', color='cyan')

    # ── Direct links (WebRTC between neurons: satorineuron/direct.py) ─────
    # A relay client takes setup messages for the Direct and hands it what the
    # neuron publishes, so an app can follow this neuron over a link
    # (lite-direct design, sections 4 and 6).

    def _directLinks(self) -> bool:
        """The config's `direct links`, on by default: off by hand in the
        config file for a network where WebRTC does not belong (as
        `nostr relay enabled`)."""
        return bool(config.get().get('direct links', True))

    def _networkDirectInit(self) -> None:
        """Make this loop's Direct, or none: with the flag off, or on an image
        without aiortc, `_direct` stays None and the neuron runs as it did, no
        tag, no hooks."""
        self._direct = None
        self._directOff = 'config'
        if not self._directLinks():
            return
        try:
            from satorineuron.direct import Direct, Key
            from satorineuron.direct_rtc import quietLibraries, seam
            if str(config.get().get('logging level', 'info')).lower() != 'debug':
                quietLibraries()  # a link's own lines are direct.py's: not aioice's, nor asyncio's about its leak
            self._direct = Direct(
                key=Key(self._networkSecretHex, self.nostrPubkey),
                central=lambda: _IceFromCentral(self.server),
                publish=self._networkSignal,
                # Asked when a link needs them, not read now: `localRelay` and
                # `networkDB` are the neuron's, and the Direct only calls these
                # (the relay's url while it runs; whether a stream is private now).
                relay=lambda: self.localRelay.local_url(),
                withheld=lambda stream: self.networkDB.is_private_publication(stream),
                **seam())
            self._directOff = None
        except ImportError as e:
            self._directOff = 'no-webrtc'
            logging.info(f'Network: no direct links here: {e}')
        except Exception as e:
            self._directOff = 'failed'
            logging.warning(f'Network: direct links not started: {e}')

    async def _networkSignal(self, event: dict) -> int:
        """Send a setup message the Direct signed to every connected relay at
        the same time, as _networkSend does. Returns how many took it."""
        async def send(relay_url, client) -> int:
            try:
                return 1 if await client.publish_event(event) else 0
            except Exception as e:
                logging.warning(
                    f'Network: setup message failed on {relay_url}: {e}')
                return 0
        return sum(await asyncio.gather(*(
            send(relay_url, client)
            for relay_url, client in list(self._networkClients.items()))))

    # Links this neuron dials. A publisher that takes direct links (its announcement
    # carries the tag) and whose streams we follow is read over one: a Bridge (a
    # loopback websocket for the link) and a SatoriNostr of its own on it, following
    # only that publisher's streams. Its observations go the way a relay's do
    # (_networkListen), the same value from a relay too being dropped there.
    # A link is not a relay: it is in _networkLinks and never in _networkClients,
    # which sending, the relay list, hold, prune and the market read as relays.

    DIRECT_MAX_OUT = 8  # links dialed at a time (the app's MAX_OUT)
    DIRECT_BACKOFF = 3600  # the wait after a first drop, doubled at each next, a day at most (the loop's hour is the unit)
    DIRECT_ICE_RETRY = 60  # the wait before the pass is tried again for want of ICE servers, and up to a quarter more

    async def _networkDirectPass(self, ConfigClass) -> bool:
        """Close the links whose publisher is no longer followed and open the ones
        that wait (the app's syncLinks), at most DIRECT_MAX_OUT in all: first the
        publisher with most streams followed, then by key. With no Direct, or no
        ICE servers from Central yet, nothing is opened and nothing closed.
        True when it stopped for want of the ICE servers (_networkSleep tries again)."""
        if self._direct is None:
            return False
        if not await self._direct.iceServers():
            return True
        pairs = [p for p in await self._networkFollowed() if p[0] != self.nostrPubkey]
        counts: dict = {}
        for provider, _ in pairs:
            counts[provider] = counts.get(provider, 0) + 1
        # A link goes when its publisher is no longer followed: not when a relay
        # says nothing of its tag (one that does not answer must not close a healthy link).
        for provider in list(self._networkLinks):
            if provider not in counts:
                await self._networkLinkEnd(provider)
        now = time.monotonic()
        waiting = {provider for provider in counts
                   if provider not in self._networkLinks
                   and self._networkDirectBackoff.get(provider, (0, 0))[1] <= now}
        room = self.DIRECT_MAX_OUT - len(self._networkLinks)
        if not waiting or room <= 0:
            return False
        asked = [p for p in pairs if p[0] in waiting]

        async def tagged(client) -> set:
            try:
                return await client.find_direct_providers(asked)
            except Exception as e:
                logging.warning(f'Network: direct links: a relay did not answer: {e}')
                return set()
        takers = set().union(*await asyncio.gather(*(
            tagged(client) for client in list(self._networkClients.values()))))
        for provider in sorted(takers & waiting, key=lambda p: (-counts[p], p))[:room]:
            await self._networkLinkOpen(provider, ConfigClass)
        return False

    async def _networkSleep(self, seconds: float, iceWait: bool, ConfigClass) -> None:
        """The loop's closing wait of `seconds`. When its direct pass stopped for want of ICE servers (`iceWait`:
        Central did not give them, as when it was down as the neuron started), the pass alone is tried again every
        DIRECT_ICE_RETRY s, and up to a quarter more so that neurons that began together do not all ask Central the moment it
        is back, until it has them: the links do not wait for the loop's next pass, an hour on. The rest of the loop waits
        its `seconds` as before, the retries counted in them."""
        while iceWait:
            step = self.DIRECT_ICE_RETRY * random.uniform(1, 1.25)
            if step >= seconds:
                break
            await asyncio.sleep(step)
            seconds -= step
            try:
                iceWait = await self._networkDirectPass(ConfigClass)
            except Exception as e:
                logging.error(f'Network direct links error: {e}')
                iceWait = False
        await asyncio.sleep(seconds)

    @property
    def directOn(self) -> bool:
        """Direct links are on: there is a Direct (the settings page's `on`, and the pipe's condition in the relay status)."""
        return self._direct is not None

    def networkDirectSnapshot(self) -> dict:
        """What the settings page tells of direct links, as they are now: {on, off, links}. `off` is why there is no Direct
        (`_directOff`) and None when there is one; `links` a row for each link, {peer, label, direction, state}: the ones this
        neuron dialed (`_networkLinks`, the state of each one's bridge) first, then the ones peers made to it (the Direct's
        `incoming()`), each by key. Read from the web thread: over copies, and never from `_networkClients` (a link is not a relay)."""
        from satorineuron.direct import link_label
        rows = [(peer, 'out', link.bridge.state if link.bridge is not None else 'connecting')
                for peer, link in list(self._networkLinks.items())]
        if self.directOn:
            rows += [(link['peer'], 'in', link['state']) for link in self._direct.incoming()]
        return {
            'on': self.directOn,
            'off': None if self.directOn else self._directOff,
            'links': [{'peer': peer, 'label': link_label(peer), 'direction': direction, 'state': state}
                      for peer, direction, state in sorted(rows, key=lambda r: (r[1] != 'out', r[0]))]}

    async def _networkLinkOpen(self, provider: str, ConfigClass):
        """A link to a publisher: its loopback socket, a client on it following
        this publisher's streams, and the listener that takes what it delivers."""
        from satorilib.satori_nostr import LinkFrames, SatoriNostr
        from satorineuron.direct import link_label
        from satorineuron.direct_bridge import Bridge
        link = SimpleNamespace(
            provider=provider, label=link_label(provider), bridge=None, client=None, task=None, wasUp=False)
        # what the peer sends that no honest link would is not given to the client
        link.frames = LinkFrames(link.label)
        try:
            # In the table before the client starts: its drop may come from then on.
            link.bridge = await Bridge.open(
                provider, self._direct.dial,
                onDrop=lambda: self._networkLinkDropped(provider),
                onOpen=lambda: self._networkLinkUp(link),
                onEnd=lambda why: self._networkLinkDown(link, why),
                passes=link.frames)
            self._networkLinks[provider] = link
            link.client = SatoriNostr(ConfigClass(
                keys=self._networkSecretHex,
                relay_urls=[link.bridge.url],
                follow_public=False,
                link=True))
            # The bridge can give up, and so end the link, at either await below. A
            # client's start() is running only once it returns, so the end made during
            # it could not stop it: end the link again with the client now running (the
            # loop's finally walks only the table), and start no listener on it.
            await link.client.start()
            if self._networkLinks.get(provider) is not link:
                return await self._networkLinkEnd(provider, link)
            # Read now, not at the pass's start: a refresh made while the client was
            # starting found it not running and was refused (_networkRefreshFollowed).
            await link.client.set_followed_streams(
                [p for p in await self._networkFollowed() if p[0] == provider])
            if self._networkLinks.get(provider) is not link:
                return await self._networkLinkEnd(provider, link)
            link.task = asyncio.ensure_future(
                self._networkListen(link.label, link.client))
            logging.info(f'Network: direct link to {link.label}', color='cyan')
        except Exception as e:
            logging.warning(f'Network: no direct link to {link.label}: {e}')
            await self._networkLinkEnd(provider, link)

    def _networkLinkUp(self, link) -> None:
        """The bridge's: a channel opened. The first is the link's open line (written by _networkLinkOpen once the link is
        followed); a later one comes after an end, and says it is back."""
        self._networkDirectBackoff.pop(link.provider, None)
        if link.wasUp:
            logging.info(f'Network: direct link to {link.label} is back', color='cyan')
        link.wasUp = True

    def _networkLinkDown(self, link, why: str) -> None:
        """The bridge's: the channel that was up has ended, and nostr-sdk dials again in about 13 s (a link that does not come
        up is dropped, below). Not said when the link is no longer in the table: it is this neuron that ended it."""
        if self._networkLinks.get(link.provider) is link:
            logging.info(f'Network: direct link to {link.label} ended: {why}', color='yellow')

    def _networkLinkDropped(self, provider: str) -> None:
        """The bridge's: the link does not come up. End it, and not dial this
        publisher again before an hour, then two, four... (a day at most)."""
        drops = self._networkDirectBackoff.get(provider, (0, 0))[0] + 1
        self._networkDirectBackoff[provider] = (
            drops, time.monotonic() + min(self.DIRECT_BACKOFF * 2 ** (drops - 1), 86400))
        from satorineuron.direct import link_label
        logging.info(f'Network: direct link to {link_label(provider)} dropped', color='yellow')
        asyncio.ensure_future(self._networkLinkEnd(provider))

    async def _networkLinkEnd(self, provider: str, link=None) -> None:
        """Close a link: its listener, its client (nostr-sdk never gives up on a
        socket), its loopback listener. Each is closed even if another fails."""
        link = self._networkLinks.pop(provider, None) or link
        if link is None:
            return
        if link.task is not None:
            link.task.cancel()
        for close in (link.client and link.client.stop, link.bridge and link.bridge.close):
            if close is None:
                continue
            try:
                await close()
            except Exception as e:
                logging.debug(f'Network: direct link to {link.label}: closing a part of it failed: {e}')
        link.frames.end()  # says what was not passed and no warning has yet

    def _networkRelayLock(self, relay_url: str) -> asyncio.Lock:
        """Held while a relay's client is made or stopped: two connects at once
        make one client, and a disconnect waits for a connect under way. Its
        holder never waits for _networkPlanLock, whose holder takes this one.
        A lock works in one loop only, and with no network loop each sync call
        (publishNowSync, tombstonePublicationSync) runs a loop of its own."""
        loops = self._networkRelayLocks
        for loop in [loop for loop in list(loops) if loop.is_closed()]:
            loops.pop(loop, None)
        return loops.setdefault(asyncio.get_running_loop(), {}).setdefault(relay_url, asyncio.Lock())

    async def _networkConnect(self, relay_url: str, ConfigClass):
        """Connect to a relay if not already connected. Returns client or None."""
        from satorilib.satori_nostr import SatoriNostr
        async with self._networkRelayLock(relay_url):
            if relay_url in self._networkClients:
                return self._networkClients[relay_url]
            try:
                # follow_public off: the connection asks the relay for nothing
                # public until it is told which streams, so it never pulls the
                # relay's whole observation firehose, not even for a moment.
                cfg = ConfigClass(
                    keys=self._networkSecretHex,
                    relay_urls=[relay_url],
                    follow_public=False,
                    direct=self._direct is not None)
                client = SatoriNostr(cfg)
                # Before start(): its subscription is what brings a setup message,
                # and one that comes at once must find its handler.
                if self._direct is not None:
                    client.set_direct_hooks(
                        on_signal=self._direct.onSignal,
                        record=self._direct.record)
                await client.start()
                try:
                    await client.set_followed_streams(
                        await self._networkFollowed())
                except Exception as e:
                    logging.warning(
                        f'Network: follow setup failed on {relay_url}: {e}')
                self._networkClients[relay_url] = client
                self._networkSubscribed[relay_url] = set()
                # start() does not fail on a relay it cannot reach; the client
                # stays and keeps retrying, so a relay that is down now is used
                # once it is back.
                if await client.is_connected():
                    logging.info(f'Network: connected to {relay_url}', color='green')
                else:
                    logging.warning(f'Network: no answer from {relay_url} yet')
                # From the moment of connecting, for a pure publisher too: a
                # buyer's subscription and payments come to a seller with no
                # subscription of its own.
                self._networkEnsureMarketListener(relay_url)
                obs_task = self._networkListeners.get(relay_url)
                if not (obs_task and not obs_task.done()):
                    self._networkListeners[relay_url] = asyncio.ensure_future(
                        self._networkListen(relay_url))
                return client
            except Exception as e:
                logging.warning(f'Network: failed to connect to {relay_url}: {e}')
                return None

    async def _networkFollowed(self) -> list:
        """The events we need from a relay: the streams we subscribe to, as
        (provider pubkey, stream name), so a relay sends those and not every
        stream of their provider; Ingest's, as (Ingest's key, label)."""
        subs = await asyncio.to_thread(self.networkDB.get_active)
        # A private subscription is not asked for by name: the name would
        # tell the relay what this neuron reads.
        streams = {(s['provider_pubkey'], s['stream_name'])
                   for s in subs if not is_private(s)}
        # Ingest's are private, and followed by the label its events carry
        # for each stream (ingest.label): the label names nothing.
        key = await asyncio.to_thread(ingest.ingest_pubkey, self.networkDB)
        if key:
            streams |= {
                (key, ingest.label(self._networkSecretHex, key, s['stream_name']))
                for s in subs if s['provider_pubkey'] == key}
        # And the streams a model takes as an input (_networkExploreOnce).
        if (self._networkPlan or {}).get('publisher'):
            streams |= {(self._networkInputKey(name), name) for name in self._networkInputs}
        return sorted(streams)

    async def _networkRefreshFollowed(self) -> None:
        """Push the current followed streams to every connected relay."""
        followed = await self._networkFollowed()
        for relay_url, client in list(self._networkClients.items()):
            try:
                await client.set_followed_streams(followed)
            except Exception as e:
                logging.warning(
                    f'Network: follow update failed on {relay_url}: {e}')
        # A link follows its own publisher's streams only.
        for provider, link in list(self._networkLinks.items()):
            if link.client is None:
                continue
            try:
                await link.client.set_followed_streams(
                    [p for p in followed if p[0] == provider])
            except Exception as e:
                logging.warning(
                    f'Network: follow update failed on {link.label}: {e}')

    # Base streams are looked up as satori-<chainId>-1..BASE_STREAM_SCAN.
    BASE_STREAM_SCAN = 32

    async def _networkEnsureBaseStreams(self) -> None:
        """Subscribe to and predict the on-chain Base streams.

        Only streams named satori-<chainId>-<streamId>, published by the
        bridge in base_config['streamProvider'], with a game on the contract.
        Any stream this neuron already has a row for is left alone: active
        means subscribed, inactive means the user unsubscribed. Only runs
        when 'predict base on-chain' is on.
        """
        if not self._networkClients or not self._basePredictEnabled():
            return
        from satorineuron.base_config import base_config
        from satorineuron.base_predict import BasePredictor
        cfg = await asyncio.to_thread(base_config)
        provider = cfg.get('streamProvider')
        chain_id = int(cfg.get('chainId') or 0)
        if not provider or not chain_id:
            return
        known = {(s['stream_name'], s['provider_pubkey'])
                 for s in await asyncio.to_thread(self.networkDB.get_all)}
        no_game = self._baseNoGame  # rechecked daily
        now = time.time()
        wanted = []
        for stream_id in range(1, self.BASE_STREAM_SCAN + 1):
            name = f'satori-{chain_id}-{stream_id}'
            if (name, provider) in known:
                continue
            if now - no_game.get(stream_id, 0) < 86400:
                continue
            wanted.append((provider, name))
        predictor = None
        for relay_url, client in list(self._networkClients.items()):
            if not wanted:
                break
            found = await client.find_datastreams(wanted)
            for key, meta in found.items():
                wanted.remove(key)
                if int(meta.price_per_obs or 0) > 0:
                    continue  # never auto-open a paid channel
                stream_id = int(meta.stream_name.rsplit('-', 1)[1])
                if predictor is None:
                    predictor = BasePredictor(
                        rpc_url=cfg['rpcUrl'], engine_address=cfg['engine'],
                        games_address=cfg['games'])
                if not await asyncio.to_thread(
                        predictor.game_for_stream, stream_id):
                    no_game[stream_id] = now
                    continue
                stream = meta.to_dict()
                await asyncio.to_thread(
                    self.networkDB.subscribe, stream, relay_url)
                await asyncio.to_thread(
                    self.networkDB.add_publication,
                    stream_name=meta.stream_name + '_pred',
                    name=f'Predictions for {meta.name or meta.stream_name}',
                    cadence_seconds=meta.cadence_seconds,
                    source_stream_name=meta.stream_name,
                    source_provider_pubkey=provider)
                logging.info(
                    f'Network: auto-subscribed to Base stream '
                    f'{meta.stream_name} on {relay_url}', color='green')

    def refreshFollowedSync(self) -> None:
        """Non-blocking _networkRefreshFollowed from the web thread, so a
        new subscription on an already-connected relay starts flowing
        without waiting for the next reconcile."""
        loop = getattr(self, '_networkLoop', None)
        if loop is None or loop.is_closed():
            return
        asyncio.run_coroutine_threadsafe(
            self._networkRefreshFollowed(), loop)

    # ── Ingest: a person's phone, as private streams ─────────────────────
    # Ingest (central ingest/SPEC.md) publishes what a person's phone posts
    # to it as events only this neuron can read. The neuron asks it which
    # streams are its own (satorineuron.ingest), subscribes to each as a
    # private stream of Ingest's key, and follows them by label.

    INGEST_URL = 'https://ingest.satorinet.io'  # the 'ingest url' setting
    INGEST_FAST_EVERY = 60  # after a new code, an ask each minute ...
    INGEST_FAST_FOR = 3600  # ... for an hour at most

    async def _networkIngestAsk(self, ConfigClass) -> bool:
        """Ask Ingest which streams are ours, connect to the relay of each
        and follow them. True when the answer changed something (a stream
        subscribed, or moved to another relay): an answer that is not valid,
        or none, or one that names what is known, is False and leaves what is
        known."""
        db = self.networkDB
        url = self.ingestUrl
        before = await asyncio.to_thread(ingest.ingest_pubkey, db)
        changed = None
        try:
            changed = await asyncio.to_thread(
                ingest.ask_directory, db, self._networkSecretHex, url)
        except Exception as e:
            logging.warning(f'Ingest: the directory was not read: {e}')
        key = await asyncio.to_thread(ingest.ingest_pubkey, db)
        if key != before and await asyncio.to_thread(
                self.localRelay.desired_mode) == 'private':
            # The private relay lets Ingest's events in by its key, and
            # strfry reads its write policy only at start.
            self.localRelay.ensure_state_async()
        rows = [s for s in await asyncio.to_thread(db.get_all)
                if key and s['provider_pubkey'] == key]
        relays = sorted({s['relay_url'] for s in rows if s['active']})
        if relays:
            # With the plan lock: _networkPrune lets go of a relay nothing
            # needs, and a relay connected beside it could be let go.
            async with self._networkPlanLock:
                for relay_url in relays:
                    await self._networkConnect(relay_url, ConfigClass)
            # A relay already connected is not told of a new stream by
            # connecting; the same follow again is not sent twice.
            await self._networkRefreshFollowed()
        return bool(changed)

    async def _networkIngestFast(self, ConfigClass) -> None:
        """After a new code: ask Ingest at once and each minute until an
        answer changes something (a stream new to us), an hour at most. A
        person who has just scanned the code, a second phone's too, sees
        their stream within a minute of their first point, not at the next
        hourly pass."""
        for attempt in range(self.INGEST_FAST_FOR // self.INGEST_FAST_EVERY):
            if attempt:
                await asyncio.sleep(self.INGEST_FAST_EVERY)
            if await self._networkIngestAsk(ConfigClass):
                return

    def _networkIngestFollow(self, ConfigClass) -> None:
        """On the network loop: the fast asks (_networkIngestFast) for the
        code just made, in place of those of an earlier one."""
        task = getattr(self, '_networkIngestTask', None)
        if task is not None and not task.done():
            task.cancel()
        self._networkIngestTask = asyncio.ensure_future(
            self._networkIngestFast(ConfigClass))

    @property
    def ingestPubkey(self) -> str | None:
        """Ingest's key as its last valid answer gave it: the private relay's
        write policy (LocalRelayManager) lets its observations in."""
        return ingest.ingest_pubkey(self.networkDB)

    @property
    def ingestUrl(self) -> str:
        """Ingest's address: the 'ingest url' setting, else its own."""
        return config.get().get('ingest url') or self.INGEST_URL

    def ingestMakeCode(self) -> tuple:
        """A new identity code for OwnTracks, (username, password), from the
        web thread: it retires every older one, so every phone set up before
        is cut off. A phone's person is shown the code made already
        (ingestShowCode). The asks of the first hour follow it on the network
        loop; before the loop runs, the ask at its start is the first."""
        return self._ingestCode(ingest.make_code)

    def ingestShowCode(self) -> tuple:
        """The code made already, (username, password), signed again: no
        older code is retired, so showing it for a second phone leaves the
        first working. A first code when none was made. The asks of the first
        hour follow, as after a new code: the new phone's stream comes within
        a minute of its first point."""
        return self._ingestCode(ingest.show_code)

    def _ingestCode(self, code) -> tuple:
        from satorilib.satori_nostr import SatoriNostrConfig
        if not hasattr(self, '_networkSecretHex'):
            raise RuntimeError('The network is not running yet.')
        made = code(self.networkDB, self._networkSecretHex)
        loop = getattr(self, '_networkLoop', None)
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(
                self._networkIngestFollow, SatoriNostrConfig)
        return made

    # ── Derived streams: private streams computed from others ────────────
    # satorineuron.derived (docs/derived-streams.md). One task, started with
    # the other network tasks: it asks the runner for each stream whose next
    # window is due, sleeps till the soonest that is not (an hour at most),
    # and is woken early when a stream is made.

    DERIVED_HOUR = 3600

    def derivedWakeSync(self) -> None:
        """Wake the derived loop from any thread (a stream was made), so a
        new stream's first values do not wait for the hour. Nothing when the
        loop is not running: its first pass finds the stream."""
        loop = getattr(self, '_networkLoop', None)
        wake = getattr(self, '_derivedWake', None)
        if loop is None or wake is None or loop.is_closed():
            return
        loop.call_soon_threadsafe(wake.set)

    async def _networkDerivedLoop(self) -> None:
        """A pass at once, then after each the time it says, or sooner when
        woken. The wake is cleared before a pass, so one that comes during it
        is not lost; a pass that fails is logged and waits the hour."""
        wake = self._derivedWake = asyncio.Event()
        while True:
            wake.clear()
            try:
                delay = await self._networkDerivedOnce()
            except Exception as e:
                logging.error(f'Derived streams pass failed: {e}')
                delay = self.DERIVED_HOUR
            try:
                await asyncio.wait_for(wake.wait(), delay)
            except asyncio.TimeoutError:
                pass

    async def _networkDerivedOnce(self) -> float:
        """One pass over the active derived streams: each whose next window is
        due is run (derived.run_pass, in a worker thread: its reads and the
        engine's forecast must not hold the loop), publishing through the
        private path of _networkPublishObservation. Returns how long to sleep:
        till the soonest window of any stream not due now, an hour at most. A
        stream still due after the pass (held by a transform that must wait
        for later points, a publish that saved nothing, one that raised) is
        no reason to come back at once: it is asked again at the next wake or
        hour."""
        db = self.networkDB
        loop = asyncio.get_running_loop()

        def publish(stream_name, value, *, timestamp, round_num, predict):
            return asyncio.run_coroutine_threadsafe(
                self._networkPublishObservation(
                    stream_name, value, timestamp=timestamp,
                    round_num=round_num, predict=predict),
                loop).result(timeout=600)

        def due(name):
            try:
                return derived.next_due(db, name)
            except Exception as e:
                logging.warning(f'Derived: {name} is not scheduled: {e}')
                return None

        def work() -> float:
            names = [r['stream_name'] for r in db.get_active_derived()]
            now = int(self._utcNow().timestamp())
            for name in names:
                at = due(name)
                if at is None or at > now:
                    continue
                try:
                    derived.run_pass(db, name, now, publish, self.nostrPubkey)
                except Exception as e:
                    logging.warning(f'Derived: pass over {name} failed: {e}')
            now = int(self._utcNow().timestamp())
            later = [at - now for at in map(due, names)
                     if at is not None and at > now]
            return min([self.DERIVED_HOUR] + later)

        return await asyncio.to_thread(work)

    def ensureBaseStreamsSync(self) -> None:
        """Non-blocking _networkEnsureBaseStreams from the web thread, so
        turning on 'predict base on-chain' subscribes right away instead of
        at the next hourly reconcile."""
        loop = getattr(self, '_networkLoop', None)
        if loop is None or loop.is_closed():
            return

        async def run():
            try:
                await self._networkEnsureBaseStreams()
                await self._networkRefreshFollowed()
            except Exception as e:
                logging.error(f'Network base stream subscribe error: {e}')
        asyncio.run_coroutine_threadsafe(run(), loop)

    async def _networkDisconnect(self, relay_url: str):
        """Disconnect from a relay and cancel its listeners."""
        async with self._networkRelayLock(relay_url):
            task = self._networkListeners.pop(relay_url, None)
            if task and not task.done():
                task.cancel()
            artask = self._accessRequestListeners.pop(relay_url, None)
            if artask and not artask.done():
                artask.cancel()
            mtask = self._marketListeners.pop(relay_url, None)
            if mtask and not mtask.done():
                mtask.cancel()
            if relay_url in self._networkClients:
                try:
                    await self._networkClients[relay_url].stop()
                except Exception:
                    pass
                self._networkClients.pop(relay_url, None)
                self._networkSubscribed.pop(relay_url, None)
                logging.info(f'Network: disconnected from {relay_url}', color='yellow')

    async def _networkProcessObservation(
            self, obs, *, round_num: Optional[int] = None,
            predict: bool = True):
        """Save an observation to DB and run engine if predicting.

        This is the single processing path for all observations, whether
        received live from a relay listener or fetched during discovery.
        `round_num` is the round it is saved under, in place of the one its
        value carries; `predict=False` feeds the engine and makes no forecast
        (a derived stream's earlier values, when a pass has several).
        """
        # One value of a stream at a time: another relay's copy of the next
        # value (the dedup took it) can arrive while this one is saved and
        # predicted, and their saves and feeds to the model would race.
        # Taken with no await before it, so the lock's queue is the order the
        # values were recorded in.
        key = (obs.stream_name, obs.nostr_pubkey)
        lock = self._networkProcessLocks.get(key)
        if lock is None:
            lock = self._networkProcessLocks[key] = asyncio.Lock()
        async with lock:
            obs_json = (obs.observation.to_json()
                        if obs.observation else None)
            # Bridge streams carry the on-chain round inside the value object; it
            # is the idempotency key that survives republishes (see
            # save_observation). Ordinary scalar streams have none, so this stays
            # None for them.
            if round_num is None and obs.observation and isinstance(
                    obs.observation.value, dict):
                candidate = obs.observation.value.get('round')
                if isinstance(candidate, int) and not isinstance(candidate, bool):
                    round_num = candidate
            is_new = await asyncio.to_thread(
                self.networkDB.save_observation,
                obs.stream_name,
                obs.nostr_pubkey,
                obs_json,
                obs.event_id,
                obs.observation.seq_num if obs.observation else None,
                obs.observation.timestamp if obs.observation else None,
                round_num)
            # Run engine only if this is a new observation (not a duplicate)
            if is_new and obs.observation:
                predicting = await asyncio.to_thread(
                    self.networkDB.is_predicting,
                    obs.stream_name, obs.nostr_pubkey)
                if predicting and not (predict and await asyncio.to_thread(
                        self._networkPredictionDue, obs.stream_name, obs.nostr_pubkey)):
                    # One of central's streams predicted today already, or the
                    # caller asked for none: the value still feeds the model, with
                    # no forecast.
                    numeric_value = self._numericObservationValue(obs.observation.value)
                    if numeric_value is not None:
                        await asyncio.to_thread(
                            self._relayPredict, obs.stream_name, obs.nostr_pubkey,
                            obs.observation, numeric_value, predict=False)
                elif predicting:
                    await self._networkRunEngine(
                        obs.stream_name,
                        obs.nostr_pubkey,
                        obs.observation)
                # A paid delivery of a stream we buy: the alias's next voucher
                if obs.paid and self.market is not None:
                    try:
                        await self.market.received(
                            obs.nostr_pubkey, obs.stream_name,
                            obs.observation.seq_num)
                    except Exception as e:
                        logging.warning(f'Market: paying for {obs.stream_name} failed: {e}')

    # The streams whose latest observations are asked for, and held, at once.
    FRESHNESS_BATCH = 500

    async def _networkCheckFreshnessBatch(
            self, client, streams, unanswered=None) -> dict:
        """Whether each of a relay's streams is publishing, by its latest
        observation there, which is saved when this neuron follows the stream
        and can read it (discovery passes every stream of the relay).

        Asked FRESHNESS_BATCH streams at a time. One the relay fails to answer
        ends the asking: its streams and those after it read as not
        publishing, and the failure is added to `unanswered`, a list, where
        one is given. Returns {(nostr_pubkey, stream_name): (last_obs_time,
        is_active)}.
        """
        # not publishing, until an observation says otherwise
        result = dict.fromkeys(
            ((s.nostr_pubkey, s.stream_name) for s in streams), (None, False))
        for i in range(0, len(streams), self.FRESHNESS_BATCH):
            batch = streams[i:i + self.FRESHNESS_BATCH]
            latest = {}  # the last batch's are let go first
            try:
                latest = await client.get_last_observation_events(
                    [(s.nostr_pubkey, s.stream_name) for s in batch])
            except Exception as e:
                logging.warning(f'Network: batch freshness check failed: {e}')
                if unanswered is not None:
                    unanswered.append(e)
                break
            for s in batch:
                key = (s.nostr_pubkey, s.stream_name)
                event = latest.get(key)
                if event is None:
                    continue
                obs = client.parse_observation_event(event)
                if obs and obs.observation:
                    ts = obs.observation.timestamp
                    try:
                        if await asyncio.to_thread(
                                self.networkDB.is_subscribed,
                                obs.stream_name, obs.nostr_pubkey):
                            await self._networkProcessObservation(obs)
                    except Exception:
                        pass
                else:
                    # Paid stream we can't decrypt: header timestamp still works
                    ts = event.created_at().as_secs()
                # A relay's streams are anyone's: one whose time or cadence is
                # not a number is not active, and the others are still looked
                # at.
                try:
                    result[key] = (ts, s.is_likely_active(ts))
                except Exception:
                    pass
        return result

    # ── Central's other streams as inputs ────────────────────────────────
    # A model may take other streams as inputs (the engine's
    # NeighboursAdapter and ChronosAdapter). The neuron gets to know central's
    # other streams by reading their past from the relays it holds, slowly
    # (their publisher stores it there), and follows on the relays those a
    # model in use takes. The rules: satorineuron/explore.py.

    EXPLORE_META_KEY = 'explored_streams'
    REPORTED_META_KEY = 'reported_inputs'

    async def _networkExploreLoop(self) -> None:
        """One step of exploring every explore.EXPLORE_EVERY, from a moment
        of the neuron's own, so the network's looks are spread."""
        from satorineuron import explore
        await asyncio.sleep(random.uniform(0, explore.EXPLORE_EVERY))
        while True:
            try:
                if await asyncio.to_thread(self._networkExploreOnce):
                    await self._networkRefreshFollowed()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logging.warning(f'Network: exploring streams failed: {e}')
            await asyncio.sleep(explore.EXPLORE_EVERY)

    def _networkExploreOnce(self) -> bool:
        """One step of exploring central's other streams as inputs: the
        streams models take are noted, the explored ones are put on the
        engine's hands, and one stream's past is read from the relays
        (explore.nextLook: one that is due, else the one looked at longest
        ago once that is a day ago). Returns whether the streams followed
        as inputs changed.

        Only while central's streams come over relays (so only a neuron in
        central's rollout) and the engine is on Automatic with a model that
        takes other streams; otherwise nothing is read and none is followed.
        """
        from satorineuron import explore
        from satorineuron.relay_ids import relay_stream_ids
        from satoriengine.veda import engine as engines

        plan = self._networkPlan or {}
        publisher = plan.get('publisher')
        if (not self._networkCentralsOverRelays()
                or engines.NeighboursAdapter is None
                or engines.NeighboursAdapter not in engines.AUTO_EXTRAS
                or engines._getPreferredAdapterSetting() != 'auto'):
            return self._networkSetInputs(set())
        engine = self.ensureEngine()
        if engine is None:
            return False
        listed = [s['name'] for s in plan['streams'] if isinstance(s, dict) and s.get('name')]
        active = {(s['provider_pubkey'], s['stream_name']) for s in self.networkDB.get_active()}
        predicted = {name for key, name in active if key == publisher}
        # The outside forecasts of the streams it predicts are inputs too, each signed by its own key.
        # One the user subscribes to has a model of its own, and the engine holds its values there.
        sources = {name: key for name, (key, of) in explore.sources(plan['streams']).items()
                   if of in predicted and (key, name) not in active}
        centrals = {relay_stream_ids(name, publisher)[0].uuid: name for name in listed}
        listed += sources
        uuids = {name: relay_stream_ids(name, sources.get(name, publisher))[0].uuid for name in listed}
        if self._networkExplored is None:
            try:
                self._networkExplored = json.loads(self.networkDB.get_meta(self.EXPLORE_META_KEY) or '{}')
            except ValueError:
                self._networkExplored = {}
        explored, now = self._networkExplored, time.time()
        # The streams a model forecasts with now.
        names = {uuid: name for name, uuid in uuids.items()}
        known = {}      # the streams it predicts that have a model now: the inputs it forecasts with
        more = {}       # and what else central is told of them: what the inputs add, the stream's profile
        newly = set()   # inputs a model starts to use, followed from the end of this step
        for streamUuid, model in list(engine.streamModels.items()):
            taken, adds = [], None
            # One that raised at its last forecast (its inputs are not on hand yet) still takes them.
            if (model.forecastsWith() in (engines.NeighboursAdapter.__name__, 'ChronosAdapter')
                    or getattr(model, '_extraRaised', False)):
                taken = [names[uuid] for uuid in getattr(model.extra, 'neighbours', ()) if uuid in names]
                # With a source among them, what they add is not the other inputs' to claim.
                adds = None if sources.keys() & set(taken) else getattr(model.extra, 'adds', lambda: None)()
                for name in taken:
                    entry = explored.setdefault(name, {})
                    if name not in predicted and now - (entry.get('used') or 0) >= explore.KEEP_FOLLOWING:
                        newly.add(name)
                    entry['used'] = now
            mine = names.get(streamUuid)
            if mine in predicted:
                known[mine] = sorted(set(taken) - {mine} - sources.keys())      # central knows its own streams only
                said = {}
                if known[mine] and adds is not None:
                    # The check's error with the inputs over its error without them.
                    said['error'] = round(max(0.0, 1.0 - adds), 6)
                profile = [
                    {'input': centrals[e['uuid']], 'score': round(float(e['score']), 6),
                     'strength': round(float(e['strength']), 6), 'lead': int(e['lead']), 'sign': int(e['sign']),
                     'steady': int(e['steady']), 'tries': int(e['tries']), 'rows': int(e['rows'])}
                    for e in getattr(model, 'inputsProfile', ())
                    if e['score'] > 0 and centrals.get(e['uuid'], mine) != mine][:explore.PROFILE_TOLD]
                if profile:
                    said['profile'] = profile
                if said:
                    more[mine] = said
        self._networkReportInputs(known, predicted, now, more)
        # A stream or source central no longer lists is off the engine's hands: the models go on without it.
        for uuid in set(list(engine.inputs)) - names.keys():
            engine.dropInput(uuid)
        for name in listed:
            entry = explored.get(name) or {}
            # A stream whose values are gone from the store is read afresh.
            if entry.get('seen') and engine.storage.getStreamRowCount(uuids[name]) == 0:
                entry.pop('seen'), entry.pop('next', None)
            # What was explored is on the engine's hands for the models' search.
            if name in predicted:
                engine.dropInput(uuids[name])
            elif (entry.get('seen') or entry.get('used')) and uuids[name] not in engine.inputs:
                engine.holdInput(uuids[name])
        name = explore.nextLook(self.nostrPubkey or '', listed, predicted, explored, now,
                                (sources, *explore.hints(plan['streams'], predicted)),
                                explore.scores(plan['streams'], predicted))
        if name is not None:
            self._networkExploreLook(engine, sources.get(name, publisher), name, uuids[name],
                                     name in predicted, explored, now)
        # An input a model starts to use is looked at once more at the next
        # step, when it is followed: the values between its last look and
        # the first one that comes over a relay.
        for name in newly:
            explored[name].pop('next', None)
        self.networkDB.set_meta(self.EXPLORE_META_KEY, json.dumps(explored))
        return self._networkSetInputs(explore.followed(explored, predicted, now) & set(listed))

    def _networkReportInputs(self, known: dict, predicted, now: float, more: dict = None) -> None:
        """Tells central the inputs this neuron's models use, {stream:
        [inputs]}, when that changed since central last took it, and again
        each week while in use (explore.inUse, explore.toReport). `known`:
        the streams it predicts that have a model now, with the model's
        inputs. `more`: what else there is to say of a stream, {stream:
        {'error': its check with the inputs over its check without them,
        'profile': what goes with the stream by the engine's correlation
        profile}}; it goes with whatever is said of the stream, and a
        stream with a profile is told though its model takes no input.
        Central makes of the neurons' reports the hints it hands out with
        its stream list, each with a score."""
        from satorineuron import explore

        try:
            reported = json.loads(self.networkDB.get_meta(self.REPORTED_META_KEY) or '{}')
        except ValueError:
            reported = {}
        uses = explore.inUse(known, predicted, reported)
        more = more or {}
        report = explore.toReport(uses, reported, now, [stream for stream in more if more[stream].get('profile')])
        tell = getattr(self.server, 'reportInputs', None)       # a satorilib from before the call: nothing is told
        if report is None or tell is None:
            return
        more = {stream: more[stream] for stream in report if stream in more}
        try:
            taken = (tell(report, more) if more else tell(report)) is not None
        except TypeError:       # a satorilib that takes the inputs alone
            more, taken = {}, tell(report) is not None
        explore.reportNoted(reported, uses, taken, now, [stream for stream in more if more[stream].get('profile')])
        self.networkDB.set_meta(self.REPORTED_META_KEY, json.dumps(reported))
        said = ', '.join(f"{stream}: {' '.join(inputs) or 'none'}" for stream, inputs in sorted(report.items()))
        logging.info(
            f'Network: inputs in use told to central ({said})' if taken
            else 'Network: central did not take the inputs in use, told again in a day', color='green')

    def _networkInputKey(self, name: str) -> str:
        """The key that must sign a stream followed as an input: the one
        central names for an outside forecast, else its stream publisher's."""
        from satorineuron import explore

        plan = self._networkPlan or {}
        return explore.sources(plan.get('streams')).get(name, (plan.get('publisher'), None))[0]

    def _networkSetInputs(self, names: set) -> bool:
        changed = names != self._networkInputs
        if changed:
            logging.info(
                'Network: streams followed as inputs: ' + (', '.join(sorted(names)) or 'none'),
                color='green')
        self._networkInputs = names
        return changed

    def _networkExploreLook(self, engine, publisher: str, name: str, uuid: str,
                            predicted: bool, explored: dict, now: float) -> None:
        """Reads one stream's past from the relays (its index, then the
        pieces that changed since they were last taken) and keeps the values
        that are new to the store: through the stream's model when it has
        one, else in the engine's store and on its hands as an input. With
        no history of it on a held relay, or not all of it, the stream is
        looked at again sooner (explore.noted)."""
        import pandas as pd
        from satorineuron import explore

        entry = explored.get(name) or {}
        index, pieces = self._networkHistoryOf(publisher, name, entry.get('seen') or {})
        taken, given, kept = {}, 0, 0
        if index and pieces:
            held = sorted(float(epoch) for epoch in engine.storage.getStreamData(uuid).index)
            rows = sorted(row for piece in pieces.values() for row in piece)
            new = explore.keep(rows, held)
            before = engine.storage.getStreamRowCount(uuid)
            if new:
                model = engine.streamModels.get(uuid)
                epochs, values = [epoch for epoch, _ in new], [value for _, value in new]
                if model is not None:
                    model.ingestForRelay(pd.DataFrame({
                        'date_time': pd.to_datetime(epochs, unit='s', utc=True),
                        'value': values, 'id': 'history'}))
                else:
                    engine.storage.storeStreamData(uuid, pd.DataFrame({
                        'epoch': epochs, 'value': values, 'id': 'history'}))
                    if not predicted:
                        engine.holdInput(uuid)
            given, kept = len(rows), engine.storage.getStreamRowCount(uuid) - before
            # Pieces count as taken only when the store took their new values:
            # one it did not take is read again, not marked as held.
            if kept >= len(new):
                taken = {piece: len(rows) for piece, rows in pieces.items()}
        explore.noted(explored, name, index, taken, now)
        if not index:
            logging.info(f'Network: explored {name}: no history of it on the relays held', color='green')
        else:
            logging.info(
                f'Network: explored {name}: {kept} of {given} values from {len(pieces)} of '
                f'{len(index)} pieces on a relay kept', color='green')

    def _networkHistoryOf(self, publisher: str, name: str, seen: dict) -> tuple:
        """_networkStreamHistory, run on the network's loop from the thread
        the exploring runs in. (None, {}) where the network is not running."""
        loop = getattr(self, '_networkLoop', None)
        if loop is None or loop.is_closed():
            return None, {}
        return asyncio.run_coroutine_threadsafe(
            self._networkStreamHistory(publisher, name, seen), loop).result(timeout=120)

    async def _networkStreamHistory(self, publisher: str, name: str, seen: dict) -> tuple:
        """A stream's history from the first relay held that has its index:
        (the index {piece: values in it}, {piece: its rows [(epoch, value)]}
        of the pieces explore.wanted asks for that the relay sent).
        (None, {}) when no relay held has an index of it. The events are the
        publisher's own, checked by satorilib, whichever relay sends them."""
        from satorineuron import explore
        from satorilib.satori_nostr.models import unpack_history, unpack_history_index

        for url, client in list(self._networkClients.items()):
            try:
                index = unpack_history_index((await client.get_stream_history(publisher, [name])).get(name, ''))
                if not index:
                    continue
                ask = explore.wanted(index, seen)
                got = await client.get_stream_history(publisher, ask) if ask else {}
                return index, {piece: unpack_history(got[piece]) for piece in ask if piece in got}
            except Exception as e:
                logging.debug(f'Network: history of {name} not read from {url}: {e}')
        return None, {}

    def _networkTakeInput(self, obs) -> None:
        """A value of a stream followed as an input alone: into the engine's
        store and onto its hands, with no model and no prediction of it. The
        same value from another relay is the same row of the store."""
        import pandas as pd
        from satorineuron.relay_ids import relay_stream_ids

        value = self._numericObservationValue(obs.observation.value)
        epoch = self._safeEpoch(obs.observation.timestamp)
        engine = self.ensureEngine()
        if value is None or epoch is None or engine is None:
            return
        uuid = relay_stream_ids(obs.stream_name, obs.nostr_pubkey)[0].uuid
        if engine.storage.storeStreamData(uuid, pd.DataFrame({
                'epoch': [epoch], 'value': [value], 'id': [str(obs.observation.seq_num)]})):
            engine.holdInput(uuid)

    async def _networkListen(self, relay_url: str, client=None):
        """Listen for observations on a relay and save them to the DB.

        After saving each observation, runs the mock engine to produce
        a prediction (echoes the value) and saves it to the predictions table.

        A client given is the one read, whatever `relay_url` names in the
        relays held (a direct link is not one: it passes its own label, which
        is then only for the log).
        """
        if client is None:
            client = self._networkClients.get(relay_url)
        if not client:
            return
        try:
            async for obs in client.observations():
                recorded = False  # this copy put its seq in _networkRecentSeqs
                # One value a relay sent that cannot be taken (a number no
                # column holds, a database that is busy) is that value's loss,
                # not the listener's: nothing starts a listener again while its
                # relay stays connected.
                try:
                    subscribed = await asyncio.to_thread(
                        self.networkDB.is_subscribed,
                        obs.stream_name, obs.nostr_pubkey)
                    if not subscribed:
                        if (obs.observation is not None
                                and obs.stream_name in self._networkInputs
                                and obs.nostr_pubkey == self._networkInputKey(obs.stream_name)):
                            await asyncio.to_thread(self._networkTakeInput, obs)
                        continue
                    if (obs.observation is not None
                            and obs.nostr_pubkey == self._networkPlan.get('publisher')):
                        self._networkWatch.delivered(
                            relay_url, obs.stream_name, obs.observation.timestamp)
                    # A private value is never written to the log, so whether
                    # the stream is private is asked here, before the record
                    # below and not after it: a copy waiting on this thread let
                    # a newer value, recorded by another relay meanwhile, be
                    # processed first.
                    private = await asyncio.to_thread(
                        self.networkDB.is_private_subscription,
                        obs.stream_name, obs.nostr_pubkey)
                    # The same value comes from every relay we hold. This check,
                    # its record and the processing's start run with no await
                    # between them, so one copy gets through and values are
                    # processed in the order they get here; save_observation's
                    # own check runs in a thread, where two copies arriving
                    # together could both look new and the engine would predict
                    # twice. The last few seqs are remembered, not only the last:
                    # a slower relay's copy of an older value can arrive after a
                    # newer one was taken.
                    if obs.observation is not None:
                        recent = self._networkRecentSeqs.setdefault(
                            (obs.stream_name, obs.nostr_pubkey), [])
                        if obs.observation.seq_num in recent:
                            continue
                        recent.append(obs.observation.seq_num)
                        recorded = True
                        del recent[:-8]
                    shown = '' if private else (
                        f' value={obs.observation.value if obs.observation else None}')
                    logging.info(
                        f'Network: received data from {relay_url} '
                        f'stream={obs.stream_name}{shown}',
                        color='cyan')
                    await self._networkProcessObservation(obs)
                except Exception as e:
                    logging.warning(
                        f'Network: a value of {getattr(obs, "stream_name", "?")} '
                        f'from {relay_url} was not taken: {e}')
                    # Another relay's copy of it may still be taken. Only the
                    # copy that recorded the seq gives it back: one that failed
                    # before its record did not take it.
                    seqs = self._networkRecentSeqs.get(
                        (obs.stream_name, obs.nostr_pubkey), [])
                    if recorded and obs.observation.seq_num in seqs:
                        seqs.remove(obs.observation.seq_num)
        except asyncio.CancelledError:
            return
        except Exception as e:
            logging.warning(
                f'Network: listener stopped on {relay_url}: {e}')

    # ── On-chain (Base) prediction ──────────────────────────────────────
    def _basePredictEnabled(self) -> bool:
        return bool(config.get().get('predict base on-chain', False))

    def submitBasePredictions(self):
        """Once a day: poll every subscribed base stream's current value + engine
        forecast from the local DB (kept fresh by the subscription) — the same
        pull-and-predict-all pattern we use for central streams — derive up/down
        for each, and submit them ALL in ONE on-chain batch (the contract allows
        one prediction tx per day). Signs with the alias (the wallet
        delegated its prediction power to it), so no wallet unlock is needed.
        Stateless: no in-memory hoarding, no window. Skips if disabled, not
        staked, already predicted this round, or nothing to predict."""
        if not self._basePredictEnabled():
            return None
        try:
            import json
            from satorilib.satori_nostr.models import DatastreamObservation
            from satorineuron.base_predict import (
                BasePredictor, parse_base_stream, chain_direction,
                named_allowed, submit_batch, evm_address_from_pubkey,
                no_power_reason)
            from satorineuron.base_config import base_config
            cfg = base_config()
            chain_id = int(cfg.get('chainId', 0))
            alias = self.walletManager.onchainAlias  # the Satori contract's alias (init/onchain_alias.py)
            address = alias.ethAddress
            private_key = alias.account.key.to_0x_hex()
            predictor = BasePredictor(
                rpc_url=cfg['rpcUrl'], engine_address=cfg['engine'],
                games_address=cfg['games'], hub_address=cfg.get('hub'),
                rewards_address=cfg['rewards'], registry_address=cfg.get('registry'))
            # Not staked (no delegated power) = predicting would earn nothing.
            if predictor.incoming_delegated_power(address) == 0:
                wallet = None
                try:
                    pubkey = self.getWalletInfoFromFile().get('pubkey')
                    wallet = evm_address_from_pubkey(pubkey) if pubkey else None
                except Exception:
                    pass
                logging.info(
                    f'base predict: skipping, {no_power_reason(predictor, address, wallet)}',
                    color='yellow')
                return None
            if predictor.already_predicted(address):
                logging.info('base predict: already predicted this round', color='cyan')
                return None

            def _is_tick(raw):
                """The bridge's unit for the value it stores: 'tick' for a pool's price."""
                try:
                    return json.loads(raw)['value'].get('unit') == 'tick'
                except Exception:
                    return False

            def _current_value(raw):
                try:
                    return self._numericObservationValue(
                        DatastreamObservation.from_json(raw).value)
                except Exception:
                    try:
                        return self._numericObservationValue(json.loads(raw).get('value'))
                    except Exception:
                        return None

            seen, requests = set(), []
            for pub in self.networkDB.get_active_publications():
                source = pub.get('source_stream_name')
                provider = pub.get('source_provider_pubkey')
                if not source or not provider or is_private(pub):
                    continue
                parsed = parse_base_stream(source)
                if not parsed:
                    continue
                cid, stream_id = parsed
                if cid != chain_id or stream_id in seen:
                    continue
                preds = self.networkDB.get_predictions(source, provider, limit=1)
                if not preds:
                    continue
                try:
                    forecast = float(preds[0].get('value'))
                except (TypeError, ValueError):
                    continue  # non-numeric forecast (echo) — can't take a direction
                # newest first; the values before the latest settle a tie, else the registry's (direction_for)
                observations = self.networkDB.get_observations(source, provider, limit=50)
                values = [_current_value(o.get('value')) for o in observations]
                if not values or values[0] is None:
                    continue
                history = [v for v in reversed(values) if v is not None]
                gid = predictor.game_for_stream(stream_id)
                if not gid:
                    continue
                try:
                    direction = chain_direction(predictor, stream_id, forecast, history,
                                                tick=_is_tick(observations[0].get('value')))
                except Exception as e:
                    logging.warning(f'base predict: stream {stream_id} left out, its pool unread: {e}')
                    continue
                requests.append((gid, direction, predictor.is_named(stream_id)))
                seen.add(stream_id)

            if not requests:
                logging.info('base predict: no base streams with values to predict', color='yellow')
                return None
            named_ok = named_allowed(self._baseLastSubmitTs(), time.time())
            if not any(named_ok or not named for _, _, named in requests):
                logging.info('base predict: only named streams, predicted under 24h ago', color='cyan')
                return None
            # Persist that we're submitting THIS round BEFORE spending gas, so a
            # crash/restart never re-submits the same day (even if the tx is
            # still pending). Only reached on a real submit (not on skips).
            try:
                config.add(data={'base predict last submit ts': int(time.time())})
            except Exception:
                pass
            txhash = submit_batch(predictor, private_key, requests, named_ok)
            logging.info(f'base predict: submitted on-chain predictions, {txhash}', color='green')
            return txhash
        except Exception as e:
            logging.warning(f'base predict submission failed (will retry next round): {e}')
            return None

    def _startBasePredictLoop(self):
        if self._basePredictThread is not None:
            return
        self._basePredictThread = threading.Thread(
            target=self._basePredictLoop, daemon=True)
        self._basePredictThread.start()

    def _baseLastSubmitTs(self) -> int:
        """Unix time of our last on-chain submit, persisted so restarts keep the
        same daily schedule and a crash-loop never re-submits within 24h. 0 = never."""
        try:
            return int(config.get().get('base predict last submit ts', 0))
        except Exception:
            return 0

    def _basePredictLoop(self):
        """Submit on STARTUP, then every 24h from that time — the schedule is
        anchored to when THIS neuron starts, so predictors around the world are
        naturally spread out rather than all firing at once. The last-submit time
        is persisted, so a restart resumes the same daily schedule and never
        re-submits within 24h (crash-loop safe). No-ops unless the toggle is on."""
        DAY = 86400
        POLL = 3600  # re-check cadence while disabled / not-yet-staked / overdue
        while True:
            try:
                if self._basePredictEnabled():
                    last = self._baseLastSubmitTs()
                    if last <= 0 or (time.time() - last) >= DAY:
                        self.submitBasePredictions()  # persists last-submit before gas
            except Exception as e:
                logging.warning(f'base predict loop error: {e}')
            last = self._baseLastSubmitTs()
            remaining = (last + DAY - time.time()) if last > 0 else 0
            time.sleep(max(60.0, remaining) if remaining > 0 else POLL)

    async def _networkRunEngine(self, stream_name: str, provider_pubkey: str,
                                observation):
        """Heavy engine: predict via the shared per-stream StreamModel.

        Numeric streams run through the unified engine (StreamModel + adapters /
        training) via predictForRelay; non-numeric streams echo the last value
        (the engine cannot store non-numeric values). The forecast is saved to
        the predictions table and published on the {stream}_pred publication,
        with its 80% range where it is of one of central's streams.
        """
        import json

        # Non-numeric streams cannot enter the engine (StreamStore stores REAL),
        # so short-circuit to echo before touching any StreamModel. Bridge
        # streams carry an object rather than a scalar; the helper unwraps it.
        numeric_value = self._numericObservationValue(observation.value)

        # How far ahead the forecast aims (0: the next value), kept with it.
        horizon = self._networkHorizon(stream_name, provider_pubkey) or 0

        value_str = None
        method = 'echo'
        if numeric_value is not None:
            prediction = await asyncio.to_thread(
                self._relayPredict, stream_name, provider_pubkey,
                observation, numeric_value)
            if prediction is not None:
                value_str = prediction
                method = 'engine'

        if value_str is None:
            # Echo fallback: non-numeric stream, or engine produced no forecast.
            value = observation.value
            value_str = json.dumps(value) if not isinstance(
                value, str) else value
            method = 'echo'

        try:
            # One of central's streams: the prediction names the game it was
            # made by, so central counts it in that game's contests.
            centrals = self._networkIsCentrals(provider_pubkey)
            game = self._networkGame(stream_name)[0] if centrals else None
            # Its range goes with it: central stores it beside the number.
            ranged = {}
            if method == 'engine' and centrals:
                range_ = self._relayRange(stream_name, provider_pubkey)
                ranged = {'range_': range_} if range_ is not None else {}
            pred_id = await asyncio.to_thread(
                self.networkDB.save_prediction,
                stream_name,
                provider_pubkey,
                value=value_str,
                observation_seq=observation.seq_num,
                observed_at=observation.timestamp,
                horizon_seconds=horizon,
                **ranged)
            logging.info(
                f'Network: prediction #{pred_id} for {stream_name} '
                f'({method})', color='cyan')
            pred_stream = stream_name + '_pred'
            # A private stream's prediction stays here, unpublished.
            if await asyncio.to_thread(
                    self.networkDB.is_private_publication, pred_stream):
                return
            # Publish prediction to all connected relays
            await self._networkPublishObservation(pred_stream, value_str, game=game, **ranged)
            await asyncio.to_thread(
                self.networkDB.mark_prediction_published, pred_id)
        except Exception as e:
            logging.warning(f'Network: prediction failed: {e}')

    @staticmethod
    def _numericObservationValue(value):
        """Coerce an observation's value to a float for the engine, or None.

        Ordinary streams carry a scalar: a number, or its string form.

        Streams published by the Base bridge carry an object instead, because
        one observation describes an on-chain write:

            {"chainId": 8453, "streamId": 1, "block": 45772737,
             "round": 41373, "raw": "1"}

        For those, `raw` is authoritative: an int256 rendered as a string,
        signed (negatives occur) and wider than a float can hold exactly. A
        converted `value` is present only when a real conversion existed (a
        Uniswap tick turned into a price) and is preferred when it is, since
        it is the economically meaningful number. Its ABSENCE means "no
        conversion was available", NOT zero, so zero is never substituted —
        and when the raw number is a tick (`unit: "tick"`) with no converted
        value, it is rejected outright rather than fed through as if it were
        one.

        Magnitudes above 2**53 lose integer exactness on the way to float.
        That is inherent to the engine, which stores REAL, and is accepted:
        forecasting cares about relative precision, not the last few digits.
        """
        if isinstance(value, dict):
            if value.get('value') is not None:
                candidate = value.get('value')
            elif value.get('unit') == 'tick':
                # A tick is the LOGARITHM of a price (1.0001^tick), not a
                # value. The bridge labels it and omits `value` precisely when
                # it could not convert — feeding the raw tick to a model that
                # later sees converted prices on the same stream would mix two
                # bases in one series (tick 213397 vs price 540.44). Refuse it;
                # the observation echoes instead.
                return None
            elif value.get('raw') is not None:
                candidate = value.get('raw')
            else:
                return None
        else:
            candidate = value
        try:
            number = float(candidate)
        except (TypeError, ValueError, OverflowError):
            return None
        # 'nan' and 'inf' read as floats: they are no value to forecast from,
        # so such an observation echoes, like text.
        return number if math.isfinite(number) else None

    @staticmethod
    def _safeEpoch(raw):
        """Parse an observation timestamp to a float unix epoch, or None.

        Bounds-checked to ~year 2000..2100 so a bad-unit timestamp (e.g.
        milliseconds) can't pollute the engine's time-ordered history.
        """
        try:
            epoch = float(raw)
        except (TypeError, ValueError, OverflowError):
            return None
        if 946684800 < epoch < 4102444800:
            return epoch
        return None

    def _utcNow(self):
        from datetime import datetime, timezone
        return datetime.now(timezone.utc)

    def _networkPredictSlot(self, slots: int) -> int:
        """This neuron's place among `slots` equal parts of a game's period:
        its key's, so the network's predictions spread over the period."""
        import hashlib
        digest = hashlib.sha256(f'predict-hour|{self.nostrPubkey}'.encode()).digest()
        return int.from_bytes(digest[:8], 'big') % slots

    def _networkPredictHour(self) -> int:
        """The UTC hour from which this neuron predicts a stream of the daily
        game each day: its place among the day's 24 hours."""
        return self._networkPredictSlot(24)

    def _networkListed(self, stream_name: str) -> dict:
        """What central's list says of this stream (its cadence and games), or {}."""
        return next((s for s in (self._networkPlan or {}).get('streams') or []
                     if isinstance(s, dict) and s.get('name') == stream_name), {})

    def _networkGameRules(self, stream_name: str) -> dict:
        """The rules this neuron predicts one of central's streams by, in
        seconds: `target_delay_seconds`, how far ahead a prediction is judged;
        `period_seconds`, the period a peer's first prediction counts for;
        `prediction_window_seconds`, how long after a value a prediction of it
        counts. They are those of the stream's first game (central names its
        default one first), of central's default game when the stream names
        none (/peer/relay-config: `game_types`, `default_game`, a stream's
        `games`). When central tells none that can be used (an older
        central), they are the daily game's as known here."""
        return self._networkGame(stream_name)[1]

    def _networkGame(self, stream_name: str) -> tuple:
        """(name, rules) of the game this neuron predicts one of central's
        streams by (_networkGameRules). The name is None when the rules are
        the daily game's as known here: its prediction then names no game,
        and central counts it in the stream's default game."""
        plan = self._networkPlan or {}
        named = self._networkListed(stream_name).get('games')
        name = named[0] if isinstance(named, list) and named else plan.get('default_game')
        types = plan.get('game_types')
        rules = types.get(name) if isinstance(types, dict) and isinstance(name, str) else None
        keys = ('target_delay_seconds', 'period_seconds', 'prediction_window_seconds')
        if isinstance(rules, dict) and all(
                isinstance(rules.get(k), int) and not isinstance(rules.get(k), bool)
                and rules[k] > 0 for k in keys):
            return name, rules
        from satoriengine.veda.engine import CENTRAL_HORIZON_SECONDS
        return None, {'target_delay_seconds': CENTRAL_HORIZON_SECONDS,
                      'period_seconds': 24 * 3600, 'prediction_window_seconds': 3600}

    def _networkIsCentrals(self, provider_pubkey: str) -> bool:
        """Whether this provider is central's stream publisher."""
        publisher = (self._networkPlan or {}).get('publisher')
        return bool(publisher) and provider_pubkey == publisher

    def _networkCentralsOverRelays(self) -> bool:
        """Whether central's streams reach this neuron over relays now:
        central lists them, names the key that signs them, and a held relay
        of its plan answers (the watch notes no fault on it). The neuron
        then predicts them over relays, so central is not polled for them
        (pollObservationsForever). With no list (an older central, or not in
        the rollout) or with every held relay failing, the poll goes on."""
        plan = self._networkPlan or {}
        streams = plan.get('streams')
        if not (isinstance(streams, list) and streams and plan.get('publisher')):
            return False
        faults = self._networkWatch.faults
        return any(relay_url not in faults for relay_url in list(self._networkHeld))

    def _networkHorizon(self, stream_name: str, provider_pubkey: str):
        """How far ahead to predict this stream, in seconds. One of central's
        is judged as far ahead as its game says (_networkGameRules; the daily
        game: 24 h); None, the next value, for another provider's stream."""
        if not self._networkIsCentrals(provider_pubkey):
            return None
        return self._networkGameRules(stream_name)['target_delay_seconds']

    def _networkPredictionDue(self, stream_name: str, provider_pubkey: str) -> bool:
        """Whether a value of this stream gets a forecast. Central scores a
        peer's first prediction of one of its streams in each period of the
        stream's game (the daily game: a UTC day), so one of central's is
        predicted once a period, on the first value at or after this neuron's
        place in it (the daily game on an hourly stream: its hour); another
        provider's stream on every value. A place is as long as the game's
        prediction window, or the stream's cadence when that is longer, so
        that a value arrives in every place."""
        if not self._networkIsCentrals(provider_pubkey):
            return True
        rules = self._networkGameRules(stream_name)
        period = rules['period_seconds']
        cadence = self._networkListed(stream_name).get('cadence_seconds')
        place = max(rules['prediction_window_seconds'],
                    cadence if isinstance(cadence, int) and not isinstance(cadence, bool) else 0)
        now = self._utcNow().timestamp()
        start = now // period * period      # as central counts periods, from 1970
        slots = max(int(period // place), 1)
        if now < start + self._networkPredictSlot(slots) * place:
            return False
        return not self.networkDB.predicted_since(stream_name, provider_pubkey, start)

    def _relayPredict(self, stream_name: str, provider_pubkey: str,
                      observation, numeric_value: float, predict: bool = True):
        """Run a relay observation through the shared heavy engine (sync helper).

        Gets-or-creates the per-stream StreamModel (keyed by a deterministic
        relay uuid), feeds the new observation, and returns the forecast value
        as a string, or None if no forecast could be produced. Runs in a worker
        thread (called via asyncio.to_thread) so the engine work never blocks the
        event loop.
        """
        import pandas as pd
        from satorineuron.relay_ids import relay_stream_ids

        engine = self.ensureEngine()
        if engine is None:
            return None

        sub_id, pub_id = relay_stream_ids(stream_name, provider_pubkey)
        sub_uuid = sub_id.uuid

        # Get-or-create under the engine lock so two concurrent observations for
        # the same stream cannot build two models or race the central poll
        # thread's registry mutations.
        with self._engineLock:
            model = engine.streamModels.get(sub_uuid)
            if model is None:
                model = self._createRelayModel(
                    engine, stream_name, provider_pubkey, sub_id, pub_id)
                if model is None:
                    return None
                engine.streamModels[sub_uuid] = model

        # Each time: central's publisher key may have come after the model.
        model.horizonSeconds = self._networkHorizon(stream_name, provider_pubkey)

        epoch = self._safeEpoch(observation.timestamp)
        if epoch is None:
            return None
        frame = pd.DataFrame({
            'date_time': pd.to_datetime([epoch], unit='s', utc=True),
            'value': [numeric_value],
            'id': [str(observation.seq_num)],
        })
        if not predict:
            model.ingestForRelay(frame)
            return None
        return model.predictForRelay(frame)

    def _relayRange(self, stream_name: str, provider_pubkey: str) -> Union[tuple, None]:
        """(low, high), the 80% range around the forecast the stream's model
        just gave (StreamModel.relayRange), or None."""
        from satorineuron.relay_ids import relay_stream_ids
        engine = self.ensureEngine()
        model = engine.streamModels.get(relay_stream_ids(stream_name, provider_pubkey)[0].uuid)
        return getattr(model, 'relayRange', None)

    def _createRelayModel(self, engine, stream_name: str, provider_pubkey: str,
                          sub_id, pub_id):
        """Create a relay StreamModel, backfilling its history once on first use."""
        from satoriengine.veda.engine import StreamModel

        sub_uuid = sub_id.uuid
        pub_uuid = pub_id.uuid

        # One-time backfill: rehydrate the engine's StreamStore from networkDB's
        # observation ledger. Skipped on restart (StreamStore already has the
        # history and loadDataFromServer rehydrates self.data from it).
        try:
            if engine.storage.getStreamRowCount(sub_uuid) == 0:
                self._backfillRelayHistory(
                    stream_name, provider_pubkey, sub_uuid)
        except Exception as e:
            logging.warning(
                f'Network: relay backfill failed for {stream_name}: {e}')
        try:
            if (self._networkIsCentrals(provider_pubkey)
                    and engine.storage.getStreamRowCount(sub_uuid) < self.BACKFILL_BELOW):
                self._backfillCentralHistory(stream_name, sub_uuid)
        except Exception as e:
            logging.warning(
                f'Network: no history from central for {stream_name}: {e}')

        subscriptionStream = Stream(streamId=sub_id)
        try:
            model = StreamModel.createFromServer(
                streamUuid=sub_uuid,
                predictionStreamUuid=pub_uuid,
                server=self.server,
                subscriptionStream=subscriptionStream,
                storage=engine.storage,
                sink='relay',
                horizonSeconds=self._networkHorizon(stream_name, provider_pubkey))
            # One that starts with enough history for a trained model: the
            # engine queues only those that reach it later.
            model.run_forever()
            return model
        except Exception as e:
            logging.error(
                f'Network: failed to create relay model for {stream_name}: {e}')
            return None

    # One of central's streams with fewer values than this gets central's history
    BACKFILL_BELOW = 200

    def _backfillCentralHistory(self, stream_name: str, sub_uuid: str):
        """Load central's history of one of its streams into the engine's
        StreamStore, so a stream new to this neuron trains from the start.

        Only what is older than the values the store holds: central's row of an
        hour and the value the publisher sent for it can be seconds apart, and
        both would be kept.
        """
        from satoriengine.data_helper import batch_to_stream_frames

        if stream_name not in self._centralStreamUuids:
            self._centralStreamUuids = {
                o['stream']['name']: o['stream']['uuid']
                for o in self.server.getObservationsBatch(limit=1000) or []
                if o.get('stream')}
        uuid = self._centralStreamUuids.get(stream_name)
        if uuid is None:
            return
        frame = batch_to_stream_frames(
            self.server.getObservationsHistory(uuid)).get(uuid)
        if frame is None:
            return
        storage = self.ensureEngine().storage
        held = storage.getStreamDataForEngine(sub_uuid)
        if len(held) > 0:
            frame = frame[frame['epoch'] < held['date_time'].min().timestamp()]
        inserted = storage.storeStreamData(sub_uuid, frame)
        logging.info(
            f'Network: {inserted} past values from central for {stream_name}',
            color='green')

    def _backfillRelayHistory(self, stream_name: str, provider_pubkey: str,
                              sub_uuid: str):
        """Load this stream's networkDB history into the engine's StreamStore.

        networkDB stores each observation's `value` as the full observation JSON
        envelope (not a scalar), so each row is parsed back to its numeric value.
        Rows are sorted oldest-first (networkDB returns newest-first; the engine
        assumes ascending time). Non-numeric rows are skipped.
        """
        import json
        import pandas as pd
        from satorilib.satori_nostr.models import DatastreamObservation

        rows = self.networkDB.get_observations(
            stream_name, provider_pubkey, limit=1_000_000)
        records = []
        for row in rows:
            raw = row.get('value')
            value = None
            try:
                value = self._numericObservationValue(
                    DatastreamObservation.from_json(raw).value)
            except Exception:
                value = None
            if value is None:
                try:
                    value = self._numericObservationValue(
                        json.loads(raw).get('value'))
                except Exception:
                    value = None
            if value is None:
                continue
            epoch = self._safeEpoch(
                row.get('observed_at') if row.get('observed_at') is not None
                else row.get('received_at'))
            if epoch is None:
                continue
            records.append({
                'epoch': epoch,
                'value': value,
                'id': str(row.get('seq_num')),
            })
        if not records:
            return
        df = pd.DataFrame(records).sort_values('epoch').reset_index(drop=True)
        inserted = self.aiengine.storage.storeStreamData(sub_uuid, df)
        logging.info(
            f'Network: backfilled {inserted} rows for relay stream '
            f'{stream_name}', color='cyan')

    def _networkEnsureListener(self, relay_url: str):
        """Start an observation listener for a relay if one isn't running."""
        self._networkEnsureAccessRequestListener(relay_url)
        task = self._networkListeners.get(relay_url)
        if task and not task.done():
            return
        self._networkListeners[relay_url] = asyncio.ensure_future(
            self._networkListen(relay_url))

    # ── Paid streams on Base (satorineuron.market) ───────────────────────────

    def _networkCreateMarket(self):
        """The paid-stream market: the wallet funds channels, the alias
        signs vouchers and the binding, settles, closes and withdraws."""
        from satorilib.chain.channels import ADDRESS, PaymentChannels
        from satorilib.chain.evm import EvmClient
        from satorineuron.base_config import base_config
        from satorineuron.base_predict import evm_address_from_pubkey
        from satorineuron.market import Market
        cfg = base_config()
        chans = PaymentChannels(
            EvmClient(cfg['rpcUrl']), int(cfg['chainId']), cfg['token'])

        def alias_key():
            try:
                return self.alias.account.key.to_0x_hex()
            except Exception:
                return None

        def wallet_address():
            try:
                pubkey = self.getWalletInfoFromFile().get('pubkey')
                return evm_address_from_pubkey(pubkey) if pubkey else None
            except Exception:
                return None

        def prices():
            return {p['stream_name']: int(p.get('price_per_obs') or 0)
                    for p in self.networkDB.get_active_publications()
                    if int(p.get('price_per_obs') or 0) > 0}

        return Market(
            db=self.networkDB, nostr_pubkey=self.nostrPubkey,
            alias_key=alias_key, wallet_address=wallet_address,
            chain=lambda: chans, send=_MarketRelays(self),
            chain_id=int(cfg['chainId']), contract=ADDRESS,
            token=cfg['token'], prices=prices)

    def _networkEnsureMarketListener(self, relay_url: str):
        """Start a relay's paid-stream listener if one isn't running."""
        task = self._marketListeners.get(relay_url)
        if task and not task.done():
            return
        self._marketListeners[relay_url] = asyncio.ensure_future(
            self._marketListen(relay_url))

    async def _marketListen(self, relay_url: str):
        """The seller's side on a relay: buyers' subscriptions (34602) and
        payments (34603) to the market."""
        client = self._networkClients.get(relay_url)
        if not client:
            return

        async def drain(items, handle):
            async for inbound in items:
                if self.market is None:
                    continue
                try:
                    await handle(inbound)
                except Exception as e:
                    logging.warning(f'Market: {e}')

        try:
            await asyncio.gather(
                drain(client.subscriptions(),
                      lambda i: self.market.on_subscription(i)),
                drain(client.payments(), lambda i: self.market.on_payment(i)))
        except asyncio.CancelledError:
            return
        except Exception as e:
            logging.warning(f'Market: listener stopped on {relay_url}: {e}')

    def _marketRun(self, make, timeout: float = 180):
        """Run a market coroutine on the network loop from a sync context."""
        loop = getattr(self, '_networkLoop', None)
        if loop is None or loop.is_closed() or self.market is None:
            raise RuntimeError('The network is not running yet.')
        return asyncio.run_coroutine_threadsafe(make(), loop).result(
            timeout=timeout)

    def marketBuySync(self, entry: dict, wallet_key: str, deposit: int = None):
        """Buy a priced stream (its discovered entry) with the unlocked wallet."""
        return self._marketRun(
            lambda: self.market.buy(entry, deposit, wallet_key=wallet_key))

    def marketStopSync(self, provider_pubkey: str, stream_name: str):
        """Stop buying: requestClose, then the unsubscribe."""
        return self._marketRun(
            lambda: self.market.stop(provider_pubkey, stream_name))

    def marketBuyingSync(self, provider_pubkey: str, stream_name: str) -> bool:
        async def buying():
            return self.market.buying(provider_pubkey, stream_name)
        return self._marketRun(buying, timeout=30)

    def marketStatusSync(self) -> dict:
        async def status():
            return self.market.status()
        return self._marketRun(status, timeout=30)

    def _networkEnsureAccessRequestListener(self, relay_url: str):
        """Start an incoming-access-requests listener for a relay if one isn't running."""
        task = self._accessRequestListeners.get(relay_url)
        if task and not task.done():
            return
        client = self._networkClients.get(relay_url)
        if not client:
            return
        self._accessRequestListeners[relay_url] = asyncio.ensure_future(
            self._incomingAccessRequestsLoop(client, relay_url))

    async def _networkAnnouncePublications(self, relay_url: str):
        """Announce all our published streams to a relay."""
        from satorilib.satori_nostr.models import DatastreamMetadata
        client = self._networkClients.get(relay_url)
        if not client:
            return
        pubs = await asyncio.to_thread(
            self.networkDB.get_active_publications)
        # Predictions of central's streams are not announced: every neuron
        # predicts some, and nobody subscribes to them one by one (central
        # reads them from the relays by name).
        publisher = self._networkPlan.get('publisher')
        pubs = [p for p in pubs
                if not (publisher and p.get('source_provider_pubkey') == publisher)]
        # A private stream is not announced, nor listed on the market.
        pubs = [p for p in pubs if not is_private(p)]
        if not pubs:
            return
        for pub in pubs:
            try:
                source = {}
                if pub.get('source_stream_name'):
                    source['source_stream_name'] = pub['source_stream_name']
                    source['source_provider_pubkey'] = pub.get(
                        'source_provider_pubkey', '')
                # The alias pubkey rides along; subscribers keep it with the
                # subscription.
                meta_dict = source or {}
                if hasattr(self, 'alias') and self.alias and self.alias.pubkey:
                    meta_dict['alias_pubkey'] = self.alias.pubkey
                # Priced: where to pay (the Satori contract, SATORI, the wallet)
                listing = (self.market.listing(pub['stream_name'])
                           if self.market is not None else None)
                if listing:
                    meta_dict['market'] = listing['market']
                metadata = DatastreamMetadata(
                    stream_name=pub['stream_name'],
                    nostr_pubkey=self.nostrPubkey,
                    name=pub.get('name', ''),
                    description=pub.get('description', ''),
                    encrypted=bool(pub.get('encrypted', 0)) or bool(listing),
                    price_per_obs=pub.get('price_per_obs', 0),
                    created_at=pub['created_at'],
                    cadence_seconds=pub.get('cadence_seconds'),
                    tags=(pub.get('tags') or '').split(',') if pub.get('tags') else [],
                    metadata=meta_dict or None,
                )
                if await client.announce_datastream(metadata):
                    logging.info(
                        f'Network: announced {pub["stream_name"]} on '
                        f'{relay_url}', color='green')
                else:
                    logging.warning(
                        f'Network: {relay_url} did not take the announcement '
                        f'of {pub["stream_name"]}')
            except Exception as e:
                logging.warning(
                    f'Network: announce failed {pub["stream_name"]}: {e}')

    async def _networkPublishObservation(self, stream_name: str, value,
                                         game: Union[str, None] = None, *,
                                         range_: Union[tuple, None] = None,
                                         timestamp: Optional[int] = None,
                                         round_num: Optional[int] = None,
                                         predict: bool = True) -> int:
        """Publish an observation to all connected relays. `game` is the
        game a prediction of one of central's streams is for (_networkGame),
        `range_` the (low, high) sent with it when its model gave one.
        A derived stream's value (satorineuron.derived) is dated `timestamp`
        (the end of its window, not now), saved under `round_num` (the
        window's identity), and forecast only if `predict`; a caller that
        says none of these is as before.

        Returns the number of relays that accepted the publish. Zero means
        the seq_num advanced locally but nothing reached the network — the
        caller should surface that as a warning rather than a success.
        """
        from satorilib.satori_nostr.models import (
            DatastreamObservation, DatastreamMetadata, InboundObservation)
        pub = await asyncio.to_thread(
            lambda: next(
                (p for p in self.networkDB.get_active_publications()
                 if p['stream_name'] == stream_name), None))
        if not pub:
            logging.warning(
                f'Network: cannot publish {stream_name}: not registered')
            return 0
        seq_num = await asyncio.to_thread(
            self.networkDB.mark_published, stream_name)
        ts = int(time.time()) if timestamp is None else timestamp
        if is_private(pub):
            # Kept here: saved and predicted as a stream read from a relay is,
            # and sent to no relay, no buyer and not to central. Nothing is
            # held for sending again.
            await self._networkProcessObservation(InboundObservation(
                stream_name=stream_name,
                nostr_pubkey=self.nostrPubkey,
                observation=DatastreamObservation(
                    stream_name=stream_name,
                    timestamp=ts,
                    value=value,
                    seq_num=seq_num),
                event_id=None), round_num=round_num, predict=predict)
            self._networkUnsent.pop(stream_name, None)
            return 0
        await asyncio.to_thread(
            self.networkDB.save_observation,
            stream_name, self.nostrPubkey, str(value), None, seq_num, ts,
            round_num)
        observation = DatastreamObservation(
            stream_name=stream_name,
            timestamp=ts,
            value=value,
            seq_num=seq_num,
            **({'game': game} if game else {}),
            **({'range': list(range_)} if range_ else {}))
        source = {}
        if pub.get('source_stream_name'):
            source['source_stream_name'] = pub['source_stream_name']
            source['source_provider_pubkey'] = pub.get(
                'source_provider_pubkey', '')
        metadata = DatastreamMetadata(
            stream_name=stream_name,
            nostr_pubkey=self.nostrPubkey,
            name=pub.get('name', ''),
            description=pub.get('description', ''),
            encrypted=bool(pub.get('encrypted', 0)),
            price_per_obs=pub.get('price_per_obs', 0),
            created_at=pub['created_at'],
            cadence_seconds=pub.get('cadence_seconds'),
            tags=(pub.get('tags') or '').split(',') if pub.get('tags') else [],
            metadata=source or None)
        delivered = await self._networkSend(observation, metadata)
        # What no relay took is sent again once one answers (the newest
        # value of a stream only; _networkResendUnsent).
        if delivered:
            self._networkUnsent.pop(stream_name, None)
        else:
            self._networkUnsent[stream_name] = (observation, metadata)
        # A priced stream: the value to each paying buyer (after its heartbeat)
        if int(pub.get('price_per_obs') or 0) > 0 and self.market is not None:
            try:
                await self.market.deliver(observation)
            except Exception as e:
                logging.warning(f'Market: delivering {stream_name} failed: {e}')
        if delivered == 0:
            logging.warning(
                f'Network: {stream_name} seq={seq_num} not delivered '
                f'(no connected relays) — seq advanced locally only')
        return delivered

    async def _networkSend(self, observation, metadata) -> int:
        """Send an observation to every connected relay at the same time, so
        a relay that hangs does not hold back the others. Returns how many
        took it.

        A private stream goes to none, whatever asks (a value made while it
        was public, sent again): the name is looked up here, a deleted row
        included."""
        if await asyncio.to_thread(
                self.networkDB.is_private_publication, observation.stream_name):
            return 0
        async def send(relay_url, client) -> int:
            try:
                if await client.publish_observation(observation, metadata):
                    logging.info(
                        f'Network: published {observation.stream_name} '
                        f'seq={observation.seq_num} value={observation.value} '
                        f'to {relay_url}', color='green')
                    return 1
                logging.warning(
                    f'Network: {relay_url} did not take '
                    f'{observation.stream_name} seq={observation.seq_num}')
            except Exception as e:
                logging.warning(
                    f'Network: publish failed on {relay_url}: {e}')
            return 0
        return sum(await asyncio.gather(*(
            send(relay_url, client)
            for relay_url, client in list(self._networkClients.items()))))

    async def _networkResendUnsent(self) -> None:
        """Send again the values no relay took when they were published."""
        for stream_name, (observation, metadata) in list(self._networkUnsent.items()):
            # One that turned private since is not sent, and not kept.
            if await asyncio.to_thread(
                    self.networkDB.is_private_publication, stream_name):
                self._networkUnsent.pop(stream_name, None)
                continue
            if await self._networkSend(observation, metadata):
                if self._networkUnsent.get(stream_name, (None,))[0] is observation:
                    del self._networkUnsent[stream_name]

    def publishObservation(self, stream_name: str, value) -> bool:
        """Publish an observation from a sync context (e.g. Flask route, engine).

        Broadcasts to all connected relays. Non-blocking. False when the
        value was not taken (the network client is not running yet), so the
        caller can say so instead of reporting a value that went nowhere.
        """
        if not hasattr(self, '_networkSecretHex'):
            return False
        loop = getattr(self, '_networkLoop', None)
        if loop is None or loop.is_closed():
            logging.warning('Network: cannot publish, the network loop is not running')
            return False
        asyncio.run_coroutine_threadsafe(
            self._networkPublishObservation(stream_name, value),
            loop)
        return True

    def publishUnsubscribeSync(
        self, stream_name: str, provider_pubkey: str
    ) -> None:
        """Publish an unsubscribe announcement to all connected relays (Fix G).

        Non-blocking — submits to the network event loop.
        """
        loop = getattr(self, '_networkLoop', None)
        if loop is None or loop.is_closed():
            logging.warning(
                'Network: cannot publish unsubscribe — loop not running')
            return
        asyncio.run_coroutine_threadsafe(
            self._publishUnsubscribeNow(stream_name, provider_pubkey),
            loop)

    async def _publishUnsubscribeNow(
        self, stream_name: str, provider_pubkey: str
    ) -> None:
        """Publish unsubscribe to all connected relays. Not for a private
        subscription: it would name the stream and its provider (a row
        unsubscribed first reads private as well)."""
        if await asyncio.to_thread(
                self.networkDB.is_private_subscription,
                stream_name, provider_pubkey):
            return
        # A copy: relays come and go while this waits on each of them, and a
        # dictionary that changes under the loop would end it half way.
        for relay_url, client in list(self._networkClients.items()):
            try:
                await client.unsubscribe_datastream(
                    stream_name, provider_pubkey)
                logging.info(
                    f'Network: published unsubscribe for {stream_name} '
                    f'on {relay_url}', color='green')
            except Exception as e:
                logging.warning(
                    f'Network: unsubscribe publish failed on {relay_url}: {e}')

    def tombstonePublicationSync(self, stream_name: str, force: bool = False):
        """Publish a tombstone (deleted) Kind 34600 announcement for a removed
        publication to all known relays. Does not wait for it.

        force: for a publication turning private, which is tombstoned once,
        as a delete would, though its row is private by the time this runs.
        A private publication is not tombstoned otherwise (_tombstoneNow).

        Replaces the original announcement so other nodes stop discovering the stream.
        It runs on the network loop, as publishNowSync does: it connects and
        disconnects relays, and a client made on another loop stays in the
        neuron's list with listeners that never run again.
        """
        from satorilib.satori_nostr import SatoriNostrConfig
        if not hasattr(self, '_networkSecretHex'):
            return
        loop = getattr(self, '_networkLoop', None)
        if loop and not loop.is_closed():
            asyncio.run_coroutine_threadsafe(
                self._tombstoneNow(stream_name, SatoriNostrConfig, force), loop)
            return
        def run():
            new_loop = asyncio.new_event_loop()
            try:
                new_loop.run_until_complete(
                    self._tombstoneNow(stream_name, SatoriNostrConfig, force))
            finally:
                new_loop.close()
        threading.Thread(target=run, daemon=True).start()

    async def _tombstoneNow(self, stream_name: str, ConfigClass,
                            force: bool = False):
        """Connect to all known relays and publish a tombstone for stream_name.
        A private publication never reached a relay, so it has none to
        replace and no relay is connected to (a deleted row included)."""
        from satorilib.satori_nostr.models import DatastreamMetadata
        if not force and await asyncio.to_thread(
                self.networkDB.is_private_publication, stream_name):
            return
        relay_urls = []
        try:
            server_relays = await asyncio.to_thread(self.server.getRelays)
            relay_urls = [r['relay_url'] for r in server_relays]
        except Exception:
            pass
        db_relays = await asyncio.to_thread(self.networkDB.get_relays)
        for r in db_relays:
            if r['relay_url'] not in relay_urls:
                relay_urls.append(r['relay_url'])
        # Minimal metadata — only stream_name and nostr_pubkey matter for the tombstone
        metadata = DatastreamMetadata(
            stream_name=stream_name,
            nostr_pubkey=self.nostrPubkey,
            name='',
            description='',
            encrypted=False,
            price_per_obs=0,
            created_at=0,
            cadence_seconds=None,
            tags=[],
        )
        for relay_url in relay_urls:
            try:
                client = await self._networkConnect(relay_url, ConfigClass)
                if not client:
                    continue
                await client.announce_datastream(metadata, deleted=True)
                logging.info(
                    f'Network: tombstoned {stream_name} on {relay_url}',
                    color='yellow')
            except Exception as e:
                logging.warning(
                    f'Network: tombstone failed on {relay_url} for {stream_name}: {e}')
            finally:
                if relay_url not in self._neededRelays():
                    await self._networkDisconnect(relay_url)

    def publishNowSync(self, stream_name: str, value: str):
        """Connect to all known relays, announce publications, and publish one
        observation. Non-blocking — runs in a background thread.

        Used on first save so the stream is immediately visible on the relay
        even when no subscriptions are keeping connections open.
        """
        from satorilib.satori_nostr import SatoriNostrConfig
        if not hasattr(self, '_networkSecretHex'):
            return
        loop = getattr(self, '_networkLoop', None)
        if loop and not loop.is_closed():
            asyncio.run_coroutine_threadsafe(
                self._publishNow(stream_name, value, SatoriNostrConfig),
                loop)
            return
        def run():
            new_loop = asyncio.new_event_loop()
            try:
                new_loop.run_until_complete(
                    self._publishNow(stream_name, value, SatoriNostrConfig))
            finally:
                new_loop.close()
        threading.Thread(target=run, daemon=True).start()

    def announceNowSync(self):
        """Connect to all known relays and re-announce active publications.

        Used after a publication is created or edited so the relay-side
        announce reflects the new metadata (price, tags, name) without
        waiting for the next observation. Non-blocking — runs in a
        background thread when no event loop is available.
        """
        from satorilib.satori_nostr import SatoriNostrConfig
        if not hasattr(self, '_networkSecretHex'):
            return
        loop = getattr(self, '_networkLoop', None)
        if loop and not loop.is_closed():
            asyncio.run_coroutine_threadsafe(
                self._announceNow(SatoriNostrConfig), loop)
            return
        def run():
            new_loop = asyncio.new_event_loop()
            try:
                new_loop.run_until_complete(
                    self._announceNow(SatoriNostrConfig))
            finally:
                new_loop.close()
        threading.Thread(target=run, daemon=True).start()

    async def _announceNow(self, ConfigClass):
        """Connect to all known relays and re-announce active publications."""
        relay_urls = []
        try:
            server_relays = await asyncio.to_thread(self.server.getRelays)
            relay_urls = [r['relay_url'] for r in server_relays]
        except Exception:
            pass
        db_relays = await asyncio.to_thread(self.networkDB.get_relays)
        for r in db_relays:
            if r['relay_url'] not in relay_urls:
                relay_urls.append(r['relay_url'])
        for relay_url in relay_urls:
            try:
                client = await self._networkConnect(relay_url, ConfigClass)
                if not client:
                    continue
                await self._networkAnnouncePublications(relay_url)
                await asyncio.sleep(2)
            except Exception as e:
                logging.warning(
                    f'Network: announce-now failed on {relay_url}: {e}')
            finally:
                if relay_url not in self._neededRelays():
                    await self._networkDisconnect(relay_url)

    async def _publishNow(self, stream_name: str, value: str, ConfigClass):
        """Connect to all known relays, announce publications, publish observation."""
        relay_urls = []
        try:
            server_relays = await asyncio.to_thread(self.server.getRelays)
            relay_urls = [r['relay_url'] for r in server_relays]
        except Exception:
            pass
        db_relays = await asyncio.to_thread(self.networkDB.get_relays)
        for r in db_relays:
            if r['relay_url'] not in relay_urls:
                relay_urls.append(r['relay_url'])
        # Connect + announce per relay first. Publish exactly once after
        # all connections are up: _networkPublishObservation advances the
        # seq via mark_published and itself broadcasts to every connected
        # relay, so calling it inside the per-relay loop produced N
        # distinct seq numbers for a single edit.
        connected = []
        for relay_url in relay_urls:
            try:
                client = await self._networkConnect(relay_url, ConfigClass)
                if not client:
                    continue
                await self._networkAnnouncePublications(relay_url)
                connected.append(relay_url)
            except Exception as e:
                logging.warning(
                    f'Network: publish-now connect/announce failed on '
                    f'{relay_url}: {e}')
        try:
            await self._networkPublishObservation(stream_name, value)
            await asyncio.sleep(2)  # allow relays to acknowledge before disconnect
            logging.info(
                f'Network: publish-now {stream_name} to '
                f'{len(connected)} relay(s)', color='green')
        except Exception as e:
            logging.warning(f'Network: publish-now failed: {e}')
        finally:
            for relay_url in connected:
                if relay_url not in self._neededRelays():
                    await self._networkDisconnect(relay_url)

    async def _networkDataSourceManager(self):
        """Reconcile per-source fetch tasks with the DB every 60s.

        Each active data source gets its own asyncio.Task that fires at
        exactly its cadence.  This manager spawns new tasks, cancels tasks
        for removed/deactivated sources, and respawns crashed workers.
        """
        while True:
            try:
                sources = await asyncio.to_thread(
                    self.networkDB.get_active_data_sources)
                pubs = await asyncio.to_thread(
                    self.networkDB.get_active_publications)
                pub_map = {p['stream_name']: p for p in pubs}

                desired = {}  # stream_name -> (source_row, pub_row)
                for src in sources:
                    sn = src['stream_name']
                    if not src.get('url') or not src.get('cadence_seconds'):
                        continue
                    pub = pub_map.get(sn)
                    if not pub:
                        continue
                    desired[sn] = (src, pub)

                # Cancel tasks for sources no longer desired
                for sn in list(self._dataSourceTasks):
                    if sn not in desired:
                        task, _ = self._dataSourceTasks.pop(sn)
                        task.cancel()

                # Spawn or respawn tasks
                for sn, (src, pub) in desired.items():
                    # What a worker fetches with: it holds the row it was
                    # started with, so an edit of any of these (a new URL, a
                    # rotated key in the headers) needs a new worker.
                    settings = tuple(src.get(k) for k in (
                        'url', 'method', 'headers', 'cadence_seconds',
                        'offset_seconds', 'parser_type', 'parser_config'))
                    existing = self._dataSourceTasks.get(sn)
                    if existing is not None:
                        task, prev_settings = existing
                        if not task.done() and prev_settings == settings:
                            continue  # healthy, no change
                        task.cancel()  # crashed or edited
                    new_task = asyncio.create_task(
                        self._networkDataSourceWorker(src, pub))
                    self._dataSourceTasks[sn] = (new_task, settings)

            except Exception as e:
                logging.error(f'Network data source manager error: {e}')
            await asyncio.sleep(60)

    async def _networkDataSourceWorker(self, src: dict, pub: dict):
        """Fetch a single data source at its exact cadence.

        Scheduling is clock-anchored to UTC: the fire-time grid is
        defined by offset_seconds (position within each cadence cycle
        relative to UTC epoch 0).  Drift never accumulates regardless
        of fetch duration or sleep overshoot.
        """
        import json as json_mod
        import requests as http_requests

        stream_name = src['stream_name']
        cadence = src['cadence_seconds']
        offset = src.get('offset_seconds') or 0

        # Build the UTC-anchored fire grid:
        # fire at every T where T % cadence == offset % cadence
        now = time.time()
        remainder = offset % cadence
        next_fire = now - (now % cadence) + remainder
        if next_fire <= now:
            next_fire += cadence
        # Don't re-fire a cycle we already published in
        last = pub.get('last_published_at') or 0
        while next_fire <= last:
            next_fire += cadence

        while True:
            delay = max(0, next_fire - time.time())
            await asyncio.sleep(delay)
            await self._networkFetchOneDataSource(src)
            next_fire += cadence
            # Slots missed meanwhile (the machine slept, a publish took
            # longer than the cadence) are passed over, not fetched one
            # after another: they would all be the same value, now.
            while next_fire <= time.time():
                next_fire += cadence

    async def _networkFetchOneDataSource(self, src: dict):
        """Fetch, parse, and publish a single data source once.

        Returns True on successful publish, False otherwise.
        """
        import json as json_mod
        import requests as http_requests

        stream_name = src['stream_name']

        # -- Fetch --
        try:
            url = src['url']
            method = src.get('method', 'GET').upper()
            headers = None
            if src.get('headers'):
                try:
                    headers = json_mod.loads(src['headers'])
                except Exception:
                    headers = None

            if method == 'POST':
                resp = await asyncio.to_thread(
                    lambda: http_requests.post(
                        url, headers=headers, timeout=15))
            else:
                resp = await asyncio.to_thread(
                    lambda: http_requests.get(
                        url, headers=headers, timeout=15))
            resp.raise_for_status()
            raw = resp.text
        except Exception as e:
            logging.warning(
                f'Network: fetch failed for {stream_name}: {e}')
            return False

        # -- Parse --
        try:
            parser_type = src.get('parser_type', 'json_path')
            parser_config = src.get('parser_config', '')

            if parser_type == 'json_path':
                obj = json_mod.loads(raw)
                for key in parser_config.split('.'):
                    if key.isdigit():
                        obj = obj[int(key)]
                    else:
                        obj = obj[key]
                value = str(obj)
            elif parser_type == 'python':
                local_vars = {'text': raw}
                exec_code = parser_config.strip()
                if ('return ' in exec_code
                        and not exec_code.startswith('def ')):
                    exec_code = (
                        'def _parse(text):\n' +
                        '\n'.join(
                            '    ' + l
                            for l in exec_code.split('\n')) +
                        '\n_result = _parse(text)')
                    exec(exec_code, {}, local_vars)
                    value = str(local_vars.get('_result', ''))
                else:
                    exec(exec_code, {}, local_vars)
                    value = str(local_vars.get(
                        'result', local_vars.get('_result', '')))
            else:
                logging.warning(
                    f'Network: unknown parser type '
                    f'{parser_type} for {stream_name}')
                return False
        except Exception as e:
            logging.warning(
                f'Network: parse failed for {stream_name}: {e}')
            return False

        # -- Publish --
        try:
            delivered = await self._networkPublishObservation(
                stream_name, value)
            if delivered == 0 and await asyncio.to_thread(
                    self.networkDB.is_private_publication, stream_name):
                logging.info(
                    f'Network: data source {stream_name} kept locally '
                    f'(private)', color='green')
                return True
            if delivered > 0:
                logging.info(
                    f'Network: data source {stream_name} published '
                    f'to {delivered} relay(s)',
                    color='green')
            else:
                logging.warning(
                    f'Network: data source {stream_name} parsed but not '
                    f'delivered — no connected relays')
            return delivered > 0
        except Exception as e:
            logging.warning(
                f'Network: publish failed for {stream_name}: {e}')
            return False

    @staticmethod
    def _networkIsPrediction(stream) -> bool:
        """Whether a listed stream is a neuron's forecast of another stream.
        Discovery leaves these out: they are most of a relay's catalog, and
        nobody looks for them one by one."""
        # An announcement is anyone's JSON: neither field is sure to be
        # of the type the neuron writes.
        meta = stream.metadata
        return (str(stream.stream_name).endswith('_pred')
                or (isinstance(meta, dict)
                    and bool(meta.get('source_stream_name'))))

    async def _networkCatalog(self, client) -> tuple:
        """What a relay's discovery lists, and whether it was cut short: then
        it is only a part of what the relay holds (DiscoveryCut)."""
        from satorilib.satori_nostr import DiscoveryCut
        try:
            return await client.discover_datastreams(limit=None), False
        except DiscoveryCut as e:
            logging.warning(f'Network discover: {e}')
            return e.datastreams, True

    async def _networkDiscover(self, ConfigClass):
        """On-demand discovery: connect to all relays, find all streams.

        Called from the API when the user loads the streams page.
        Not part of the reconciliation loop.
        """
        try:
            relays = await asyncio.to_thread(self.server.getRelays)
            relay_urls = [r['relay_url'] for r in relays]
        except Exception as e:
            logging.warning(f'Network discover: could not fetch relay list: {e}')
            relay_urls = list(self._neededRelays())
            if not relay_urls:
                return
            logging.info(
                f'Network discover: falling back to {len(relay_urls)} '
                f'known relays', color='yellow')
        # Relays the operator added in Settings are searched too: central
        # lists only relays that already carry neuron traffic, so a new relay
        # is reachable from here first.
        try:
            added = await asyncio.to_thread(self.networkDB.get_relays)
            relay_urls += [r['relay_url'] for r in added
                           if r.get('user_added') and r['relay_url'] not in relay_urls]
        except Exception as e:
            logging.warning(f'Network discover: could not read added relays: {e}')

        all_streams = []
        cut = []
        for relay_url in relay_urls:
            client = await self._networkConnect(relay_url, ConfigClass)
            if not client:
                continue
            try:
                listed, short = await self._networkCatalog(client)
                if short:
                    cut.append(relay_url)
                streams = [
                    s for s in listed if not self._networkIsPrediction(s)]
                unanswered = []
                fresh = await self._networkCheckFreshnessBatch(
                    client, streams, unanswered)
                if unanswered and not short:
                    cut.append(relay_url)
                for s in streams:
                    d = s.to_dict()
                    d['relay_url'] = relay_url
                    d['last_observation_at'], d['active'] = fresh.get(
                        (s.nostr_pubkey, s.stream_name), (None, False))
                    all_streams.append(d)
                logging.info(
                    f'Network discover: {len(streams)} streams from '
                    f'{relay_url}', color='green')
            except Exception as e:
                logging.warning(
                    f'Network discover: failed on {relay_url}: {e}')
            # Disconnect if we only connected for discovery
            if relay_url not in self._neededRelays():
                await self._networkDisconnect(relay_url)

        self.networkStreams = all_streams
        self.networkDiscoveryCut = cut

    async def _networkDiscoverRelay(self, relay_url: str, ConfigClass):
        """Discover streams on a single relay. Returns list of stream dicts,
        and whether it is not complete: discovery cut short, or the freshness
        check failed."""
        client = await self._networkConnect(relay_url, ConfigClass)
        if not client:
            return [], False
        result = []
        short = False
        try:
            listed, short = await self._networkCatalog(client)
            streams = [
                s for s in listed if not self._networkIsPrediction(s)]
            unanswered = []
            fresh = await self._networkCheckFreshnessBatch(
                client, streams, unanswered)
            short = short or bool(unanswered)
            for s in streams:
                d = s.to_dict()
                d['relay_url'] = relay_url
                d['last_observation_at'], d['active'] = fresh.get(
                    (s.nostr_pubkey, s.stream_name), (None, False))
                result.append(d)
        except Exception as e:
            logging.warning(
                f'Network discover: failed on {relay_url}: {e}')
        if relay_url not in self._neededRelays():
            await self._networkDisconnect(relay_url)
        return result, short

    def discoverRelaySync(self, relay_url: str) -> tuple:
        """Discover streams on a single relay from a sync context.

        Blocks until discovery completes and returns the stream list, and
        whether it is not complete.
        """
        from satorilib.satori_nostr import SatoriNostrConfig
        if not hasattr(self, '_networkSecretHex'):
            return [], False
        loop = getattr(self, '_networkLoop', None)
        if loop is None or loop.is_closed():
            return [], False
        future = asyncio.run_coroutine_threadsafe(
            self._networkDiscoverRelay(relay_url, SatoriNostrConfig), loop)
        return future.result(timeout=30)

    def _neededRelays(self) -> set:
        """Relays we want persistent connections to.

        Active subscriptions pin their specific relay. Active publications
        pin every known relay: the publisher broadcasts to all of them and
        needs the connection alive between publishes to keep its listeners
        running and to stay discoverable.

        A relay being taken for the plan (_networkTaking) is needed too.

        With central's relay plan: the relays held from it, the relay of
        each subscription that is not to one of central's streams (those
        arrive on the held relays), and, with active publications, the
        relays added in Settings.
        """
        subs = self.networkDB.get_active()
        if self._networkPlanRelays():
            publisher = self._networkPlan.get('publisher')
            needed = set(self._networkHeld) | self._networkTaking
            needed |= {s['relay_url'] for s in subs
                       if s.get('relay_url') and s['provider_pubkey'] != publisher}
            if self.networkDB.get_active_publications():
                needed |= {r['relay_url']
                           for r in self.networkDB.get_user_added_relays()}
            return needed
        needed = {s['relay_url'] for s in subs} | self._networkTaking
        if self.networkDB.get_active_publications():
            for r in self.networkDB.get_relays():
                needed.add(r['relay_url'])
        return needed

    # ── Access Request handling (producer side) ─────────────────────────────

    async def _incomingAccessRequestsLoop(self, client, relay_url: str):
        """Consume incoming access requests from a relay client (producer side).

        Runs as a background async task. Stores each request in the DB as
        pending. The producer approves or rejects via the UI/API.
        """
        logging.info(f'AccessGate: listening for access requests on {relay_url}')
        try:
            async for inbound in client.incoming_access_requests():
                try:
                    req = inbound.access_request
                    await asyncio.to_thread(
                        self.networkDB.add_access_request,
                        stream_name=req.stream_name,
                        requester_pubkey=req.requester_pubkey,
                        message=req.message,
                        requested_at=req.timestamp,
                    )
                    logging.info(
                        f'AccessGate: received request from '
                        f'{req.requester_pubkey[:12]}… for {req.stream_name}')
                except Exception as e:
                    logging.warning(f'AccessGate: failed to save request: {e}')
        except asyncio.CancelledError:
            return
        except Exception as e:
            logging.warning(
                f'AccessGate: request listener stopped on {relay_url}: {e}')

    def approveAccessRequestSync(
        self,
        stream_name: str,
        requester_pubkey: str,
    ) -> None:
        """Approve an access request (sync context, e.g. Flask route).

        Adds the requester to the approved_subscribers table.
        """
        self.networkDB.approve_access_request(stream_name, requester_pubkey)

    def rejectAccessRequestSync(
        self,
        stream_name: str,
        requester_pubkey: str,
    ) -> None:
        """Reject an access request (sync context)."""
        self.networkDB.reject_access_request(stream_name, requester_pubkey)

    def revokeSubscriberSync(
        self,
        stream_name: str,
        subscriber_pubkey: str,
    ) -> None:
        """Revoke a previously approved subscriber (sync context).

        Removes from the approved_subscribers table. The producer simply
        stops encrypting for them on the next observation — no key
        rotation needed since NIP-04 encrypts individually per subscriber.
        """
        self.networkDB.revoke_subscriber(stream_name, subscriber_pubkey)

    def requestAccessSync(
        self,
        stream_name: str,
        producer_pubkey: str,
        message: str = '',
    ) -> None:
        """Request access to an approval-gated stream (subscriber, sync context)."""
        if not self._networkClients:
            return
        loop = getattr(self, '_networkLoop', None)
        if loop is None or loop.is_closed():
            return
        async def _request():
            for client in list(self._networkClients.values()):
                try:
                    await client.request_access(
                        stream_name=stream_name,
                        producer_pubkey=producer_pubkey,
                        message=message,
                    )
                except Exception as e:
                    logging.warning(f'AccessGate: request failed: {e}')
        asyncio.run_coroutine_threadsafe(_request(), loop)
    def triggerNetworkDiscover(self):
        """Trigger on-demand discovery from a sync context (e.g. Flask route).

        Schedules the coroutine on the live network event loop so it shares
        the existing WS clients. Fire-and-forget.
        """
        from satorilib.satori_nostr import SatoriNostrConfig
        if not hasattr(self, '_networkSecretHex'):
            return
        loop = getattr(self, '_networkLoop', None)
        if loop is None or loop.is_closed():
            return
        # One run at a time: a run lists the relay's whole catalog, and
        # every load of the streams page asks for one.
        if self._networkDiscovering:
            return
        self._networkDiscovering = True

        async def run():
            try:
                await self._networkDiscover(SatoriNostrConfig)
            finally:
                self._networkDiscovering = False
        try:
            asyncio.run_coroutine_threadsafe(run(), loop)
        except Exception:
            self._networkDiscovering = False
            raise

    async def _networkReconcile(self, ConfigClass):
        """Single reconciliation pass.

        Every 5 minutes:
        1. Get subscriptions from DB
        2. Check which are inactive (no observation within 1.5 * cadence)
        3. For inactive ones not recently marked stale: hunt relays
        4. If not found anywhere: mark stale
        """
        # 1. Get subscriptions
        desired = await asyncio.to_thread(self.networkDB.get_active)
        if not desired:
            return
        # Don't subscribe to streams we publish ourselves
        my_pub_names = {
            p['stream_name']
            for p in await asyncio.to_thread(self.networkDB.get_active_publications)
        }
        desired = [s for s in desired if s['stream_name'] not in my_pub_names]
        # A private subscription is not hunted: a hunt names it to each relay.
        desired = [s for s in desired if not is_private(s)]
        # With central's relay plan its streams arrive on the held relays,
        # so they are not hunted relay by relay.
        if self._networkPlanRelays() and self._networkPlan.get('publisher'):
            desired = [s for s in desired
                       if s['provider_pubkey'] != self._networkPlan['publisher']]
        if not desired:
            return

        # 2. Find inactive subscriptions
        #    On first run, treat all as inactive to establish connections
        if self._networkFirstRun:
            inactive = list(desired)
            self._networkFirstRun = False
        else:
            inactive = []
            for sub in desired:
                cadence = sub.get('cadence_seconds')
                is_stale = await asyncio.to_thread(
                    self.networkDB.is_locally_stale,
                    sub['stream_name'], sub['provider_pubkey'], cadence)
                if is_stale:
                    inactive.append(sub)

        if not inactive:
            return

        # 3. Build hunt list: inactive subs not recently marked stale.
        # Paid subs bypass the cooldown — an open channel is an authoritative
        # declaration of intent, and relay freshness for a paid stream is a
        # chicken-and-egg signal (see Fix M).
        hunting = {}  # stream_name -> sub dict
        for sub in inactive:
            stale_since = sub.get('stale_since')
            is_paid = int(sub.get('price_per_obs', 0) or 0) > 0
            if (stale_since and not is_paid
                    and not self.networkDB.should_recheck_stale(stale_since)):
                continue
            hunting[sub['stream_name']] = sub

        if not hunting:
            return

        followed = {(s['stream_name'], s['provider_pubkey']) for s in desired}

        async def carries_another(relay_url: str) -> bool:
            """Whether the relay is held or being taken, or carries a
            subscription that is not being hunted. Such a relay is kept though
            it has none of the hunted streams: leaving it would silence a
            healthy stream."""
            subs = await asyncio.to_thread(self.networkDB.get_active)
            # looked at after the read: a take may have begun during it
            if relay_url in self._networkHeld or relay_url in self._networkTaking:
                return True
            return any(
                s.get('relay_url') == relay_url
                and (s['stream_name'], s['provider_pubkey']) in followed
                and s['stream_name'] not in hunting
                for s in subs)

        # Get relay list from central, fall back to known relays from DB
        import random
        try:
            relays = await asyncio.to_thread(self.server.getRelays)
            relay_urls = [r['relay_url'] for r in relays]
            random.shuffle(relay_urls)
        except Exception as e:
            logging.warning(f'Could not fetch relay list from central: {e}')
            relay_urls = list({sub['relay_url'] for sub in desired})
            if not relay_urls:
                return
            logging.info(
                f'Network: falling back to {len(relay_urls)} known relays',
                color='yellow')

        # 4. Hunt relay by relay — check all wanted streams per relay
        for relay_url in relay_urls:
            if not hunting:
                break  # all found
            client = await self._networkConnect(relay_url, ConfigClass)
            if not client:
                continue
            # Look up only the wanted streams, not the relay's whole catalog
            try:
                relay_index = await client.find_datastreams(
                    [(sub['provider_pubkey'], name)
                     for name, sub in hunting.items()])
                # Paid subscriptions skip freshness: the provider only
                # publishes to known subscribers, so the relay may have no
                # recent events even though the provider is alive. Connect
                # and announce so the provider learns about us again.
                fresh = await self._networkCheckFreshnessBatch(
                    client,
                    [m for m in relay_index.values()
                     if not int(hunting[m.stream_name].get(
                         'price_per_obs', 0) or 0) > 0])
            except Exception:
                if not await carries_another(relay_url):
                    await self._networkDisconnect(relay_url)
                continue

            # Check which of our wanted streams are on this relay and active
            found_any = False
            for stream_name in list(hunting.keys()):
                key = (hunting[stream_name]['provider_pubkey'], stream_name)
                metadata = relay_index.get(key)
                if not metadata:
                    continue
                if key in fresh and not fresh[key][1]:
                    continue
                # Found active — update DB, subscribe
                sub = hunting.pop(stream_name)
                found_any = True
                await asyncio.to_thread(
                    self.networkDB.update_relay,
                    stream_name, sub['provider_pubkey'], relay_url)
                # Refresh price from the provider's metadata
                discovered_price = getattr(metadata, 'price_per_obs', None)
                if discovered_price is not None:
                    await asyncio.to_thread(
                        self.networkDB.update_subscription_price,
                        stream_name, sub['provider_pubkey'],
                        discovered_price)
                try:
                    await client.subscribe_datastream(
                        stream_name, sub['provider_pubkey'],
                        payment_channel=(
                            self.market.payment_channel(
                                sub['provider_pubkey'], stream_name)
                            if self.market is not None else None))
                    logging.info(
                        f'Network: found {stream_name} active on '
                        f'{relay_url}', color='green')
                except Exception as e:
                    logging.warning(
                        f'Network: subscribe failed {stream_name}: {e}')

            if found_any:
                # Start listening for observations on this relay
                self._networkEnsureListener(relay_url)
                # Announce our publications to this relay
                await self._networkAnnouncePublications(relay_url)
            elif not await carries_another(relay_url):
                # Disconnect if this relay had nothing we needed
                await self._networkDisconnect(relay_url)

        # 5. Whatever's left in hunting wasn't found anywhere — mark stale
        for stream_name, sub in hunting.items():
            await asyncio.to_thread(
                self.networkDB.mark_stale,
                stream_name, sub['provider_pubkey'])
            logging.info(
                f'Network: {stream_name} stale everywhere, '
                f'recheck in 24h', color='yellow')

    @staticmethod
    def getUiPort() -> int:
        """Get UI port with priority: config file > environment variable > default (24601)"""
        existing_port = config.get().get('uiport')
        if existing_port is not None:
            return int(existing_port)
        else:
            port = int(os.environ.get('SATORI_UI_PORT', '24601'))
            config.add(data={'uiport': port})
            return port

    @property
    def walletOnlyMode(self) -> bool:
        return self.runMode == RunMode.wallet

    @property
    def rewardAddress(self) -> str:
        return self.configRewardAddress

    @property
    def network(self) -> str:
        return 'main' if self.env in ['prod', 'local', 'testprod'] else 'test'

    @property
    def wallet(self) -> EvrmoreWallet:
        return self.walletManager.wallet

    @property
    def alias(self) -> EvrmoreWallet:
        return self.walletManager.alias

    @property
    def holdingBalance(self) -> float:
        if self.alias.balance.amount > 0:
            self._holdingBalance = round(
                self.alias.balance.amount
                + (self.wallet.balance.amount if self.wallet is not None else 0),
                8)
        else:
            self._holdingBalance = self.getBalance()
        return self._holdingBalance

    def refreshBalance(self, threaded: bool = True, forAlias: bool = True, forWallet: bool = True):
        self.walletManager.connect()
        if forAlias and isinstance(self.alias, EvrmoreWallet):
            if threaded:
                threading.Thread(target=self.alias.get).start()
            else:
                self.alias.get()
        if forWallet and isinstance(self.wallet, EvrmoreWallet):
            if threaded:
                threading.Thread(target=self.wallet.get).start()
            else:
                self.wallet.get()
        return self.holdingBalance

    def refreshUnspents(self, threaded: bool = True, forAlias: bool = True, forWallet: bool = True):
        self.walletManager.connect()
        if forAlias and isinstance(self.alias, EvrmoreWallet):
            if threaded:
                threading.Thread(target=self.alias.getReadyToSend).start()
            else:
                self.alias.getReadyToSend()
        if forWallet and isinstance(self.wallet, EvrmoreWallet):
            if threaded:
                threading.Thread(target=self.wallet.getReadyToSend).start()
            else:
                self.wallet.getReadyToSend()
        return self._holdingBalance

    @property
    def holdingBalanceBase(self) -> float:
        """Get Satori from Base with 5-minute interval cache"""
        # TEMPORARY DISABLE
        return 0

    @property
    def ethaddressforward(self) -> str:
        eth_address = self.wallet.ethAddress
        if eth_address:
            return eth_address
        else:
            return ""

    def getWalletInfoFromFile(self) -> dict:
        """Read the wallet's address and pubkey from its file without decrypting.

        The address and pubkey are stored unencrypted in the wallet's file, so we can
        read them even when the wallet is locked.

        Returns:
            dict: {'address': str, 'pubkey': str} or empty dict if file doesn't exist
        """
        try:
            import yaml
            wallet_path = config.walletPath()
            if not os.path.exists(wallet_path):
                return {}

            with open(wallet_path, 'r') as f:
                wallet_data = yaml.safe_load(f)

            result = {}
            if wallet_data:
                # Address is under evr: section
                if 'evr' in wallet_data and 'address' in wallet_data['evr']:
                    result['address'] = wallet_data['evr']['address']
                # publicKey is at top level
                if 'publicKey' in wallet_data:
                    result['pubkey'] = wallet_data['publicKey']

            return result
        except Exception as e:
            logging.warning(f"Could not read wallet info from file: {e}")
            return {}

    def setupWalletManager(self):
        # Never auto-decrypt the global wallet - it should remain encrypted
        self.walletManager = WalletManager.create()

    def shutdownWallets(self):
        self.walletManager._electrumx = None
        self.walletManager._alias = None
        self.walletManager._wallet = None

    def closeWallet(self):
        self.walletManager.closeWallet()

    def openWallet(self, password: Union[str, None] = None, create: bool = False):
        return self.walletManager.openWallet(password=password, create=create)

    def getAlias(self, **kwargs):
        return self.walletManager.alias

    def getWallet(self, password: Union[str, None] = None, create: bool = False) -> Union[EvrmoreWallet, None]:
        return self.walletManager.openWallet(password=password, create=create)

    def electrumxCheck(self):
        return self.walletManager.isConnected()

    def collectAndSubmitPredictions(self):
        """Collect predictions from all models and submit in batch."""
        try:
            if not hasattr(self, 'aiengine') or self.aiengine is None:
                logging.warning("AI Engine not initialized, skipping prediction collection", color='yellow')
                return

            # Collect predictions from all models. Snapshot the registry (the
            # relay path inserts models from another thread) and skip relay
            # models -- their predictions are published to Nostr, not submitted
            # to central. Relay models never populate _pending_prediction, so
            # this is also belt-and-suspenders.
            predictions_collected = 0
            for stream_uuid, model in list(self.aiengine.streamModels.items()):
                if getattr(model, 'sink', 'central') != 'central':
                    continue
                if hasattr(model, '_pending_prediction') and model._pending_prediction:
                    # Queue prediction in engine
                    pred = model._pending_prediction
                    self.aiengine.queuePrediction(
                        stream_uuid=pred['stream_uuid'],
                        stream_name=pred['stream_name'],
                        value=pred['value'],
                        t1_value=pred.get('t1_value'),
                        observed_at=pred['observed_at'],
                        hash_val=pred['hash']
                    )
                    predictions_collected += 1
                    # Clear the pending prediction
                    del model._pending_prediction

            if predictions_collected > 0:
                logging.info(f"Collected {predictions_collected} predictions from models", color='cyan')
                # Submit all queued predictions in batch
                result = self.aiengine.flushPredictionQueue()
                if not result:
                    logging.warning("Failed to submit batch predictions", color='yellow')
                elif result.get('kept'):
                    logging.warning(f"Batch predictions submitted: {result['successful']}/{result['total_submitted']}, {result['kept']} kept for the next flush", color='yellow')
                else:
                    logging.info(f"✓ Batch predictions submitted: {result['successful']}/{result['total_submitted']}", color='green')
            else:
                logging.debug("No predictions ready to submit")

        except Exception as e:
            logging.error(f"Error collecting and submitting predictions: {e}", color='red')

    def logTrainingQueueStatus(self):
        """Log training queue statistics for monitoring."""
        try:
            if self.aiengine is None:
                return

            # Import the queue manager getter
            from satoriengine.veda.training.queue_manager import get_training_manager

            manager = get_training_manager()
            status = manager.get_queue_status()

            if status['worker_alive']:
                if status['current']:
                    logging.info(
                        f"Training Queue: {status['queued']} waiting, "
                        f"currently training: {status['current']}",
                        color='cyan')
                else:
                    logging.info(
                        f"Training Queue: {status['queued']} waiting, worker idle",
                        color='cyan')
            else:
                logging.warning("Training queue worker is not running!", color='yellow')

        except Exception as e:
            logging.error(f"Error logging training queue status: {e}", color='red')

    def pollObservationsForever(self):
        """
        Poll the central server for new observations.
        Initial delay: random (5-30 minutes) to distribute load.
        Subsequent polls: every 11 hours.
        Not while central's streams reach the neuron over relays
        (_networkCentralsOverRelays): it predicts them there, and a batch
        from here would take the places central counts. That is looked at
        every hour, so the poll is back within the hour when no relay answers.
        """
        import pandas as pd
        import random
        from satoriengine.data_helper import batch_to_stream_frames

        def pollForever():
            initial_delay = random.randint(60 * 5, 60 * 30)
            logging.info(f"First observation poll in {initial_delay / 60:.1f} minutes", color='blue')
            time.sleep(initial_delay)

            overRelays = False
            while True:
                try:
                    if not hasattr(self, 'server') or self.server is None:
                        logging.warning("Server not initialized, skipping observation poll", color='yellow')
                        time.sleep(60 * 60 * 11)
                        continue

                    if not hasattr(self, 'aiengine') or self.aiengine is None:
                        logging.warning("AI Engine not initialized, skipping observation poll", color='yellow')
                        time.sleep(60 * 60 * 11)
                        continue

                    if self._networkCentralsOverRelays():
                        if not overRelays:
                            logging.info(
                                "Central's streams arrive over relays: central is not polled for them",
                                color='blue')
                        overRelays = True
                        # checkinCheck restarts a neuron whose last poll is a
                        # day old; 0 is "not polling", which it leaves alone.
                        self.latestObservationTime = 0
                        time.sleep(60 * 60)
                        continue
                    if overRelays:
                        logging.info(
                            "Central's streams no longer arrive over relays: polling central again",
                            color='blue')
                    overRelays = False

                    storage = getattr(self.aiengine, 'storage', None)
                    observations = self.server.getObservationsBatch(storage=storage)

                    if observations is None or len(observations) == 0:
                        logging.info("No new observations available", color='blue')
                        time.sleep(60 * 60 * 11)
                        continue

                    logging.info(f"Received {len(observations)} observations from server", color='cyan')
                    self.latestObservationTime = time.time()

                    # Normalize + group into one DataFrame per stream.
                    # Timestamp parsed to float epoch exactly once here.
                    stream_frames = batch_to_stream_frames(observations)

                    observations_processed = 0
                    for stream_uuid, frame in stream_frames.items():
                        try:
                            stream = next(
                                (o.get('stream') for o in observations
                                 if o.get('stream_uuid') == stream_uuid), {})
                            stream_name = (stream or {}).get('name', 'unknown')
                            # As far ahead as its game says: central's list may
                            # come after the model.
                            horizon = self._networkGameRules(stream_name)['target_delay_seconds']

                            # Create StreamModel if it doesn't exist
                            if stream_uuid not in self.aiengine.streamModels:
                                try:
                                    from satoriengine.veda.engine import StreamModel
                                    sub_id = StreamId(
                                        source='central-lite',
                                        author='satori',
                                        stream=stream_name,
                                        target='')
                                    pub_id = StreamId(
                                        source='central-lite',
                                        author='satori',
                                        stream=f"{stream_name}_pred",
                                        target='')
                                    subscriptionStream = Stream(streamId=sub_id)
                                    self.aiengine.streamModels[stream_uuid] = StreamModel.createFromServer(
                                        streamUuid=stream_uuid,
                                        predictionStreamUuid=pub_id.uuid,
                                        server=self.server,
                                        subscriptionStream=subscriptionStream,
                                        storage=self.aiengine.storage,
                                        horizonSeconds=horizon)
                                    self.aiengine.streamModels[stream_uuid].chooseAdapter(inplace=True)
                                    try:
                                        self.aiengine.streamModels[stream_uuid].run_forever()
                                    except Exception as e:
                                        logging.error(f"Failed to start training thread for {stream_name}: {e}", color='red')
                                except Exception as e:
                                    logging.error(f"Failed to create model for {stream_name}: {e}", color='red')
                                    import traceback
                                    logging.error(traceback.format_exc())
                                    continue

                            # Convert epoch -> datetime64 once per stream, pass to engine.
                            if stream_uuid in self.aiengine.streamModels:
                                engine_frame = pd.DataFrame({
                                    'date_time': pd.to_datetime(frame['epoch'], unit='s', utc=True),
                                    'value': frame['value'].values,
                                    'id': frame['id'].values,
                                })
                                try:
                                    self.aiengine.streamModels[stream_uuid].horizonSeconds = horizon
                                    self.aiengine.streamModels[stream_uuid].onDataReceived(engine_frame)
                                    observations_processed += 1
                                except Exception as e:
                                    logging.error(f"Error passing data to engine for {stream_name}: {e}", color='red')

                        except Exception as e:
                            logging.error(f"Error processing stream {stream_uuid}: {e}", color='red')

                    logging.info(f"✓ Processed {observations_processed}/{len(stream_frames)} streams", color='cyan')
                    self.collectAndSubmitPredictions()
                    self.logTrainingQueueStatus()

                except Exception as e:
                    logging.error(f"Error polling observations: {e}", color='red')

                time.sleep(60 * 60 * 11)

        self.pollObservationsThread = threading.Thread(
            target=pollForever,
            daemon=True)
        self.pollObservationsThread.start()

    def checkinCheck(self):
        """Every 6 hours: restart a neuron whose poll of central has brought
        nothing for a day. Central being unreachable is no reason to restart:
        a restart does not bring central back, and it costs the relay
        connections, the hosted relay and what waits to be sent, which all
        work without central."""
        while True:
            time.sleep(60 * 60 * 6)
            current_time = time.time()
            if self.latestObservationTime and (current_time - self.latestObservationTime > 60*60*24):
                logging.warning("No observations in 24 hours, restarting", print=True)
                self.triggerRestart()

    def networkIsTest(self, network: str = None) -> bool:
        return network.lower().strip() in ("testnet", "test", "ravencoin", "rvn")

    def start(self):
        """start the satori engine."""
        if self.ranOnce:
            time.sleep(60 * 60)
        self.ranOnce = True
        if self.env == 'prod' and self.serverConnectedRecently():
            last_checkin = config.get().get('server checkin')
            elapsed_minutes = (time.time() - last_checkin) / 60
            wait_minutes = max(0, 10 - elapsed_minutes)
            if wait_minutes > 0:
                logging.info(f"Server connected recently, waiting {wait_minutes:.1f} minutes")
                time.sleep(wait_minutes * 60)
        self.recordServerConnection()
        if self.walletOnlyMode:
            self.createServerConn()
            self.authWithCentral()
            self.setRewardAddress(globally=True)  # Sync reward address with server
            logging.info("in WALLETONLYMODE")
            startWebUI(self, port=self.uiPort)  # Start web UI after sync
            return
        self.createServerConn()
        self.authWithCentral()
        self.setRewardAddress(globally=True)  # Sync reward address with server
        # Build the engine before relay listeners start so a relay observation
        # can never reach _networkRunEngine before self.aiengine exists.
        self.ensureEngine()
        self.startNetworkClient()
        self.localRelay.ensure_state_async()
        self.spawnEngine()
        startWebUI(self, port=self.uiPort)  # Start web UI after sync

    def startWalletOnly(self):
        """start the satori engine."""
        logging.info("running in walletOnly mode", color="blue")
        self.createServerConn()
        return

    def startWorker(self):
        """start the satori engine."""
        logging.info("running in worker mode", color="blue")
        if self.env == 'prod' and self.serverConnectedRecently():
            last_checkin = config.get().get('server checkin')
            elapsed_minutes = (time.time() - last_checkin) / 60
            wait_minutes = max(0, 10 - elapsed_minutes)
            if wait_minutes > 0:
                logging.info(f"Server connected recently, waiting {wait_minutes:.1f} minutes")
                time.sleep(wait_minutes * 60)
        self.recordServerConnection()
        self.createServerConn()
        self.authWithCentral()
        self.setRewardAddress(globally=True)  # Sync reward address with server
        # Build the engine before relay listeners start (see start()).
        self.ensureEngine()
        self.startNetworkClient()
        self.localRelay.ensure_state_async()
        self.spawnEngine()
        startWebUI(self, port=self.uiPort)  # Start web UI after sync
        threading.Event().wait()

    def serverConnectedRecently(self, threshold_minutes: int = 10) -> bool:
        """Check if server was connected to recently without side effects."""
        last_checkin = config.get().get('server checkin')
        if last_checkin is None:
            return False
        elapsed_seconds = time.time() - last_checkin
        return elapsed_seconds < (threshold_minutes * 60)

    def recordServerConnection(self) -> None:
        """Record the current time as the last server connection time."""
        config.add(data={'server checkin': time.time()})

    def createServerConn(self):
        # logging.debug(self.urlServer, color="teal")
        self.server = SatoriServerClient(self.alias)

    def authWithCentral(self):
        """Register the peer with central. Central being unreachable does not
        hold the start (relays, the engine and the pages work without it):
        the registration is then tried again in the background until central
        takes it, so a neuron started during an outage is not unknown to
        central until its next restart. So too a wallet's link refused for
        want of the alias's proof."""
        if not self._registerBoth():
            self.registerAgain()

    def _registerBoth(self) -> bool:
        """The neuron's registration: the alias, then always a separate on-chain
        one, so central's pick for the contract stays on it. False when asking
        again mends what came back of either."""
        taken = self._registerWithCentral()
        return self._registerOnchainWithCentral() and taken

    def _registerWithCentral(self) -> bool:
        """One register of the alias. False when asking again mends what came back."""
        try:
            # Register the alias, with the wallet's link once there is
            # one (made when the wallet is unlocked, kept beside the keys)
            registration = dict(
                walletLink=readWalletLink(),
                nostrPubkey=self.nostrPubkey,
                version=VERSION)
            try:        # with the secret, satorilib proves the Nostr key to central
                answer = self.server.checkin(**registration, nostrSecret=self.nostrSecret)
            except TypeError:       # a satorilib from before the proof
                answer = self.server.checkin(**registration)
        except Exception as e:
            logging.warning(f"connecting to central err: {e}")
            return False
        registered = answer.get('registered', True)
        again = answer.get('retry', not registered)     # a satorilib from before 'retry': as it did
        if registered:
            self.linkedWalletAddress = answer.get('walletAddress')
            logging.info("authenticated with central-lite", color="green")
        if not again and (not registered or answer.get('walletLinkError')):
            logging.error("asking central again would not mend its refusal: not trying again", color="red")
        return not again

    def _registerOnchainWithCentral(self) -> bool:
        """A separate on-chain alias's register, to follow the alias's: checkin
        reports the alias for the contract too, and central takes the one
        reported last. False when asking again mends what came back."""
        try:
            from web.routes import register_separate_onchain_alias, retry_mends
            answer = register_separate_onchain_alias(
                self.server.url, self.walletManager, self.nostrPubkey, self.nostrSecret)
            if answer is None:      # no separate one
                return True
            again = retry_mends(answer)
        except Exception as e:
            # by its type alone: the error's text may quote a key
            logging.warning(f"the on-chain alias was not registered: {type(e).__name__}")
            return False
        if answer.get('error'):
            logging.warning(f"the on-chain alias was not registered: {answer['error']}")
        if not again and (answer.get('error') or answer.get('wallet_link_error')):
            logging.error("asking central again would not mend its refusal of the on-chain alias: "
                          "not trying again", color="red")
        return not again

    def registerAgain(self) -> None:
        """Have central asked again until it answers linked or a refusal no retry
        mends: on one thread, the first try a minute on."""
        with self._registerLock:
            if self._registerThread is not None:
                self._registerAsked.set()   # a new reason: it counts from now
                return
            self._registerAsked.clear()
            self._registerThread = threading.Thread(
                target=self._registerUntilTaken, daemon=True)
            self._registerThread.start()

    def _registerUntilTaken(self) -> None:
        wait = 60
        while True:
            logging.warning(f"central has not taken all of the registration, trying again in {int(wait)} s")
            if self._registerAsked.wait(wait):      # asked anew: from a minute again
                self._registerAsked.clear()
                wait = 60
                continue
            taken = self._registerBoth()
            with self._registerLock:
                if taken and not self._registerAsked.is_set():
                    self._registerThread = None
                    return
            wait = min(wait * 1.5, 60 * 60 * 6)

    def getBalance(self, currency: str = 'currency') -> float:
        return self.balances.get(currency, 0)

    def setRewardAddress(
        self,
        address: Union[str, None] = None,
        globally: bool = False
    ) -> tuple[bool, str]:
        """
        Set the reward address at central, or sync the local copy with it.

        The reward address is a Base address and central is its source.

        Args:
            address: A Base 0x address to set (any case, or correctly
                checksummed). It is posted to central checksummed and kept
                locally only once central accepts it. None syncs instead: the
                local copy becomes what central answers (the Base address
                rewards are paid at, or none). An old non-0x local value is
                dropped, never re-posted.
            globally: Kept for callers; setting always goes through central.

        Returns:
            (True, '') on success, else (False, a plain reason).
        """
        if address is not None:
            base = _baseAddress(address)
            if base is None:
                return False, 'Invalid Base address: 0x and 40 hex digits, all one case or correctly checksummed.'
            if getattr(self, 'server', None) is None:
                return False, 'Not connected to central.'
            ok, text = self.server.setRewardAddress(address=base)
            if not ok:
                return False, _centralReason(text) or 'Central did not accept the reward address.'
            self._keepRewardAddress(base)
            logging.info(f"Updated server reward address: {base[:8]}...", color="green")
            return True, ''
        self.configRewardAddress = _baseAddress(config.get().get('reward address')) or ''
        if getattr(self, 'server', None) is None:
            return False, 'Not connected to central.'
        try:
            serverAddress = self.server.mineToAddressStatus()
        except Exception as e:
            logging.debug(f"Could not sync reward address with server: {e}")
            serverAddress = None
        if serverAddress is None:
            return False, 'Could not reach central.'
        self._keepRewardAddress(_baseAddress(serverAddress) or '')
        return True, ''

    def _keepRewardAddress(self, address: str):
        self.configRewardAddress = address
        if config.get().get('reward address') != address:
            config.add(data={'reward address': address})

    @staticmethod
    def predictionStreams(streams: list[Stream]):
        """filter down to prediciton publications"""
        return [s for s in streams if s.predicting is not None]

    @staticmethod
    def oracleStreams(streams: list[Stream]):
        """filter down to prediciton publications"""
        return [s for s in streams if s.predicting is None]

    def ensureEngine(self) -> Union[Engine, None]:
        """Construct the AI Engine if it does not exist yet (idempotent, thread-safe).

        One Engine instance backs BOTH the relay and central prediction paths,
        holding every StreamModel in a single registry, which starts empty: a
        stream's model is made as its values come (pollObservationsForever,
        _networkRunEngine). The relay path needs it before relay observations
        arrive. Call this after createServerConn() so it has a live server.
        """
        if self.aiengine is not None:
            return self.aiengine
        with self._engineLock:
            if self.aiengine is not None:
                return self.aiengine
            try:
                self.aiengine = Engine.createFromNeuron(server=self.server)
                logging.info("AI Engine created", color="green")
            except Exception as e:
                logging.error(f"Failed to create AI Engine: {e}")
        return self.aiengine

    def spawnEngine(self):
        """Start the AI Engine's central path: polling central for observations.

        The Engine object itself is created by ensureEngine() (called earlier so
        the relay path has it available).
        """
        if self.ensureEngine() is None:
            logging.warning("Engine unavailable, skipping central Engine spawn")
            return
        try:
            self.pollObservationsForever()
            logging.info("AI Engine spawned successfully", color="green")
        except Exception as e:
            logging.error(f"Failed to spawn AI Engine: {e}")

    def triggerRestart(self, return_code=1):
        os._exit(return_code)

    def emergencyRestart(self):
        import time
        logging.warning("restarting in 10 minutes", print=True)
        time.sleep(60 * 10)
        self.triggerRestart()

    def restartEverythingPeriodic(self):
        import random
        restartTime = time.time() + config.get().get(
            "restartTime", random.randint(60 * 60 * 21, 60 * 60 * 24)
        )
        while True:
            if time.time() > restartTime:
                self.triggerRestart()
            time.sleep(random.randint(60 * 60, 60 * 60 * 4))


def startWebUI(startupDag: StartupDag, host: str = '0.0.0.0', port: int = 24601):
    """Start the Flask web UI in a background thread, over HTTPS with the
    neuron's own certificate unless the config says `ui https: false` (for a
    neuron behind a proxy of its own that does the HTTPS)."""
    try:
        from web.app import create_app
        from web.routes import set_wallet_manager, set_startup
        from web import tls

        app = create_app()

        # Connect wallet and startup to web routes
        set_wallet_manager(startupDag.walletManager)
        set_startup(startupDag)  # Set startup immediately - initialization is complete

        cert = None
        if config.get().get('ui https', True) is not False:
            try:
                cert = tls.certificate(config.root('config'))
                app.config['SESSION_COOKIE_SECURE'] = True
            except Exception as e:
                logging.warning(
                    f"Web UI: no HTTPS certificate ({e}), so it is served over plain HTTP")

        def run_flask():
            # Suppress Flask/werkzeug logging
            import logging as stdlib_logging
            werkzeug_logger = stdlib_logging.getLogger('werkzeug')
            werkzeug_logger.setLevel(stdlib_logging.ERROR)
            # Use werkzeug server (not for production, but fine for local use)
            if cert:
                tls.Server(host, port, app, *cert).serve_forever()
            else:
                app.run(host=host, port=port, debug=False, use_reloader=False)

        web_thread = threading.Thread(target=run_flask, daemon=True)
        web_thread.start()
        if cert:
            logging.info(
                f"Web UI started at https://localhost:{port} (its certificate's "
                f"SHA-256 fingerprint: {tls.fingerprint(cert[0])})", color="green")
        else:
            logging.info(f"Web UI started at http://{host}:{port}", color="green")
        return web_thread
    except ImportError as e:
        logging.warning(f"Web UI not available: {e}")
        return None
    except Exception as e:
        logging.error(f"Failed to start Web UI: {e}")
        return None


def getStart() -> Union[StartupDag, None]:
    """Get the singleton instance of StartupDag.

    Returns:
        The singleton StartupDag instance if it exists, None otherwise.
    """
    return StartupDag._instances.get(StartupDag, None)


if __name__ == "__main__":
    logging.info("Starting Satori Node", color="green")

    # Web UI will be started after initialization completes
    # (called from start() or startWorker() methods after reward address sync)
    startup = StartupDag.create(env=os.environ.get('SATORI_ENV', 'prod'), runMode='worker')

    threading.Event().wait()
