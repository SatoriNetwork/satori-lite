"""ChronosAdapter (chronos-first, 2026-12-26): Chronos 3 mini as an ONNX file, run by onnxruntime.

The adapter is loaded here under stand in `onnxruntime` and `huggingface_hub` modules: its own code runs (the grid, the
load, the hash, the batches), nothing is downloaded and no weights are needed. What it gives the model is what the
research gave it (tasks/research-2026-12-24): those numbers are why it is used.
"""
import copy
import hashlib
import importlib.util
import sys
import threading
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from satoriengine.veda import adapters
from satoriengine.veda.adapters.interface import beatsLastValue

HOUR = 3600
WEIGHTS = b'stand in weights'
INPUTS = {
    'context': 'tensor(float)', 'group_ids': 'tensor(int64)', 'attention_mask': 'tensor(bool)',
    'future_covariates': 'tensor(float)', 'future_covariates_mask': 'tensor(bool)',
    'text_embeds': 'tensor(float)', 'text_mask': 'tensor(bool)'}


class Session:
    """The stand in of onnxruntime's: keeps what it is given, and answers the median (index 51 of 103) at step h with
    the series' newest value plus h, so a test sees which quantile and which step were read."""

    made = []
    add = 1.0

    def __init__(self, path, options=None, providers=None):
        self.path, self.options, self.providers, self.feeds = path, options, providers, []
        Session.made.append(self)

    def get_inputs(self):
        return [SimpleNamespace(name=name, type=kind) for name, kind in INPUTS.items()]

    def run(self, outputs, feed):
        self.feeds.append(feed)
        batch = len(feed['context'])
        out = np.full((batch, 103, 48), -1000.0, dtype=np.float32)
        out[:, 51, :] = feed['context'][:, -1:] + self.add * np.arange(1, 49)
        return [out]


