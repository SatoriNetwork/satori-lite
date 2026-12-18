"""TimesFmAdapter's two seams with the rest of the neuron (short-series, 2026-12-18).

The adapter is loaded here under fake `torch` and `timesfm` modules: its own code runs (_build, the check through
beatsLastValue), no 1.3 GB of weights and no torch on the machine.

1. _build sizes torch's threads. It once also called threadpoolctl.threadpool_limits(limits=threads) for the whole
   process: that made numpy's and scipy's OpenBLAS pools 4 threads again after start.py had made them 1
   (OPENBLAS_NUM_THREADS, tests/test_thread_pool_env.py), and in the satori-lite image (scipy's OpenBLAS 0.3.28) the next
   fit of ETS ended the process with a segmentation fault in scipy's L-BFGS-B (measured, 2026-12-18).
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


def test_building_the_model_limits_the_libraries_that_torch_brings_and_no_others(timesfm_module, monkeypatch, tmp_path):
    """On a machine where torch ships its own OpenBLAS (ARM) or OpenMP, torch.set_num_threads may not reach all of it:
    the libraries in torch's own folder are lowered to the threads, numpy's, scipy's and any other package's are not
    touched, and nothing is limited for the whole process."""
    module, _ = timesfm_module
    site = tmp_path / 'site-packages'
    limited, whole = [], []

    class Lib:
        def __init__(self, path, threads):
            self.filepath = str(path)
            self.num_threads = threads

        def set_num_threads(self, n):
            limited.append((Path(self.filepath).name, n))

    libs = [Lib(site / 'torch' / 'lib' / 'libgomp.so.1', 8), Lib(site / 'torch_other' / 'lib' / 'libx.so', 8),
            Lib(site / 'numpy.libs' / 'libopenblas64_p-r0.so', 8), Lib(site / 'scipy.libs' / 'libscipy_openblas.so', 8)]
    monkeypatch.setattr(threadpoolctl, 'ThreadpoolController', lambda: SimpleNamespace(lib_controllers=libs))
    monkeypatch.setattr(threadpoolctl, 'threadpool_limits', lambda *a, **k: whole.append((a, k)))
    module.TimesFmAdapter._build()
    assert limited == [('libgomp.so.1', 4)]
    assert whole == []


def test_building_the_model_never_raises_a_pool_of_torch_only_lowers_it(timesfm_module, monkeypatch, tmp_path):
    """start.py's OPENBLAS_NUM_THREADS=1 leaves torch's own OpenBLAS (ARM) at one thread. Raising a pool from the
    one the variable set is what ended the process in scipy's OpenBLAS (a segmentation fault); whether torch's can be
    raised is not known, so a pool at 1 stays at 1, one already at the threads is left alone, one above is lowered."""
    module, _ = timesfm_module
    torchLib = tmp_path / 'site-packages' / 'torch' / 'lib'
    limited = []

    class Lib:
        def __init__(self, name, threads):
            self.filepath = str(torchLib / name)
            self.num_threads = threads

        def set_num_threads(self, n):
            limited.append((Path(self.filepath).name, n))

    libs = [Lib('libopenblas.so.0', 1), Lib('libgomp.so.1', 8), Lib('libarm_compute.so', 4)]
    monkeypatch.setattr(threadpoolctl, 'ThreadpoolController', lambda: SimpleNamespace(lib_controllers=libs))
    module.TimesFmAdapter._build()
    assert limited == [('libgomp.so.1', 4)]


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
