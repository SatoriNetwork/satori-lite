"""The testground's runs of the whole engine meet Chronos the same way in every case (chronos-first, 2026-12-26): it is
loaded before the first one, as TimesFM is, and left out where the run is of another adapter alone."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

TESTGROUND = Path(__file__).resolve().parents[2] / 'engine-lite' / 'testground'

# Chronos and its module stood in for: it loads at the second time it is asked, and no case is run.
STAND_IN = '''
import sys, types
sys.path.insert(0, {testground!r})
from satoriengine.veda import engine

asked = []

class Stand:
    @classmethod
    def readiness(cls):
        asked.append(1)
        return None if len(asked) == 1 else True

module = types.ModuleType('chronos_adapter')
module.CHRONOS_LOAD_WAIT_SECONDS = 60
package = types.ModuleType('satoriengine.veda.adapters.chronos')
package.chronos_adapter = module
sys.modules[package.__name__] = package
engine.AUTO_FIRST, engine.ChronosAdapter, engine.TimesFmAdapter = [Stand], Stand, None

def report():
    print('RESULT', len(asked), module.CHRONOS_LOAD_WAIT_SECONDS, len(engine.AUTO_FIRST), flush=True)
'''


def run(testground, script, **env):
    if not TESTGROUND.is_dir():
        pytest.skip('no testground here')
    done = subprocess.run(
        [sys.executable, '-c', STAND_IN.format(testground=str(TESTGROUND)) + script],
        capture_output=True, text=True, timeout=120, env={**os.environ, **env})
    lines = [line for line in done.stdout.splitlines() if line.startswith('RESULT')]
    assert lines, done.stderr[-2000:]
    return [int(x) for x in lines[0].split()[1:]]


@pytest.mark.parametrize('adapter, expected', [
    ('auto', [2, 0, 1]),            # waited for, with no random wait
    ('chronos', [2, 0, 1]),
    ('neighbours', [0, 60, 0])])    # Related streams alone beside the default model
def test_the_stress_run(adapter, expected):
    assert run(TESTGROUND, f'''
import engine_stress
engine_stress.cases = lambda: iter(())
engine_stress.run({adapter!r})
report()
''') == expected


def test_the_pipeline_simulation():
    mini = Path('/satorilib/tests/mini_relay.py')
    if not mini.is_file():
        mini = Path(__file__).resolve().parents[3] / 'satorilib' / 'tests' / 'mini_relay.py'
    if not mini.is_file():
        pytest.skip('no satorilib tests here')
    assert run(TESTGROUND, '''
import pipeline_simulation
pipeline_simulation.training = report
sys.argv = ['pipeline_simulation', 'training']
pipeline_simulation.main()
''', MINI_RELAY=str(mini)) == [3, 0, 1]     # once more, to say that it is loaded
