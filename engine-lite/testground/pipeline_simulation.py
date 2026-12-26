"""Simulates the relay path from a value coming in to its prediction going out,
and the training of each stream.

Real: the neuron's listener, processing and publishing (start.py), the engine,
its adapters, storage and training queue, network_db and the Nostr client.
Made up: the values, the clock, central's history, and the relay (satorilib's
in-process MiniRelay). No network is needed, and nothing outside a temporary
folder is written except the models, so run it in a throwaway container with
no network, /Satori/Neuron/models on a tmpfs and MINI_RELAY set to
satorilib/tests/mini_relay.py:

    python pipeline_simulation.py [flow|busy|faults|cadence|training|sizes ...]

Lines of the report start with SIM. Exit code 1 when a check fails.
"""
import asyncio
import importlib.util
import os
import statistics
import sys
import tempfile
import threading
import time
import types
from datetime import datetime, timezone

import numpy as np
import pandas as pd

TMP = tempfile.mkdtemp(prefix='simulation-')

# The real engine first: tests.neuron_start stubs it only when it is not loaded.
from satoriengine.veda.storage import EngineStorageManager
STORAGE = EngineStorageManager.getInstance(TMP, 'engine.db')
from satoriengine.veda import engine as engineModule
from satoriengine.veda.adapters.xgboost import xgb as xgbModule
from satoriengine.veda.training import queue_manager
from satorilib.satori_nostr import SatoriNostr, SatoriNostrConfig
from satorilib.satori_nostr.models import (
    DatastreamMetadata, DatastreamObservation, InboundObservation, pack_history, pack_history_index)
from satorineuron.network_db import NetworkDB
from satorineuron.relay_ids import relay_stream_ids
from nostr_sdk import Keys
from tests.neuron_start import start

_spec = importlib.util.spec_from_file_location('mini_relay', os.environ['MINI_RELAY'])
_mini = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mini)

# Limits, set before the first run (2026-12-01).
MAX_SECONDS = 1.0           # from a value sent to its prediction received
MAX_BURST_SECONDS = 5.0     # the same for the last of BURST values sent together
BURST = 10
TEN_MINUTES = 600
WINDOW_10_MIN = 300         # central counts a 10 minute stream's prediction only this soon

START = int(datetime(2026, 11, 2, tzinfo=timezone.utc).timestamp())
HOUR = 3600
GAP = 1.1                   # a relay keeps one value a stream a second

failed = []


def say(text=''):
    print(f'SIM {text}', flush=True)


def check(ok, text):
    say(f"{'PASS' if ok else 'FAIL'}  {text}")
    if not ok:
        failed.append(text)


# Nothing from this computer's own config: the default adapters, no wait.
engineModule._getPreferredAdapterSetting = lambda: 'auto'
engineModule.StreamModel._loadTrainingDelay = lambda self: 0


def made(kind, n, seed, perDay=24):
    """n made-up values, perDay of them a day (hourly by default)."""
    rng = np.random.default_rng(seed)
    t = np.arange(n)
    if kind == 'temperature':        # a daily cycle about a slow swing, below 0 too
        swing = np.zeros(n)
        keep, step = 0.98 ** (24 / perDay), 0.6 * (24 / perDay) ** 0.5
        for i in range(1, n):
            swing[i] = keep * swing[i - 1] + rng.normal(0, step)
        return 2 + 6 * np.sin(2 * np.pi * t / perDay) + swing + rng.normal(0, 0.3, n)
    if kind == 'random walk':
        return 80000 + np.cumsum(rng.normal(0, 300, n))
    if kind == 'tiny walk':
        return 1e-5 * np.exp(np.cumsum(rng.normal(0, 0.01, n)))
    if kind == 'flat':
        return np.full(n, 5.0)
    if kind == 'mostly zero':
        return np.where(rng.random(n) < 0.9, 0.0, rng.exponential(3, n))
    if kind == 'noise':              # returns to its average, below 0 too
        return -3 + rng.normal(0, 1, n)
    raise ValueError(kind)


class FakeServer:
    """Central's history of its streams."""
    histories = {}

    def getObservationsBatch(self, storage=None, limit=100):
        return [{'stream_uuid': f'central-{n}', 'stream': {'name': n, 'uuid': f'central-{n}'}}
                for n in self.histories]

    def getObservationsHistory(self, uuid, limit=1000):
        return [{'stream_uuid': uuid, 'value': str(v), 'observed_at': str(t), 'ts': t,
                 'hash': f'{uuid}-{t}'}
                for t, v in self.histories.get(uuid[len('central-'):], [])]


