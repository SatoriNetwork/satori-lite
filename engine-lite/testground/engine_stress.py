"""Does anything break? Every adapter a user can pick, on many kinds of data.

Each case is one made-up stream that goes through the engine the way a relay
stream does: its past is put in the engine's store, the StreamModel is made
from it, it takes a training turn when it is in the queue, the last values
come in one at a time and each is forecast, then the neuron "restarts" (a new
StreamModel from the same store and model files).

Limits, set before the first run (2026-12-02). A case fails when:
  - an error is logged, or an exception leaves the engine
  - a forecast is not a finite number (central's streams: there must always be
    one; next value streams may give none, the relay then repeats the value)
  - a forecast is further from the stream's last value than 3 times the spread
    of its last 500 values (flat stream: it must be the value)
  - a forecast takes over 1 s, a training turn over 10 s, a whole case 120 s
  - the forecast after a restart differs (every adapter since 2026-12-05: ETS
    has one setting and keeps its fitted state)

Run in a throwaway container with no network (see the scratchpad's stress.sh):
    python engine_stress.py [adapter ...]      # auto xgboost ets timesfm chronos starter
    python engine_stress.py neighbours         # Automatic with NeighboursAdapter, see run()
"""
import json
import logging
import os
import signal
import sys
import tempfile
import time
import types
from multiprocessing import get_context

import numpy as np
import pandas as pd

DAY = 86400
START = 1767225640           # 2026-01-01 00:00:40 UTC
ADAPTERS = ['auto', 'xgboost', 'ets', 'timesfm', 'chronos', 'starter']
MAX_FORECAST_SECONDS, MAX_TURN_SECONDS, MAX_CASE_SECONDS = 1.0, 10.0, 120
LIVE = 10                    # values that come in one at a time


def walk(rng, n):
    return np.cumsum(rng.normal(0, 1, n))


def cycle(n, perDay):
    return np.sin(2 * np.pi * np.arange(n) / max(perDay, 2))


