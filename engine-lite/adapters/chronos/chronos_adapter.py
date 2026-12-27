from typing import Callable, Union
import gc
import hashlib
import json
import os
import random
import time
from threading import Lock, Thread
import numpy as np
import pandas as pd
import onnxruntime
from huggingface_hub import hf_hub_download
from satorilib.logging import info, warning
from satoriengine.veda.priority import stepAside
from satoriengine.veda.adapters.interface import CHECK_FORECASTS, CHRONOS_MIN_POINTS
from satoriengine.veda.adapters.pretrained import PretrainedAdapter, freeMemoryGigs, usableCores
# An input is read as the neighbours' search, which finds it, reads it.
from satoriengine.veda.adapters.neighbours.neighbours import NeighboursAdapter, _asOf, _unit, _DELAY, _FRESH

# The weights (Chronos 3 mini as one ONNX file, Apache 2.0), at one revision and
# one hash: every neuron forecasts with the same model, and a file that is not
# that one is never loaded.
CHRONOS_REPO = 'OpenSTEF/chronos-3-onnx'
CHRONOS_REVISION = '7b654706722285d2df1b00eed64c39b310157d31'
CHRONOS_FILE = 'chronos-3-mini/chronos-3-mini.onnx'        # 148,095,992 bytes
CHRONOS_SHA256 = '7dfef73b7ed9b308972d5fcd774bee065d20eecc35a980985b5caf28173d42e8'

# The model's shape: it reads 1,024 steps of an even grid and gives 103
# quantiles of each of the next 48 steps, the median at index 51.
CHRONOS_CONTEXT = 1024
CHRONOS_MAX_HORIZON = 48
CHRONOS_QUANTILES = 103
CHRONOS_MEDIAN = 51
CHRONOS_TEXT_SIZE = 1024
CHRONOS_BATCH = 8
CHRONOS_INPUT_POINTS = 10           # an input with this many values on the grid or fewer is left out
# The model reads float32. Where the gap between two float32 numbers at a
# series' size is over this share of its standard deviation, its moves would be
# lost: it is read from its newest value.
CHRONOS_FLOAT_SPACING = 0.01

# What a machine needs to load the model (ChronosAdapter.readiness).
CHRONOS_MIN_FREE_GIGS = 1.0         # free memory, swap not counted
CHRONOS_LOAD_WAIT_SECONDS = 60      # a random wait up to this, then the memory is looked at again
CHRONOS_MAX_CHECK_SECONDS = 15      # a trial check slower than this: off until the next start
CHRONOS_RETRY_SECONDS = 3600        # after a load that failed

# onnxruntime's input types, as numpy's
_TYPES = {'tensor(float)': np.float32, 'tensor(int64)': np.int64,
          'tensor(int32)': np.int32, 'tensor(bool)': np.bool_}


