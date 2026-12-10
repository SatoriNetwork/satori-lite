from typing import Union, Optional
import math
import os
import random
import re
import time
import json
import asyncio
import threading
import hashlib
import yaml
from satorilib.concepts.structs import StreamId, Stream
from satorilib.wallet import EvrmoreWallet
from satorilib.server import SatoriServerClient
from satorineuron import logging
from satorineuron import config
from satorineuron import VERSION
from satorineuron.relay_manager import LocalRelayManager
from satorineuron.relay_watch import RelayWatch
from satorineuron.init.wallet import WalletManager, readWalletLink
from satorineuron.structs.start import RunMode, StartupDagStruct
# from satorilib.utils.ip import getPublicIpv4UsingCurl  # Removed - not needed
from satoriengine.veda.engine import Engine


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


class SingletonMeta(type):
    _instances = {}

    def __call__(cls, *args, **kwargs):
        if cls not in cls._instances:
            cls._instances[cls] = super(SingletonMeta, cls).__call__(*args, **kwargs)
        return cls._instances[cls]


class StartupDag(StartupDagStruct, metaclass=SingletonMeta):
    """a DAG of startup tasks."""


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
        self.publications: list[Stream] = []  # Keep for engine
        self.subscriptions: list[Stream] = []  # Keep for engine
        # the wallet's Base address the Satori Network pays (its register answer)
        self.linkedWalletAddress: Optional[str] = None
        self.nostrPubkey: Optional[str] = self._initNostrKeys()
        self.localRelay = LocalRelayManager(self)
        self._networkClients: dict = {}  # relay_url -> SatoriNostr client
        self._networkSubscribed: dict = {}  # relay_url -> set of (stream_name, provider_pubkey)
        self._networkRecentSeqs: dict = {}  # (stream_name, provider_pubkey) -> seqs of the values last taken
        self._networkPlan: dict = {}  # central's relay plan for this neuron: relays (in order), keep, publisher
        self._centralStreamUuids: dict = {}  # stream name -> central's uuid of it (_backfillCentralHistory)
        self._networkExplored: Optional[dict] = None  # what is known of central's streams as inputs (_networkExploreOnce)
        self._networkInputs: set = set()  # names of central's streams followed as inputs alone
        self._networkHeld: list = []  # the relays of the plan this neuron holds now
        self._networkWatch = RelayWatch()  # what each held relay delivered, and which to leave
        self._networkUnsent: dict = {}  # stream_name -> (observation, metadata) no relay took yet
        self._networkListeners: dict = {}  # relay_url -> asyncio.Task
        self._baseNoGame: dict = {}  # base stream_id -> last time it had no game
        self._basePredictThread = None
        self._channelListeners: dict = {}  # relay_url -> asyncio.Task
        self._channelOpenListeners: dict = {}  # relay_url -> asyncio.Task
        self._channelSettlementListeners: dict = {}  # relay_url -> asyncio.Task
        self._channelTombstoneListeners: dict = {}  # relay_url -> asyncio.Task
        self._predictionListeners: dict = {}  # relay_url -> asyncio.Task
        self._accessRequestListeners: dict = {}  # relay_url -> asyncio.Task
        self._settledChannels: set = set()  # p2sh addresses settled this session (race guard)
        self._marketListeners: dict = {}  # relay_url -> asyncio.Task (paid-stream subscriptions + payments)
        self.market = None  # satorineuron.market.Market, on the network loop
        self._mundoCache: dict = {}        # p2sh_address -> {signed_hex, incomplete_hex, ...} (Fix J)
        self._dataSourceTasks: dict = {}  # stream_name -> (asyncio.Task, cadence)
        self._networkFirstRun: bool = True
        self.networkStreams: list = []  # All discovered streams across relays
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

    def _initNostrKeys(self) -> Optional[str]:
        """Load or generate Nostr keypair, store in nostr.yaml.

        Returns the 64-char lowercase hex public key, or None on failure.
        """
        nostrPath = config.keysPath('nostr.yaml')
        try:
            if os.path.exists(nostrPath):
                with open(nostrPath, 'r') as f:
                    data = yaml.safe_load(f)
                if data and data.get('pubkey_hex'):
                    pubkey = data['pubkey_hex'].lower()
                    logging.info(f'loaded Nostr pubkey: {pubkey[:16]}...', color='green')
                    return pubkey
            # Generate new keypair
            from nostr_sdk import Keys
            keys = Keys.generate()
            pubkey = keys.public_key().to_hex().lower()
            secret = keys.secret_key().to_hex().lower()
            os.makedirs(os.path.dirname(nostrPath), exist_ok=True)
            with open(nostrPath, 'w') as f:
                yaml.dump({
                    'pubkey_hex': pubkey,
                    'secret_hex': secret,
                }, f, default_flow_style=False)
            logging.info(f'generated Nostr keypair, pubkey: {pubkey[:16]}...', color='green')
            return pubkey
        except Exception as e:
            logging.error(f'failed to init Nostr keys: {e}')
            return None

    def _initNetworkDB(self):
        """Initialize the local network subscriptions database."""
        from satorineuron.network_db import NetworkDB
        db_path = os.path.join(config.dataPath(), 'network.db')
        return NetworkDB(db_path)

    def startNetworkClient(self):
        """Start the network reconciliation thread.

        Reads Nostr secret key, then starts a background thread that
        manages relay connections and stream subscriptions.
        """
        if not self.nostrPubkey:
            logging.info('Network client not started: missing keys', color='yellow')
            return
        nostrPath = config.keysPath('nostr.yaml')
        try:
            with open(nostrPath, 'r') as f:
                data = yaml.safe_load(f)
            secret_hex = data.get('secret_hex', '')
        except Exception as e:
            logging.error(f'Cannot read Nostr secret key: {e}')
            return
        if not secret_hex:
            logging.error('Nostr secret key is empty')
            return
        self._networkSecretHex = secret_hex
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
        2. Ensure relay connections exist for active publications
        3. The paid-stream market's pass (settle daily, withdraw refunds)
        4. Check channel expiries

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
        self._networkWatch = RelayWatch()
        self._networkPlanLock = asyncio.Lock()
        self._networkListeners.clear()
        self._channelListeners.clear()
        self._channelOpenListeners.clear()
        self._channelSettlementListeners.clear()
        self._channelTombstoneListeners.clear()
        self._predictionListeners.clear()
        self._accessRequestListeners.clear()
        self._marketListeners.clear()
        self._settledChannels.clear()
        self._networkSubscribed.clear()
        for _sn, (task, _cad) in list(self._dataSourceTasks.items()):
            task.cancel()
        self._dataSourceTasks.clear()
        self._networkFirstRun = True

        try:
            self.market = await asyncio.to_thread(self._networkCreateMarket)
            await self.market.load()
        except Exception as e:
            self.market = None
            logging.error(f'Network: paid-stream market not started: {e}')

        fetch_task = None
        watch_task = None
        explore_task = None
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
                    await self._networkRefreshFollowed()
                except Exception as e:
                    logging.error(f'Network follow refresh error: {e}')
                try:
                    await self._networkEnsurePublisherConnections(SatoriNostrConfig)
                except Exception as e:
                    logging.error(f'Network publisher connect error: {e}')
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
                if self.market is not None:
                    await self.market.pass_()
                # Start the data source manager after the first reconcile
                # cycle so publisher relay connections exist before the
                # first fetch attempts to publish.
                if fetch_task is None or fetch_task.done():
                    fetch_task = asyncio.create_task(
                        self._networkDataSourceManager())
                try:
                    await self._channelExpiryCheck()
                except Exception as e:
                    logging.error(f'Channel expiry check error: {e}')
                # Daily, and whenever the relays that answer change: a relay
                # added since the last list is how central finds it.
                connected = await self._networkConnectedRelays()
                if (time.monotonic() >= next_relay_publish_at
                        or set(connected) != published_relays):
                    try:
                        await self._networkPublishRelayList(connected)
                        published_relays = set(connected)
                    except Exception as e:
                        logging.error(f'NIP-65 relay list publish error: {e}')
                    next_relay_publish_at = time.monotonic() + 86400
                # Not exactly an hour: neurons that started together drift
                # apart, so they do not all return to a relay in one moment.
                await asyncio.sleep(3600 + random.uniform(0, 300))
        finally:
            for task in (fetch_task, watch_task, explore_task):
                if task is not None and not task.done():
                    task.cancel()
                    try:
                        await task
                    except BaseException:
                        pass
            for _sn, (task, _cad) in list(self._dataSourceTasks.items()):
                task.cancel()
            self._dataSourceTasks.clear()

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
        day, prime 11-30), all when central gives no count. Not one the user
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
        which of them is the neuron's own choice (prime, 11-29;
        _networkChooseStreams). Each chosen is subscribed with its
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
            if not await asyncio.to_thread(db.is_predicting, name, publisher):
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
                await asyncio.to_thread(db.remove_publication, name + '_pred')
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
        new = relay_url not in self._networkClients
        client = await self._networkConnect(relay_url, ConfigClass)
        if not client:
            return False
        if new:
            await self._networkAnnouncePublications(relay_url)
            if await asyncio.to_thread(self.networkDB.get_active_publications):
                self._networkEnsurePredictionListener(relay_url)
                self._networkEnsureAccessRequestListener(relay_url)
        try:
            return bool(await client.is_connected())
        except Exception:
            return False

    async def _networkHoldPlan(self, ConfigClass) -> None:
        """Hold the first `keep` relays of central's list that answer.

        Central lists the healthy relays first, in this neuron's own order,
        so taking them from the top spreads the neurons over the relays. A
        relay that does not answer is passed over for the next one. This
        hourly pass is also when a neuron returns to a relay it had left.
        """
        held = []
        for relay_url in self._networkPlanRelays():
            if len(held) >= self._networkPlanKeep():
                break
            if await self._networkTake(relay_url, ConfigClass):
                held.append(relay_url)
        if held != self._networkHeld and (held or self._networkHeld):
            logging.info(
                f"Network: holding {', '.join(held) or 'no relay'} "
                f"of central's list", color='green')
        for relay_url in set(self._networkHeld) - set(held):
            self._networkWatch.forget(relay_url)
        self._networkWatch.let_go.clear()  # central's order decides again
        self._networkHeld = held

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
            return
        watch = self._networkWatch
        for relay_url in list(self._networkHeld):
            client = self._networkClients.get(relay_url)
            try:
                connected = bool(client) and await client.is_connected()
            except Exception:
                connected = False
            if not connected:
                reason = 'does not answer'
            elif watch.behind(relay_url, self._networkHeld):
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
            # Hosts need prediction + access-request listeners on every
            # relay where they publish, even when the reconcile loop
            # (subscription path) never touches that relay.
            if relay_url in self._networkClients:
                self._networkEnsurePredictionListener(relay_url)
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

    async def _networkConnect(self, relay_url: str, ConfigClass):
        """Connect to a relay if not already connected. Returns client or None."""
        from satorilib.satori_nostr import SatoriNostr
        if relay_url in self._networkClients:
            return self._networkClients[relay_url]
        try:
            # follow_public off: the connection asks the relay for nothing
            # public until it is told which streams, so it never pulls the
            # relay's whole observation firehose, not even for a moment.
            cfg = ConfigClass(
                keys=self._networkSecretHex,
                relay_urls=[relay_url],
                follow_public=False)
            client = SatoriNostr(cfg)
            await client.start()
            try:
                await client.set_followed_streams(
                    *await self._networkFollowed())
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
            # Start channel-related listeners immediately on connect — they
            # must run for pure publishers (no stream subscriptions) too, so
            # senders can receive settlement/tombstone notifications from
            # receivers who claim their channels.
            self._networkEnsureChannelListener(relay_url)
            self._networkEnsureChannelOpenListener(relay_url)
            self._networkEnsureSettlementListener(relay_url)
            self._networkEnsureTombstoneListener(relay_url)
            self._networkEnsureMarketListener(relay_url)
            obs_task = self._networkListeners.get(relay_url)
            if not (obs_task and not obs_task.done()):
                self._networkListeners[relay_url] = asyncio.ensure_future(
                    self._networkListen(relay_url))
            asyncio.ensure_future(
                self._channelPublishStaleTombstones(relay_url))
            return client
        except Exception as e:
            logging.warning(f'Network: failed to connect to {relay_url}: {e}')
            return None

    async def _networkFollowed(self) -> tuple:
        """The public events we need from a relay: the streams we subscribe
        to, as (provider pubkey, stream name), so a relay sends those and
        not every stream of their provider; and the receivers of channels we
        fund (their commitment tombstones)."""
        subs = await asyncio.to_thread(self.networkDB.get_active)
        channels = await asyncio.to_thread(
            self.networkDB.get_channels_as_sender)
        streams = {(s['provider_pubkey'], s['stream_name']) for s in subs}
        # And central's streams a model takes as an input (_networkExploreOnce).
        publisher = (self._networkPlan or {}).get('publisher')
        if publisher:
            streams |= {(publisher, name) for name in self._networkInputs}
        streams = sorted(streams)
        receivers = sorted({c['receiver_nostr_pubkey'] for c in channels
                            if c.get('receiver_nostr_pubkey')})
        return streams, receivers

    async def _networkRefreshFollowed(self) -> None:
        """Push the current followed streams to every connected relay."""
        followed = await self._networkFollowed()
        for relay_url, client in list(self._networkClients.items()):
            try:
                await client.set_followed_streams(*followed)
            except Exception as e:
                logging.warning(
                    f'Network: follow update failed on {relay_url}: {e}')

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

    async def _channelPublishStaleTombstones(self, relay_url: str) -> None:
        """On reconnect, tombstone relay commitments whose UTXO is outdated.

        If a prior session claimed a channel but was killed before publishing
        the tombstone, the relay retains the stale commitment event. We detect
        this by comparing each stored pending_commitment's UTXO against the
        channel's current funding_txid (which was updated by the claim). A
        mismatch means the commitment is stale: clear it from the DB and publish
        a tombstone so the relay drops it and won't replay it again.
        """
        client = self._networkClients.get(relay_url)
        if not client:
            return
        try:
            channels = await asyncio.to_thread(
                self.networkDB.get_channels_as_receiver)
            for channel in channels:
                prior_json = channel.get('pending_commitment')
                if not prior_json:
                    continue
                try:
                    from satorilib.satori_nostr.models import ChannelCommitment
                    prior = ChannelCommitment.from_json(prior_json)
                    raw = bytes.fromhex(prior.partial_tx_hex)
                    commitment_txid = raw[5:37][::-1].hex()
                    if commitment_txid == channel['funding_txid']:
                        continue
                    p2sh = channel['p2sh_address']
                    logging.warning(
                        f'Channel: stale commitment detected for {p2sh} on '
                        f'reconnect — clearing DB and tombstoning relay '
                        f'({commitment_txid[:12]}… != {channel["funding_txid"][:12]}…)',
                        color='yellow')
                    await asyncio.to_thread(
                        self.networkDB.clear_pending_commitment, p2sh)
                    await client.remove_commitment(p2sh)
                except Exception as e:
                    logging.warning(
                        f'Channel: stale tombstone check failed for '
                        f'{channel.get("p2sh_address", "?")}: {e}')
        except Exception as e:
            logging.warning(
                f'Channel: stale tombstone scan failed on {relay_url}: {e}')

    async def _networkDisconnect(self, relay_url: str):
        """Disconnect from a relay and cancel its listeners."""
        task = self._networkListeners.pop(relay_url, None)
        if task and not task.done():
            task.cancel()
        ctask = self._channelListeners.pop(relay_url, None)
        if ctask and not ctask.done():
            ctask.cancel()
        otask = self._channelOpenListeners.pop(relay_url, None)
        if otask and not otask.done():
            otask.cancel()
        stask = self._channelSettlementListeners.pop(relay_url, None)
        if stask and not stask.done():
            stask.cancel()
        ttask = self._channelTombstoneListeners.pop(relay_url, None)
        if ttask and not ttask.done():
            ttask.cancel()
        ptask = self._predictionListeners.pop(relay_url, None)
        if ptask and not ptask.done():
            ptask.cancel()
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
            del self._networkClients[relay_url]
            self._networkSubscribed.pop(relay_url, None)
            logging.info(f'Network: disconnected from {relay_url}', color='yellow')

    async def _networkProcessObservation(self, obs):
        """Save an observation to DB and run engine if predicting.

        This is the single processing path for all observations, whether
        received live from a relay listener or fetched during discovery.
        """
        obs_json = (obs.observation.to_json()
                    if obs.observation else None)
        # Bridge streams carry the on-chain round inside the value object; it
        # is the idempotency key that survives republishes (see
        # save_observation). Ordinary scalar streams have none, so this stays
        # None for them.
        round_num = None
        if obs.observation and isinstance(obs.observation.value, dict):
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
            if predicting and not await asyncio.to_thread(
                    self._networkPredictionDue, obs.stream_name, obs.nostr_pubkey):
                # One of central's streams predicted today already: the value
                # still feeds the model, with no forecast.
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
            # Score bounty predictions and pay predictors if we host one
            await self._bountyScoreAndPay(
                stream_name=obs.stream_name,
                provider_pubkey=obs.nostr_pubkey,
                seq_num=obs.observation.seq_num,
                raw_value=obs.observation.value,
            )

    async def _bountyScoreAndPay(
        self,
        stream_name: str,
        provider_pubkey: str,
        seq_num: int,
        raw_value,
    ) -> None:
        """Score predictions and pay winners when an observation arrives (host side).

        Only runs if this node is the host of an active bounty for the stream.
        Delegates scoring logic to bounty_scoring.compute_payouts(), then
        calls _bountyPayPredictor for each non-zero payout.

        raw_value is the observation value as-is; the cast to float happens
        only after the bounty-host gate, so non-numeric streams do not
        crash the observation pipeline.
        """
        try:
            bounty = await asyncio.to_thread(
                self.networkDB.get_bounty,
                stream_name, provider_pubkey, self.nostrPubkey)
            if not bounty or not bounty.get('active'):
                return

            # Dedup: skip if we've already scored this seq_num
            already_scored = await asyncio.to_thread(
                self.networkDB.is_seq_already_scored,
                stream_name, provider_pubkey, seq_num)
            if already_scored:
                return

            observed_value = self._numericObservationValue(raw_value)
            if observed_value is None:
                logging.warning(
                    f'Bounty: skipping score for {stream_name} seq={seq_num} '
                    f'— non-numeric observation value')
                return

            predictions = await asyncio.to_thread(
                self.networkDB.get_bounty_predictions,
                stream_name, provider_pubkey, seq_num)
            if not predictions:
                return

            # Fetch observation timestamps so scoring modules can enforce
            # timing windows (e.g. disqualify predictions submitted too
            # close to the observation they're predicting).
            #
            # For horizon > 1 (step-ahead predictions), the relevant
            # submission window starts at the trigger observation
            # (seq_num - horizon), not the immediately preceding one.
            # The window runs from the trigger to the target observation,
            # so the 90% late-cutoff scales naturally with horizon.
            horizon = bounty.get('horizon', 1)
            cur_obs = await asyncio.to_thread(
                self.networkDB.get_observation_by_seq,
                stream_name, provider_pubkey, seq_num)
            observed_at = (cur_obs or {}).get('observed_at', 0)
            trigger_seq = seq_num - horizon
            trigger_obs = None
            if trigger_seq >= 1:
                trigger_obs = await asyncio.to_thread(
                    self.networkDB.get_observation_by_seq,
                    stream_name, provider_pubkey, trigger_seq)
            prev_observed_at = (trigger_obs or {}).get('observed_at', 0)

            from satorineuron.bounty_scoring import compute_payouts
            payouts = await asyncio.to_thread(
                compute_payouts, bounty, predictions, observed_value,
                observed_at, prev_observed_at)

            # Index predictions by pubkey so we can look up the alias pubkey
            preds_by_pubkey = {
                row['predictor_pubkey']: row for row in predictions}

            for pubkey, sats in payouts.items():
                row = preds_by_pubkey.get(pubkey)
                alias_pubkey = (row or {}).get('predictor_alias_pubkey')
                await self._bountyPayPredictor(
                    pubkey, alias_pubkey, sats,
                    stream_name, provider_pubkey, seq_num)
        except Exception as e:
            logging.warning(f'Bounty: score-and-pay failed: {e}')

    async def _bountyPayPredictor(
        self,
        predictor_nostr_pubkey: str,
        predictor_alias_pubkey: Optional[str],
        sats: int,
        stream_name: str,
        provider_pubkey: str,
        seq_num: int,
    ) -> None:
        """Score and pay a predictor for a bounty (host side).

        Always records the payment obligation in the DB (for leaderboard /
        accountability) even if the actual channel payment fails.  The channel
        payment is best-effort — the alias's balance or network issues should not
        prevent scoring results from being persisted.
        """
        import time as _time
        # Always record the scoring result first
        try:
            await asyncio.to_thread(
                self.networkDB.record_bounty_payment,
                stream_name,
                provider_pubkey,
                predictor_nostr_pubkey,
                seq_num,
                sats,
                int(_time.time()),
            )
            logging.info(
                f'Bounty: scored {sats} sats for '
                f'{predictor_nostr_pubkey[:12]}… seq={seq_num}',
                color='green')
        except Exception as e:
            logging.warning(
                f'Bounty: failed to record payment for '
                f'{predictor_nostr_pubkey[:12]}…: {e}')
            return

        # Now attempt the actual channel payment (best-effort)
        if not predictor_alias_pubkey:
            logging.warning(
                f'Bounty: no alias pubkey for predictor '
                f'{predictor_nostr_pubkey[:12]}…, payment recorded but '
                f'channel transfer skipped')
            return
        try:
            # Find an open sender channel with enough remainder
            channels = await asyncio.to_thread(
                self.networkDB.get_channels_as_sender)
            channel = next(
                (c for c in channels
                 if c['receiver_pubkey'] == predictor_alias_pubkey
                 and c['remainder_sats'] >= sats),
                None)
            if not channel:
                fund_sats = self._channelFundSats()
                timeout_minutes = self._channelTimeoutMinutes()
                logging.info(
                    f'Bounty: opening channel to predictor '
                    f'{predictor_alias_pubkey[:16]}… '
                    f'fund={fund_sats} sats',
                    color='cyan')
                p2sh = await self.openChannel(
                    receiver_pubkey=predictor_alias_pubkey,
                    amount_sats=fund_sats,
                    minutes=timeout_minutes,
                    receiver_nostr_pubkey=predictor_nostr_pubkey,
                )
                channel = await asyncio.to_thread(
                    self.networkDB.get_channel, p2sh)
                if not channel or channel['remainder_sats'] < sats:
                    logging.warning(
                        f'Bounty: channel insufficient for '
                        f'{sats} sats to {predictor_alias_pubkey[:16]}… '
                        f'(payment recorded, transfer pending)')
                    return

            await self.sendChannelPayment(
                channel['p2sh_address'], sats, stream_name)
            logging.info(
                f'Bounty: channel payment sent — {sats} sats to '
                f'{predictor_nostr_pubkey[:12]}… for seq={seq_num}',
                color='green')
        except Exception as e:
            logging.warning(
                f'Bounty: channel transfer failed for '
                f'{predictor_nostr_pubkey[:12]}… (payment recorded, '
                f'transfer pending): {e}')

    async def _networkCheckFreshnessBatch(self, client, streams) -> dict:
        """Whether each of a relay's streams is publishing, by its latest
        observation there, which is saved when this neuron follows the stream
        and can read it (discovery passes every stream of the relay).

        One relay round trip per 200 providers. Returns {(nostr_pubkey,
        stream_name): (last_obs_time, is_active)}.
        """
        pairs = [(s.nostr_pubkey, s.stream_name) for s in streams]
        try:
            latest = await client.get_last_observation_events(pairs)
        except Exception as e:
            logging.warning(f'Network: batch freshness check failed: {e}')
            latest = {}
        result = {}
        for s in streams:
            key = (s.nostr_pubkey, s.stream_name)
            event = latest.get(key)
            if event is None:
                result[key] = (None, False)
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
            result[key] = (ts, s.is_likely_active(ts))
        return result

    # ── Central's other streams as inputs ────────────────────────────────
    # A model may take other streams as inputs (the engine's
    # NeighboursAdapter). The neuron gets to know central's other streams by
    # reading their past from the relays it holds, slowly (their publisher
    # stores it there), and follows on the relays those a model in use
    # takes. The rules: satorineuron/explore.py.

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
        uuids = {name: relay_stream_ids(name, publisher)[0].uuid for name in listed}
        predicted = {s['stream_name'] for s in self.networkDB.get_active()
                     if s['provider_pubkey'] == publisher}
        if self._networkExplored is None:
            try:
                self._networkExplored = json.loads(self.networkDB.get_meta(self.EXPLORE_META_KEY) or '{}')
            except ValueError:
                self._networkExplored = {}
        explored, now = self._networkExplored, time.time()
        # The streams a model forecasts with now.
        names = {uuid: name for name, uuid in uuids.items()}
        known = {}      # the streams it predicts that have a model now: the inputs it forecasts with
        newly = set()   # inputs a model starts to use, followed from the end of this step
        for streamUuid, model in list(engine.streamModels.items()):
            taken = []
            if model.forecastsWith() == engines.NeighboursAdapter.__name__:
                taken = [names[uuid] for uuid in model.extra.neighbours if uuid in names]
                for name in taken:
                    entry = explored.setdefault(name, {})
                    if name not in predicted and now - (entry.get('used') or 0) >= explore.KEEP_FOLLOWING:
                        newly.add(name)
                    entry['used'] = now
            mine = names.get(streamUuid)
            if mine in predicted:
                known[mine] = sorted(set(taken) - {mine})
        self._networkReportInputs(known, predicted, now)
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
                                explore.hints(plan['streams'], predicted))
        if name is not None:
            self._networkExploreLook(engine, publisher, name, uuids[name], name in predicted, explored, now)
        # An input a model starts to use is looked at once more at the next
        # step, when it is followed: the values between its last look and
        # the first one that comes over a relay.
        for name in newly:
            explored[name].pop('next', None)
        self.networkDB.set_meta(self.EXPLORE_META_KEY, json.dumps(explored))
        return self._networkSetInputs(explore.followed(explored, predicted, now) & set(listed))

    def _networkReportInputs(self, known: dict, predicted, now: float) -> None:
        """Tells central the inputs this neuron's models use, {stream:
        [inputs]}, when that changed since central last took it, and again
        each week while in use (explore.inUse, explore.toReport). `known`:
        the streams it predicts that have a model now, with the model's
        inputs. Central makes of the neurons' reports the hints it hands
        out with its stream list."""
        from satorineuron import explore

        try:
            reported = json.loads(self.networkDB.get_meta(self.REPORTED_META_KEY) or '{}')
        except ValueError:
            reported = {}
        uses = explore.inUse(known, predicted, reported)
        report = explore.toReport(uses, reported, now)
        tell = getattr(self.server, 'reportInputs', None)       # a satorilib from before the call: nothing is told
        if report is None or tell is None:
            return
        taken = tell(report) is not None
        explore.reportNoted(reported, uses, taken, now)
        self.networkDB.set_meta(self.REPORTED_META_KEY, json.dumps(reported))
        said = ', '.join(f"{stream}: {' '.join(inputs) or 'none'}" for stream, inputs in sorted(report.items()))
        logging.info(
            f'Network: inputs in use told to central ({said})' if taken
            else 'Network: central did not take the inputs in use, told again in a day', color='green')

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

    async def _networkListen(self, relay_url: str):
        """Listen for observations on a relay and save them to the DB.

        After saving each observation, runs the mock engine to produce
        a prediction (echoes the value) and saves it to the predictions table.
        """
        client = self._networkClients.get(relay_url)
        if not client:
            return
        try:
            async for obs in client.observations():
                subscribed = await asyncio.to_thread(
                    self.networkDB.is_subscribed,
                    obs.stream_name, obs.nostr_pubkey)
                if not subscribed:
                    if (obs.observation is not None
                            and obs.stream_name in self._networkInputs
                            and obs.nostr_pubkey == self._networkPlan.get('publisher')):
                        await asyncio.to_thread(self._networkTakeInput, obs)
                    continue
                if (obs.observation is not None
                        and obs.nostr_pubkey == self._networkPlan.get('publisher')):
                    self._networkWatch.delivered(
                        relay_url, obs.stream_name, obs.observation.timestamp)
                # The same value comes from every relay we hold. This check
                # and its record run with no await between them, so one copy
                # gets through; save_observation's own check runs in a thread,
                # where two copies arriving together could both look new and
                # the engine would predict twice. The last few seqs are
                # remembered, not only the last: a slower relay's copy of an
                # older value can arrive after a newer one was taken.
                if obs.observation is not None:
                    recent = self._networkRecentSeqs.setdefault(
                        (obs.stream_name, obs.nostr_pubkey), [])
                    if obs.observation.seq_num in recent:
                        continue
                    recent.append(obs.observation.seq_num)
                    del recent[:-8]
                logging.info(
                    f'Network: received data from {relay_url} '
                    f'stream={obs.stream_name} value={obs.observation.value if obs.observation else None}',
                    color='cyan')
                await self._networkProcessObservation(obs)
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
                BasePredictor, parse_base_stream, direction_from,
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
                if not source or not provider:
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
                obs = self.networkDB.get_observations(source, provider, limit=1)
                if not obs:
                    continue
                current = _current_value(obs[0].get('value'))
                if current is None:
                    continue
                gid = predictor.game_for_stream(stream_id)
                if not gid:
                    continue
                requests.append((gid, direction_from(forecast, current),
                                 predictor.is_named(stream_id)))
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
        the predictions table, published on the {stream}_pred publication, and
        sent as bounty DMs -- exactly as before.
        """
        import json

        # Non-numeric streams cannot enter the engine (StreamStore stores REAL),
        # so short-circuit to echo before touching any StreamModel. Bridge
        # streams carry an object rather than a scalar; the helper unwraps it.
        numeric_value = self._numericObservationValue(observation.value)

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
            pred_id = await asyncio.to_thread(
                self.networkDB.save_prediction,
                stream_name,
                provider_pubkey,
                value=value_str,
                observation_seq=observation.seq_num,
                observed_at=observation.timestamp)
            logging.info(
                f'Network: prediction #{pred_id} for {stream_name} '
                f'({method})', color='cyan')
            # Publish prediction to all connected relays
            pred_stream = stream_name + '_pred'
            # One of central's streams: the prediction names the game it was
            # made by, so central counts it in that game's contests.
            game = (self._networkGame(stream_name)[0]
                    if self._networkIsCentrals(provider_pubkey) else None)
            await self._networkPublishObservation(pred_stream, value_str, game=game)
            await asyncio.to_thread(
                self.networkDB.mark_prediction_published, pred_id)
        except Exception as e:
            logging.warning(f'Network: prediction failed: {e}')

        # Submit this prediction privately (encrypted DM) to every bounty
        # host we've joined for this stream. The engine's prediction is public
        # via {stream}_pred above; bounty DMs are in addition to that,
        # private to each host.
        try:
            joined = await asyncio.to_thread(
                self.networkDB.get_joined_bounties_for_stream,
                stream_name, provider_pubkey)
            if joined:
                try:
                    predicted_float = float(value_str)
                except (TypeError, ValueError):
                    predicted_float = None
                if predicted_float is not None:
                    for j in joined:
                        # Look up bounty horizon so we target the right
                        # future observation.  horizon=1 (default) means
                        # "predict the next value"; horizon=2 means "predict
                        # two steps ahead", etc.
                        comp = await asyncio.to_thread(
                            self.networkDB.get_bounty,
                            stream_name, provider_pubkey,
                            j['host_pubkey'])
                        horizon = (comp or {}).get('horizon', 1)
                        await self.submitPrediction(
                            stream_name=stream_name,
                            stream_provider_pubkey=provider_pubkey,
                            host_pubkey=j['host_pubkey'],
                            seq_num=observation.seq_num + horizon,
                            predicted_value=predicted_float,
                        )
        except Exception as e:
            logging.warning(
                f'Network: bounty DM submit failed for {stream_name}: {e}')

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
        except (TypeError, ValueError):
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
        except (TypeError, ValueError):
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
        game: 24 h); None, the next value, is what bounties on another
        provider's streams score."""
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
        task = self._networkListeners.get(relay_url)
        if task and not task.done():
            return
        self._networkListeners[relay_url] = asyncio.ensure_future(
            self._networkListen(relay_url))
        self._networkEnsureChannelListener(relay_url)
        self._networkEnsureChannelOpenListener(relay_url)
        self._networkEnsureSettlementListener(relay_url)
        self._networkEnsureTombstoneListener(relay_url)
        self._networkEnsurePredictionListener(relay_url)
        self._networkEnsureAccessRequestListener(relay_url)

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

    # ── Channel support ───────────────────────────────────────────────────────

    def _networkEnsureChannelListener(self, relay_url: str):
        """Start a channel commitment listener for a relay if one isn't running."""
        task = self._channelListeners.get(relay_url)
        if task and not task.done():
            return
        self._channelListeners[relay_url] = asyncio.ensure_future(
            self._channelListen(relay_url))

    def _networkEnsureChannelOpenListener(self, relay_url: str):
        """Start a channel open announcement listener for a relay if one isn't running."""
        task = self._channelOpenListeners.get(relay_url)
        if task and not task.done():
            return
        self._channelOpenListeners[relay_url] = asyncio.ensure_future(
            self._channelOpenListen(relay_url))

    def _networkEnsureSettlementListener(self, relay_url: str):
        """Start a channel settlement listener for a relay if one isn't running."""
        task = self._channelSettlementListeners.get(relay_url)
        if task and not task.done():
            return
        self._channelSettlementListeners[relay_url] = asyncio.ensure_future(
            self._channelSettleListen(relay_url))

    async def _channelSettleListen(self, relay_url: str):
        """Listen for settlement notifications on channels we opened (sender side)."""
        client = self._networkClients.get(relay_url)
        if not client:
            return
        logging.info(
            f'Channel: settlement listener started on {relay_url}', color='cyan')
        try:
            async for inbound in client.settlements():
                logging.info(
                    f'Channel: received settlement on {relay_url} '
                    f'p2sh={inbound.settlement.p2sh_address} '
                    f'new_vout={inbound.settlement.new_funding_vout}',
                    color='cyan')
                await self._channelHandleSettlement(inbound)
        except asyncio.CancelledError:
            return
        except Exception as e:
            logging.warning(
                f'Channel: settlement listener stopped on {relay_url}: {e}')

    async def _channelHandleSettlement(self, inbound):
        """Handle a settlement notification: update DB with new funding UTXO (sender side)."""
        s = inbound.settlement
        channel = await asyncio.to_thread(
            self.networkDB.get_channel, s.p2sh_address)
        if not channel or not channel.get('is_sender'):
            return
        # Mark as settled so the tombstone fallback doesn't double-reset
        self._settledChannels.add(s.p2sh_address)
        if s.new_funding_vout == -1 or s.new_locked_sats == 0:
            # Channel fully drained — remainder is already 0 from sender's
            # micropayment tracking; next observation will trigger refund.
            logging.info(
                f'Channel: {s.p2sh_address} fully drained, awaiting refund',
                color='yellow')
        else:
            # Update to new UTXO; cumulative tracking resets to 0.
            # Use the settlement's timestamp so the sender's CSV-timer
            # anchor matches the receiver's (Nostr delivery can be delayed).
            await asyncio.to_thread(
                self.networkDB.update_channel_funding,
                s.p2sh_address,
                s.claim_txid,
                s.new_funding_vout,
                s.new_locked_sats,
                int(getattr(s, 'timestamp', 0)) or None)
            logging.info(
                f'Channel: {s.p2sh_address} settled, new UTXO '
                f'{s.claim_txid[:12]}…:{s.new_funding_vout} '
                f'({s.new_locked_sats} sats)',
                color='green')

    def _networkEnsureTombstoneListener(self, relay_url: str):
        """Start a tombstone listener for a relay if one isn't running."""
        task = self._channelTombstoneListeners.get(relay_url)
        if task and not task.done():
            return
        self._channelTombstoneListeners[relay_url] = asyncio.ensure_future(
            self._channelTombstoneListen(relay_url))

    def _networkEnsurePredictionListener(self, relay_url: str):
        """Start an incoming-predictions listener for a relay if one isn't running."""
        task = self._predictionListeners.get(relay_url)
        if task and not task.done():
            return
        client = self._networkClients.get(relay_url)
        if not client:
            return
        self._predictionListeners[relay_url] = asyncio.ensure_future(
            self._incomingPredictionsLoop(client, relay_url))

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

    async def _channelTombstoneListen(self, relay_url: str):
        """Listen for commitment tombstones as a fallback reset (sender side).

        KIND_CHANNEL_SETTLED is the primary mechanism. This handles the case
        where that event is not received (network issue, offline sender, etc.)
        by using the tombstone the receiver always publishes after claiming.
        """
        client = self._networkClients.get(relay_url)
        if not client:
            return
        try:
            async for p2sh in client.tombstones():
                await self._channelHandleTombstone(p2sh)
        except asyncio.CancelledError:
            return
        except Exception as e:
            logging.warning(
                f'Channel: tombstone listener stopped on {relay_url}: {e}')

    async def _channelHandleTombstone(self, p2sh_address: str):
        """Fallback reset for sender when a tombstone arrives.

        If KIND_CHANNEL_SETTLED was already received and processed, the channel
        is in _settledChannels and we skip. Otherwise this is the safety net:
        Alice claimed (spending the UTXO) but we missed the settlement, so
        our funding_txid is stale. Zero remainder_sats so the next observation
        triggers a refund instead of building txs against a spent UTXO.

        Note: do NOT discard the _settledChannels marker here — multiple
        tombstones arrive (one per relay) for the same claim, and popping the
        marker after the first would cause subsequent tombstones to wrongly
        zero out a channel the settlement already refreshed.
        """
        if p2sh_address in self._settledChannels:
            return  # settlement already handled this properly
        channel = await asyncio.to_thread(
            self.networkDB.get_channel, p2sh_address)
        if not channel or not channel.get('is_sender'):
            return
        await asyncio.to_thread(
            self.networkDB.update_channel_remainder, p2sh_address, 0)
        logging.info(
            f'Channel: {p2sh_address} tombstone fallback — '
            f'remainder zeroed, next observation will refund',
            color='yellow')

    async def _channelOpenListen(self, relay_url: str):
        """Listen for inbound channel open announcements on a relay.

        When a sender opens a channel to us, they publish a KIND_CHANNEL_OPEN
        event that we receive here. We save the channel to our DB so we can
        process future commitments from that sender.
        """
        client = self._networkClients.get(relay_url)
        if not client:
            return
        try:
            async for inbound in client.channel_opens():
                await self._channelHandleOpen(inbound)
        except asyncio.CancelledError:
            return
        except Exception as e:
            logging.warning(
                f'Channel: open listener stopped on {relay_url}: {e}')

    async def _channelHandleOpen(self, inbound):
        """Save an incoming channel open announcement to the DB (receiver side).

        Only saves if the receiver_pubkey in the announcement matches our own
        alias pubkey. Silently ignores announcements intended for others.
        """
        co = inbound.channel_open
        if co.receiver_pubkey != self.alias.pubkey:
            return
        existing = await asyncio.to_thread(
            self.networkDB.get_channel, co.p2sh_address)
        # Ignore replays: same P2SH + same funding_txid means we already have it.
        # A different funding_txid is the authoritative reset signal (Fix D) —
        # the sender refunded/reopened with a new UTXO. Accept unconditionally;
        # the on-chain UTXO change is proof that this is a real state transition
        # regardless of timestamp ordering (clock skew, relay delivery latency,
        # or missing timestamps can all make the old timestamp check unreliable).
        if existing:
            if existing.get('funding_txid') == co.funding_txid:
                return
        await asyncio.to_thread(
            self.networkDB.save_channel,
            co.p2sh_address,
            co.sender_pubkey,
            co.receiver_pubkey,
            co.redeem_script,
            co.funding_txid,
            co.funding_vout,
            co.locked_sats,
            co.locked_sats,  # remainder = locked at time of open
            False,            # is_sender = False
            co.blocks,
            co.minutes,
            sender_nostr_pubkey=co.sender_nostr_pubkey,
            receiver_nostr_pubkey=self.nostrPubkey or '',
            created_at=int(getattr(co, 'timestamp', 0)) or None,
        )
        # If the funding UTXO changed (refund/reopen), clear the stale
        # pending commitment from the previous funding round — otherwise the
        # next legitimate commitment looks like a remainder-rollback attack.
        if existing and existing.get('funding_txid') != co.funding_txid:
            await asyncio.to_thread(
                self.networkDB.clear_pending_commitment, co.p2sh_address)
        logging.info(
            f'Channel: {"updated" if existing else "registered inbound"} '
            f'channel {co.p2sh_address} from {co.sender_pubkey[:16]}… '
            f'txid={co.funding_txid[:12]}…',
            color='green')

    async def _channelListen(self, relay_url: str):
        """Listen for inbound channel commitments on a relay.

        When the buyer publishes a partial tx addressed to us, we receive it
        here, sign it, and broadcast — completing the payment.
        """
        client = self._networkClients.get(relay_url)
        if not client:
            return
        try:
            async for inbound in client.commitments():
                logging.info(
                    f'Channel: received commitment on {relay_url} '
                    f'p2sh={inbound.commitment.p2sh_address} '
                    f'pay={inbound.commitment.pay_amount_sats} sats',
                    color='cyan')
                await self._channelProcessCommitment(inbound.commitment)
        except asyncio.CancelledError:
            return
        except Exception as e:
            logging.warning(f'Channel: listener stopped on {relay_url}: {e}')

    async def _channelProcessCommitment(self, commitment):
        """Store an inbound channel commitment for later claiming (receiver side).

        Called when the buyer has published a half-signed transaction to Nostr.
        We store the latest commitment in the DB. The receiver claims manually
        (or automatically 24 h before channel expiry) to pay a single fee for
        all accumulated micropayments.
        """
        channel = await asyncio.to_thread(
            self.networkDB.get_channel, commitment.p2sh_address)
        if not channel:
            # Channel open event may still be in-flight — retry once after a
            # short delay before dropping (open and commit arrive simultaneously)
            await asyncio.sleep(3)
            channel = await asyncio.to_thread(
                self.networkDB.get_channel, commitment.p2sh_address)
        if not channel:
            logging.warning(
                f'Channel: commitment for unknown channel '
                f'{commitment.p2sh_address} — ignoring')
            return
        # Only the receiver should process inbound commitments.
        # The sender also knows about the channel (it opened it) and sees the
        # same commitment events on the relay — skip if we're the sender.
        if channel.get('receiver_pubkey') != self.alias.pubkey:
            return
        # Fix I: require stream_name to prevent cross-stream over-granting
        if not commitment.stream_name:
            logging.warning(
                f'Channel: rejecting commitment for {commitment.p2sh_address} — '
                f'missing stream_name',
                color='yellow')
            return
        # Bind the commitment envelope to the channel's known pubkeys. Nostr
        # kind 34604 is parameterized-replaceable by (kind, author, d_tag), so
        # any publisher can emit an event with d=p2sh_address; we must verify
        # the payload claims the right sender/receiver before accepting it,
        # otherwise a spoofed commitment can DoS the real pending state.
        if commitment.sender_pubkey != channel['sender_pubkey']:
            logging.warning(
                f'Channel: rejecting commitment for {commitment.p2sh_address} — '
                f'sender_pubkey mismatch (got {commitment.sender_pubkey[:16]}…, '
                f'expected {channel["sender_pubkey"][:16]}…)',
                color='yellow')
            return
        if commitment.receiver_pubkey != channel['receiver_pubkey']:
            logging.warning(
                f'Channel: rejecting commitment for {commitment.p2sh_address} — '
                f'receiver_pubkey mismatch',
                color='yellow')
            return
        # Verify the commitment references the current funding UTXO. After a
        # successful claim the DB funding_txid advances to the claim tx output;
        # a relay-replayed commitment still pointing at the old UTXO is stale.
        try:
            raw = bytes.fromhex(commitment.partial_tx_hex)
            # version (4 bytes) + input count varint (1 byte) + txid LE (32 bytes)
            commitment_txid = raw[5:37][::-1].hex()
            if commitment_txid != channel['funding_txid']:
                logging.warning(
                    f'Channel: rejecting stale commitment for '
                    f'{commitment.p2sh_address} — references old UTXO '
                    f'{commitment_txid[:12]}… (current: '
                    f'{channel["funding_txid"][:12]}…); tombstoning relay',
                    color='yellow')
                for client in self._networkClients.values():
                    try:
                        await client.remove_commitment(commitment.p2sh_address)
                    except Exception:
                        pass
                return
        except Exception as e:
            logging.warning(
                f'Channel: could not verify commitment UTXO for '
                f'{commitment.p2sh_address}: {e} — accepting')
        # Bounds + monotonicity. remainder_sats tracks what's still locked in
        # the channel; each new commitment must not exceed what was originally
        # locked, and must not *increase* vs the prior pending commitment (that
        # would roll back a payment the receiver already accepted).
        locked = int(channel.get('locked_sats') or 0)
        if (commitment.remainder_sats < 0
                or commitment.remainder_sats > locked
                or commitment.pay_amount_sats < 0):
            logging.warning(
                f'Channel: rejecting commitment for {commitment.p2sh_address} — '
                f'out-of-range amounts (pay={commitment.pay_amount_sats}, '
                f'remainder={commitment.remainder_sats}, locked={locked})',
                color='yellow')
            return
        prior_json = channel.get('pending_commitment')
        if prior_json:
            try:
                from satorilib.satori_nostr.models import ChannelCommitment
                prior = ChannelCommitment.from_json(prior_json)
                if commitment.remainder_sats > prior.remainder_sats:
                    logging.warning(
                        f'Channel: rejecting commitment for '
                        f'{commitment.p2sh_address} — remainder increased '
                        f'({prior.remainder_sats} → {commitment.remainder_sats}), '
                        f'which would roll back an accepted payment',
                        color='yellow')
                    return
            except Exception as e:
                logging.warning(
                    f'Channel: could not parse prior commitment for '
                    f'{commitment.p2sh_address}: {e} — accepting new one')
        # Cryptographically verify the sender's signature on the partial tx.
        # Without this, a Nostr publisher who knows the sender's public EVR
        # pubkey could forge a commitment (e.g. remainder=0) that passes the
        # monotonicity check and overwrites the real pending commitment —
        # broadcast would later fail, but the legit state is already lost.
        if not self._channelVerifySenderSig(commitment, channel):
            logging.warning(
                f'Channel: rejecting commitment for {commitment.p2sh_address} — '
                f'sender signature failed to verify against stored pubkey',
                color='red')
            return
        if not self._channelPaysAsStated(commitment, channel):
            logging.warning(
                f'Channel: rejecting commitment for {commitment.p2sh_address} — '
                f'its transaction does not pay what it states',
                color='red')
            return
        try:
            commitment_json = commitment.to_json()
            await asyncio.to_thread(
                self.networkDB.store_pending_commitment,
                commitment.p2sh_address,
                commitment_json)
            logging.info(
                f'Channel: stored commitment {commitment.p2sh_address} '
                f'pay={commitment.pay_amount_sats} sats '
                f'remainder={commitment.remainder_sats} sats',
                color='cyan')
        except Exception as e:
            logging.error(
                f'Channel: failed to store commitment '
                f'{commitment.p2sh_address}: {e}')

    async def claimChannel(self, p2sh_address: str) -> str:
        """Claim accumulated micropayments from a channel (receiver side).

        Signs and broadcasts the latest pending commitment using 3-path fee logic:
        PATH A — fee already embedded in the partial tx → broadcast directly.
        PATH B — fee deficit but receiver has EVR → add EVR input, sign, broadcast.
        PATH C — no EVR at all → pay SATORI fee to Mundo, Mundo adds EVR.

        Updates the channel DB with the new funding UTXO so the sender can
        continue paying. Publishes a KIND_CHANNEL_SETTLED notification.

        Args:
            p2sh_address: The channel to claim from

        Returns:
            The broadcast txid
        """
        from satorilib.satori_nostr.models import ChannelCommitment, ChannelSettlement
        await self._channelEnsureAlias()
        # Refresh UTXOs so PATH B can see our EVR for the mining fee
        await asyncio.to_thread(self.alias.getUnspents)
        channel = await asyncio.to_thread(
            self.networkDB.get_channel, p2sh_address)
        if not channel:
            raise ValueError(f'Unknown channel: {p2sh_address}')
        expires_at = self._channelExpiresAt(channel)
        if expires_at and int(time.time()) >= expires_at:
            raise ValueError(
                f'Channel {p2sh_address} has expired — the sender can now '
                f'reclaim on-chain, so claiming here would race that reclaim '
                f'and is not safe. Claim before the timeout next time.')
        commitment_json = channel.get('pending_commitment')
        if not commitment_json:
            raise ValueError(f'No pending commitment for channel: {p2sh_address}')
        commitment = ChannelCommitment.from_json(commitment_json)
        if not self._channelPaysAsStated(commitment, channel):
            raise ValueError(
                f'The pending commitment for {p2sh_address} does not pay what '
                f'it states, so it is not claimed.')
        from evrmore.core import (
            CMutableTransaction, CMutableTxIn, CMutableTxOut, COutPoint, lx, Hash160)
        from evrmore.core.script import (
            CScript, SIGHASH_ALL, SIGHASH_ANYONECANPAY,
            OP_DUP, OP_HASH160, OP_EQUALVERIFY, OP_CHECKSIG)
        from evrmore.wallet import CEvrmoreAddress
        from satorilib.wallet.utils.transaction import TxUtils
        from satorilib.wallet.evrmore.scripts.channels import unlock
        from functools import partial as funcpartial
        tx = CMutableTransaction.deserialize(
            bytes.fromhex(commitment.partial_tx_hex))
        # Ensure all sub-objects are mutable (deserialize may yield immutable)
        tx.vin = [CMutableTxIn(v.prevout, v.scriptSig, v.nSequence)
                   for v in tx.vin]
        tx.vout = [CMutableTxOut(v.nValue, v.scriptPubKey)
                    for v in tx.vout]
        redeem_script = CScript(bytes.fromhex(channel['redeem_script']))
        sender_sigs = [bytes.fromhex(s) for s in commitment.sender_sigs]
        # ── Pre-compute change_vout from partial_tx (independent of claim path) ──
        # Done here so DB can be updated immediately after broadcast, before any
        # Nostr ops — minimises the crash window between broadcast and DB update.
        redeem_bytes = bytes.fromhex(channel['redeem_script'])
        script_hash = hashlib.new(
            'ripemd160', hashlib.sha256(redeem_bytes).digest()).digest()
        p2sh_script = bytes([0xa9, 0x14]) + script_hash + bytes([0x87])
        change_vout = -1
        change_sats = commitment.remainder_sats
        for i, out in enumerate(tx.vout):
            spk = bytes(out.scriptPubKey)
            if spk == p2sh_script or spk.startswith(p2sh_script):
                change_vout = i
                break
        # ── Fee estimation ──────────────────────────────────────────────────
        # Size of the serialised partial tx (P2SH vin has empty scriptSig yet)
        # plus the space the completed 2-of-2+CSV scriptSig will occupy.
        P2SH_SCRIPTSIG_SIZE = 265   # 2-of-2 + CSV redeemScript + sigs
        EVR_INPUT_SIZE = 148        # P2PKH input
        EVR_CHANGE_SIZE = 34        # P2PKH change output
        partial_size = len(bytes.fromhex(commitment.partial_tx_hex))
        estimated_size = partial_size + P2SH_SCRIPTSIG_SIZE
        existing_fee = commitment.fee   # 0 for EVR-less partial txs
        required_fee_a = math.ceil(estimated_size * TxUtils.feeRate)
        deficit = required_fee_a - existing_fee

        def _make_redeem_params(sig):
            return funcpartial(
                unlock.paymentChannel,
                sender_sig=sender_sigs[0],
                receiver_sig=sig)

        def _check_broadcast(result):
            from satorilib.wallet.concepts.transaction import TransactionFailure
            if isinstance(result, dict) and result.get('code') is not None:
                raise TransactionFailure(
                    f'broadcast rejected: {result.get("message", result)}')
            return result

        if deficit <= 0:
            # ── PATH A: fee already embedded ────────────────────────────────
            our_sig = await asyncio.to_thread(
                self.alias.paymentChannelMultisigTransactionMiddle,
                tx, redeem_script, 0, SIGHASH_ALL)
            await asyncio.to_thread(
                self.alias._compileClaimOnP2SHMultiSigEnd,
                tx, redeem_script, _make_redeem_params(our_sig), 1, None)
            tx_hex = tx.serialize().hex()
            txid = _check_broadcast(
                await asyncio.to_thread(self.alias.broadcast, tx_hex))
            logging.info(
                f'Channel: PATH A claimed {p2sh_address} '
                f'({commitment.pay_amount_sats} sats) — txid={txid}',
                color='green')
        else:
            # Need extra fee — try PATH B first (receiver adds EVR input)
            estimated_size_b = estimated_size + EVR_INPUT_SIZE + EVR_CHANGE_SIZE
            required_fee_b = math.ceil(estimated_size_b * TxUtils.feeRate)
            # Find a usable EVR UTXO: prefer one that covers the fee exactly,
            # fall back to the largest available.
            evr_utxo = None
            for u in sorted(
                (self.alias.unspentCurrency or []),
                key=lambda x: x.get('value', 0)
            ):
                if u.get('value', 0) >= required_fee_b:
                    evr_utxo = u
                    break
            if evr_utxo is None:
                for u in sorted(
                    (self.alias.unspentCurrency or []),
                    key=lambda x: -x.get('value', 0)
                ):
                    if u.get('value', 0) > 0:
                        evr_utxo = u
                        break

            # Allow PATH B even if the UTXO can't cover fee+change — any EVR
            # that covers at least the fee-with-input is usable (excess becomes fee).
            required_fee_input_only = math.ceil(
                (estimated_size + EVR_INPUT_SIZE) * TxUtils.feeRate)
            if evr_utxo and evr_utxo.get('value', 0) >= required_fee_input_only:
                # ── PATH B: receiver adds EVR input to cover fee ─────────────
                evr_value = evr_utxo['value']
                evr_change = evr_value - required_fee_b
                # Append EVR input
                evr_txin = CMutableTxIn(
                    COutPoint(lx(evr_utxo['tx_hash']), evr_utxo['tx_pos']))
                tx.vin.append(evr_txin)
                # Append EVR change output if above dust (546 sats)
                if evr_change >= 546:
                    tx.vout.append(CMutableTxOut(
                        evr_change,
                        CEvrmoreAddress(self.alias.address).to_scriptPubKey()))
                # Receiver signs P2SH vin[0] with SIGHASH_ALL
                our_sig = await asyncio.to_thread(
                    self.alias.paymentChannelMultisigTransactionMiddle,
                    tx, redeem_script, 0, SIGHASH_ALL)
                # Standard P2PKH scriptPubKey for the EVR input
                evr_script = CScript([
                    OP_DUP, OP_HASH160,
                    Hash160(bytes.fromhex(self.alias.pubkey)),
                    OP_EQUALVERIFY, OP_CHECKSIG])
                # Compile: sets P2SH scriptSig (vin[0]) and signs EVR (vin[1])
                await asyncio.to_thread(
                    self.alias._compileClaimOnP2SHMultiSigEnd,
                    tx, redeem_script, _make_redeem_params(our_sig), 1,
                    [evr_script])
                tx_hex = tx.serialize().hex()
                txid = _check_broadcast(
                    await asyncio.to_thread(self.alias.broadcast, tx_hex))
                logging.info(
                    f'Channel: PATH B claimed {p2sh_address} '
                    f'({commitment.pay_amount_sats} sats, EVR fee {required_fee_b}) '
                    f'— txid={txid}',
                    color='green')
            else:
                # ── PATH C: Mundo — receiver has no EVR, pays SATORI fee ─────
                txid = await self._claimChannelViaMundo(
                    channel=channel,
                    commitment=commitment,
                    partial_tx=tx,
                    redeem_script=redeem_script,
                    sender_sigs=sender_sigs)
                logging.info(
                    f'Channel: PATH C claimed {p2sh_address} via Mundo '
                    f'({commitment.pay_amount_sats} sats) — txid={txid}',
                    color='green')
        # ── DB update: must happen before Nostr ops to survive a crash ─────────
        # If the process is killed after broadcast but before this block, the
        # relay still has the old commitment. On restart, Part 1/2 of the stale
        # tombstone fix will detect the UTXO mismatch and clean it up. By doing
        # DB writes here (before Nostr), we minimise that window.
        settlement_ts = int(time.time())
        if change_vout >= 0 and change_sats > 0:
            await asyncio.to_thread(
                self.networkDB.update_channel_funding,
                p2sh_address, txid, change_vout, change_sats,
                settlement_ts)
            logging.info(
                f'Channel: {p2sh_address} new UTXO '
                f'{txid[:12]}…:{change_vout} ({change_sats} sats)',
                color='cyan')
        else:
            logging.info(
                f'Channel: {p2sh_address} fully drained, awaiting refund',
                color='yellow')
        logging.info(
            f'Channel: claimed {commitment.pay_amount_sats} sats '
            f'from {p2sh_address} — txid={txid}',
            color='green')
        # Notify sender so they can update their funding UTXO.
        sender_nostr_pubkey = channel.get('sender_nostr_pubkey')
        if sender_nostr_pubkey:
            from satorilib.satori_nostr.models import ChannelSettlement
            settlement = ChannelSettlement(
                p2sh_address=p2sh_address,
                claim_txid=txid,
                new_funding_vout=change_vout,
                new_locked_sats=change_sats,
                timestamp=settlement_ts,
            )
            for relay_url, client in self._networkClients.items():
                try:
                    await client.publish_settlement(settlement, sender_nostr_pubkey)
                    logging.info(
                        f'Channel: published settlement on {relay_url} '
                        f'to sender {sender_nostr_pubkey[:16]}…', color='cyan')
                except Exception as e:
                    logging.warning(
                        f'Channel: failed to publish settlement on {relay_url}: {e}')
        else:
            logging.warning(
                f'Channel: {p2sh_address} has no sender_nostr_pubkey — '
                f'cannot notify sender of settlement')
        # Tombstone the old commitment on all relays
        for client in self._networkClients.values():
            try:
                await client.remove_commitment(p2sh_address)
            except Exception:
                pass
        await asyncio.to_thread(
            self.networkDB.clear_pending_commitment, p2sh_address)
        return txid

    async def _claimChannelViaMundo(
        self,
        channel: dict,
        commitment,
        partial_tx,
        redeem_script,
        sender_sigs: list,
    ) -> str:
        """PATH C claim: receiver has no EVR — pay SATORI fee to Mundo.

        Fix J — idempotent retry: the built tx and Mundo params are cached in
        _mundoCache[p2sh] so a retry after a mid-flow failure reuses the same
        tx rather than rebuilding with potentially different UTXOs/params.

        Three retry tiers:
          a) signed_hex cached → skip to broadcast (Step 6).
          b) incomplete_hex cached → skip to Mundo POST (Step 5).
          c) nothing cached → full build (Steps 1-6).
        """
        import requests as _requests
        from evrmore.core import (
            CMutableTransaction, CMutableTxIn, CMutableTxOut, COutPoint, lx)
        from evrmore.core.script import (
            CScript, SIGHASH_ALL, SIGHASH_ANYONECANPAY)
        from evrmore.wallet import CEvrmoreAddress
        from satorilib.wallet.evrmore.scripts.channels import unlock
        from satorilib.wallet.concepts.transaction import AssetTransaction
        from satorilib.wallet.utils.transaction import TxUtils
        from functools import partial as funcpartial

        MUNDO_URL = os.environ.get('MUNDO_URL', 'https://mundo.satorinet.org')
        p2sh = channel['p2sh_address']
        cached = self._mundoCache.get(p2sh, {})

        # ── Tier A: fully-signed tx from Mundo already cached ───────────
        if cached.get('signed_hex'):
            logging.info(
                f'Channel: Mundo retry tier A — broadcasting cached tx '
                f'for {p2sh}', color='cyan')
            try:
                txid = await asyncio.to_thread(
                    self.alias.broadcast, cached['signed_hex'])
                self._mundoCache.pop(p2sh, None)
                return txid
            except Exception as e:
                logging.warning(
                    f'Channel: cached signed tx failed: {e} — rebuilding')
                self._mundoCache.pop(p2sh, None)

        # ── Tier B: signed incomplete tx cached, re-post to Mundo ───────
        if cached.get('incomplete_hex') and cached.get('fee_sats_reserved'):
            logging.info(
                f'Channel: Mundo retry tier B — re-posting to Mundo '
                f'for {p2sh}', color='cyan')
            try:
                def _mundo_post_cached():
                    resp = _requests.post(
                        f'{MUNDO_URL}/simple_partial/broadcast/evrmore'
                        f'/{cached["fee_sats_reserved"]}/{cached["fee_sats"]}/0',
                        params={'signOnly': 'true'},
                        data=cached['incomplete_hex'],
                        headers={'Content-Type': 'text/plain'},
                        timeout=30)
                    resp.raise_for_status()
                    return resp.text
                signed_hex = await asyncio.to_thread(_mundo_post_cached)
                self._mundoCache[p2sh] = {
                    **cached, 'signed_hex': signed_hex}
                txid = await asyncio.to_thread(
                    self.alias.broadcast, signed_hex)
                self._mundoCache.pop(p2sh, None)
                return txid
            except Exception as e:
                logging.warning(
                    f'Channel: Mundo tier B failed: {e} — full rebuild')
                self._mundoCache.pop(p2sh, None)

        # ── Tier C: full build ──────────────────────────────────────────

        # Step 1: find receiver's SATORI UTXO
        satori_utxo = None
        for u in sorted(
            [u for u in (self.alias.unspentAssets or [])
             if u.get('name', u.get('asset')) == 'SATORI'
             and u.get('value', 0) > 0],
            key=lambda x: x.get('value', 0)
        ):
            satori_utxo = u
            break
        if not satori_utxo:
            raise ValueError(
                f'Channel {channel["p2sh_address"]}: no EVR and no SATORI — '
                f'cannot cover the mining fee to claim this channel')

        # Step 2: compute tx shape for Mundo fee request
        p2sh_input_count = len(partial_tx.vin)
        existing_output_count = len(partial_tx.vout)
        # Inputs: P2SH inputs + 1 SATORI + 1 Mundo EVR (added by Mundo)
        final_input_count = p2sh_input_count + 1 + 1
        # Outputs: existing + SATORI fee + SATORI change (maybe) + EVR change
        final_output_count = existing_output_count + 3

        def _request_mundo():
            resp = _requests.get(
                f'{MUNDO_URL}/simple_partial/request/evrmore',
                params={
                    'inputCount': final_input_count,
                    'outputCount': final_output_count},
                timeout=15)
            resp.raise_for_status()
            return resp.json()

        mundo_data = await asyncio.to_thread(_request_mundo)
        mundo_satori_fee = int(mundo_data['satoriFeeAmount'])
        mundo_satori_fee_addr = mundo_data['satoriFeeAddress']
        mundo_evr_change_addr = mundo_data.get('changeAddress', '')
        mundo_evr_change_amt = int(mundo_data.get('changeAmount', 0))
        fee_sats_reserved = int(mundo_data['feeSatsReserved'])
        fee_sats = int(mundo_data['feeSats'])

        satori_value = satori_utxo['value']
        if satori_value < mundo_satori_fee:
            raise ValueError(
                f'Channel: SATORI UTXO ({satori_value} sats) < '
                f'Mundo fee ({mundo_satori_fee} sats)')

        # Step 3: build new tx with SATORI input + Mundo outputs
        new_vins = list(partial_tx.vin)
        new_vouts = list(partial_tx.vout)

        # Add receiver's SATORI input
        satori_txin = CMutableTxIn(
            COutPoint(lx(satori_utxo['tx_hash']), satori_utxo['tx_pos']))
        satori_vin_idx = len(new_vins)
        new_vins.append(satori_txin)

        # Add SATORI change output to receiver (if any) — must come BEFORE
        # Mundo fee so that vout[-2]=fee matches _verifyClaimAddress expectation
        from evrmore.core.script import OP_EVR_ASSET, OP_DROP
        satori_change = satori_value - mundo_satori_fee
        if satori_change > 0:
            change_script = CScript([
                *CEvrmoreAddress(self.alias.address).to_scriptPubKey(),
                OP_EVR_ASSET,
                bytes.fromhex(
                    AssetTransaction.satoriHex(self.alias.symbol) +
                    TxUtils.padHexStringTo8Bytes(
                        TxUtils.intToLittleEndianHex(satori_change))),
                OP_DROP])
            new_vouts.append(CMutableTxOut(0, change_script))

        # Add SATORI fee output to Mundo (vout[-2] position)
        fee_script = CScript([
            *CEvrmoreAddress(mundo_satori_fee_addr).to_scriptPubKey(),
            OP_EVR_ASSET,
            bytes.fromhex(
                AssetTransaction.satoriHex(self.alias.symbol) +
                TxUtils.padHexStringTo8Bytes(
                    TxUtils.intToLittleEndianHex(mundo_satori_fee))),
            OP_DROP])
        new_vouts.append(CMutableTxOut(0, fee_script))

        # Add EVR change output for Mundo
        if mundo_evr_change_addr and mundo_evr_change_amt > 0:
            new_vouts.append(CMutableTxOut(
                mundo_evr_change_amt,
                CEvrmoreAddress(mundo_evr_change_addr).to_scriptPubKey()))

        new_tx = CMutableTransaction(new_vins, new_vouts)

        # Step 4: sign P2SH vin[0] with 0x81 (SIGHASH_ALL | ANYONECANPAY)
        # This locks all outputs but still allows Mundo to add its EVR input.
        mundo_sighash = SIGHASH_ALL | SIGHASH_ANYONECANPAY  # 0x81
        our_sig = await asyncio.to_thread(
            self.alias.paymentChannelMultisigTransactionMiddle,
            new_tx, redeem_script, 0, mundo_sighash)
        redeemParams = funcpartial(
            unlock.paymentChannel,
            sender_sig=sender_sigs[0],
            receiver_sig=our_sig)
        new_tx.vin[0].scriptSig = redeemParams() + redeem_script

        # Sign receiver's SATORI input with 0x81
        # _compileInputs returns (txins, txinScripts); we need the script
        _, satori_scripts = await asyncio.to_thread(
            self.alias._compileInputs,
            [],              # gatheredCurrencyUnspents (positional)
            [satori_utxo],  # gatheredSatoriUnspents (positional)
        )
        satori_script = satori_scripts[0]
        await asyncio.to_thread(
            self.alias._signInput,
            new_tx, satori_vin_idx, satori_txin, satori_script, mundo_sighash)

        # Cache the signed incomplete tx (tier B on retry)
        incomplete_hex = new_tx.serialize().hex()
        self._mundoCache[p2sh] = {
            'incomplete_hex': incomplete_hex,
            'fee_sats_reserved': fee_sats_reserved,
            'fee_sats': fee_sats,
        }

        # Step 5: POST to Mundo (signOnly=true)
        def _broadcast_via_mundo():
            resp = _requests.post(
                f'{MUNDO_URL}/simple_partial/broadcast/evrmore'
                f'/{fee_sats_reserved}/{fee_sats}/0',
                params={'signOnly': 'true'},
                data=incomplete_hex,
                headers={'Content-Type': 'text/plain'},
                timeout=30)
            resp.raise_for_status()
            return resp.text

        signed_hex = await asyncio.to_thread(_broadcast_via_mundo)
        # Cache the fully-signed tx (tier A on retry)
        self._mundoCache[p2sh] = {
            **self._mundoCache.get(p2sh, {}), 'signed_hex': signed_hex}

        # Step 6: broadcast the fully-signed tx and return txid
        txid = await asyncio.to_thread(self.alias.broadcast, signed_hex)
        self._mundoCache.pop(p2sh, None)
        return txid

    async def _channelExpiryCheck(self):
        """Auto-claim receiver channels every 15 days.

        Called from the reconcile loop but throttled to run at most every
        15 days. Ensures the provider collects accrued micropayments well
        before the 31-day CSV timeout.
        """
        now = time.time()
        last = getattr(self, '_lastChannelExpiryCheck', 0)
        if now - last < 1296000:  # 15 days
            return
        self._lastChannelExpiryCheck = now
        try:
            near_expiry = await asyncio.to_thread(
                self.networkDB.get_channels_near_expiry, 1296000)
            for channel in near_expiry:
                p2sh = channel['p2sh_address']
                logging.info(
                    f'Channel: auto-claiming near-expiry channel {p2sh}',
                    color='yellow')
                try:
                    await self.claimChannel(p2sh)
                except Exception as e:
                    logging.error(
                        f'Channel: auto-claim failed for {p2sh}: {e}')
        except Exception as e:
            logging.warning(f'Channel: expiry check failed: {e}')

    def _channelFundSats(self, price_per_obs: int = 0) -> int:
        """Return channel funding amount in sats, scaled by observation economics.

        Fix K: instead of a hardcoded 1M sats, compute from price_per_obs *
        observations_per_refill (configurable, default 500). Clamped between
        100k (min) and 1M (max) sats. Falls back to the static config value
        or 1M when price_per_obs is not supplied.
        """
        static = int(config.get().get('channel_fund_sats', 1_000_000))
        if price_per_obs <= 0:
            return static
        obs_per_refill = int(config.get().get('observations_per_refill', 500))
        computed = price_per_obs * obs_per_refill
        return max(100_000, min(computed, 1_000_000))

    def _channelFetchUtxoSatori(
        self,
        txid: str,
        vout: int,
        fallback_sats: int,
    ) -> int:
        """Parse the broadcast tx's SATORI asset output to get the exact
        on-chain amount. Falls back to the requested amount on any error.
        """
        try:
            raw = self.alias.electrumx.api.sendRequest(
                method='blockchain.transaction.get',
                params=[txid, True])
            if not isinstance(raw, dict):
                return fallback_sats
            vouts = raw.get('vout') or []
            if vout >= len(vouts):
                return fallback_sats
            asm = vouts[vout].get('scriptPubKey', {}).get('asm', '')
            # Asset data hex comes after 'OP_EVR_ASSET '. Format:
            # <len><'evrt'><asset_name_len><asset_name><8-byte LE amount>...
            marker = 'OP_EVR_ASSET '
            idx = asm.find(marker)
            if idx < 0:
                return fallback_sats
            asset_hex = asm[idx + len(marker):].split()[0]
            # skip 1 byte length, 4 bytes 'evrt' (total 5 bytes = 10 hex)
            data = asset_hex[10:]
            # skip asset name: 1 byte length + name
            name_len = int(data[:2], 16)
            amount_hex = data[2 + 2 * name_len : 2 + 2 * name_len + 16]
            # little-endian to int
            amount = int.from_bytes(bytes.fromhex(amount_hex), 'little')
            return amount
        except Exception as e:
            logging.warning(f'Channel: could not parse UTXO amount for {txid[:12]}: {e}')
            return fallback_sats

    async def _channelVerifyUtxo(self, channel: dict) -> dict:
        """Check on-chain that the channel's funding UTXO still exists.

        Queries electrum for unspent outputs at the P2SH address. If the
        recorded funding_txid:funding_vout is missing, looks for the newest
        SATORI UTXO at that address and updates the DB to point at it.
        Always stamps utxo_checked_at so we don't re-check for 24 hours.

        Returns the (possibly updated) channel dict.
        """
        p2sh = channel['p2sh_address']
        funding_txid = channel['funding_txid']
        funding_vout = channel['funding_vout']
        try:
            scripthash = EvrmoreWallet.p2shScripthash(p2sh)
            unspents = await asyncio.to_thread(
                self.alias.electrumx.api.getUnspentAssets,
                scripthash, 'SATORI')
            unspents = unspents or []
            found = any(
                u.get('tx_hash') == funding_txid
                and u.get('tx_pos') == funding_vout
                for u in unspents)
            if found:
                await asyncio.to_thread(
                    self.networkDB.update_utxo_checked_at, p2sh)
                channel = await asyncio.to_thread(
                    self.networkDB.get_channel, p2sh)
                return channel
            # UTXO is gone — find the replacement (newest by block height)
            if unspents:
                best = max(unspents, key=lambda u: u.get('height', 0))
                new_txid = best['tx_hash']
                new_vout = best['tx_pos']
                new_sats = self._channelFetchUtxoSatori(
                    new_txid, new_vout, best.get('value', 0))
                await asyncio.to_thread(
                    self.networkDB.update_channel_funding,
                    p2sh, new_txid, new_vout, new_sats)
                logging.info(
                    f'Channel: UTXO liveness check — {p2sh} funding moved '
                    f'from {funding_txid[:12]}…:{funding_vout} to '
                    f'{new_txid[:12]}…:{new_vout} ({new_sats} sats)',
                    color='yellow')
            else:
                # No SATORI UTXOs at this address at all — channel is drained
                await asyncio.to_thread(
                    self.networkDB.update_channel_remainder, p2sh, 0)
                logging.info(
                    f'Channel: UTXO liveness check — {p2sh} has no '
                    f'unspent SATORI, zeroing remainder',
                    color='yellow')
            await asyncio.to_thread(
                self.networkDB.update_utxo_checked_at, p2sh)
            channel = await asyncio.to_thread(
                self.networkDB.get_channel, p2sh)
        except Exception as e:
            logging.warning(
                f'Channel: UTXO liveness check failed for {p2sh}: {e}')
        return channel

    def _channelTimeoutMinutes(self) -> int:
        """Return the configured channel lifetime in minutes (default 7 days).

        Fix L: lowered from 90 days (129,600 min) to 7 days (10,080 min) so
        subscriber funds aren't idle for a quarter year in the failure case.
        """
        return int(config.get().get('channel_timeout_minutes', 44640))

    @staticmethod
    def _channelVerifySenderSig(commitment, channel: dict) -> bool:
        """Verify the sender's ECDSA signature on the commitment's partial tx.

        The commitment carries `sender_sigs[0]` — a DER signature with the
        sighash-flag byte appended, covering vin[0] of `partial_tx_hex` under
        the channel's redeem script. We recompute the sighash and check it
        against the stored sender EVR pubkey. This closes the forgery path
        where a third-party publisher fills in the correct-looking sender
        pubkey fields but cannot sign for the real sender.
        """
        try:
            from evrmore.core import CMutableTransaction
            from evrmore.core.script import CScript, SignatureHash
            from evrmore.core.key import CPubKey
            sigs = getattr(commitment, 'sender_sigs', None) or []
            if not sigs:
                return False
            raw_sig = bytes.fromhex(sigs[0])
            if len(raw_sig) < 2:
                return False
            sighash_flag = raw_sig[-1]
            der_sig = raw_sig[:-1]
            tx = CMutableTransaction.deserialize(
                bytes.fromhex(commitment.partial_tx_hex))
            if not tx.vin:
                return False
            redeem_script = CScript(bytes.fromhex(channel['redeem_script']))
            sighash = SignatureHash(redeem_script, tx, 0, sighash_flag)
            pubkey = CPubKey(bytes.fromhex(channel['sender_pubkey']))
            return bool(pubkey.verify(sighash, der_sig))
        except Exception as e:
            logging.warning(
                f'Channel: signature verification errored for '
                f'{getattr(commitment, "p2sh_address", "?")}: {e}')
            return False

    def _channelPaysAsStated(self, commitment, channel: dict) -> bool:
        """Whether the partial tx pays what the commitment states.

        The sender's signature covers the tx, not the commitment's numbers, so
        the tx's outputs must be exactly the ones sendChannelPayment builds:
        locked − remainder SATORI to the receiver, then any remainder back to
        the channel. A commitment that pays nothing is refused too.
        """
        try:
            from evrmore.core import CMutableTransaction
            locked = int(channel['locked_sats'])
            paid = locked - int(commitment.remainder_sats)
            if paid <= 0:
                return False
            expected = self.alias._compileSatoriOutputs({
                EvrmoreWallet.generateAddress(channel['receiver_pubkey']): paid})
            change = self.alias._compileSatoriChangeOutput(
                satoriSats=paid, gatheredSatoriSats=locked,
                changeAddress=channel['p2sh_address'])
            expected += [change] if change else []
            tx = CMutableTransaction.deserialize(
                bytes.fromhex(commitment.partial_tx_hex))
            return ([(o.nValue, bytes(o.scriptPubKey)) for o in tx.vout]
                    == [(o.nValue, bytes(o.scriptPubKey)) for o in expected])
        except Exception as e:
            logging.warning(
                f'Channel: could not check the outputs of the commitment for '
                f'{getattr(commitment, "p2sh_address", "?")}: {e}')
            return False

    @staticmethod
    def _channelExpiresAt(channel: dict) -> int:
        """Unix time after which the CSV lock is (best-effort) satisfied.

        Uses the real CSV-rounded seconds (512-second granularity for time-
        locks, ~60-second approximation for block-locks). Returns 0 if the
        channel lacks a created_at or a timeout spec.
        """
        created_at = int(channel.get('created_at') or 0)
        if not created_at:
            return 0
        minutes = channel.get('minutes')
        blocks = channel.get('blocks')
        if minutes:
            units = max(1, math.ceil(float(minutes) * 60 / 512))
            return created_at + units * 512
        if blocks:
            return created_at + int(blocks) * 60
        return 0

    async def _channelEnsureAlias(self) -> None:
        """Ensure the alias has a live Electrumx connection (Fix E).

        Channel operations (open, refund, claim, pay) need the alias online.
        On startup the connection may not be ready yet; this retries once after
        a short delay. Raises RuntimeError if the alias is still unreachable
        so the caller gets a clear error instead of a swallowed warning.
        """
        if self.walletManager.isConnected():
            return
        if await asyncio.to_thread(self.walletManager.connect):
            return
        # Retry once after a short wait — the connection often recovers quickly
        await asyncio.sleep(3)
        if await asyncio.to_thread(self.walletManager.connect):
            logging.info('Channel: alias connected on retry', color='green')
            return
        raise RuntimeError(
            'The alias is not connected — channel operation aborted. '
            'The Electrumx connection will be retried on the next cycle.')

    async def openChannel(
        self,
        receiver_pubkey: str,
        amount_sats: int,
        minutes: int = None,
        blocks: int = None,
        receiver_nostr_pubkey: str = None,
    ) -> str:
        """Fund a new payment channel to a receiver (sender/buyer side).

        Locks funds in a 2-of-2 P2SH multisig with a CSV timeout so the
        sender can reclaim if the receiver never claims.  If receiver_nostr_pubkey
        is provided, a KIND_CHANNEL_OPEN announcement is published to all
        connected relays so the receiver can register the channel automatically.

        Args:
            receiver_pubkey: Receiver's alias public key (hex)
            amount_sats: Amount to lock in the channel in satoshis
            minutes: CSV timeout in minutes (mutually exclusive with blocks)
            blocks: CSV timeout in blocks (mutually exclusive with minutes)
            receiver_nostr_pubkey: Receiver's Nostr pubkey for push delivery

        Returns:
            The P2SH address of the new channel
        """
        await self._channelEnsureAlias()
        await asyncio.to_thread(self.alias.getUnspents)
        amount_satori = amount_sats / 1e8
        txid, script_payload = await asyncio.to_thread(
            self.alias.producePaymentChannel,
            receiver_pubkey,
            None,       # sender defaults to our own pubkey
            blocks,
            minutes,
            None,       # memo
            amount_satori,
            True,       # broadcast
        )
        p2sh_address = script_payload['p2sh_address']
        # Persist the actual SATORI amount that landed in the funding UTXO, not
        # the user's requested amount. Query the broadcast tx's output to get
        # the exact on-chain value — producePaymentChannel's internal rounding
        # can shift a sat, and every subsequent commitment would fail to
        # balance inputs/outputs on-chain if we stored the request.
        funding_vout = script_payload['funding_vout'] or 0
        actual_locked = await asyncio.to_thread(
            self._channelFetchUtxoSatori,
            script_payload['funding_txid'],
            funding_vout,
            amount_sats)
        # Single shared timestamp for local DB + announcement so sender and
        # receiver agree on the CSV-timer anchor (mirrors refundChannel).
        open_ts = int(time.time())
        await asyncio.to_thread(
            self.networkDB.save_channel,
            p2sh_address,
            self.alias.pubkey,
            receiver_pubkey,
            script_payload['redeem_script_hex'],
            script_payload['funding_txid'],
            script_payload['funding_vout'] or 0,
            actual_locked,
            actual_locked,  # remainder starts equal to locked
            True,            # is_sender
            blocks,
            minutes,
            sender_nostr_pubkey=self.nostrPubkey or '',
            receiver_nostr_pubkey=receiver_nostr_pubkey or '',
            created_at=open_ts,
        )
        logging.info(
            f'Channel: opened {p2sh_address} '
            f'amount={amount_sats} sats receiver={receiver_pubkey}',
            color='green')
        # Announce to receiver via Nostr so they can register the channel
        if receiver_nostr_pubkey:
            from satorilib.satori_nostr.models import ChannelOpen
            channel_open = ChannelOpen(
                p2sh_address=p2sh_address,
                sender_pubkey=self.alias.pubkey,
                receiver_pubkey=receiver_pubkey,
                redeem_script=script_payload['redeem_script_hex'],
                funding_txid=script_payload['funding_txid'],
                funding_vout=script_payload['funding_vout'] or 0,
                locked_sats=actual_locked,
                blocks=blocks,
                minutes=minutes,
                timestamp=open_ts,
                sender_nostr_pubkey=self.nostrPubkey or '',
            )
            for client in self._networkClients.values():
                try:
                    await client.publish_channel_open(
                        channel_open, receiver_nostr_pubkey)
                except Exception as e:
                    logging.warning(
                        f'Channel: failed to announce open: {e}')
        return p2sh_address

    async def sendChannelPayment(
        self,
        p2sh_address: str,
        pay_amount_sats: int,
        stream_name: str = '',
    ) -> None:
        """Issue a payment commitment to the receiver over Nostr (sender side).

        Builds a half-signed transaction and publishes it to all connected
        relays. The receiver's _channelListen loop picks it up and broadcasts.

        The partial tx contains only the P2SH channel input and SATORI outputs
        (no EVR inputs). The receiver handles the mining fee via 3-path logic:
        PATH A (fee embedded), PATH B (receiver adds EVR), PATH C (Mundo).

        Args:
            p2sh_address: The channel to pay from
            pay_amount_sats: Amount to pay the receiver this round (sats)
        """
        channel = await asyncio.to_thread(
            self.networkDB.get_channel, p2sh_address)
        if not channel:
            raise ValueError(f'Unknown channel: {p2sh_address}')
        expires_at = self._channelExpiresAt(channel)
        if expires_at and int(time.time()) >= expires_at:
            raise ValueError(
                f'Channel {p2sh_address} has expired — the sender can now '
                f'reclaim, so new commitments would race that reclaim and '
                f'are not safe to send')
        # UTXO liveness check: if we haven't verified the funding UTXO
        # on-chain in the last 24 hours, query electrum to make sure it's
        # still unspent. If the receiver claimed and we missed the Nostr
        # settlement, this catches it from the source of truth.
        UTXO_CHECK_INTERVAL = 86400  # 24 hours
        utxo_checked_at = channel.get('utxo_checked_at', 0) or 0
        if int(time.time()) - utxo_checked_at > UTXO_CHECK_INTERVAL:
            channel = await self._channelVerifyUtxo(channel)
        if pay_amount_sats > channel['remainder_sats']:
            raise ValueError(
                f'Pay amount {pay_amount_sats} exceeds channel remainder '
                f'{channel["remainder_sats"]}')
        from evrmore.core.script import CScript
        from satorilib.satori_nostr.models import ChannelCommitment
        from satorilib.wallet.utils.transaction import TxUtils
        redeem_script = CScript(bytes.fromhex(channel['redeem_script']))
        locked_sats = channel['locked_sats']
        cumulative_sats = (
            locked_sats - channel['remainder_sats'] + pay_amount_sats)
        # The channel stores the receiver's 33-byte alias pubkey, but the
        # partial tx output needs a P2PKH address string.
        receiver_address = EvrmoreWallet.generateAddress(
            channel['receiver_pubkey'])
        # Build partial tx with ONLY the P2SH input and SATORI outputs.
        # No EVR inputs are included — the receiver resolves the fee via
        # 3-path logic so the sender doesn't need EVR to send micropayments.
        if self.alias.divisibility == 0:
            await asyncio.to_thread(self.alias.getReadyToSend)
        def _build_partial_tx():
            sat_sats = TxUtils.roundSatsDownToDivisibility(
                sats=cumulative_sats,
                divisibility=self.alias.divisibility)
            change_out = self.alias._compileSatoriChangeOutput(
                satoriSats=sat_sats,
                gatheredSatoriSats=locked_sats,
                changeAddress=channel['p2sh_address'])
            return self.alias._compileClaimOnP2SHMultiSigStart(
                toAddress=receiver_address,
                satoriSats=sat_sats,
                feeOverride=None,
                fundingTxIds=[channel['funding_txid']],
                fundingVouts=[channel['funding_vout']],
                extraVins=[],
                extraVouts=[change_out] if change_out else [])
        tx = await asyncio.to_thread(_build_partial_tx)
        sig = await asyncio.to_thread(
            self.alias.paymentChannelMultisigTransactionMiddle,
            tx,
            redeem_script,
            0,    # vinIndex
            None, # sighashFlag — use default SIGHASH_SINGLE|ANYONECANPAY (0x83)
        )
        remainder = channel['remainder_sats'] - pay_amount_sats
        commitment = ChannelCommitment(
            p2sh_address=p2sh_address,
            sender_pubkey=self.alias.pubkey,
            receiver_pubkey=channel['receiver_pubkey'],
            partial_tx_hex=tx.serialize().hex(),
            sender_sigs=[sig.hex()],
            pay_amount_sats=pay_amount_sats,
            remainder_sats=remainder,
            fee=0,  # no fee embedded; receiver handles via 3-path
            timestamp=int(time.time()),
            stream_name=stream_name,
        )
        # The Nostr `p` tag must be a 32-byte x-only Nostr pubkey — that is a
        # different value from the 33-byte alias pubkey stored in
        # channel['receiver_pubkey'], so we thread the persisted nostr pubkey
        # from the channel row into the library call.
        receiver_nostr_pubkey = channel.get('receiver_nostr_pubkey') or ''
        for client in self._networkClients.values():
            try:
                await client.publish_commitment(
                    commitment, receiver_nostr_pubkey)
            except Exception as e:
                logging.warning(f'Channel: failed to publish commitment: {e}')
        # Update sender's remainder so cumulative tracking is correct
        await asyncio.to_thread(
            self.networkDB.update_channel_remainder,
            p2sh_address,
            remainder)
        # Store the sent commitment so we can re-send it if the receiver
        # never responds (gap recovery: buyer re-publishes as a reminder).
        await asyncio.to_thread(
            self.networkDB.store_pending_commitment,
            p2sh_address, commitment.to_json())
        logging.info(
            f'Channel: published commitment {p2sh_address} '
            f'pay={pay_amount_sats} sats remainder={remainder} sats',
            color='cyan')

    async def reclaimChannel(self, p2sh_address: str) -> str:
        """Reclaim locked SATORI after the CSV timeout has expired (sender side).

        PATH A: sender has EVR → gather EVR for fees, build reclaim tx using
                the CSV single-sig unlock path (OP_FALSE branch), sign with
                SIGHASH_ALL, and broadcast directly.
        PATH B: no EVR → _reclaimChannelViaMundo pays the mining fee via a
                SATORI fee output, signing with SIGHASH_ALL|ANYONECANPAY so
                Mundo can add its EVR input.

        Args:
            p2sh_address: The channel to reclaim

        Returns:
            The broadcast txid
        """
        import math
        from evrmore.core.script import CScript, OP_FALSE, SIGHASH_ALL
        from satorilib.wallet.concepts.transaction import TransactionFailure
        from satorilib.wallet.utils.transaction import TxUtils

        await asyncio.to_thread(self.alias.getUnspents)
        channel = await asyncio.to_thread(
            self.networkDB.get_channel, p2sh_address)
        if not channel:
            raise ValueError(f'Unknown channel: {p2sh_address}')

        redeem_script = CScript(bytes.fromhex(channel['redeem_script']))

        # Compute CSV sequence value from stored timeout
        CSV_TIME_BIT = 0x00400000
        CSV_UNIT_SECS = 512
        if channel.get('blocks'):
            csv_value = int(channel['blocks'])
        elif channel.get('minutes'):
            csv_value = CSV_TIME_BIT | max(
                1, math.ceil(int(channel['minutes']) * 60 / CSV_UNIT_SECS))
        else:
            raise ValueError(
                f'Channel {p2sh_address}: no timeout (blocks/minutes) defined')

        sat_sats = TxUtils.roundSatsDownToDivisibility(
            sats=channel['locked_sats'],
            divisibility=self.alias.divisibility)

        def _build_standard_reclaim():
            """PATH A: gather EVR, build csv reclaim tx, sign, broadcast."""
            from evrmore.core.script import CScript, OP_FALSE, SIGHASH_ALL
            # P2SH scriptSig is large (~200 bytes); use size-aware fee estimate
            # (2 inputs: P2SH + EVR, 2 outputs: SATORI + EVR change)
            fee = TxUtils.estimatedFee(inputCount=2, outputCount=2)
            # raises TransactionFailure if not enough EVR
            gathered_utxos, gathered_sats = self.alias._gatherCurrencyUnspents(
                feeOverride=fee)
            txins_evr, txin_scripts_evr = self.alias._compileInputs(
                gatheredCurrencyUnspents=gathered_utxos)
            evr_change_out = self.alias._compileCurrencyChangeOutput(
                gatheredCurrencySats=gathered_sats,
                fee=fee)
            # Build bare tx: P2SH vin + EVR vins, SATORI output + EVR change
            tx = self.alias._compileClaimOnP2SHMultiSigStart(
                toAddress=self.alias.address,
                satoriSats=sat_sats,
                fundingTxIds=[channel['funding_txid']],
                fundingVouts=[channel['funding_vout']],
                extraVins=txins_evr,
                extraVouts=[evr_change_out] if evr_change_out else [])
            # Set CSV fields BEFORE signing (they are part of the sighash)
            tx.nVersion = 2
            tx.vin[0].nSequence = csv_value
            # Sign P2SH vin[0] with SIGHASH_ALL (single-sig CSV path)
            sig = self.alias._compileClaimOnP2SHMultiSigMiddle(
                tx, redeem_script, 0, SIGHASH_ALL)
            # redeemParams() must return just the unlock prefix (no sig arg)
            def redeem_params_csv():
                return CScript([sig, OP_FALSE])
            # Set P2SH scriptSig and sign EVR vins
            self.alias._compileClaimOnP2SHMultiSigEnd(
                tx, redeem_script, redeem_params_csv, 1, txin_scripts_evr)
            return self.alias.broadcast(self.alias._txToHex(tx))

        def _check_broadcast(result):
            from satorilib.wallet.concepts.transaction import TransactionFailure
            if isinstance(result, dict) and result.get('code') is not None:
                raise TransactionFailure(
                    f'broadcast rejected: {result.get("message", result)}')
            return result

        try:
            txid = _check_broadcast(await asyncio.to_thread(_build_standard_reclaim))
        except TransactionFailure as e:
            err = str(e).lower()
            # Chain-side rejections that Mundo fallback cannot help with
            if 'non-final' in err or 'nonfinal' in err:
                raise TransactionFailure(
                    'reclaim not yet valid on-chain — the CSV lock uses '
                    'median-time-past which lags real time by ~30-60 min. '
                    'The UI shows "expired" at the nominal timeout, but the '
                    'network will only accept the reclaim once enough blocks '
                    'have confirmed past that time. Try again later.')
            if 'broadcast rejected' in err:
                raise
            # Otherwise assume EVR gathering failed → PATH B via Mundo
            txid = await self._reclaimChannelViaMundo(
                channel=channel,
                redeem_script=redeem_script,
                csv_value=csv_value,
                sat_sats=sat_sats)

        # Zero the remainder so no payments are attempted against the spent UTXO.
        # The rest of the channel row (keys, redeem_script, etc.) stays intact.
        await asyncio.to_thread(
            self.networkDB.update_channel_remainder, p2sh_address, 0)
        logging.info(
            f'Channel: reclaimed {p2sh_address} — txid={txid}',
            color='yellow')
        # Refresh UTXOs so the alias's balance reflects the reclaimed funds
        await asyncio.to_thread(self.alias.getUnspents)
        return txid

    async def _reclaimChannelViaMundo(
        self,
        channel: dict,
        redeem_script,
        csv_value: int,
        sat_sats: int,
    ) -> str:
        """PATH B reclaim: sender has no EVR — pay SATORI fee to Mundo.

        Fix J — idempotent retry: same tier A/B/C cache pattern as
        _claimChannelViaMundo. Uses 'reclaim_' prefix in _mundoCache key.
        """
        import requests as _requests
        from evrmore.core import (
            CMutableTransaction, CMutableTxIn, CMutableTxOut, COutPoint, lx)
        from evrmore.core.script import (
            CScript, SIGHASH_ALL, SIGHASH_ANYONECANPAY,
            OP_EVR_ASSET, OP_DROP, OP_FALSE)
        from evrmore.wallet import CEvrmoreAddress
        from satorilib.wallet.concepts.transaction import AssetTransaction, TransactionFailure
        from satorilib.wallet.utils.transaction import TxUtils

        MUNDO_URL = os.environ.get('MUNDO_URL', 'https://mundo.satorinet.org')
        cache_key = f'reclaim_{channel["p2sh_address"]}'
        cached = self._mundoCache.get(cache_key, {})

        # ── Tier A: fully-signed tx cached ──────────────────────────────
        if cached.get('signed_hex'):
            logging.info(
                f'Channel: Mundo reclaim retry tier A for '
                f'{channel["p2sh_address"]}', color='cyan')
            try:
                result = await asyncio.to_thread(
                    self.alias.broadcast, cached['signed_hex'])
                if isinstance(result, dict) and result.get('code') is not None:
                    raise TransactionFailure(
                        f'broadcast rejected: {result.get("message", result)}')
                self._mundoCache.pop(cache_key, None)
                return result
            except Exception as e:
                logging.warning(
                    f'Channel: cached reclaim tx failed: {e} — rebuilding')
                self._mundoCache.pop(cache_key, None)

        # ── Tier B: incomplete tx cached, re-post to Mundo ──────────────
        if cached.get('incomplete_hex') and cached.get('fee_sats_reserved'):
            logging.info(
                f'Channel: Mundo reclaim retry tier B for '
                f'{channel["p2sh_address"]}', color='cyan')
            try:
                def _mundo_post_cached():
                    resp = _requests.post(
                        f'{MUNDO_URL}/simple_partial/broadcast/evrmore'
                        f'/{cached["fee_sats_reserved"]}/{cached["fee_sats"]}/0',
                        params={'signOnly': 'true'},
                        data=cached['incomplete_hex'],
                        headers={'Content-Type': 'text/plain'},
                        timeout=30)
                    resp.raise_for_status()
                    return resp.text
                signed_hex = await asyncio.to_thread(_mundo_post_cached)
                self._mundoCache[cache_key] = {
                    **cached, 'signed_hex': signed_hex}
                result = await asyncio.to_thread(
                    self.alias.broadcast, signed_hex)
                if isinstance(result, dict) and result.get('code') is not None:
                    raise TransactionFailure(
                        f'broadcast rejected: {result.get("message", result)}')
                self._mundoCache.pop(cache_key, None)
                return result
            except Exception as e:
                logging.warning(
                    f'Channel: Mundo reclaim tier B failed: {e} — full rebuild')
                self._mundoCache.pop(cache_key, None)

        # ── Tier C: full build ──────────────────────────────────────────

        # Step 1: find sender's SATORI UTXO
        satori_utxo = None
        for u in sorted(
            [u for u in (self.alias.unspentAssets or [])
             if u.get('name', u.get('asset')) == 'SATORI'
             and u.get('value', 0) > 0],
            key=lambda x: x.get('value', 0)
        ):
            satori_utxo = u
            break
        if not satori_utxo:
            raise ValueError(
                f'Channel {channel["p2sh_address"]}: no EVR and no SATORI — '
                f'cannot cover the mining fee to reclaim this channel')

        # Step 2: compute final tx shape for Mundo fee request
        # Inputs: 1 P2SH + 1 SATORI + 1 Mundo EVR
        # Outputs: 1 SATORI→sender + 1 SATORI fee + 1 SATORI change + 1 EVR change
        final_input_count = 3
        final_output_count = 4

        def _request_mundo():
            resp = _requests.get(
                f'{MUNDO_URL}/simple_partial/request/evrmore',
                params={
                    'inputCount': final_input_count,
                    'outputCount': final_output_count},
                timeout=15)
            resp.raise_for_status()
            return resp.json()

        mundo_data = await asyncio.to_thread(_request_mundo)
        mundo_satori_fee = int(mundo_data['satoriFeeAmount'])
        mundo_satori_fee_addr = mundo_data['satoriFeeAddress']
        mundo_evr_change_addr = mundo_data.get('changeAddress', '')
        mundo_evr_change_amt = int(mundo_data.get('changeAmount', 0))
        fee_sats_reserved = int(mundo_data['feeSatsReserved'])
        fee_sats = int(mundo_data['feeSats'])

        satori_value = satori_utxo['value']
        if satori_value < mundo_satori_fee:
            raise ValueError(
                f'Channel: SATORI UTXO ({satori_value} sats) < '
                f'Mundo fee ({mundo_satori_fee} sats)')

        # Step 3: build tx
        p2sh_txin = CMutableTxIn(
            COutPoint(lx(channel['funding_txid']), channel['funding_vout']))
        satori_txin = CMutableTxIn(
            COutPoint(lx(satori_utxo['tx_hash']), satori_utxo['tx_pos']))
        satori_vin_idx = 1  # vin[0]=P2SH, vin[1]=SATORI

        def _satori_asset_script(address: str, amount_sats: int) -> CScript:
            return CScript([
                *CEvrmoreAddress(address).to_scriptPubKey(),
                OP_EVR_ASSET,
                bytes.fromhex(
                    AssetTransaction.satoriHex(self.alias.symbol) +
                    TxUtils.padHexStringTo8Bytes(
                        TxUtils.intToLittleEndianHex(amount_sats))),
                OP_DROP])

        vouts = [
            # SATORI back to sender
            CMutableTxOut(0, _satori_asset_script(self.alias.address, sat_sats)),
            # SATORI fee to Mundo
            CMutableTxOut(0, _satori_asset_script(mundo_satori_fee_addr, mundo_satori_fee)),
        ]
        satori_change = satori_value - mundo_satori_fee
        if satori_change > 0:
            vouts.append(CMutableTxOut(
                0, _satori_asset_script(self.alias.address, satori_change)))
        if mundo_evr_change_addr and mundo_evr_change_amt > 0:
            vouts.append(CMutableTxOut(
                mundo_evr_change_amt,
                CEvrmoreAddress(mundo_evr_change_addr).to_scriptPubKey()))

        new_tx = CMutableTransaction([p2sh_txin, satori_txin], vouts)

        # Step 4: set CSV fields BEFORE signing
        new_tx.nVersion = 2
        new_tx.vin[0].nSequence = csv_value

        # Step 5: sign P2SH vin[0] with 0x81 (CSV single-sig branch)
        mundo_sighash = SIGHASH_ALL | SIGHASH_ANYONECANPAY  # 0x81
        p2sh_sig = await asyncio.to_thread(
            self.alias.paymentChannelMultisigTransactionMiddle,
            new_tx, redeem_script, 0, mundo_sighash)
        new_tx.vin[0].scriptSig = CScript([p2sh_sig, OP_FALSE]) + redeem_script

        # Step 6: sign SATORI vin[1] with 0x81
        _, satori_scripts = await asyncio.to_thread(
            self.alias._compileInputs,
            [],              # gatheredCurrencyUnspents
            [satori_utxo],  # gatheredSatoriUnspents
        )
        await asyncio.to_thread(
            self.alias._signInput,
            new_tx, satori_vin_idx, satori_txin,
            satori_scripts[0], mundo_sighash)

        # Cache the signed incomplete tx (tier B on retry)
        incomplete_hex = new_tx.serialize().hex()
        self._mundoCache[cache_key] = {
            'incomplete_hex': incomplete_hex,
            'fee_sats_reserved': fee_sats_reserved,
            'fee_sats': fee_sats,
        }

        # Step 7: POST to Mundo (signOnly=true)
        def _broadcast_via_mundo():
            resp = _requests.post(
                f'{MUNDO_URL}/simple_partial/broadcast/evrmore'
                f'/{fee_sats_reserved}/{fee_sats}/0',
                params={'signOnly': 'true'},
                data=incomplete_hex,
                headers={'Content-Type': 'text/plain'},
                timeout=30)
            resp.raise_for_status()
            return resp.text

        signed_hex = await asyncio.to_thread(_broadcast_via_mundo)
        # Cache the fully-signed tx (tier A on retry)
        self._mundoCache[cache_key] = {
            **self._mundoCache.get(cache_key, {}), 'signed_hex': signed_hex}

        # Step 8: broadcast the fully-signed tx
        result = await asyncio.to_thread(self.alias.broadcast, signed_hex)
        if isinstance(result, dict) and result.get('code') is not None:
            raise TransactionFailure(
                f'broadcast rejected: {result.get("message", result)}')
        self._mundoCache.pop(cache_key, None)
        return result

    # ── End channel support ───────────────────────────────────────────────────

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
        if not pubs:
            return
        for pub in pubs:
            try:
                source = {}
                if pub.get('source_stream_name'):
                    source['source_stream_name'] = pub['source_stream_name']
                    source['source_provider_pubkey'] = pub.get(
                        'source_provider_pubkey', '')
                # Include our alias pubkey so subscribers can auto-open
                # payment channels without any manual configuration.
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
                                         game: Union[str, None] = None) -> int:
        """Publish an observation to all connected relays. `game` is the
        game a prediction of one of central's streams is for (_networkGame).

        Returns the number of relays that accepted the publish. Zero means
        the seq_num advanced locally but nothing reached the network — the
        caller should surface that as a warning rather than a success.
        """
        from satorilib.satori_nostr.models import (
            DatastreamObservation, DatastreamMetadata)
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
        ts = int(time.time())
        await asyncio.to_thread(
            self.networkDB.save_observation,
            stream_name, self.nostrPubkey, str(value), None, seq_num, ts)
        observation = DatastreamObservation(
            stream_name=stream_name,
            timestamp=int(time.time()),
            value=value,
            seq_num=seq_num,
            **({'game': game} if game else {}))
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
        # Score bounty predictions for this observation (host side).
        # The host publishes observations but doesn't subscribe to its own
        # stream, so _networkProcessObservation never fires for its own data.
        await self._bountyScoreAndPay(
            stream_name=stream_name,
            provider_pubkey=self.nostrPubkey,
            seq_num=seq_num,
            raw_value=value,
        )
        if delivered == 0:
            logging.warning(
                f'Network: {stream_name} seq={seq_num} not delivered '
                f'(no connected relays) — seq advanced locally only')
        return delivered

    async def _networkSend(self, observation, metadata) -> int:
        """Send an observation to every connected relay at the same time, so
        a relay that hangs does not hold back the others. Returns how many
        took it."""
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
            if await self._networkSend(observation, metadata):
                if self._networkUnsent.get(stream_name, (None,))[0] is observation:
                    del self._networkUnsent[stream_name]

    def publishObservation(self, stream_name: str, value):
        """Publish an observation from a sync context (e.g. Flask route, engine).

        Broadcasts to all connected relays. Non-blocking.
        """
        if not hasattr(self, '_networkSecretHex'):
            return
        loop = getattr(self, '_networkLoop', None)
        if loop is None or loop.is_closed():
            logging.warning('Network: cannot publish — network loop not running')
            return
        asyncio.run_coroutine_threadsafe(
            self._networkPublishObservation(stream_name, value),
            loop)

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
        """Publish unsubscribe to all connected relays."""
        for relay_url, client in self._networkClients.items():
            try:
                await client.unsubscribe_datastream(
                    stream_name, provider_pubkey)
                logging.info(
                    f'Network: published unsubscribe for {stream_name} '
                    f'on {relay_url}', color='green')
            except Exception as e:
                logging.warning(
                    f'Network: unsubscribe publish failed on {relay_url}: {e}')

    def tombstonePublicationSync(self, stream_name: str):
        """Publish a tombstone (deleted) Kind 34600 announcement for a removed
        publication to all known relays. Non-blocking — runs in a background thread.

        Replaces the original announcement so other nodes stop discovering the stream.
        """
        from satorilib.satori_nostr import SatoriNostrConfig
        if not hasattr(self, '_networkSecretHex'):
            return
        def run():
            loop = asyncio.new_event_loop()
            try:
                loop.run_until_complete(
                    self._tombstoneNow(stream_name, SatoriNostrConfig))
            finally:
                loop.close()
        threading.Thread(target=run, daemon=True).start()

    async def _tombstoneNow(self, stream_name: str, ConfigClass):
        """Connect to all known relays and publish a tombstone for stream_name."""
        from satorilib.satori_nostr.models import DatastreamMetadata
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
                    cadence = src['cadence_seconds']
                    existing = self._dataSourceTasks.get(sn)
                    if existing is not None:
                        task, prev_cadence = existing
                        if not task.done() and prev_cadence == cadence:
                            continue  # healthy, no change
                        task.cancel()  # crashed or cadence changed
                    new_task = asyncio.create_task(
                        self._networkDataSourceWorker(src, pub))
                    self._dataSourceTasks[sn] = (new_task, cadence)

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
        for relay_url in relay_urls:
            client = await self._networkConnect(relay_url, ConfigClass)
            if not client:
                continue
            try:
                streams = [
                    s for s in await client.discover_datastreams(limit=None)
                    if not self._networkIsPrediction(s)]
                fresh = await self._networkCheckFreshnessBatch(
                    client, streams)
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

    async def _networkDiscoverRelay(self, relay_url: str, ConfigClass):
        """Discover streams on a single relay. Returns list of stream dicts."""
        client = await self._networkConnect(relay_url, ConfigClass)
        if not client:
            return []
        result = []
        try:
            streams = [
                s for s in await client.discover_datastreams(limit=None)
                if not self._networkIsPrediction(s)]
            fresh = await self._networkCheckFreshnessBatch(client, streams)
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
        return result

    def discoverRelaySync(self, relay_url: str) -> list:
        """Discover streams on a single relay from a sync context.

        Blocks until discovery completes and returns the stream list.
        """
        from satorilib.satori_nostr import SatoriNostrConfig
        if not hasattr(self, '_networkSecretHex'):
            return []
        loop = getattr(self, '_networkLoop', None)
        if loop is None or loop.is_closed():
            return []
        future = asyncio.run_coroutine_threadsafe(
            self._networkDiscoverRelay(relay_url, SatoriNostrConfig), loop)
        return future.result(timeout=30)

    def _neededRelays(self) -> set:
        """Relays we want persistent connections to.

        Active subscriptions pin their specific relay. Active publications
        pin every known relay — the publisher broadcasts to all of them and
        needs the connection alive between publishes to keep settlement /
        tombstone listeners running and to stay discoverable.

        With central's relay plan: the relays held from it, the relay of
        each subscription that is not to one of central's streams (those
        arrive on the held relays), and, with active publications, the
        relays added in Settings.
        """
        subs = self.networkDB.get_active()
        if self._networkPlanRelays():
            publisher = self._networkPlan.get('publisher')
            needed = set(self._networkHeld)
            needed |= {s['relay_url'] for s in subs
                       if s.get('relay_url') and s['provider_pubkey'] != publisher}
            if self.networkDB.get_active_publications():
                needed |= {r['relay_url']
                           for r in self.networkDB.get_user_added_relays()}
            return needed
        needed = {s['relay_url'] for s in subs}
        if self.networkDB.get_active_publications():
            for r in self.networkDB.get_relays():
                needed.add(r['relay_url'])
        return needed

    # ── Bounty sync wrappers ──────────────────────────────────

    def announceBountySync(self, bounty_data: dict) -> None:
        """Announce a bounty on all connected relays (sync context)."""
        from satorilib.satori_nostr.models import BountyAnnouncement
        if not hasattr(self, '_networkSecretHex') or not self._networkClients:
            return
        loop = getattr(self, '_networkLoop', None)
        if loop is None or loop.is_closed():
            return
        import json as _json
        bounty = BountyAnnouncement(
            stream_name=bounty_data['stream_name'],
            stream_provider_pubkey=bounty_data['stream_provider_pubkey'],
            host_pubkey=self.nostrPubkey,
            pay_per_obs_sats=int(bounty_data['pay_per_obs_sats']),
            paid_predictors=int(bounty_data['paid_predictors']),
            competing_predictors=int(bounty_data['competing_predictors']),
            scoring_metric=bounty_data['scoring_metric'],
            scoring_params=bounty_data.get('scoring_params', {}),
            horizon=int(bounty_data.get('horizon', 1)),
            active=True,
            timestamp=int(time.time()),
        )
        async def _announce():
            for client in self._networkClients.values():
                try:
                    await client.announce_bounty(bounty)
                except Exception as e:
                    logging.warning(f'Bounty: announce failed: {e}')
        asyncio.run_coroutine_threadsafe(_announce(), loop)

    def closeBountySync(
        self, stream_name: str, stream_provider_pubkey: str
    ) -> None:
        """Close a bounty on all connected relays (sync context)."""
        from satorilib.satori_nostr.models import BountyAnnouncement
        if not hasattr(self, '_networkSecretHex') or not self._networkClients:
            return
        loop = getattr(self, '_networkLoop', None)
        if loop is None or loop.is_closed():
            return
        row = self.networkDB.get_bounty(
            stream_name, stream_provider_pubkey, self.nostrPubkey)
        if not row:
            return
        import json as _json
        bounty = BountyAnnouncement(
            stream_name=row['stream_name'],
            stream_provider_pubkey=row['stream_provider_pubkey'],
            host_pubkey=row['host_pubkey'],
            pay_per_obs_sats=row['pay_per_obs_sats'],
            paid_predictors=row['paid_predictors'],
            competing_predictors=row['competing_predictors'],
            scoring_metric=row['scoring_metric'],
            scoring_params=_json.loads(row.get('scoring_params', '{}')),
            horizon=row.get('horizon', 1),
            active=False,
            timestamp=int(time.time()),
        )
        async def _close():
            for client in self._networkClients.values():
                try:
                    await client.close_bounty(bounty)
                except Exception as e:
                    logging.warning(f'Bounty: close failed: {e}')
        asyncio.run_coroutine_threadsafe(_close(), loop)

    def discoverBountiesSync(self, active_only: bool = True) -> list:
        """Discover bounties from connected relays (sync context)."""
        if not self._networkClients:
            return self.networkDB.get_all_bounties(active_only=active_only)
        loop = getattr(self, '_networkLoop', None)
        if loop is None or loop.is_closed():
            return self.networkDB.get_all_bounties(active_only=active_only)
        async def _discover():
            seen: dict[str, tuple[int, dict]] = {}
            for client in self._networkClients.values():
                try:
                    comps = await client.discover_bounties(
                        active_only=active_only)
                    for c in comps:
                        d = c.d_tag()
                        if d not in seen or c.timestamp > seen[d][0]:
                            seen[d] = (c.timestamp, c.to_dict())
                except Exception as e:
                    logging.warning(f'Bounty: discover failed: {e}')
            return [v for _, v in seen.values()]
        future = asyncio.run_coroutine_threadsafe(_discover(), loop)
        try:
            return future.result(timeout=15)
        except Exception:
            return self.networkDB.get_all_bounties(active_only=active_only)

    async def _incomingPredictionsLoop(self, client, relay_url: str):
        """Consume incoming prediction submissions from a relay client (host side).

        Runs as a background async task. Stores each received prediction in the
        DB keyed by (stream_name, stream_provider_pubkey, predictor_pubkey, seq_num).
        The scoring pipeline reads from the DB when an observation arrives.

        A prediction's time is this host's clock as it arrives, not the time
        its DM states, which is its sender's to write: the scorer's late
        cutoff runs on it. So one that arrives after its observation is
        late, and nothing scores it.
        """
        logging.info(f'Bounty: listening for predictions on {relay_url}')
        try:
            async for inbound in client.incoming_predictions():
                try:
                    p = inbound.prediction
                    await asyncio.to_thread(
                        self.networkDB.save_bounty_prediction,
                        stream_name=p.stream_name,
                        stream_provider_pubkey=p.stream_provider_pubkey,
                        predictor_pubkey=p.predictor_pubkey,
                        host_pubkey=self.nostrPubkey,
                        seq_num=p.seq_num,
                        predicted_value=str(p.predicted_value),
                        received_at=int(time.time()),
                        predictor_alias_pubkey=getattr(
                            p, 'predictor_alias_pubkey', None),
                    )
                    logging.info(
                        f'Bounty: received prediction from '
                        f'{p.predictor_pubkey[:12]}… for {p.stream_name} '
                        f'seq={p.seq_num}')
                except Exception as e:
                    logging.warning(f'Bounty: failed to save prediction: {e}')
        except asyncio.CancelledError:
            return
        except Exception as e:
            logging.warning(
                f'Bounty: prediction listener stopped on {relay_url}: {e}')

    async def submitPrediction(
        self,
        stream_name: str,
        stream_provider_pubkey: str,
        host_pubkey: str,
        seq_num: int,
        predicted_value: float,
    ) -> None:
        """Submit a prediction to a bounty host on all connected relays (predictor side).

        The predictor's alias pubkey is attached so the host can open a
        payment channel back without needing a separate directory lookup.
        """
        alias_pubkey = getattr(
            getattr(self, 'alias', None), 'pubkey', None) or ''
        for client in self._networkClients.values():
            try:
                await client.submit_prediction(
                    stream_name=stream_name,
                    stream_provider_pubkey=stream_provider_pubkey,
                    host_pubkey=host_pubkey,
                    seq_num=seq_num,
                    predicted_value=predicted_value,
                    predictor_alias_pubkey=alias_pubkey,
                )
            except Exception as e:
                logging.warning(f'Bounty: submit prediction failed: {e}')

    def submitPredictionSync(
        self,
        stream_name: str,
        stream_provider_pubkey: str,
        host_pubkey: str,
        seq_num: int,
        predicted_value: float,
    ) -> None:
        """Submit a prediction from a sync context (e.g. prediction engine callback)."""
        loop = getattr(self, '_networkLoop', None)
        if loop is None or loop.is_closed() or not self._networkClients:
            return
        asyncio.run_coroutine_threadsafe(
            self.submitPrediction(
                stream_name, stream_provider_pubkey,
                host_pubkey, seq_num, predicted_value),
            loop)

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
            for client in self._networkClients.values():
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
                if relay_url not in self._networkHeld:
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
            elif relay_url not in self._networkHeld:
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
                if result:
                    logging.info(f"✓ Batch predictions submitted: {result['successful']}/{result['total_submitted']}", color='green')
                else:
                    logging.warning("Failed to submit batch predictions", color='yellow')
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
                                        storage=self.aiengine.storage)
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
        while True:
            time.sleep(60 * 60 * 6)  # Check every 6 hours
            current_time = time.time()
            if self.latestObservationTime and (current_time - self.latestObservationTime > 60*60*24):
                logging.warning("No observations in 24 hours, restarting", print=True)
                self.triggerRestart()
            if hasattr(self, 'server') and hasattr(self.server, 'checkinCheck') and self.server.checkinCheck():
                logging.warning("Server check failed, restarting", print=True)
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
        self.setupDefaultStream()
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
        self.setupDefaultStream()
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
        """Register peer with central-lite server."""
        x = 30
        attempt = 0
        while True:
            attempt += 1
            try:
                # Register the alias, with the wallet's link once there is
                # one (made when the wallet is unlocked, kept beside the keys)
                answer = self.server.checkin(
                    walletLink=readWalletLink(),
                    nostrPubkey=self.nostrPubkey,
                    version=VERSION)
                self.linkedWalletAddress = answer.get('walletAddress')

                logging.info("authenticated with central-lite", color="green")
                break
            except Exception as e:
                logging.warning(f"connecting to central err: {e}")
            x = x * 1.5 if x < 60 * 60 * 6 else 60 * 60 * 6
            logging.warning(f"trying again in {x}")
            time.sleep(x)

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

    def getMatchingStream(self, streamId: StreamId) -> Union[StreamId, None]:
        for stream in self.publications:
            if stream.streamId == streamId:
                return stream.predicting
            if stream.predicting == streamId:
                return stream.streamId
        return None

    def setupDefaultStream(self):
        """Setup hard-coded default stream for central-lite.

        Central-lite has a single observation stream, so we create one
        subscription/publication pair for the engine to work with.
        """
        # Create subscription stream (input observations)
        sub_id = StreamId(
            source="central-lite",
            author="satori",
            stream="observations",
            target=""
        )
        subscription = Stream(streamId=sub_id)

        # Create publication stream (output predictions)
        pub_id = StreamId(
            source="central-lite",
            author="satori",
            stream="predictions",
            target=""
        )
        publication = Stream(streamId=pub_id, predicting=sub_id)

        # Assign to neuron
        self.subscriptions = [subscription]
        self.publications = [publication]

        # Suppress log for default stream to reduce noise
        # logging.info(f"Default stream configured: {sub_id.uuid}", color="green")

    def ensureEngine(self) -> Union[Engine, None]:
        """Construct the AI Engine if it does not exist yet (idempotent, thread-safe).

        One Engine instance backs BOTH the relay and central prediction paths,
        holding every StreamModel in a single registry. It is built
        unconditionally -- even with no central stream assignments -- because the
        relay path needs it available before relay observations start arriving,
        and an Engine with zero initial streams is a valid (empty) registry.

        Call this AFTER setupDefaultStream() and createServerConn() so the engine
        is built with the central subscriptions and a live server.
        """
        if self.aiengine is not None:
            return self.aiengine
        with self._engineLock:
            if self.aiengine is not None:
                return self.aiengine
            try:
                self.aiengine = Engine.createFromNeuron(
                    subscriptions=self.subscriptions or [],
                    publications=self.publications or [],
                    server=self.server)
                logging.info("AI Engine created", color="green")
            except Exception as e:
                logging.error(f"Failed to create AI Engine: {e}")
        return self.aiengine

    def spawnEngine(self):
        """Start the AI Engine's central path: model init + observation polling.

        The Engine object itself is created by ensureEngine() (called earlier so
        the relay path has it available); here we only wire up the central stream
        assignments and start polling. With no central assignments this is a
        no-op and the engine remains a bare registry the relay path still uses.
        """
        self.ensureEngine()
        if self.aiengine is None:
            logging.warning("Engine unavailable, skipping central Engine spawn")
            return
        if not self.subscriptions or not self.publications:
            logging.info("No central stream assignments; engine ready as a bare registry")
            return

        # logging.info("Spawning AI Engine...", color="blue")
        try:
            def runEngine():
                try:
                    self.aiengine.initializeFromNeuron()

                    # Start training threads for initial stream models only
                    # Additional models will be created dynamically when observations arrive
                    for stream_uuid, model in self.aiengine.streamModels.items():
                        try:
                            model.run_forever()
                        except Exception as e:
                            logging.error(f"Failed to start training thread for {stream_uuid}: {e}")

                    logging.info("Models will be created dynamically when observations arrive", color="cyan")

                    # Keep engine thread alive
                    while True:
                        time.sleep(60)
                except Exception as e:
                    logging.error(f"Engine error: {e}")

            engineThread = threading.Thread(target=runEngine, daemon=True)
            engineThread.start()

            # Start polling for observations from central-lite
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
    logging.info("Starting Satori Neuron", color="green")

    # Web UI will be started after initialization completes
    # (called from start() or startWorker() methods after reward address sync)
    startup = StartupDag.create(env=os.environ.get('SATORI_ENV', 'prod'), runMode='worker')

    threading.Event().wait()
