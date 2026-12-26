from typing import Union
import copy
import gc
import os
import random
import time
import numpy as np
import pandas as pd
from threading import Lock, Thread
import torch
import timesfm
from satorilib.logging import info, warning
from satoriengine.veda.adapters.interface import (
    stepsAhead, CHECK_FORECASTS, TIMESFM_MIN_POINTS)
from satoriengine.veda.adapters.pretrained import PretrainedAdapter, freeMemoryGigs, usableCores

# The most steps ahead the model is compiled to forecast.
TIMESFM_MAX_HORIZON = 128

# The weights, at one revision: every neuron forecasts with the same model,
# and a change of the weights at the source changes nothing here.
TIMESFM_REPO = 'google/timesfm-2.5-200m-pytorch'
TIMESFM_REVISION = '1d952420fba87f3c6dee4f240de0f1a0fbc790e3'

# What a machine needs to load the model (TimesFmAdapter.readiness). Loading
# takes about 2.1 GB at its peak and holds 1.3 GB after.
TIMESFM_MIN_FREE_GIGS = 4.0         # free memory, swap not counted
TIMESFM_LOAD_WAIT_SECONDS = 60      # a random wait up to this, then the memory is looked at again
TIMESFM_MAX_CHECK_SECONDS = 15      # a trial check slower than this: off until the next start
TIMESFM_RETRY_SECONDS = 3600        # after a load that failed