def makeNeuron(name, pubkey, publisher=None):
    """A StartupDag with only what the relay path uses."""
    neuron = object.__new__(start.StartupDag)
    neuron.networkDB = NetworkDB(os.path.join(TMP, f'{name}.db'))
    neuron.nostrPubkey = pubkey
    for key in ('_networkClients', '_networkSubscribed', '_networkListeners',
                '_networkRecentSeqs', '_networkUnsent', '_centralStreamUuids'):
        setattr(neuron, key, {})
    neuron._networkPlan = {'publisher': publisher} if publisher else {}
    neuron._networkHeld = []
    neuron._networkWatch = start.RelayWatch()
    neuron._networkExplored, neuron._networkInputs = None, set()
    neuron._engineLock = threading.RLock()
    neuron.aiengine = None
    neuron.market = None
    neuron.server = FakeServer()
    neuron.simNow = datetime.fromtimestamp(START, timezone.utc)
    neuron._utcNow = lambda: neuron.simNow
    return neuron


def follow(neuron, stream, provider, relay='sim'):
    """What subscribing and predicting a stream saves."""
    meta = metadata(stream, provider)
    neuron.networkDB.subscribe(meta.to_dict(), relay)
    neuron.networkDB.add_publication(
        f'{stream}_pred', name=f'{stream}_pred', cadence_seconds=HOUR,
        source_stream_name=stream, source_provider_pubkey=provider)


def metadata(stream, provider):
    return DatastreamMetadata(
        stream_name=stream, nostr_pubkey=provider, name=stream, description='',
        encrypted=False, price_per_obs=0, created_at=START,
        cadence_seconds=HOUR, tags=[])


def seed(stream, provider, values, end=START):
    """Past hourly values in the engine's store, the last an hour before end."""
    uuid = relay_stream_ids(stream, provider)[0].uuid
    n = len(values)
    STORAGE.storeStreamData(uuid, pd.DataFrame({
        'epoch': [end - (n - i) * HOUR for i in range(n)],
        'value': values, 'id': [f'past-{i}' for i in range(n)]}))
    return uuid


def modelOf(neuron, stream, provider):
    return neuron.ensureEngine().streamModels.get(
        relay_stream_ids(stream, provider)[0].uuid)