@pytest.fixture
def chronos(monkeypatch, tmp_path):
    """The adapter's module under the stand ins, its weights a small file at the hash it asks for."""
    ort = ModuleType('onnxruntime')
    ort.InferenceSession = Session
    ort.SessionOptions = SimpleNamespace
    hub = ModuleType('huggingface_hub')
    asked = []

    def download(repo_id, filename, revision=None, cache_dir=None):
        asked.append((repo_id, filename, revision, cache_dir))
        path = Path(cache_dir) / Path(filename).name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(WEIGHTS)
        return str(path)
    hub.hf_hub_download = download
    monkeypatch.setitem(sys.modules, 'onnxruntime', ort)
    monkeypatch.setitem(sys.modules, 'huggingface_hub', hub)
    monkeypatch.setenv('HF_HOME', str(tmp_path / 'huggingface'))
    monkeypatch.setattr(Session, 'made', [])
    spec = importlib.util.spec_from_file_location(
        'chronos_adapter_under_test', Path(adapters.__file__).parent / 'chronos' / 'chronos_adapter.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    real = module.CHRONOS_SHA256
    monkeypatch.setattr(module, 'CHRONOS_SHA256', hashlib.sha256(WEIGHTS).hexdigest())
    monkeypatch.setattr(module, 'CHRONOS_LOAD_WAIT_SECONDS', 0)
    free = [8.0]
    monkeypatch.setattr(module, 'freeMemoryGigs', lambda: free.pop(0) if len(free) > 1 else free[0])
    monkeypatch.setattr(module, 'usableCores', lambda: 16)
    return SimpleNamespace(module=module, Adapter=module.ChronosAdapter, asked=asked, free=free, sha=real)


def load(chronos):
    asked = chronos.Adapter.readiness()
    if chronos.Adapter._loader is not None:
        chronos.Adapter._loader.join(10)
    return asked


@pytest.fixture
def loaded(chronos):
    load(chronos)
    session = Session.made[0]
    session.feeds.clear()
    return chronos.Adapter(uid='a'), session


def frame(values, seconds=None):
    """The engine's frame; `seconds` are the values' times from the first, hourly without them."""
    values = np.asarray(values, dtype=float)
    seconds = np.arange(len(values)) * HOUR if seconds is None else np.asarray(seconds)
    return pd.DataFrame({
        'date_time': pd.Timestamp('2026-01-01') + pd.to_timedelta(seconds, unit='s'),
        'value': values, 'id': 'x'})


def walk(n, seed=1):
    return np.cumsum(np.random.default_rng(seed).normal(size=n)) + 100


# ── what the model is given ─────────────────────────────────────────

def test_the_weights_are_one_file_at_one_revision_and_checked_by_its_hash(chronos):
    module = chronos.module
    assert module.CHRONOS_REPO == 'OpenSTEF/chronos-3-onnx'
    assert module.CHRONOS_REVISION == '7b654706722285d2df1b00eed64c39b310157d31'
    assert module.CHRONOS_FILE == 'chronos-3-mini/chronos-3-mini.onnx'
    assert chronos.sha == '7dfef73b7ed9b308972d5fcd774bee065d20eecc35a980985b5caf28173d42e8'


def test_it_is_given_the_values_padded_on_the_left_to_1024(chronos, loaded):
    adapter, session = loaded
    values = walk(500)
    adapter.predict(data=frame(values), horizonSeconds=HOUR)
    feed, = session.feeds
    assert feed['context'].shape == (1, 1024) and feed['context'].dtype == np.float32
    assert np.isnan(feed['context'][0, :524]).all()
    assert np.array_equal(feed['context'][0, 524:], values.astype(np.float32))
    assert np.array_equal(feed['attention_mask'][0], np.isfinite(feed['context'][0]))
    assert feed['future_covariates'].shape == (1, 48) and np.isnan(feed['future_covariates']).all()
    assert not feed['future_covariates_mask'].any() and not feed['text_mask'].any()


def test_only_the_newest_1024_steps_are_given(chronos, loaded):
    adapter, session = loaded
    values = walk(1500)
    adapter.predict(data=frame(values), horizonSeconds=HOUR)
    assert np.array_equal(session.feeds[0]['context'][0], values[-1024:].astype(np.float32))


def test_the_grid_ends_at_the_newest_value_takes_a_steps_newest_and_fills_holes_by_a_line(chronos, loaded):
    adapter, session = loaded
    seconds = [h * HOUR for h in range(10)]
    values = [float(h) for h in range(10)]
    # a second value within the step of hour 3, and hours 5 and 6 missing
    seconds, values = seconds[:4] + [3 * HOUR + 60] + seconds[4:5] + seconds[7:], values[:4] + [30.0] + values[4:5] + values[7:]
    adapter.predict(data=frame(values, seconds), horizonSeconds=HOUR)
    given = session.feeds[0]['context'][0]
    assert given[~np.isnan(given)].tolist() == [0, 1, 2, 30, 4, 5, 6, 7, 8, 9]


def test_the_grids_step_is_the_median_gap_to_the_nearest_minute(chronos, loaded):
    adapter, session = loaded
    values = walk(600)
    gaps = 3601.7                        # an hour, as a poll that runs a little late stamps it
    out = adapter.predict(data=frame(values, np.arange(600) * gaps), horizonSeconds=24 * HOUR)
    given = session.feeds[0]['context'][0]
    # an hour's grid: 600 values 3601.7 s apart span 599 and a bit hours
    assert np.isfinite(given).sum() == 600
    assert given[-1] == np.float32(values[-1])
    assert out['pred'].iloc[0] == pytest.approx(float(np.float32(values[-1])) + 24)


@pytest.mark.parametrize('horizon, steps', [(None, 1), (HOUR, 1), (24 * HOUR, 24), (48 * HOUR, 48)])
def test_the_median_is_read_at_the_step_of_the_horizon(chronos, loaded, horizon, steps):
    adapter, _ = loaded
    values = walk(500)
    out = adapter.predict(data=frame(values), horizonSeconds=horizon)
    assert out['pred'].iloc[0] == pytest.approx(float(np.float32(values[-1])) + steps)


@pytest.mark.parametrize('values, horizon', [
    (walk(500), 49 * HOUR),             # beyond the model's 48 steps
    (np.full(500, 7.25), HOUR),         # a flat series
    ([], HOUR)])
def test_where_the_model_is_not_asked_the_forecast_is_the_last_value(chronos, loaded, values, horizon):
    adapter, session = loaded
    out = adapter.predict(data=frame(values), horizonSeconds=horizon)
    assert out['pred'].iloc[0] == (values[-1] if len(values) else 0.0) and session.feeds == []


def test_a_forecast_that_is_not_finite_is_the_last_value(chronos, loaded, monkeypatch):
    adapter, _ = loaded
    monkeypatch.setattr(Session, 'add', np.inf)
    values = walk(500)
    assert adapter.predict(data=frame(values), horizonSeconds=HOUR)['pred'].iloc[0] == values[-1]


def test_forecasts_are_made_in_batches_of_8_and_series_are_never_mixed(chronos, loaded):
    adapter, session = loaded
    values = walk(1000)
    frames = [frame(values[:600 + 10 * i]) for i in range(19)] + [frame(np.full(600, 2.0))]
    many = adapter.predictMany(frames, 2 * HOUR)
    assert [len(f['context']) for f in session.feeds] == [8, 8, 3]
    for feed in session.feeds:
        assert len(set(feed['group_ids'].tolist())) == len(feed['context'])
    assert many == pytest.approx([float(np.float32(values[599 + 10 * i])) + 2 for i in range(19)] + [2.0])


def test_the_check_against_the_last_value_asks_in_five_batches(chronos, loaded):
    adapter, session = loaded
    beatsLastValue(adapter, frame(walk(600)), 24 * HOUR)
    assert [len(f['context']) for f in session.feeds] == [8] * 5


def test_without_the_model_the_forecast_is_the_last_value_and_building_loads_nothing(chronos):
    adapter = chronos.Adapter(uid='a')
    values = walk(500)
    assert adapter.predict(data=frame(values), horizonSeconds=HOUR)['pred'].iloc[0] == values[-1]
    assert adapter.fit(data=frame(values)).status == 1 and adapter.fitsAnew is False
    assert adapter.model is None and chronos.Adapter._loader is None and Session.made == [] and chronos.asked == []


@pytest.mark.parametrize('base', [1e8, -3e9])
def test_where_float32_cannot_hold_the_moves_the_newest_value_is_taken_off_and_added_back(chronos, loaded, base):
    adapter, session = loaded
    values = base + np.cumsum(np.random.default_rng(3).normal(size=500))
    out = adapter.predict(data=frame(values), horizonSeconds=2 * HOUR)
    given = session.feeds[0]['context'][0, 524:]
    assert np.array_equal(given, (values - values[-1]).astype(np.float32)) and len(set(given.tolist())) > 400
    assert out['pred'].iloc[0] == pytest.approx(values[-1] + 2, abs=1e-4)


def test_every_other_series_is_given_as_it_is_beside_one_of_those(chronos, loaded):
    adapter, session = loaded
    ordinary, large = 1e5 + walk(500), 1e8 + walk(500)
    many = adapter.predictMany([frame(ordinary), frame(large)], HOUR)
    given = session.feeds[0]['context']
    assert np.array_equal(given[0, 524:], ordinary.astype(np.float32))
    assert given[1, -1] == 0
    assert many == pytest.approx([float(np.float32(ordinary[-1])) + 1, large[-1] + 1], abs=1e-4)


# ── when it is used and how it loads ────────────────────────────────

def test_only_a_stream_of_450_values_within_48_steps_is_tried(chronos):
    condition = chronos.Adapter.condition
    assert condition(data=frame(walk(449))) == 0.0 and chronos.Adapter._loader is None
    assert condition(data=frame(walk(500)), horizonSeconds=49 * HOUR) == 0.0 and chronos.Adapter._loader is None
    assert condition(data=frame(walk(450)), horizonSeconds=48 * HOUR) == 1.0
    chronos.Adapter._loader.join(10)
    assert condition(data=frame(walk(450))) == 1.0


def test_asking_starts_the_download_in_a_thread_of_its_own_and_does_not_wait(chronos, monkeypatch):
    go = threading.Event()
    build = chronos.Adapter._build
    monkeypatch.setattr(chronos.Adapter, '_build', classmethod(lambda cls: go.wait(10) and build()))
    assert chronos.Adapter.readiness() is None and chronos.Adapter.readiness() is None
    assert chronos.Adapter._loader.name == 'chronos-load'
    go.set()
    chronos.Adapter._loader.join(10)
    assert chronos.Adapter.readiness() is True and len(Session.made) == 1
    (repo, file, revision, cache), = chronos.asked
    assert (repo, file, revision) == (
        chronos.module.CHRONOS_REPO, chronos.module.CHRONOS_FILE, chronos.module.CHRONOS_REVISION)
    assert cache.endswith('huggingface/hub')
    session = Session.made[0]
    assert session.providers == ['CPUExecutionProvider']
    assert session.options.intra_op_num_threads == 4 and session.options.inter_op_num_threads == 1
    assert [len(f['context']) for f in session.feeds] == [8] * 5          # the trial check


@pytest.mark.parametrize('cores, threads', [(1, 1), (4, 2), (16, 4)])
def test_it_takes_half_the_cores_and_at_most_4(chronos, monkeypatch, cores, threads):
    monkeypatch.setattr(chronos.module, 'usableCores', lambda: cores)
    load(chronos)
    assert Session.made[0].options.intra_op_num_threads == threads


def test_a_file_with_another_hash_is_deleted_and_never_loaded(chronos, monkeypatch, tmp_path):
    monkeypatch.setattr(chronos.module, 'CHRONOS_SHA256', '0' * 64)
    load(chronos)
    assert Session.made == [] and chronos.Adapter._shared_model is None
    assert not list((tmp_path / 'huggingface').rglob('*.onnx'))
    assert chronos.Adapter.readiness() is False          # tried again in an hour, not at once
    assert chronos.Adapter._retryAt > time.monotonic() + 3000 and len(chronos.asked) == 1


def test_a_link_in_the_cache_goes_with_its_file(chronos, monkeypatch, tmp_path):
    """huggingface_hub gives a link to the file it keeps: both go."""
    blob, link = tmp_path / 'blob', tmp_path / 'link.onnx'
    blob.write_bytes(b'not the weights')
    link.symlink_to(blob)
    monkeypatch.setattr(sys.modules['huggingface_hub'], 'hf_hub_download', lambda *a, **k: str(link))
    monkeypatch.setattr(chronos.module, 'hf_hub_download', lambda *a, **k: str(link))
    load(chronos)
    assert Session.made == [] and not blob.exists() and not link.is_symlink()


def test_too_little_free_memory_loads_nothing(chronos):
    chronos.free[:] = [chronos.module.CHRONOS_MIN_FREE_GIGS - 0.1]
    assert load(chronos) is False and chronos.Adapter._loader is None and chronos.asked == []
    assert chronos.Adapter.condition(data=frame(walk(500))) == 0.0


def test_memory_gone_at_the_second_look_loads_nothing(chronos):
    chronos.free[:] = [8.0, 0.5]
    assert load(chronos) is None
    assert Session.made == [] and chronos.Adapter.readiness() is False


def test_a_slow_trial_check_turns_it_off_until_the_next_start(chronos, monkeypatch):
    monkeypatch.setattr(chronos.module, 'CHRONOS_MAX_CHECK_SECONDS', -1)
    load(chronos)
    assert chronos.Adapter._off and chronos.Adapter._shared_model is None
    chronos.Adapter._retryAt = 0.0
    assert load(chronos) is False and len(Session.made) == 1


def test_a_load_that_failed_is_tried_again_after_an_hour(chronos, monkeypatch):
    build = chronos.Adapter.__dict__['_build']
    monkeypatch.setattr(chronos.Adapter, '_build', classmethod(lambda cls: 1 / 0))
    load(chronos)
    assert chronos.Adapter.readiness() is False and chronos.Adapter._retryAt > time.monotonic() + 3000
    monkeypatch.setattr(chronos.Adapter, '_build', build)
    chronos.Adapter._retryAt = time.monotonic() - 1
    assert load(chronos) is None and chronos.Adapter.readiness() is True


# ── as the engine handles it ────────────────────────────────────────

def test_a_copy_shares_the_model(chronos, loaded):
    adapter, session = loaded
    assert copy.deepcopy(adapter).model is session is adapter.model


def test_only_the_range_of_its_check_is_saved_and_loaded(chronos, tmp_path):
    path = tmp_path / 'deep' / 'ChronosAdapter.joblib'
    adapter = chronos.Adapter(uid='a')
    assert adapter.save(str(path)) is True and path.is_file()
    assert chronos.Adapter(uid='a').load(str(path)).missRange is None
    adapter.missRange = (-1.0, 2.0)
    assert adapter.save(str(path)) is True
    assert chronos.Adapter(uid='a').load(str(path)).missRange == (-1.0, 2.0)


@pytest.mark.parametrize('missing', ['onnxruntime', 'huggingface_hub'])
def test_without_its_packages_it_cannot_be_imported_so_the_engine_hides_it(chronos, monkeypatch, missing):
    monkeypatch.setitem(sys.modules, missing, None)
    spec = importlib.util.spec_from_file_location(
        'chronos_adapter_without', Path(adapters.__file__).parent / 'chronos' / 'chronos_adapter.py')
    with pytest.raises(ImportError):
        spec.loader.exec_module(importlib.util.module_from_spec(spec))
    assert hasattr(adapters, 'ChronosAdapter')


# ── the image ───────────────────────────────────────────────────────

@pytest.mark.parametrize('name', ['Dockerfile', 'Dockerfile.dev', 'Dockerfile.slim'])
def test_every_image_pins_onnxruntime_where_it_installs_timesfm(name):
    dockerfile = Path(__file__).resolve().parents[2] / name
    if not dockerfile.is_file():
        pytest.skip('the Dockerfiles are not in a neuron\'s container')
    step, = [line for line in dockerfile.read_text().replace('\\\n', ' ').splitlines()
             if line.startswith('RUN ') and 'timesfm==' in line]
    assert 'onnxruntime==1.23.2' in step