class TimesFmAdapter(PretrainedAdapter):
    """
    Google TimesFM 2.5 (200M, PyTorch) as a zero-shot forecasting adapter.

    Zero-shot: there is no per-stream training. The model weights are loaded
    once per process and shared across every stream (unlike Chronos, which loads
    per instance) so a node with many streams pays the 1.3 GB resident cost only
    once. They load in a thread of their own, the first time a stream asks
    whether the model is ready (readiness): building an adapter loads nothing,
    and until the model is there a forecast is the last value. A forecast does
    not wait for another one: the model keeps nothing between calls.
    """

    # The one loaded model, shared by every stream: compiled for one forecast
    # at a time, and (the same weights) for the forecasts of a check at once,
    # which is 2.0 to 2.4 times as fast as one by one (40 forecasts, measured
    # in the satori-lite image with random weights).
    _shared_model = None
    _shared_batch = None
    # Loading: the thread, whether this machine proved too slow (until the
    # next start), and when a load may next be tried after one that failed.
    _stateLock = Lock()
    _loader: Union[Thread, None] = None
    _off: bool = False
    _retryAt: float = 0.0

    @staticmethod
    def condition(*args, **kwargs) -> float:
        """
        Eligible only with enough history for the long-context model to earn
        its keep, on a machine that can hold the model (readiness). Returns
        exactly 1.0 (the engine selects on `== 1`) or 0.0. The memory the
        engine passes counts swap and is not used.
        """
        if len(kwargs.get('data', [])) < TIMESFM_MIN_POINTS:
            return 0.0
        return 0.0 if TimesFmAdapter.readiness() is False else 1.0

    @classmethod
    def readiness(cls) -> Union[bool, None]:
        """True: the model is loaded. None: it is loading, ask again. False:
        not on this machine now (too little free memory, a load that failed
        within the last hour, or a trial check that was too slow). Asking
        starts the load, in a thread of its own; it never waits."""
        with cls._stateLock:
            if cls._shared_model is not None:
                return True
            if cls._loader is not None and cls._loader.is_alive():
                return None
            if cls._off or time.monotonic() < cls._retryAt:
                return False
            if freeMemoryGigs() < TIMESFM_MIN_FREE_GIGS:
                return False
            cls._loader = Thread(target=cls._load, daemon=True, name='timesfm-load')
            cls._loader.start()
            return None

    @classmethod
    def _load(cls) -> None:
        """Loads the model and times a trial check with it. After a random
        wait and a second look at the free memory: neurons on one machine all
        see the same free memory at the same moment."""
        time.sleep(random.uniform(0, TIMESFM_LOAD_WAIT_SECONDS))
        one = batch = None
        try:
            if freeMemoryGigs() < TIMESFM_MIN_FREE_GIGS:
                raise MemoryError('the free memory is gone')
            one, batch = cls._build()
            began = time.monotonic()
            batch.forecast(horizon=24, inputs=[
                np.sin(np.arange(512) / 4 + i).astype(np.float32) for i in range(CHECK_FORECASTS)])
            took = time.monotonic() - began
        except Exception as e:
            cls._retryAt = time.monotonic() + TIMESFM_RETRY_SECONDS
            warning(f'TimesFM did not load ({type(e).__name__}: {e}); not tried again for {TIMESFM_RETRY_SECONDS // 60} minutes')
            one = batch = None
        else:
            if took > TIMESFM_MAX_CHECK_SECONDS:
                cls._off = True
                info(f'TimesFM is off until the next start: a check took {took:.0f} s on this machine, '
                     f'over the {TIMESFM_MAX_CHECK_SECONDS} s it may take')
                one = batch = None
        if one is None:
            # A model that is not kept must leave the memory now: it holds
            # itself in a circle, and stayed (1.3 GB) until this was here.
            gc.collect()
            return
        cls._shared_batch, cls._shared_model = batch, one
        info(f'TimesFM is loaded (a check takes {took:.1f} s on this machine)')

    @staticmethod
    def _build() -> tuple:
        """The model compiled twice over the same weights: for one forecast
        and for the forecasts of a check at once."""
        # Persist HF weights to the mounted models volume so the ~800 MB
        # download survives container restarts. Export it (not just a
        # local var) so huggingface_hub actually honors it.
        hfhome = os.environ.get('HF_HOME', '/Satori/Neuron/models/huggingface')
        os.environ['HF_HOME'] = hfhome
        os.makedirs(hfhome, exist_ok=True)
        # Half the cores, at most 4: a check takes 5.4 s on one core, 1.5 s on
        # four and 1.2 s on twelve, and more threads than cores make it slower.
        # torch's own pool only: numpy's and scipy's are the engine's (start.py
        # sets OPENBLAS_NUM_THREADS, and no pool may be raised after that).
        threads = max(1, min(4, usableCores() // 2))
        torch.set_num_threads(threads)
        torch.set_float32_matmul_precision('high')
        one = timesfm.TimesFM_2p5_200M_torch.from_pretrained(TIMESFM_REPO, revision=TIMESFM_REVISION)
        batch = copy.copy(one)      # its own compile, the same weights
        for model, size in ((one, 1), (batch, CHECK_FORECASTS)):
            model.compile(timesfm.ForecastConfig(
                max_context=512,
                max_horizon=TIMESFM_MAX_HORIZON,
                per_core_batch_size=size,
                normalize_inputs=True,   # predict() scales too (it skips a near flat series)
                use_continuous_quantile_head=True,
                fix_quantile_crossing=True))
        return one, batch

    def __init__(self, **kwargs):
        # Not ModelAdapter's: model is the shared one here (the property).
        self.modelError: float = None
        self.contextLen = 512  # max history fed to the model

    @property
    def model(self):
        """The shared model, None until it is loaded."""
        return TimesFmAdapter._shared_model

    def predictMany(self, frames: list, horizonSeconds: Union[int, None] = None) -> list:
        """The forecast from each of the frames, in one call of the model:
        the forty of a check are 2.0 to 2.4 times as fast as one by one
        (measured in the satori-lite image), and give the same numbers."""
        asked = [self._asked(data, horizonSeconds) for data in frames]
        forecasts = [last for last, _, _, _ in asked]   # the last value where the model is not asked
        todo = [i for i, (_, _, _, given) in enumerate(asked) if given is not None]
        model = self.model if len(todo) == 1 else TimesFmAdapter._shared_batch or self.model
        if self.model is not None and todo:
            point, _ = model.forecast(
                horizon=max(asked[i][2] for i in todo), inputs=[asked[i][3] for i in todo])
            for row, i in enumerate(todo):
                last, step, steps, _ = asked[i]
                forecasts[i] = last + float(point[row, steps - 1]) * step
        return forecasts

    def _asked(self, data: pd.DataFrame, horizonSeconds: Union[int, None]) -> tuple:
        """For one forecast: the last value, the usual step, the steps ahead
        and what the model is given, which is None where the last value is
        the forecast (no values, or a flat series: nothing to forecast)."""
        series = self._extractSeries(data)
        if len(series) == 0:
            return 0.0, 0.0, 1, None
        steps = stepsAhead(data, horizonSeconds)
        # Past the model's horizon, every stride-th value, the last one kept.
        stride = -(-steps // TIMESFM_MAX_HORIZON)
        steps = round(steps / stride)
        context = series[::-stride][::-1][-self.contextLen:]
        # The model gets the series from its last value, in units of its
        # usual step: TimesFM does not scale a series that varies by less than
        # 0.000001, and that would be any stream of very small values. Moving
        # or rescaling a stream then does the same to its forecast.
        last = float(context[-1])
        step = float(np.mean(np.abs(np.diff(context)))) if len(context) > 1 else 0.0
        if not step > 0:
            return last, 0.0, steps, None
        return last, step, steps, ((context - last) / step).astype(np.float32)
