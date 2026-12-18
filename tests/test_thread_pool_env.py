"""The neuron's BLAS thread pool, set where its process starts (start.py).

numpy's bundled OpenBLAS starts one thread per core of the host (8 in the image), and
those threads spin on each small call. A turn of the training worker (the ETS try, 25 to
40 small fits and a backtest; short-series piece 4, measured in a real neuron of 80
short streams) cost 2.4 s on its own thread and 22 s of the process's CPU, and wall 6x
longer than with one thread. OMP_WAIT_POLICY=PASSIVE did nothing (OpenBLAS's pthread pool is
not OpenMP); one thread did: the process's CPU came down to the thread's.

The variable is read when OpenBLAS loads, with numpy, so it has to be set before start.py
imports anything outside the standard library. Each test runs start.py in a fresh
interpreter and stops it at that first import."""
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

START = Path(__file__).resolve().parent.parent / 'neuron-lite' / 'start.py'

# runs start.py (as a module, not as __main__) until its first import that is not in the
# standard library, and says what it holds then
_RUN = textwrap.dedent('''
    import os, runpy, sys
    after = sys.argv[2]
    class Stop:
        def find_spec(self, name, path=None, target=None):
            if name.split('.')[0] in sys.stdlib_module_names:
                return None
            sys.meta_path.remove(self)
            if after == 'numpy':       # what numpy's own BLAS then starts with
                import numpy
                from threadpoolctl import threadpool_info
                print([p['num_threads'] for p in threadpool_info() if p['user_api'] == 'blas'])
            else:
                print(repr(os.environ.get(after)))
            sys.stdout.flush()
            os._exit(0)
    sys.meta_path.insert(0, Stop())
    runpy.run_path(sys.argv[1], run_name='_neuron_start')
    print('start.py imported nothing outside the standard library')
    os._exit(1)
''')


def _at_first_outside_import(what, **env):
    clean = {k: v for k, v in os.environ.items()
             if k not in ('OPENBLAS_NUM_THREADS', 'OMP_NUM_THREADS', 'MKL_NUM_THREADS')}
    out = subprocess.run([sys.executable, '-c', _RUN, str(START), what],
                         env={**clean, **env}, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stdout + out.stderr
    return out.stdout.strip()


def test_start_sets_one_blas_thread_before_anything_outside_the_standard_library():
    assert _at_first_outside_import('OPENBLAS_NUM_THREADS') == "'1'"


def test_a_setting_of_the_box_is_kept():
    assert _at_first_outside_import('OPENBLAS_NUM_THREADS', OPENBLAS_NUM_THREADS='4') == "'4'"


def test_numpy_imported_after_it_has_one_blas_thread():
    pytest.importorskip('threadpoolctl')
    assert _at_first_outside_import('numpy') == '[1]'
