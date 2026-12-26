"""What the adapters of a model trained beforehand (TimesFM, Chronos) share: what
the machine has free, and an adapter with no training of its own."""
from typing import Union
import copy
import json
import os
import numpy as np
import pandas as pd
import psutil
from satoriengine.veda.adapters.interface import ModelAdapter, TrainingResult


def freeMemoryGigs() -> float:
    """Free memory without swap: the less of the machine's and of what the
    container's limit leaves (a neuron runs in one, and going over the limit
    ends it)."""
    free = psutil.virtual_memory().available
    for limit, used in (
        ('/sys/fs/cgroup/memory.max', '/sys/fs/cgroup/memory.current'),
        ('/sys/fs/cgroup/memory/memory.limit_in_bytes', '/sys/fs/cgroup/memory/memory.usage_in_bytes'),
    ):
        try:
            with open(limit) as f:
                most = f.read().strip()
            with open(used) as f:
                free = min(free, int(most) - int(f.read()))
        except (OSError, ValueError):       # no such file, or no limit ('max')
            pass
    return free / 1e9


def usableCores() -> int:
    """The cores this process may use: the machine's, or fewer where the
    container has a limit."""
    cores = len(os.sched_getaffinity(0)) if hasattr(os, 'sched_getaffinity') else os.cpu_count() or 2
    for path in ('/sys/fs/cgroup/cpu.max', '/sys/fs/cgroup/cpu/cpu.cfs_quota_us'):
        try:
            with open(path) as f:
                quota = f.read().split()
            period = quota[1] if len(quota) > 1 else open('/sys/fs/cgroup/cpu/cpu.cfs_period_us').read()
            if int(quota[0]) > 0:
                cores = min(cores, max(1, int(quota[0]) // int(period)))
        except (OSError, ValueError, IndexError):       # no such file, or no limit ('max', -1)
            pass
    return cores


class PretrainedAdapter(ModelAdapter):
    """Zero-shot: no per stream training. One model is loaded once per process
    and shared by every stream (the subclass keeps it); what a stream keeps of
    its own is the range of its check. A forecast is made by predictMany."""

    fitsAnew = False        # fit() does nothing: the check asks for its forecasts in one call

    def __deepcopy__(self, memo) -> "PretrainedAdapter":
        """A copy shares the model. The engine copies its adapter for every
        stream, and a copy of the model is up to 1 GB."""
        return copy.copy(self)

    def load(self, modelPath: str, *args, **kwargs) -> Union[None, "ModelAdapter"]:
        """Zero-shot: nothing to load from disk but the range of its check."""
        try:
            with open(modelPath) as kept:
                self.missRange = tuple(json.load(kept))
        except (OSError, TypeError, ValueError):
            pass        # none was kept: an empty file
        return self

    def save(self, modelpath: str, *args, **kwargs) -> bool:
        """Zero-shot: nothing to persist but the range of its check. The file
        is written without one too, so that a model file is there as for every
        other adapter (StreamModel._loadExtra)."""
        try:
            os.makedirs(os.path.dirname(modelpath), exist_ok=True)
            with open(modelpath, 'w') as kept:
                if self.missRange is not None:
                    json.dump(self.missRange, kept)
            return True
        except OSError:
            return False

    def fit(self, *args, **kwargs) -> TrainingResult:
        """Zero-shot: no training. Report success so the model stays usable."""
        return TrainingResult(1, self)

    def compare(self, *args, **kwargs) -> bool:
        return kwargs.get('override', True)

    def score(self, *args, **kwargs) -> float:
        return np.inf

    @staticmethod
    def _extractSeries(data: pd.DataFrame) -> np.ndarray:
        """Numeric univariate series from the engine's [date_time, value, id]
        frame, NaNs dropped. float64: predict() scales it before the model's
        float32, which would lose a small move on a large value."""
        if isinstance(data, pd.DataFrame):
            if 'value' in data.columns:
                series = pd.to_numeric(data['value'], errors='coerce')
            elif data.shape[1] >= 2:
                series = pd.to_numeric(data.iloc[:, 1], errors='coerce')
            else:
                series = pd.to_numeric(data.iloc[:, 0], errors='coerce')
            return series.dropna().to_numpy(dtype=np.float64)
        return np.asarray(data, dtype=np.float64).reshape(-1)

    @staticmethod
    def _wrapPrediction(data: pd.DataFrame, pred: float) -> pd.DataFrame:
        """Build the engine's expected {date_time, pred} frame, inferring the
        next timestamp from the observed cadence (mirrors ETSAdapter)."""
        try:
            if isinstance(data, pd.DataFrame) and 'date_time' in data.columns:
                times = pd.to_datetime(data['date_time'])
                last = times.iloc[-1]
                diff = times.diff().median() if len(times) >= 2 else pd.Timedelta(hours=1)
                next_ts = last + diff
            else:
                next_ts = pd.Timestamp.now() + pd.Timedelta(hours=1)
        except Exception:
            next_ts = pd.Timestamp.now() + pd.Timedelta(hours=1)
        return pd.DataFrame({'date_time': [next_ts], 'pred': [float(pred)]})

    def predict(self, data: pd.DataFrame, horizonSeconds: Union[int, None] = None, **kwargs) -> Union[None, pd.DataFrame]:
        return self._wrapPrediction(data, self.predictMany([data], horizonSeconds)[0])
