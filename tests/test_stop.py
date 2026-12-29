"""`docker stop` sends the neuron SIGTERM. As its container's first process it
ignores a signal it has no handler for, so a stop ended in a kill ten seconds
later (exit 137)."""
import os
import signal
import subprocess
import sys
from pathlib import Path

START = Path(__file__).parent.parent / 'neuron-lite' / 'start.py'


def test_a_stop_ends_the_neuron_at_once(tmp_path):
    # stands in for satorilib, the first of start.py's imports from outside: a
    # start still going, with a thread that is no daemon (as asyncio's workers are)
    (tmp_path / 'satorilib').mkdir()
    (tmp_path / 'satorilib' / '__init__.py').write_text(
        'import threading, time\n'
        'threading.Thread(target=time.sleep, args=(60,)).start()\n'
        'print("starting", flush=True)\n'
        'time.sleep(60)\n')
    neuron = subprocess.Popen(
        [sys.executable, str(START)], env={**os.environ, 'PYTHONPATH': str(tmp_path)},
        stdout=subprocess.PIPE, text=True)
    try:
        assert neuron.stdout.readline() == 'starting\n'
        neuron.send_signal(signal.SIGTERM)
        assert neuron.wait(10) == 0
    finally:
        neuron.kill()
        neuron.wait()