class Net:
    """A relay, the neuron on it, publishers, and an observer who records
    every prediction the relay delivers."""

    async def __aenter__(self):
        self.relay = _mini.MiniRelay()
        await self.relay.start()
        self.keys = {n: Keys.generate() for n in ('central', 'other', 'neuron', 'observer')}
        self.pub = {n: k.public_key().to_hex() for n, k in self.keys.items()}
        self.clients = {
            n: SatoriNostr(SatoriNostrConfig(
                keys=k.secret_key().to_hex(), relay_urls=[self.relay.url]))
            for n, k in self.keys.items()}
        for client in self.clients.values():
            await client.start()
        self.neuron = makeNeuron(f'neuron-{time.time_ns()}', self.pub['neuron'],
                                 self.pub['central'])
        self.neuron._networkClients = {self.relay.url: self.clients['neuron']}
        self.got = []       # (stream, value, when) of each prediction received
        self.sent = {}      # (stream, seq) -> when its value was sent
        self.tasks = [
            asyncio.create_task(self.neuron._networkListen(self.relay.url)),
            asyncio.create_task(self._observe())]
        await asyncio.sleep(1)
        return self

    async def __aexit__(self, *exc):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        for client in self.clients.values():
            try:
                await asyncio.wait_for(client.stop(), 5)
            except Exception:
                pass
        await self.relay.stop()

    async def _observe(self):
        async for obs in self.clients['observer'].observations():
            if obs.nostr_pubkey == self.pub['neuron']:
                self.got.append((obs.stream_name, obs.observation.value, time.monotonic()))

    async def send(self, who, stream, seq, when, value):
        self.sent[stream, seq] = time.monotonic()
        ids = await self.clients[who].publish_observation(
            DatastreamObservation(stream_name=stream, timestamp=when, value=value, seq_num=seq),
            metadata(stream, self.pub[who]))
        assert ids, f'the relay refused {stream} {seq}'

    def of(self, stream):
        return [g for g in self.got if g[0] == f'{stream}_pred']

    async def wait(self, done, seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if done():
                return True
            await asyncio.sleep(0.01)
        return False


def isNumber(value):
    try:
        return bool(np.isfinite(float(value)))
    except (TypeError, ValueError):
        return False


async def flow():
    say('== flow: values in, predictions out, 2 made-up days of hourly values')
    async with Net() as net:
        neuron, hours = net.neuron, 48
        central = {'temp': made('temperature', 300 + hours, 1),
                   'rain': made('mostly zero', 300 + hours, 2)}
        prices = made('random walk', 300 + hours, 3)
        for name, values in central.items():
            follow(neuron, name, net.pub['central'], net.relay.url)
            FakeServer.histories[name] = [
                (START - (300 - i) * HOUR, float(values[i])) for i in range(300)]
        follow(neuron, 'prices', net.pub['other'], net.relay.url)
        seed('prices', net.pub['other'], prices[:300])
        hour = neuron._networkPredictHour()
        say(f'this neuron predicts central\'s streams from {hour:02d}:00 UTC')
        times, centralTimes, order = [], {n: [] for n in central}, True
        for h in range(hours):
            when = START + h * HOUR + 40
            neuron.simNow = datetime.fromtimestamp(when, timezone.utc)
            before = {n: len(net.of(n)) for n in central}
            for name, values in central.items():
                await net.send('central', name, h + 1, when, float(values[300 + h]))
            await net.send('other', 'prices', h + 1, when, float(prices[300 + h]))
            order &= await net.wait(lambda: len(net.of('prices')) == h + 1, 20)
            if net.of('prices'):
                times.append(net.of('prices')[-1][2] - net.sent['prices', h + 1])
            await asyncio.sleep(GAP)
            for name in central:
                if len(net.of(name)) > before[name]:
                    centralTimes[name].append(
                        (h, net.of(name)[-1][2] - net.sent[name, h + 1]))
        check(order and len(net.of('prices')) == hours,
              f"another provider's stream: {len(net.of('prices'))} predictions for {hours} values")
        check(all(isNumber(v) for _, v, _ in net.got), 'every prediction is a finite number')
        for name, sent in centralTimes.items():
            check([h for h, _ in sent] == [hour, 24 + hour],
                  f"central's {name}: one prediction a day at the neuron's hour "
                  f'(hours {[h for h, _ in sent]} of {hours})')
            uuid = relay_stream_ids(name, net.pub['central'])[0].uuid
            rows = STORAGE.getStreamRowCount(uuid)
            check(rows == 300 + hours,
                  f"central's {name}: 300 past values from central and all {hours} new ones "
                  f'are stored ({rows})')
        rows = neuron.networkDB.get_predictions('prices', limit=1000)
        check(len(rows) == hours and all(r['published'] for r in rows),
              'every prediction is saved and marked published')
        check(modelOf(neuron, 'temp', net.pub['central']).horizonSeconds == 24 * HOUR
              and modelOf(neuron, 'prices', net.pub['other']).horizonSeconds is None,
              "central's streams are forecast 24 h ahead, another provider's the next value")
        say(f'first prediction (makes the model): {times[0]:.3f} s')
        check(max(times[1:]) <= MAX_SECONDS,
              f'value sent to prediction received, the {len(times) - 1} others: median '
              f'{statistics.median(times[1:]):.3f} s, worst {max(times[1:]):.3f} s')
        late = [s for sent in centralTimes.values() for _, s in sent]
        check(bool(late) and max(late) <= MAX_SECONDS,
              f"the same for central's {len(late)} predictions: worst "
              f'{max(late) if late else float("nan"):.3f} s')


async def busy():
    say(f'== busy: {BURST} streams at once, then values during a training turn')
    async with Net() as net:
        names = [f's{i}' for i in range(BURST)]
        for i, name in enumerate(names):
            follow(net.neuron, name, net.pub['other'], net.relay.url)
            seed(name, net.pub['other'], made('random walk', 1000, 10 + i))
        when = START
        # The first value makes each model, the second is measured.
        for seq in (1, 2):
            have = len(net.got)
            begun = time.monotonic()
            await asyncio.gather(*(
                net.send('other', n, seq, when + (seq - 1) * HOUR, 80000.0 + i)
                for i, n in enumerate(names)))
            done = await net.wait(lambda: len(net.got) == have + BURST, 60)
            took = (net.got[-1][2] - begun) if net.got else float('nan')
            if seq == 1:
                say(f'making {BURST} models of 1000 values: the last prediction after {took:.3f} s')
            else:
                check(done and took <= MAX_BURST_SECONDS,
                      f'{len(net.got) - have} of {BURST} predictions, the last after {took:.3f} s')
            await asyncio.sleep(GAP)

        # One stream trains while its own value and another stream's come in.
        model = modelOf(net.neuron, 's0', net.pub['other'])
        realFit, inFit, fitEnd = model.pilot.fit, threading.Event(), []

        def markedFit(*args, **kwargs):
            inFit.set()
            return realFit(*args, **kwargs)
        model.pilot.fit = markedFit

        def train():
            begun = time.monotonic()
            model._single_training_iteration()
            fitEnd.append(time.monotonic() - begun)
        # The real training turn. deepcopy of the pilot after a promotion would
        # copy the stand-in fit, so it is taken off again below.
        worker = threading.Thread(target=train, daemon=True)
        worker.start()
        await asyncio.to_thread(inFit.wait, 10)
        have = {n: len(net.of(n)) for n in ('s0', 's1')}
        await net.send('other', 's0', 3, when + 2 * HOUR, 80000.0)
        await asyncio.sleep(0.1)
        await net.send('other', 's1', 3, when + 2 * HOUR, 80001.0)
        done = await net.wait(
            lambda: all(len(net.of(n)) > have[n] for n in have), 60)
        await asyncio.to_thread(worker.join, 60)
        model.pilot.__dict__.pop('fit', None)
        model.stable.__dict__.pop('fit', None)
        say(f'the training turn (1000 values) took {fitEnd[0]:.3f} s, the stream\'s lock held')
        for name, what in (('s0', 'the stream that trains'), ('s1', 'another stream')):
            got = net.of(name)
            took = got[-1][2] - net.sent[name, 3] if len(got) > have[name] else float('nan')
            check(done and took <= MAX_SECONDS,
                  f'a value during training, {what}: prediction after {took:.3f} s')


async def faults():
    say('== faults: a repeated value, text, and a relay that is down')
    async with Net() as net:
        neuron, other = net.neuron, net.pub['other']
        for name in ('repeat', 'words', 'down'):
            follow(neuron, name, other, net.relay.url)
        await net.send('other', 'repeat', 1, START, 10.0)
        await net.wait(lambda: len(net.of('repeat')) == 1, 10)
        await asyncio.sleep(GAP)
        await net.send('other', 'repeat', 1, START, 10.0)
        await asyncio.sleep(2)
        check(len(net.of('repeat')) == 1,
              f"a value sent twice is predicted once ({len(net.of('repeat'))})")

        await net.send('other', 'words', 1, START, 'cloudy')
        await net.wait(lambda: len(net.of('words')) == 1, 10)
        check([v for _, v, _ in net.of('words')] == ['cloudy'],
              'a value that is not a number is repeated')

        # The value reaches the neuron, then the relay goes down before the
        # prediction is sent.
        port = net.relay._port
        await net.relay.stop()
        await net.wait(lambda: False, 1)
        await asyncio.wait_for(neuron._networkProcessObservation(InboundObservation(
            stream_name='down', nostr_pubkey=other, event_id='down-1',
            observation=DatastreamObservation(
                stream_name='down', timestamp=START, value=7.0, seq_num=1))), 60)
        check('down_pred' in neuron._networkUnsent,
              'the relay is down: the prediction is kept to send again')
        row = neuron.networkDB.get_predictions('down')[0]
        say(f"note: it is saved as published={row['published']} though no relay took it")
        await net.relay.start(port)
        client = net.clients['neuron']
        end = time.monotonic() + 60
        while not await client.is_connected() and time.monotonic() < end:
            await asyncio.sleep(0.2)
        await neuron._networkResendUnsent()

        def stored():
            return any(e['pubkey'] == net.pub['neuron'] and ['d', 'down_pred'] in e['tags']
                       for e in net.relay.events)
        check(await net.wait(stored, 10) and not neuron._networkUnsent,
              'the relay is back: the prediction is sent')


async def cadence():
    """The rule to come: central's streams predicted on every value, an hourly
    and a 10 minute one, with the real training queue at work beside them."""
    ticks = 60
    say(f'== cadence: central\'s streams predicted on every value, hourly and 10 minute, '
        f'{ticks} values each, the training queue running')
    fitting = []        # fits running now
    realFit = xgbModule.XgbAdapter.fit

    def countedFit(self, *args, **kwargs):
        fitting.append(1)
        try:
            return realFit(self, *args, **kwargs)
        finally:
            fitting.pop()
    xgbModule.XgbAdapter.fit = countedFit
    fitsBefore = []
    async with Net() as net:
        neuron, central = net.neuron, net.pub['central']
        neuron._networkPredictionDue = lambda *a: True
        streams = {'hourly': (HOUR, made('temperature', 1000 + ticks, 31)),
                   'tenmin': (TEN_MINUTES, made('temperature', 1000 + ticks, 32, perDay=144))}
        FakeServer.histories = {}
        for name, (step, values) in streams.items():
            follow(neuron, name, central, net.relay.url)
            FakeServer.histories[name] = [
                (START - (1000 - i) * step, float(values[i])) for i in range(1000)]
        times = {name: [] for name in streams}
        duringFit = []
        for i in range(ticks):
            for name, (step, values) in streams.items():
                when = START + i * step + 40
                neuron.simNow = datetime.fromtimestamp(when, timezone.utc)
                have, busy = len(net.of(name)), bool(fitting)
                await net.send('central', name, i + 1, when, float(values[1000 + i]))
                ok = await net.wait(lambda: len(net.of(name)) > have, 30)
                took = net.of(name)[-1][2] - net.sent[name, i + 1] if ok else float('inf')
                times[name].append(took)
                if busy or fitting:
                    duringFit.append(took)
            await asyncio.sleep(GAP)
        for name in streams:
            got = net.of(name)
            check(len(got) == ticks and all(isNumber(v) for _, v, _ in got),
                  f'{name}: {len(got)} predictions for {ticks} values, all finite numbers')
            check(max(times[name]) <= MAX_SECONDS,
                  f'{name}: value sent to prediction received, median '
                  f'{statistics.median(times[name]):.3f} s, worst {max(times[name]):.3f} s')
            model = modelOf(neuron, name, central)
            say(f'{name}: {STORAGE.getStreamRowCount(model.streamUuid)} values stored, '
                f'horizon {model.horizonSeconds} s, adapter {model.adapter.__name__}')
        check(max(times['tenmin']) <= WINDOW_10_MIN,
              f'10 minute stream: every prediction inside central\'s {WINDOW_10_MIN} s window')
        # A fit is about a hundredth of a second now, so few or no values meet one.
        say(f'values sent while a fit ran: {len(duringFit)}, their worst wait '
            f'{max(duringFit) if duringFit else 0.0:.3f} s')
        check(not duringFit or max(duringFit) <= MAX_SECONDS,
              'a value sent while its queue trains is predicted in time')
    xgbModule.XgbAdapter.fit = realFit
    # Its queue's worker would go on in the next parts.
    if queue_manager._training_manager is not None:
        queue_manager._training_manager.running = False


def sizes():
    """How long one training of a 10 minute stream takes as its history grows."""
    import psutil
    say('== sizes: one training of a 10 minute stream, by days of history')
    process = psutil.Process()
    for days in (7, 14, 30, 60):
        n = days * 144
        values = made('temperature', n, 41, perDay=144)
        data = pd.DataFrame({
            'date_time': pd.to_datetime([START + i * TEN_MINUTES + 40 for i in range(n)], unit='s', utc=True),
            'value': values, 'id': [str(i) for i in range(n)]})
        adapter = xgbModule.XgbAdapter()
        before = process.memory_info().rss
        begun = time.monotonic()
        adapter.fit(data=data, horizonSeconds=24 * HOUR)
        took = time.monotonic() - begun
        adapter.belowFloor = False          # time the model's forecast, not the last value
        begun = time.monotonic()
        adapter.predict(data=data, horizonSeconds=24 * HOUR)
        say(f'{days:3d} days, {n:5d} values: training {took:.2f} s, a forecast '
            f'{time.monotonic() - begun:.3f} s, memory +{(process.memory_info().rss - before) / 1e6:.0f} MB '
            f'(process {process.memory_info().rss / 1e6:.0f} MB)')


def training():
    say('== training: six made-up streams of central\'s, hourly, from their first value')
    fits = []           # seconds of each model trained (6 a turn: 5 in the check, then the one used)
    realFit = xgbModule.XgbAdapter._train

    def countedFit(*args, **kwargs):
        begun = time.monotonic()
        try:
            return realFit(*args, **kwargs)
        finally:
            fits.append(time.monotonic() - begun)
    xgbModule.XgbAdapter._train = staticmethod(countedFit)

    # The real queue, its turns run here one after another. Its waits are
    # counted, not slept.
    manager = queue_manager.TrainingQueueManager()
    queue_manager._training_manager = manager
    waits = []
    queue_manager.time = types.SimpleNamespace(sleep=waits.append)

    engineModule.StreamModel._loadTrainingDelay = lambda self: 600
    publisher = 'c' * 64
    neuron = makeNeuron('training', 'd' * 64, publisher)
    FakeServer.histories = {}
    kinds = ['temperature', 'random walk', 'tiny walk', 'flat', 'mostly zero', 'noise']
    marks = [5, 50, 100, 300, 500, 510, 700]
    data = {k: made(k, marks[-1], 20 + i) for i, k in enumerate(kinds)}
    for kind in kinds:
        follow(neuron, kind, publisher)
    loop = asyncio.new_event_loop()
    seen, turnFits, badForecasts = 0, [], 0
    say('values  stream        adapter          queued  fits  seconds  forecast')

    def forecast(model):
        out = model._runForecast(model.stable)
        return None if out is None else float(out['pred'].iloc[0])

    for mark in marks:
        for i in range(seen, mark):
            when = START + i * HOUR + 40
            neuron.simNow = datetime.fromtimestamp(when, timezone.utc)
            for kind in kinds:
                loop.run_until_complete(neuron._networkProcessObservation(InboundObservation(
                    stream_name=kind, nostr_pubkey=publisher, event_id=f'{kind}-{i}',
                    observation=DatastreamObservation(
                        stream_name=kind, timestamp=when, value=float(data[kind][i]),
                        seq_num=i + 1))))
        seen = mark
        turn = {}
        for _ in range(manager.queue.qsize()):
            model = manager.queue.get_nowait()
            begun, had = time.monotonic(), len(fits)
            manager._train_stream(model)
            turn[model.streamUuid] = (len(fits) - had, time.monotonic() - begun)
        for kind in kinds:
            model = modelOf(neuron, kind, publisher)
            count, seconds = turn.get(model.streamUuid, (0, 0.0))
            value = forecast(model)
            last = float(data[kind][mark - 1])
            if value is None or not np.isfinite(value):
                badForecasts += 1
                what = f'none or not finite ({value})'
            else:
                what = 'last value' if value == last else (model.forecastsWith() or 'model')
            turnFits.append((mark, kind, count, seconds))
            say(f'{mark:6d}  {kind:12s}  {model.adapter.__name__:15s}  '
                f'{str(model._queued):6s}  {count:4d}  {seconds:7.2f}  {what}')
    check(badForecasts == 0, 'every stream has a finite forecast at every stage')
    queued = [m for m in neuron.aiengine.streamModels.values() if m._queued]
    check(len(queued) == len(kinds) and manager.queue.qsize() == len(kinds),
          f'each stream is in the queue once ({manager.queue.qsize()} of {len(kinds)})')

    turnsTimed = [t for _, _, count, t in turnFits if count]
    check(bool(waits) and all(w >= 600 for w in waits),
          f'the queue waits the set training delay after every turn ({len(waits)} waits)')
    say(f'models trained: {len(fits)}, the slowest {max(fits):.3f} s; a training turn at most '
        f'{max(turnsTimed):.3f} s; a round of 10 streams takes {10 * 600 / 60:.0f} min at a 600 s delay')

    # A restart: new models from the same storage and model files.
    same, kept = 0, 0
    saved = 0
    for kind in kinds:
        old = modelOf(neuron, kind, publisher)
        subId, pubId = relay_stream_ids(kind, publisher)
        new = engineModule.StreamModel.createFromServer(
            streamUuid=subId.uuid, predictionStreamUuid=pubId.uuid, server=None,
            subscriptionStream=old.subscriptionStream, storage=STORAGE, sink='relay')
        a, b = forecast(old), forecast(new)
        if getattr(old.stable, 'model', None) is not None:
            saved += 1
            kept += getattr(new.stable, 'model', None) is not None
        same += a is not None and b is not None and bool(np.isclose(a, b, rtol=1e-6, atol=1e-12))
    check(kept == saved, f'restart: {kept} of {saved} saved models load again')
    check(same == len(kinds), f'restart: {same} of {len(kinds)} forecasts are the same as before')

    # The real worker thread takes turns by itself.
    queue_manager.time = time
    for model in neuron.aiengine.streamModels.values():
        model.trainingDelay = 0
    queue_manager.MIN_REQUEUE_DELAY_SECONDS = 0.05
    turns = []
    realTurn = engineModule.StreamModel._single_training_iteration

    def countedTurn(self):
        realTurn(self)
        turns.append(self.streamUuid)
    engineModule.StreamModel._single_training_iteration = countedTurn
    manager.start_worker()
    end = time.monotonic() + 120
    while len(set(turns) & {m.streamUuid for m in neuron.aiengine.streamModels.values()}) < len(kinds) \
            and time.monotonic() < end:
        time.sleep(0.1)
    manager.running = False
    mine = {m.streamUuid for m in neuron.aiengine.streamModels.values()}
    check(set(turns) & mine == mine,
          f'the real worker thread gave {len(set(turns) & mine)} of {len(kinds)} streams a turn')
    engineModule.StreamModel._single_training_iteration = realTurn
    xgbModule.XgbAdapter._train = staticmethod(realFit)


def inputs():
    """Central's other streams as inputs, with the real neuron, engine and store: the streams' past is read
    from a relay one stream a step, a model finds the stream that leads its own, and that one is followed."""
    say('== inputs: a neuron explores central\'s other streams, a model takes one as an input, it is followed')
    publisher, n = 'e' * 64, 3000
    rng = np.random.default_rng(71)
    led = rng.normal(0, 1, n + 1)
    change = np.sqrt(0.5) * rng.normal(0, 1, n + 1)
    change[24:] += np.sqrt(0.5) * led[:-24]         # half of each change repeats `lead`'s of a day before
    series = {'target': 100 + np.cumsum(change), 'lead': 100 + np.cumsum(led),
              'walk1': 100 + np.cumsum(rng.normal(0, 1, n + 1)), 'walk2': 100 + np.cumsum(rng.normal(0, 1, n + 1))}
    end = START + 200 * 24 * HOUR
    times = [end - (n - i) * HOUR + 7 for i in range(n + 1)]       # the last one is the live value

    class Central(FakeServer):
        """Only for the newest 1,000 values a new model starts with (_backfillCentralHistory)."""
        histories = {name: list(zip(times[:n], values[:n])) for name, values in series.items()}

        told = []       # the reports of inputs it took

        def getObservationsHistory(self, uuid, limit=1000):
            return FakeServer.getObservationsHistory(self, uuid)[-limit:]

        def reportInputs(self, uses):
            self.told.append(uses)
            return uses

    class Relay:
        """A held relay with the streams' past as their publisher keeps it there: each stream's index and
        its pieces (windows of 500 hours), in satorilib's own packing."""
        asked = []

        def __init__(self):
            self.events = {}
            for name, rows in Central.histories.items():
                pieces = {}
                for t, v in rows:
                    pieces.setdefault(f'{name}:{500 * HOUR}:{int(t // (500 * HOUR))}', []).append((float(t), float(v)))
                self.events.update({d: pack_history(inside) for d, inside in pieces.items()})
                self.events[name] = pack_history_index({d: len(inside) for d, inside in pieces.items()})

        async def get_stream_history(self, author, ds):
            Relay.asked.append(list(ds))
            return {d: self.events[d] for d in ds if d in self.events} if author == publisher else {}

    def neuronOf():
        neuron = makeNeuron('inputs', 'f' * 64, publisher)
        neuron.server = Central()
        neuron._networkPlan = {'publisher': publisher, 'streams': [
            {'name': name, 'cadence_seconds': HOUR} for name in series]}
        neuron._networkHeld = ['sim']
        # The neuron's own reading of a relay, with no network loop to run it on here.
        reader = types.SimpleNamespace(_networkClients={'sim': Relay()})
        neuron._networkHistoryOf = lambda *a: asyncio.run(start.StartupDag._networkStreamHistory(reader, *a))
        return neuron

    neuron = neuronOf()
    follow(neuron, 'target', publisher)
    live = lambda name, at: types.SimpleNamespace(
        stream_name=name, nostr_pubkey=publisher,
        observation=types.SimpleNamespace(timestamp=times[at], value=float(series[name][at]), seq_num=at))
    first = live('target', n).observation
    neuron._relayPredict('target', publisher, first, first.value)
    model = modelOf(neuron, 'target', publisher)
    check(model is not None and len(model.data) == 1001, 'the predicted stream starts with central\'s newest 1,000 values')
    steps = 0
    while steps < 60:
        before = len(Relay.asked)
        neuron._networkExploreOnce()
        steps += 1
        if len(Relay.asked) == before:
            break
    uuid = lambda name: relay_stream_ids(name, publisher)[0].uuid
    held = {name: STORAGE.getStreamRowCount(uuid(name)) for name in series}
    check(held == {'target': n + 1, 'lead': n, 'walk1': n, 'walk2': n} and len(model.data) == n + 1,
          f'after {steps - 1} looks, one stream a step ({len(Relay.asked)} requests to the relay), every stream '
          f'holds its whole past: {held}')
    engine = neuron.ensureEngine()
    check(sorted(engine.inputs) == sorted(uuid(name) for name in ('lead', 'walk1', 'walk2')),
          'the three streams it does not predict are on the engine\'s hands as inputs, with no model')
    model._single_training_iteration()
    check(model.forecastsWith() == 'NeighboursAdapter' and model.extra.neighbours == [uuid('lead')],
          f'the model of the predicted stream finds the stream that leads it: forecasts with {model.forecastsWith()}')
    changed = neuron._networkExploreOnce()
    streams = asyncio.run(neuron._networkFollowed())
    check(changed and neuron._networkInputs == {'lead'} and streams == [(publisher, 'lead'), (publisher, 'target')],
          f'that stream is followed on the relays as an input: {sorted(neuron._networkInputs)}')
    neuron._networkExploreOnce()
    check(Central.told == [{'target': ['lead']}],
          f'central is told the input the model uses, once: {Central.told}')
    lastValue = float(model.data['value'].iloc[-1])
    forecast = float(model._runForecast(model.stable)['pred'].iloc[0])
    neuron._networkTakeInput(live('lead', n))
    check(float(engine.inputs[uuid('lead')]['value'].iloc[-1]) == float(series['lead'][n])
          and modelOf(neuron, 'lead', publisher) is None,
          'a value of it from a relay is kept, with no model and no prediction of it')
    check(np.isfinite(forecast) and forecast != lastValue, f'the forecast is not the last value: {forecast:.3f}, {lastValue:.3f}')
    again = neuronOf()
    again._networkExploreOnce()
    check(len(again.ensureEngine().inputs) == 3 and again._networkInputs == {'lead'} and len(Central.told) == 1,
          'after a restart the inputs are on hand again, the stream is still followed, and central is not told again')


def main():
    parts = sys.argv[1:] or ['flow', 'busy', 'faults', 'cadence', 'training', 'inputs', 'sizes']
    if engineModule.TimesFmAdapter is not None:
        # TimesFM loads in a thread of its own. Here it is loaded before the
        # first part, so that every stream meets it the same way.
        from satoriengine.veda.adapters.timesfm import timesfm_adapter
        timesfm_adapter.TIMESFM_LOAD_WAIT_SECONDS = 0
        while engineModule.TimesFmAdapter.readiness() is None:
            time.sleep(0.2)
        say(f'TimesFM is loaded: {engineModule.TimesFmAdapter.readiness()}')
    if engineModule.ChronosAdapter is not None:
        # Chronos too, for the same reason.
        from satoriengine.veda.adapters.chronos import chronos_adapter
        chronos_adapter.CHRONOS_LOAD_WAIT_SECONDS = 0
        while engineModule.ChronosAdapter.readiness() is None:
            time.sleep(0.2)
        say(f'Chronos is loaded: {engineModule.ChronosAdapter.readiness()}')
    for part in parts:
        begun = time.monotonic()
        try:
            if part in ('training', 'sizes', 'inputs'):
                {'training': training, 'sizes': sizes, 'inputs': inputs}[part]()
            else:
                asyncio.run({'flow': flow, 'busy': busy, 'faults': faults,
                             'cadence': cadence}[part]())
        except Exception as e:
            import traceback
            traceback.print_exc()
            check(False, f'{part} stopped: {type(e).__name__}: {e}')
        say(f'({part} took {time.monotonic() - begun:.0f} s)')
    say(f'{len(failed)} checks failed')
    for text in failed:
        say(f'  {text}')
    sys.stdout.flush()
    # Nostr and training threads may still be running.
    os._exit(1 if failed else 0)


if __name__ == '__main__':
    main()
