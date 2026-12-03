"""Backtest XgbAdapter against the value central scores.

Central judges a prediction made on a value against the stream's first real
value at or after the top of that value's clock hour plus 24 h
(central-lite/src/scripts/games.py, DAILY.target_from). This replays real
history the way the engine runs: a stable model predicts on every value, and
every REFIT values a few pilots are trained on the history so far and replace
it when they compare better. Nothing after a value is seen when predicting it.

Methods, each judged by central's rule:
  last     repeat the last value (the baseline)
  twostep  what the engine shipped until 2026-11-30: predict the next value,
           append it, predict again, ship the second
  horizon  fit and predict with horizonSeconds (one-step on an adapter that
           does not know it)

Series: hourly as central has it, its first value of each UTC day (daily), and
daily with no values on weekends (a stream silent on weekends).

    python horizon_backtest.py DATA.json [--central URL] [--streams a,b]

DATA.json ({stream: [[epoch, value], ...]}) is fetched from --central when it
does not exist, and reused when it does, so two runs compare on the same data.
"""
from __future__ import annotations
import argparse
import copy
import json
import os
from multiprocessing import Pool

import numpy as np
import pandas as pd

HORIZON = 24 * 3600
ROUNDS = 5          # pilots trained at each refit
WARMUP = 0.6        # share of the history before the first prediction judged
REFIT = {'hourly': 24, 'daily': 3, 'no weekends': 3}    # values between refits
STREAMS = ('bitcoin,eth,sol,xrp,doge,link,gold,crypto_fear_greed,'
           'safetrade_sat,safetrade_evr,safetrade_xmr,safetrade_qubic')


def fetch(central: str, names: list[str]) -> dict:
    import requests
    batch = requests.get(f'{central}/api/v1/observations/batch?limit=200', timeout=30).json()
    uuids = {o['stream']['name']: o['stream']['uuid'] for o in batch if o.get('stream')}
    return {name: [[float(o['observed_at']), float(o['value'])] for o in requests.get(
                f'{central}/api/v1/observations/history',
                params={'stream_uuid': uuids[name], 'limit': 1000}, timeout=30).json()]
            for name in names if name in uuids}


def toFrame(rows: list) -> pd.DataFrame:
    return pd.DataFrame({
        'date_time': pd.to_datetime([int(t) for t, _ in rows], unit='s', utc=True),
        'value': [float(v) for _, v in rows],
        'id': [str(int(t)) for t, _ in rows],
    }).drop_duplicates('date_time').sort_values('date_time').reset_index(drop=True)


def seriesOf(hourly: pd.DataFrame) -> dict:
    daily = hourly.groupby(hourly['date_time'].dt.floor('D')).head(1).reset_index(drop=True)
    weekdays = daily[daily['date_time'].dt.dayofweek < 5].reset_index(drop=True)
    return {'hourly': hourly, 'daily': daily, 'no weekends': weekdays}


def targets(df: pd.DataFrame) -> np.ndarray:
    """Central's target for a prediction made on each row; nan when not in yet."""
    times = pd.DatetimeIndex(df['date_time'])
    at = times.searchsorted(times.floor('h') + pd.Timedelta(seconds=HORIZON), side='left')
    values = np.append(df['value'].to_numpy(), np.nan)
    return values[at]


def train(stable, history: pd.DataFrame, **kwargs):
    """The engine's training loop (StreamModel._single_training_iteration)."""
    pilot = copy.deepcopy(stable)
    for _ in range(ROUNDS):
        if pilot.fit(data=history.copy(), **kwargs).status == 1 and pilot.compare(stable):
            stable = copy.deepcopy(pilot)
    return stable


def valueOf(forecast):
    return float(forecast['pred'].iloc[0]) if isinstance(forecast, pd.DataFrame) else None