# name -> values(rng, n, values a day)
KINDS = {
    'random walk': lambda r, n, d: 100 + walk(r, n),
    'tiny prices (0.0000001)': lambda r, n, d: 1e-7 * np.exp(walk(r, n) / 100),
    'huge prices (a billion)': lambda r, n, d: 1e9 * np.exp(walk(r, n) / 100),
    'very small (1e-12)': lambda r, n, d: 1e-12 * (5 + cycle(n, d) + r.normal(0, 0.1, n)),
    'very large whole numbers (1e15)': lambda r, n, d: np.round(1e15 + 1e12 * walk(r, n)),
    'temperature below zero': lambda r, n, d: -8 + 6 * cycle(n, d) + walk(r, n) * 0.2,
    'counts': lambda r, n, d: r.poisson(4 + 3 * (1 + cycle(n, d))).astype(float),
    '0 to 100 (humidity)': lambda r, n, d: np.clip(60 + 30 * cycle(n, d) + r.normal(0, 8, n), 0, 100),
    'mostly zero (rain)': lambda r, n, d: np.where(r.random(n) < 0.9, 0.0, r.exponential(3, n)),
    'zero or one': lambda r, n, d: (r.random(n) < 0.3).astype(float),
    'steps': lambda r, n, d: np.repeat(r.normal(50, 20, n // 50 + 1), 50)[:n],
    'trend up': lambda r, n, d: 10 + 0.5 * np.arange(n) + r.normal(0, 1, n),
    'trend down through zero': lambda r, n, d: 100 - 0.4 * np.arange(n) + r.normal(0, 1, n),
    'fast growth': lambda r, n, d: np.exp(np.arange(n) / (n / 12)),
    'rare huge spikes': lambda r, n, d: 10 + r.normal(0, 1, n) + (r.random(n) < 0.005) * 1e6,
    'flat': lambda r, n, d: np.full(n, -42.5),
    'flat, then it moves': lambda r, n, d: np.where(np.arange(n) < n * 0.9, 7.0, 7.0 + walk(r, n)),
    'alternating': lambda r, n, d: np.where(np.arange(n) % 2 == 0, 10.0, 20.0),
    'heavy tails': lambda r, n, d: np.cumsum(r.standard_t(1.5, n)),
    'weekly pattern': lambda r, n, d: 5 * np.sin(2 * np.pi * np.arange(n) / max(7 * d, 2)) + r.normal(0, 0.5, n),
    'unit change (times 1000)': lambda r, n, d: (20 + walk(r, n) * 0.1) * np.where(np.arange(n) < n * 0.7, 1, 1000),
    'noise below zero': lambda r, n, d: -3 + r.normal(0, 1, n),
}

# name -> (seconds between values, values a day); None: made by times()
CADENCES = {'1 minute': 60, '10 minutes': 600, 'hourly': 3600, '6 hours': 21600, 'daily': 86400,
            'irregular': None, 'no weekends': None}


def times(cadence, n, rng):
    """n epochs and the values a day."""
    if cadence == 'irregular':
        return START + np.cumsum(rng.integers(300, 7200, n)), 24
    if cadence == 'no weekends':
        days = pd.date_range('2024-01-01 00:00:40', periods=n * 2, freq='D', tz='UTC')
        days = days[days.dayofweek < 5][:n]
        return (days.astype('int64') // 10 ** 9).to_numpy(), 1
    step = CADENCES[cadence]
    return START + step * np.arange(n), max(1, DAY // step)


def trouble(name, t, v, rng):
    """Bad input a stream can carry."""
    t, v = t.copy(), v.copy()
    n = len(v)
    if name == 'some values not a number':
        v[rng.random(n) < 0.05] = np.nan
        v[-3] = np.nan
    elif name == 'some values infinite':
        v[rng.random(n) < 0.02] = np.inf
        v[-4] = -np.inf
    elif name == 'the newest value not a number':
        v[-1] = np.nan
    elif name == 'every value not a number':
        v[:] = np.nan
    elif name == 'repeated timestamps':
        t[1::7] = t[0::7][:len(t[1::7])]
    elif name == 'values out of order':
        order = np.arange(n)
        for i in range(0, n - 5, 50):
            order[i:i + 5] = order[i:i + 5][::-1]
        order[-6:] = order[-6:][::-1]
        t, v = t[order], v[order]
    elif name == 'a gap of 30 days':
        t[n // 2:] += 30 * DAY
    elif name == 'a gap just before now':
        t[-LIVE:] += 10 * DAY
    elif name == 'one value 50 times in a row':
        v[-80:-30] = v[-80]
    elif name == 'jittered times':
        t = t + rng.integers(-1200, 1200, n)
    else:
        raise ValueError(name)
    return t, v


TROUBLES = ['some values not a number', 'some values infinite', 'the newest value not a number',
            'every value not a number', 'repeated timestamps', 'values out of order', 'a gap of 30 days',
            'a gap just before now', 'one value 50 times in a row', 'jittered times']
SIZES = [1, 2, 5, 10, 11, 30, 100, 399, 424, 425, 2000]


def cases():
    """(group, cadence, kind, n, trouble) for every case."""
    for cadence in CADENCES:
        for kind in KINDS:
            yield 'kinds', cadence, kind, 700, None
    for name in TROUBLES:
        for kind in ('random walk', 'temperature below zero'):
            yield 'bad input', 'hourly', kind, 700, name
    for n in SIZES:
        for kind in ('random walk', 'temperature below zero'):
            yield 'sizes', 'hourly', kind, n, None
    yield 'sizes', '1 minute', 'temperature below zero', 6000, None
    yield 'sizes', '10 minutes', 'temperature below zero', 9000, None
    yield 'sizes', 'hourly', 'random walk', 100000, None


class Timeout(Exception):
    pass


def run(adapter):
    """Every case for one adapter the user can pick. Returns its results."""
    tmp = tempfile.mkdtemp(prefix=f'stress-{adapter}-')
    from satoriengine.veda.storage import EngineStorageManager
    storage = EngineStorageManager.getInstance(tmp, 'engine.db')
    from satoriengine.veda import engine as engineModule
    from satoriengine.veda.training import queue_manager
    from satorilib.concepts.structs import Stream, StreamId
    import psutil

    engineModule._getPreferredAdapterSetting = lambda: 'auto' if adapter == 'neighbours' else adapter
    held = {}
    if adapter == 'neighbours':
        # Automatic with NeighboursAdapter alone beside it, and two other
        # streams held for every case: the case's own values 26 hours early
        # (so it is found and forecasts on every kind of data) and a walk.
        engineModule.AUTO_FIRST = []
        engineModule.AUTO_EXTRAS = [engineModule.NeighboursAdapter]
        engineModule.NeighboursAdapter.others = staticmethod(lambda uid: held)
    engineModule.StreamModel._loadTrainingDelay = lambda self: 0
    queued = []
    queue_manager.get_training_manager = lambda: types.SimpleNamespace(queue_training=queued.append)
    engineModule.StreamModel.modelPath = lambda self: os.path.join(
        tmp, 'models', self.predictionStreamUuid, f'{self.adapter.__name__}.joblib')

    if adapter in ('auto', 'timesfm') and engineModule.TimesFmAdapter is not None:
        # TimesFM loads in a thread of its own. Here it is loaded before the
        # first case, so that every case meets it the same way.
        from satoriengine.veda.adapters.timesfm import timesfm_adapter
        timesfm_adapter.TIMESFM_LOAD_WAIT_SECONDS = 0
        while engineModule.TimesFmAdapter.readiness() is None:
            time.sleep(0.2)

    if adapter in ('auto', 'chronos') and engineModule.ChronosAdapter is not None:
        # Chronos too, so that no case's result hangs on when it is loaded.
        from satoriengine.veda.adapters.chronos import chronos_adapter
        chronos_adapter.CHRONOS_LOAD_WAIT_SECONDS = 0
        while engineModule.ChronosAdapter.readiness() is None:
            time.sleep(0.2)

    errors = []

    class Catch(logging.Handler):
        def emit(self, record):
            if record.levelno >= logging.ERROR:
                errors.append(record.getMessage()[:160])
    logging.getLogger().addHandler(Catch())

    def alarm(signum, frame):
        raise Timeout()
    signal.signal(signal.SIGALRM, alarm)
    process = psutil.Process()
    results = []

    def make(uuid, horizon):
        return engineModule.StreamModel.createFromServer(
            streamUuid=uuid, predictionStreamUuid=uuid + '-pred', server=None,
            subscriptionStream=Stream(streamId=StreamId(source='stress', author='a', stream=uuid, target='')),
            storage=storage, sink='relay', horizonSeconds=horizon)

    def turn(model, found):
        if not model._queued:
            return
        begun = time.monotonic()
        model._single_training_iteration()
        took = time.monotonic() - begun
        if took > MAX_TURN_SECONDS:
            found.append(f'a training turn took {took:.1f} s')

    for number, (group, cadence, kind, n, bad) in enumerate(cases()):
        for horizon in (DAY, None):
            rng = np.random.default_rng(number)
            t, perDay = times(cadence, n, rng)
            v = KINDS[kind](rng, n, perDay).astype(float)
            if bad:
                t, v = trouble(bad, t, v, rng)
            uuid = f'{adapter}-{number}-{horizon}'
            if adapter == 'neighbours':
                held.clear()
                held['early'] = pd.DataFrame({
                    'date_time': pd.to_datetime(np.asarray(t, dtype=float) - 26 * 3600, unit='s', utc=True), 'value': v})
                held['walk'] = pd.DataFrame({
                    'date_time': pd.to_datetime(np.asarray(t, dtype=float), unit='s', utc=True),
                    'value': 100 + np.cumsum(np.random.default_rng(number + 1).normal(0, 1, len(v)))})
            found, forecasts, begun = [], [], time.monotonic()
            had, rssBefore = len(errors), process.memory_info().rss
            signal.alarm(MAX_CASE_SECONDS)
            try:
                live = min(LIVE, n)
                if n > live:
                    storage.storeStreamData(uuid, pd.DataFrame({
                        'epoch': t[:-live], 'value': v[:-live], 'id': [str(i) for i in range(n - live)]}))
                model = make(uuid, horizon)
                model.chooseAdapter(inplace=True)
                model.run_forever()
                turn(model, found)
                for i in range(n - live, n):
                    frame = pd.DataFrame({
                        'date_time': pd.to_datetime([t[i]], unit='s', utc=True), 'value': [v[i]], 'id': [str(i)]})
                    at = time.monotonic()
                    out = model.predictForRelay(frame)
                    took = time.monotonic() - at
                    if took > MAX_FORECAST_SECONDS:
                        found.append(f'a forecast took {took:.2f} s')
                    forecasts.append(out)
                    seen = v[:i + 1][np.isfinite(v[:i + 1])]
                    if out is None:
                        if horizon is not None and len(seen):
                            found.append('no forecast for one of central\'s streams')
                        continue
                    try:
                        value = float(out)
                    except (TypeError, ValueError):
                        found.append(f'forecast {out!r} is not a number')
                        continue
                    if not np.isfinite(value):
                        found.append(f'forecast {out} is not finite')
                    elif len(seen):
                        recent = seen[-500:]
                        spread = float(recent.max() - recent.min())
                        room = 3 * spread + 1e-9 * max(1.0, abs(float(seen[-1])))
                        if abs(value - float(seen[-1])) > room:
                            found.append(f'forecast {value:.6g} is far from the last value {seen[-1]:.6g} '
                                         f'(spread {spread:.3g})')
                    if i == n - live // 2:
                        turn(model, found)
                before = model._runForecast(model.stable)
                again = make(uuid, horizon)
                after = again._runForecast(again.stable)
                a = None if before is None else float(before['pred'].iloc[0])
                b = None if after is None else float(after['pred'].iloc[0])
                same = (a is None and b is None) or (
                    a is not None and b is not None and (
                        (not np.isfinite(a) and not np.isfinite(b)) or np.isclose(a, b, rtol=1e-6, atol=1e-12)))
                if not same:
                    found.append(f'after a restart the forecast is {b}, it was {a}')
                restart = 'same' if same else 'differs'
                used = model.adapter.__name__
                gave = model.forecastsWith() or 'the last value'
            except Timeout:
                gave = '?'
                found.append(f'the case took over {MAX_CASE_SECONDS} s')
                restart, used = 'not reached', getattr(getattr(locals().get('model'), 'adapter', None), '__name__', '?')
            except Exception as e:
                found.append(f'{type(e).__name__} left the engine: {str(e)[:120]}')
                restart, used, gave = 'not reached', '?', '?'
            finally:
                signal.alarm(0)
            for message in dict.fromkeys(errors[had:]):
                found.append(f'error logged: {message}')
            results.append({
                'adapter': adapter, 'group': group, 'cadence': cadence, 'kind': kind, 'n': n, 'trouble': bad,
                'horizon': '24 h' if horizon else 'next value', 'used': used, 'gave': gave, 'restart': restart,
                'none': sum(f is None for f in forecasts), 'forecasts': len(forecasts),
                'seconds': round(time.monotonic() - begun, 2),
                'memory MB': round((process.memory_info().rss - rssBefore) / 1e6, 1),
                'failures': list(dict.fromkeys(found))})
    return results


def main():
    picked = sys.argv[1:] or ADAPTERS
    with get_context('spawn').Pool(len(picked)) as pool:
        results = [r for part in pool.map(run, picked) for r in part]
    out = os.environ.get('STRESS_OUT', '/tmp/stress.json')
    json.dump(results, open(out, 'w'))
    print(f'STRESS {len(results)} cases')
    for adapter in picked:
        mine = [r for r in results if r['adapter'] == adapter]
        failed = [r for r in mine if r['failures']]
        used = sorted({r['used'] for r in mine})
        print(f'STRESS {adapter:8s} {len(mine)} cases, {len(failed)} failed, slowest {max(r["seconds"] for r in mine):.1f} s, '
              f'most memory in a case {max(r["memory MB"] for r in mine):.0f} MB, ran as {used}, '
              f'restarts that differ {sum(r["restart"] == "differs" for r in mine)}, forecasts at the end from '
              + ', '.join(f'{g} {sum(r["gave"] == g for r in mine)}' for g in sorted({r['gave'] for r in mine})))
    kinds = {}
    for r in results:
        for failure in r['failures']:
            key = (r['adapter'], failure.split(':')[0][:70] if failure.startswith('error logged') else
                   ' '.join(w for w in failure.split() if not any(c.isdigit() for c in w))[:70])
            kinds.setdefault(key, []).append(r)
    print('STRESS failures by kind:')
    for (adapter, what), rows in sorted(kinds.items(), key=lambda kv: -len(kv[1])):
        r = rows[0]
        print(f'STRESS   {len(rows):4d}  {adapter:8s} {what}  e.g. {r["cadence"]}, {r["kind"]}, '
              f'{r["trouble"] or str(r["n"]) + " values"}, {r["horizon"]}: {r["failures"][0][:150]}')
    sys.exit(1 if kinds else 0)


if __name__ == '__main__':
    main()
