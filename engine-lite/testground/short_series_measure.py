"""What the short-stream gate does on real daily series (short-series design, section 7, test 5).

A stream under 400 values forecasts the last value until ETS has beaten it on the stream's own past
(adapters/interface.py beatsLastValue, from SHORT_MIN_VALUES values). This replays that on windows of
real daily series with the engine's own code, nothing copied of the rule:

  window    N values of one series, a start every STRIDE values
  decision  as StreamModel._tryExtras: ETS fitted on the window, beatsLastValue on a copy of it. Passed:
            the forecast of the next value is ETS's, else the last value
  score     the next real value of the series

Errors are in units of the series' own typical daily move (mean |diff|), so a series priced in 90000 and
one priced in 0.007 weigh alike. Class numbers pool the class's windows. "error vs the last value":
1.000 is as good as repeating it, below 1 is better. The crypto pass share is the lucky passes (they
are random walks: a pass there is false).

Series: the last value of each UTC day, the first and the last day dropped (partial).

    python short_series_measure.py DATA.json [--central URL]

DATA.json ({stream: [[epoch, value], ...]}, Central's history) is fetched when it does not exist and
reused when it does. Run it where the engine tests run (satorilib and the engine on PYTHONPATH). One
thread a process, two processes at most: the engine's own limit on this machine.
"""
from __future__ import annotations
import os
for _var in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS'):
    os.environ.setdefault(_var, '1')
import argparse
import copy
import json
import warnings
from multiprocessing import Pool

import numpy as np
import pandas as pd

SIZES = (30, 100)           # values in a window: the engine's floor, and well above it
STRIDE = {30: 8, 100: 16}   # values between window starts
CENTRAL = 'https://central2.satorinet.io'
PROCESSES = 2
CRYPTO = ('bitcoin,doge,ada,matic,dot,bnb,mkr,aave,xmr,'
          'safetrade_kcn,safetrade_nock,safetrade_xel,safetrade_gnk')
STREAMS = (CRYPTO + ',temp_london,temp_wellington,temp_singapore,temp_moscow,temp_new_delhi,'
           'temp_washington,temp_buenos_aires,temp_cairo,crypto_fear_greed,gold').split(',')
CLASSES = ('crypto', 'temperature', 'fear and greed', 'gold')


def klass(name: str) -> str:
    if name.startswith('temp_'):
        return 'temperature'
    return {'crypto_fear_greed': 'fear and greed', 'gold': 'gold'}.get(name, 'crypto')


def fetch(central: str, names: list[str]) -> dict:
    """Each stream's whole history from Central, oldest first (1000 a call, paged back with `before`)."""
    import requests
    batch = requests.get(f'{central}/api/v1/observations/batch?limit=200', timeout=30).json()
    uuids = {o['stream']['name']: o['stream']['uuid'] for o in batch if o.get('stream')}
    out = {}
    for name in names:
        if name not in uuids:
            raise SystemExit(f'{name} is not a stream on {central}')
        rows, before = {}, None
        while True:
            params = {'stream_uuid': uuids[name], 'limit': 1000}
            if before is not None:
                params['before'] = before
            page = requests.get(f'{central}/api/v1/observations/history', params=params, timeout=30).json()
            for o in page:
                rows[float(o['observed_at'])] = float(o['value'])
            if len(page) < 1000:
                break
            before = page[0]['observed_at']             # a page is oldest first
        out[name] = [[t, v] for t, v in sorted(rows.items())]
    return out


def dailyFrame(rows: list) -> pd.DataFrame:
    """The last value of each UTC day, the engine's frame (date_time, value, id)."""
    df = pd.DataFrame(rows, columns=['t', 'value'])
    last = df.sort_values('t').groupby((df['t'] // 86400).astype(int))['value'].last().iloc[1:-1]
    return pd.DataFrame({
        'date_time': pd.to_datetime(last.index * 86400, unit='s', utc=True),
        'value': last.to_numpy(float),
        'id': [str(day) for day in last.index]})


def decide(window: pd.DataFrame) -> tuple:
    """The engine's turn on one window (StreamModel._tryExtras with ETS alone): -> (passed, ETS's forecast)."""
    from satoriengine.veda.adapters.ets.ets_model import ETSAdapter
    from satoriengine.veda.adapters.interface import beatsLastValue
    model = ETSAdapter()
    model.fit(data=window)
    passed = beatsLastValue(copy.deepcopy(model), window, None)
    return bool(passed), float(model.predict(data=window)['pred'].iloc[0])


def measureSeries(job: tuple) -> tuple:
    """-> (name, {size: [(start, passed, gated forecast, last value, next real value), ...]})."""
    name, frame = job
    warnings.filterwarnings('ignore')
    values = frame['value'].to_numpy()
    out = {}
    for size in SIZES:
        out[size] = []
        for s in range(0, len(frame) - size, STRIDE[size]):
            passed, ets = decide(frame.iloc[s:s + size].reset_index(drop=True))
            last = float(values[s + size - 1])
            out[size].append((s, passed, ets if passed else last, last, float(values[s + size])))
    return name, out


def report(frames: dict, results: dict) -> None:
    print('Windows of N values of real daily series; the gate decides on the N values alone, the next real value scores it.')
    print('Errors in units of each series\' mean |diff|; 1.000 = as good as the last value, below 1 = better.\n')
    print('| class | values | series | windows | passed | error vs last | on the windows that passed |')
    print('|---|---|---|---|---|---|---|')
    groups = {c: [n for n in frames if klass(n) == c] for c in CLASSES}
    groups['all real'] = list(frames)
    for group, names in groups.items():
        for size in SIZES:
            windows = passed = 0
            err = lastErr = errPassed = lastPassed = 0.0
            for name in names:
                scale = float(np.mean(np.abs(np.diff(frames[name]['value'].to_numpy()))))
                for _, ok, forecast, last, actual in results[name][size]:
                    windows += 1
                    err += abs(forecast - actual) / scale
                    lastErr += abs(last - actual) / scale
                    if ok:
                        passed += 1
                        errPassed += abs(forecast - actual) / scale
                        lastPassed += abs(last - actual) / scale
            if not windows:
                continue
            ratio = lambda a, b: f'{a / b:.3f}' if b > 0 else '-'
            print(f'| {group} | {size} | {len(names)} | {windows} | {100 * passed / windows:.0f}% | '
                  f'{ratio(err, lastErr)} | {ratio(errPassed, lastPassed)} |')


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('data')
    parser.add_argument('--central', default=CENTRAL)
    args = parser.parse_args()
    if not os.path.exists(args.data):
        with open(args.data, 'w') as f:
            json.dump(fetch(args.central, STREAMS), f)
    with open(args.data) as f:
        rows = json.load(f)
    frames = {name: dailyFrame(rows[name]) for name in STREAMS if name in rows}
    with Pool(PROCESSES) as pool:
        results = dict(pool.map(measureSeries, frames.items(), chunksize=1))
    report(frames, results)


if __name__ == '__main__':
    main()