class ChronosAdapter(PretrainedAdapter):
    """
    Amazon Chronos 3 mini, run by onnxruntime on the processor: a model trained
    beforehand on many other series, the first one tried on Automatic.

    The model is loaded once per process and shared by every stream. It is
    downloaded and loaded in a thread of its own, the first time a stream asks
    whether it is ready (readiness): building an adapter loads nothing, and until
    the model is there a forecast is the last value. It gets the stream on an
    even grid (_grid). With inputs (neighbours), other streams on that grid
    are its group, which it reads together with it; no series sees one of
    another group.
    """

    # The one loaded model: an onnxruntime session, which may be run by several
    # threads at once.
    _shared_model = None
    # A record of its past forecasts, made by these weights, can be asked (record.py).
    keepsRecord = True
    weightsId = CHRONOS_SHA256
    # Loading: the thread, whether this machine proved too slow (until the
    # next start), and when a load may next be tried after one that failed.
    _stateLock = Lock()
    _loader: Union[Thread, None] = None
    _off: bool = False
    _retryAt: float = 0.0

    # Set by the Engine, as NeighboursAdapter's: given a stream's uuid, the
    # values of the other streams this neuron holds.
    others: Union[Callable[[str], dict], None] = None
    _held = NeighboursAdapter._held

    @staticmethod
    def condition(*args, **kwargs) -> float:
        """
        1.0 for a stream of CHRONOS_MIN_POINTS values on a machine that can
        hold the model (readiness), else 0.0. With a horizon beyond the steps
        the model gives, 0.0 too, and nothing is loaded for it.
        """
        data = kwargs.get('data', [])
        if len(data) < CHRONOS_MIN_POINTS:
            return 0.0
        horizon = kwargs.get('horizonSeconds')
        if horizon is not None and ChronosAdapter._steps(ChronosAdapter._series(data)[0], horizon) > CHRONOS_MAX_HORIZON:
            return 0.0
        return 0.0 if ChronosAdapter.readiness() is False else 1.0

    @classmethod
    def readiness(cls) -> Union[bool, None]:
        """True: the model is loaded. None: it is downloading or loading, ask
        again. False: not on this machine now (too little free memory, a load
        that failed within the last hour, or a trial check that was too slow).
        Asking starts the load, in a thread of its own; it never waits."""
        with cls._stateLock:
            if cls._shared_model is not None:
                return True
            if cls._loader is not None and cls._loader.is_alive():
                return None
            if cls._off or time.monotonic() < cls._retryAt:
                return False
            if freeMemoryGigs() < CHRONOS_MIN_FREE_GIGS:
                return False
            cls._loader = Thread(target=cls._load, daemon=True, name='chronos-load')
            cls._loader.start()
            return None

    @classmethod
    def _load(cls) -> None:
        """Downloads and loads the model and times a trial check with it. After
        a random wait and a second look at the free memory: neurons on one
        machine all see the same free memory at the same moment."""
        time.sleep(random.uniform(0, CHRONOS_LOAD_WAIT_SECONDS))
        session = None
        try:
            if freeMemoryGigs() < CHRONOS_MIN_FREE_GIGS:
                raise MemoryError('the free memory is gone')
            session = cls._build()
            began = time.monotonic()
            cls._run(session, [[np.sin(np.arange(CHRONOS_CONTEXT) / 4 + i)] for i in range(CHECK_FORECASTS)],
                     [CHRONOS_MAX_HORIZON] * CHECK_FORECASTS)
            took = time.monotonic() - began
        except Exception as e:
            cls._retryAt = time.monotonic() + CHRONOS_RETRY_SECONDS
            warning(f'Chronos did not load ({type(e).__name__}: {e}); not tried again for {CHRONOS_RETRY_SECONDS // 60} minutes')
            session = None
        else:
            if took > CHRONOS_MAX_CHECK_SECONDS:
                cls._off = True
                info(f'Chronos is off until the next start: a check took {took:.0f} s on this machine, '
                     f'over the {CHRONOS_MAX_CHECK_SECONDS} s it may take')
                session = None
        if session is None:
            gc.collect()        # a model that is not kept leaves the memory now
            return
        cls._shared_model = session
        info(f'Chronos is loaded (a check takes {took:.1f} s on this machine)')

    @classmethod
    def _build(cls):
        """The session over the weights, downloaded if this neuron does not
        hold them yet (HF_HOME, on the mounted models folder) and checked by
        their hash before they are loaded."""
        hfhome = os.environ.get('HF_HOME', '/Satori/Neuron/models/huggingface')
        path = hf_hub_download(
            CHRONOS_REPO, CHRONOS_FILE, revision=CHRONOS_REVISION, cache_dir=os.path.join(hfhome, 'hub'))
        digest = hashlib.sha256()
        with open(path, 'rb') as weights:
            for chunk in iter(lambda: weights.read(1 << 20), b''):
                digest.update(chunk)
        if digest.hexdigest() != CHRONOS_SHA256:
            # The cache gives a link to the file it keeps: both go, so the next
            # try downloads it again.
            for name in {os.path.realpath(path), path}:
                os.remove(name)
            raise ValueError('the downloaded weights are not the expected file; it is deleted')
        options = onnxruntime.SessionOptions()
        # Half the cores, at most 4, as for TimesFM.
        options.intra_op_num_threads = max(1, min(4, usableCores() // 2))
        options.inter_op_num_threads = 1
        return onnxruntime.InferenceSession(path, options, providers=['CPUExecutionProvider'])

    @staticmethod
    def _offset(row: np.ndarray) -> float:
        """What is taken off a series before the model reads it: its newest
        value where float32 cannot hold its moves (CHRONOS_FLOAT_SPACING),
        else nothing."""
        values = row[np.isfinite(row)]
        lost = np.spacing(np.float32(np.max(np.abs(values)))) > CHRONOS_FLOAT_SPACING * np.std(values)
        return values[-1] if lost else 0.0

    @staticmethod
    def _run(session, groups: list, steps: list) -> np.ndarray:
        """The median forecast of each group's first series at its step, whole
        groups to a call, CHRONOS_BATCH series of them. A series sees those of
        its group and no other. One whose moves float32 cannot hold is given
        less its newest value (_offset), which its forecast gets back; the
        others are given as they are, as they were tested."""
        kinds = {i.name: _TYPES[i.type] for i in session.get_inputs()}
        batches, held = [[]], 0
        for group in groups:
            if batches[-1] and held + len(group) > CHRONOS_BATCH:
                batches.append([])
                held = 0
            batches[-1].append(group)
            held += len(group)
        forecasts = []
        for number, batch in enumerate(batches):
            if number:
                stepAside()     # prediction first: a check waits for a new value's forecast
            rows = [row for group in batch for row in group]
            offsets = [ChronosAdapter._offset(row) for row in rows]
            context = np.stack([
                np.r_[np.full(CHRONOS_CONTEXT - len(row), np.nan), row - offset]
                for row, offset in zip(rows, offsets)])
            size = len(rows)
            feed = {
                'context': context,
                'group_ids': np.repeat(np.arange(len(batch)), [len(group) for group in batch]),
                'attention_mask': np.isfinite(context),
                'future_covariates': np.full((size, CHRONOS_MAX_HORIZON), np.nan),
                'future_covariates_mask': np.zeros((size, CHRONOS_MAX_HORIZON)),
                'text_embeds': np.zeros((size, 1, CHRONOS_TEXT_SIZE)),
                'text_mask': np.zeros((size, 1))}
            out = session.run(None, {
                name: np.asarray(value).astype(kinds[name]) for name, value in feed.items() if name in kinds})[0]
            out = np.asarray(out).reshape(size, CHRONOS_QUANTILES, -1)
            first = 0
            for group in batch:
                forecasts.append(float(out[first, CHRONOS_MEDIAN, steps[len(forecasts)] - 1]) + offsets[first])
                first += len(group)
        return np.array(forecasts, dtype=np.float64)

    def __init__(self, **kwargs):
        # Not ModelAdapter's: model is the shared one here (the property).
        self.uid: str = str(kwargs.get('uid') or '')
        self.modelError: float = None
        # The uuids of the streams it reads beside its own, [] for none.
        self.neighbours: list = []
        # Whether it beat the last value without them when it passed: with none of them left
        # it forecasts alone only then.
        self.alone: bool = True
        # Kept in force though it did not pass the check (StreamModel._mayStay):
        # its inputs are then checked at each turn, however fresh the search.
        self.stayed: bool = False
        # When inputs were last searched for (time.time()) and at what horizon.
        self.searched: Union[float, None] = None
        self.horizon: Union[int, None] = None
        # The error of its check without the inputs, where it has them.
        self.aloneError: Union[float, None] = None

    @property
    def model(self):
        """The shared model, None until it is loaded."""
        return ChronosAdapter._shared_model

    def adds(self) -> Union[float, None]:
        """What the inputs add, as NeighboursAdapter.adds: how far the check's
        error is under the better of the last value's and that without them."""
        if not self.neighbours or self.checkError is None or self.aloneError is None:
            return None
        return 1.0 - self.checkError / min(1.0, self.aloneError)

    def load(self, modelPath: str, *args, inputs: bool = False, **kwargs) -> Union[None, "ChronosAdapter"]:
        """The range of its check and, for a verdict of Automatic (inputs), the
        rest of it. None for a file that cannot be read. A file with a list is
        one without inputs, an empty one has no range either."""
        try:
            with open(modelPath) as kept:
                text = kept.read()
            state = json.loads(text) if text.strip() else []
            if isinstance(state, list):
                state = {'range': state}
            missRange = tuple(float(v) for v in state.get('range') or ())
            if len(missRange) not in (0, 2):
                raise ValueError('not a range')
            neighbours = state.get('neighbours') or []
            if not (isinstance(neighbours, list) and all(isinstance(u, str) for u in neighbours)):
                raise ValueError('not uuids')
            numbers = {name: None if state.get(name) is None else float(state[name])
                       for name in ('searched', 'horizon', 'error', 'aloneError')}
        except (OSError, AttributeError, TypeError, ValueError):
            return None
        self.missRange = missRange or None
        if inputs:
            self.neighbours, self.alone = neighbours, bool(state.get('alone', True))
            self.stayed = bool(state.get('stayed', False))
            self.searched, self.horizon = numbers['searched'], numbers['horizon']
            self.checkError, self.aloneError = numbers['error'], numbers['aloneError']
        return self

    def save(self, modelpath: str, *args, **kwargs) -> bool:
        """The range of its check (PretrainedAdapter.save), and with it, once
        inputs have been searched for, what the verdict was."""
        if self.searched is None and not self.neighbours:
            return super().save(modelpath)
        try:
            os.makedirs(os.path.dirname(modelpath), exist_ok=True)
            with open(modelpath, 'w') as kept:
                json.dump({
                    'range': self.missRange, 'neighbours': self.neighbours, 'alone': self.alone,
                    'searched': self.searched, 'horizon': self.horizon, 'stayed': self.stayed,
                    'error': self.checkError, 'aloneError': self.aloneError}, kept)
            return True
        except OSError:
            return False

    def predictMany(self, frames: list, horizonSeconds: Union[int, None] = None) -> list:
        """The forecast from each of the frames, the model asked in batches.
        It raises where it has inputs, none of them is left and it did not
        pass without them: the default model forecasts then."""
        held = self._held(only=self.neighbours) if self.neighbours else {}
        asked = [self._asked(data, horizonSeconds, held) for data in frames]
        forecasts = [last for last, _, _ in asked]      # the last value where the model is not asked
        todo = [i for i, (_, _, group) in enumerate(asked) if group is not None]
        session = self.model
        if session is not None and todo:
            if self.neighbours and not self.alone and any(len(asked[i][2]) == 1 for i in todo):
                raise RuntimeError('none of its inputs is left')
            made = self._run(session, [asked[i][2] for i in todo], [asked[i][1] for i in todo])
            for i, value in zip(todo, made):
                if np.isfinite(value):
                    forecasts[i] = float(value)
        return forecasts

    def _asked(self, data: pd.DataFrame, horizonSeconds: Union[int, None], held: dict) -> tuple:
        """For one forecast: the last value, the steps ahead and what the model
        is given (the stream on its grid, then its inputs on the same one),
        which is None where the last value is the forecast (under two values,
        a flat series, or a horizon beyond the model's steps)."""
        seconds, values = self._series(data)
        if len(values) == 0:
            return 0.0, 1, None
        last = float(values[-1])
        step = self._step(seconds)
        if step is None:
            return last, 1, None
        steps = self._steps(seconds, horizonSeconds)
        if steps > CHRONOS_MAX_HORIZON:
            return last, steps, None
        grid = self._grid(seconds, values, step)
        if np.all(grid == grid[0]):
            return last, steps, None
        rows = (self._onGrid(*held[u], seconds[-1], step, len(grid)) for u in self.neighbours if u in held)
        return last, steps, [grid] + [row for row in rows if row is not None]

    @staticmethod
    def _onGrid(pt: np.ndarray, pv: np.ndarray, end: float, step: float, count: int) -> Union[np.ndarray, None]:
        """Another stream (times in ns, values) on the grid of `count` steps
        that ends at `end`: at each step its newest value at least _DELAY
        older, none where that is older than _FRESH of its units past it, and
        no value later than `end`. None with too few, and for one that is gone:
        it has no value at the newest step."""
        known = int(np.searchsorted(pt / 1e9, end, side='right'))
        if known < 3:
            return None
        pt, pv = pt[:known], pv[:known]
        at = ((end + step * np.arange(1 - count, 1)) * 1e9).astype(np.int64)
        row = _asOf(pt, pv, at - _DELAY, _FRESH * max(_unit(pt), int(step * 1e9)))
        return row if np.isfinite(row[-1]) and np.isfinite(row).sum() > CHRONOS_INPUT_POINTS else None

    @staticmethod
    def _series(data: pd.DataFrame) -> tuple:
        """The times (seconds) and values of the engine's [date_time, value, id]
        frame, the rows with no number dropped."""
        if not isinstance(data, pd.DataFrame) or 'date_time' not in data.columns or len(data) == 0:
            return np.array([]), np.array([])
        values = pd.to_numeric(data['value'], errors='coerce').to_numpy(dtype=np.float64)
        seconds = pd.to_datetime(data['date_time']).astype('int64').to_numpy() / 1e9
        finite = np.isfinite(values)
        return seconds[finite], values[finite]

    @staticmethod
    def _step(seconds: np.ndarray) -> Union[float, None]:
        """The grid's step: the median gap to the nearest minute (values 3601.7
        s apart are hourly), as it is where that is no minute at all. None
        where there is no gap to go by."""
        if len(seconds) < 2:
            return None
        gap = float(np.median(np.diff(seconds)))
        if not gap > 0:
            return None
        return round(gap / 60) * 60 or gap

    @staticmethod
    def _steps(seconds: np.ndarray, horizonSeconds: Union[int, None]) -> int:
        """The steps of the grid the horizon is ahead; 1 without a horizon."""
        step = ChronosAdapter._step(seconds)
        if horizonSeconds is None or step is None:
            return 1
        return max(1, round(horizonSeconds / step))

    @staticmethod
    def _grid(seconds: np.ndarray, values: np.ndarray, step: float) -> np.ndarray:
        """The newest CHRONOS_CONTEXT steps of an even grid that ends at the
        newest value: each step has its newest value, and a hole is filled by a
        straight line between the values beside it. As the model was tested."""
        steps = np.rint((seconds - seconds[-1]) / step).astype(np.int64)
        keep = steps > -CHRONOS_CONTEXT - 50
        steps, values = steps[keep], values[keep]
        newest = np.r_[steps[1:] != steps[:-1], True]
        steps, values = steps[newest], values[newest]
        first = max(steps[0], 1 - CHRONOS_CONTEXT)
        return np.interp(np.arange(first, 1), steps, values)