def twoStep(model, history: pd.DataFrame):
    first = model.predict(data=history.copy())
    if not isinstance(first, pd.DataFrame):
        return None
    extra = pd.DataFrame({'date_time': [first['date_time'].iloc[0]],
                          'value': [valueOf(first)], 'id': ['synthetic']})
    second = valueOf(model.predict(data=pd.concat([history, extra], ignore_index=True)))
    return second if second is not None else valueOf(first)


def newAdapter(seed: int):
    from types import SimpleNamespace
    from satoriengine.veda.adapters.xgboost import xgb
    xgb.psutil = SimpleNamespace(cpu_count=lambda logical: 1)   # one core a job
    adapter = xgb.XgbAdapter()
    adapter.rng = np.random.default_rng(seed)
    return adapter


def backtest(job: tuple) -> dict:
    name, kind, df = job
    truth = targets(df)
    start = int(len(df) * WARMUP)
    models = {'twostep': newAdapter(7), 'horizon': newAdapter(7)}
    errors = {'last': [], 'twostep': [], 'horizon': []}
    for i in range(start, len(df)):
        if np.isnan(truth[i]):
            break
        history = df.iloc[:i + 1]
        if (i - start) % REFIT[kind] == 0:
            models['twostep'] = train(models['twostep'], history)
            models['horizon'] = train(models['horizon'], history, horizonSeconds=HORIZON)
        last = float(history['value'].iloc[-1])
        guesses = {
            'last': last,
            'twostep': twoStep(models['twostep'], history),
            'horizon': valueOf(models['horizon'].predict(
                data=history.copy(), horizonSeconds=HORIZON))}
        for method, guess in guesses.items():
            errors[method].append(abs((last if guess is None else guess) - truth[i]))
    return {'stream': name, 'kind': kind,
            **{method: np.array(e) for method, e in errors.items()}}


def report(results: list[dict]) -> None:
    print('MAE over the MAE of repeating the last value (below 1.00 is better),')
    print('and how often the method is closer / exactly level / farther than it.\n')
    print(f"{'series':<12}{'stream':<20}{'n':>5}  {'twostep':>8} {'closer/level/farther':>21}"
          f"  {'horizon':>8} {'closer/level/farther':>21}")
    ratios: dict = {}
    for r in sorted(results, key=lambda r: (r['kind'], r['stream'])):
        base = r['last']
        if len(base) == 0:
            continue
        line = f"{r['kind']:<12}{r['stream']:<20}{len(base):>5}"
        for method in ('twostep', 'horizon'):
            e = r[method]
            ratio = e.mean() / base.mean() if base.mean() > 0 else np.nan
            ratios.setdefault((r['kind'], method), []).append(ratio)
            split = '/'.join(f'{share:.0%}' for share in (
                (e < base).mean(), (e == base).mean(), (e > base).mean()))
            line += f'  {ratio:>8.3f} {split:>21}'
        print(line)
    print('\nMedian ratio over the streams:')
    for kind in REFIT:
        print(f'  {kind:<12}' + ''.join(
            f'  {method} {np.nanmedian(ratios[(kind, method)]):.3f}'
            for method in ('twostep', 'horizon') if (kind, method) in ratios))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('data')
    parser.add_argument('--central', default='https://central2.satorinet.io')
    parser.add_argument('--streams', default=STREAMS)
    args = parser.parse_args()
    names = args.streams.split(',')
    if not os.path.isfile(args.data):
        with open(args.data, 'w') as f:
            json.dump(fetch(args.central, names), f)
    with open(args.data) as f:
        data = json.load(f)
    jobs = [(name, kind, df) for name in names if name in data
            for kind, df in seriesOf(toFrame(data[name])).items()]
    jobs.sort(key=lambda job: -len(job[2]))     # the long ones first
    with Pool(max(1, (os.cpu_count() or 2) - 2)) as pool:
        report(pool.map(backtest, jobs, chunksize=1))


if __name__ == '__main__':
    main()
