"""TimesFmAdapter's two seams with the rest of the neuron (short-series, 2026-12-18).

The adapter is loaded here under fake `torch` and `timesfm` modules: its own code runs (_build, the check through
beatsLastValue), no 1.3 GB of weights and no torch on the machine.

1. _build sizes torch's threads and no other pool. It once also called threadpoolctl.threadpool_limits(limits=threads)
   for the whole process: that made numpy's and scipy's OpenBLAS pools 4 threads again after start.py had made them 1
   (OPENBLAS_NUM_THREADS, tests/test_thread_pool_env.py), and in the satori-lite image (scipy's OpenBLAS 0.3.28) the next
   fit of ETS ended the process with a segmentation fault in scipy's L-BFGS-B (measured, 2026-12-18). It then went over
   the libraries in torch's folder, only to lower them; with start.py's 1 that never acted, and it is gone.
2. The check of a stream under 400 values fits the model on each of 40 frames, then forecasts: TimesFM fits nothing, and
   forty single forecasts of a 200M model took 75 s where one batch took 32 s (a loaded 5-core box, random weights).
"""
import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from satoriengine.veda import adapters
from satoriengine.veda.adapters.interface import beatsLastValue

threadpoolctl = pytest.importorskip('threadpoolctl')


@pytest.fixture
def timesfm_module(monkeypatch, tmp_path):
    """The adapter's module, loaded under fake torch and timesfm. Returns (module, the thread counts torch was given)."""
    torchThreads = []
    torch = ModuleType('torch')
    torch.__file__ = str(tmp_path / 'site-packages' / 'torch' / '__init__.py')
    torch.set_num_threads = torchThreads.append
    torch.set_float32_matmul_precision = lambda *a, **k: None

    class Model:
        def compile(self, config):
            pass

    timesfm = ModuleType('timesfm')
    timesfm.TimesFM_2p5_200M_torch = SimpleNamespace(from_pretrained=lambda repo, revision=None: Model())
    timesfm.ForecastConfig = lambda **kw: SimpleNamespace(**kw)
    monkeypatch.setitem(sys.modules, 'torch', torch)
    monkeypatch.setitem(sys.modules, 'timesfm', timesfm)
    monkeypatch.setenv('HF_HOME', str(tmp_path / 'huggingface'))
    spec = importlib.util.spec_from_file_location(
        'timesfm_adapter_under_test', Path(adapters.__file__).parent / 'timesfm' / 'timesfm_adapter.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, 'usableCores', lambda: 16)          # TimesFM takes 4 threads of them
    return module, torchThreads


@pytest.fixture
def engine_pools():
    """Every numeric library's pool at one thread, as start.py's OPENBLAS_NUM_THREADS leaves numpy's and scipy's, and as
    it was when the test ends, whatever the test did to it. Returns the pools as they stand: {library file: threads}."""
    with threadpoolctl.threadpool_limits(limits=1):
        yield lambda: {p['filepath']: p['num_threads'] for p in threadpoolctl.threadpool_info()}


def test_building_the_model_leaves_the_pools_of_numpy_and_scipy_as_the_engine_sized_them(timesfm_module, engine_pools):
    module, torchThreads = timesfm_module
    before = engine_pools()
    module.TimesFmAdapter._build()
    assert torchThreads == [4]
    assert engine_pools() == before


def test_building_the_model_touches_no_thread_pool_but_torchs_own(timesfm_module, monkeypatch):
    """_build sizes torch (set_num_threads) and nothing else: it asks threadpoolctl for no library and limits none. A pool
    raised once start.py has set it to 1 ended the process in scipy's OpenBLAS (a segmentation fault), and where a box sets
    more than the threads, torch's own pool is the box's choice."""
    module, torchThreads = timesfm_module

    def touched(*args, **kwargs):
        raise AssertionError('_build reached for a thread pool through threadpoolctl')

    monkeypatch.setattr(threadpoolctl, 'ThreadpoolController', touched)
    monkeypatch.setattr(threadpoolctl, 'threadpool_limits', touched)
    module.TimesFmAdapter._build()
    assert torchThreads == [4]


def test_the_check_of_a_short_stream_asks_timesfm_for_its_forty_forecasts_in_one_batch(timesfm_module, monkeypatch):
    module, _ = timesfm_module
    Adapter = module.TimesFmAdapter

    class Model:
        def __init__(self):
            self.calls = []

        def forecast(self, horizon, inputs):
            self.calls.append((horizon, len(inputs)))
            return np.zeros((len(inputs), horizon)), None

    one, batch = Model(), Model()
    monkeypatch.setattr(Adapter, '_shared_model', one)
    monkeypatch.setattr(Adapter, '_shared_batch', batch)
    n = 380                                                          # over TimesFM's own 350, under the check's 400 answered
    walk = np.cumsum(np.random.default_rng(7).normal(size=n)) + 100
    data = pd.DataFrame({'date_time': pd.date_range('2026-01-01', periods=n, freq='D').astype(str), 'value': walk})
    beatsLastValue(Adapter(), data, None)
    assert batch.calls == [(1, 40)]
    assert one.calls == []
