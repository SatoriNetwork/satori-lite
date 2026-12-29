from typing import Union
import os
import time
import copy
import warnings
import threading
import hashlib
import shutil
import numpy as np
import joblib
import pandas as pd
from satorilib.concepts import Stream
from satorilib.logging import INFO, setup, debug, info, warning, error
from satorilib.utils.system import getProcessorCount
from satorilib.utils.time import datetimeToUnixTimestamp, now
from satorilib.server import SatoriServerClient
from satoriengine.veda.data import StreamForecast
from satoriengine.veda.adapters import (
    ModelAdapter, StarterAdapter, XgbAdapter, XgbTreesAdapter, XgbChronosAdapter, ETSAdapter,
    TimesFmAdapter, ChronosAdapter, NeighboursAdapter, beatsLastValue)
from satoriengine.veda.adapters.interface import CHECK_KEEP_ERROR
from satoriengine.veda.adapters.ranges import changeRange, rangeAround
from satoriengine.veda.adapters.record import Record, moves, recordBeatsLastValue
from satoriengine.veda.priority import predicting
from satoriengine.veda.storage import EngineStorageManager


# ---------------------------------------------------------------------------
# Adapter selection
# ---------------------------------------------------------------------------
# Registry of all user-selectable adapters. Values may be None when the
# underlying dependency isn't installed; those entries are filtered from the
# user-visible choices below. xgb-chronos is intentionally not exposed yet —
# enable it by adding it back to the registry once torch is shipped.
ADAPTER_REGISTRY = {
    'ets':     ETSAdapter,
    'xgboost': XgbTreesAdapter,
    'starter': StarterAdapter,
    'timesfm': TimesFmAdapter,
    'chronos': ChronosAdapter,
}

# Auto-selection order preserves the historical default (XGBoost → Starter)
# so existing neurons don't silently migrate to ETS on upgrade. Users must
# opt in to ETS via the settings UI.
AUTO_ADAPTERS = [XgbAdapter, StarterAdapter]

# What a stream on Automatic tries before what its default model says counts:
# the first that beats the last value on the stream's own past forecasts, over
# a default model that passed too. Chronos (a model trained beforehand on many
# other series) did better on the streams tried than the engine without it
# (tasks/research-2026-12-24). It takes other streams as inputs where that
# does better on the stream's past (StreamModel._withInputs). Where a stream
# would else be given the last value, it is asked once more, by the record of
# its past forecasts (StreamModel._byRecord).
AUTO_FIRST = [a for a in (ChronosAdapter,) if a is not None]

# What a stream on Automatic tries next, in this order, where its default model
# gives the last value: the first that beats the last value on the stream's
# own past forecasts (StreamModel._tryExtras). The order is fixed, not by the
# lowest error: the adapters' errors are measured on different forecasts.
# XgbTreesAdapter was tried here too and left out (2026-12-05): where it
# forecast on the real streams its error was 1.12 of the last value's.
# NeighboursAdapter (other streams this neuron holds as inputs) comes after
# ETS: it was tested where the two before it gave the last value
# (tasks/todo.md, 2026-12-06).
# TimesFM is last: it is the heavy one, and tried only on a machine that can
# hold it (TimesFmAdapter.readiness).
AUTO_EXTRAS = [a for a in (ETSAdapter, NeighboursAdapter, TimesFmAdapter) if a is not None]

# How often inputs are looked for, for one of AUTO_FIRST that takes them: the
# search and the check with what it finds, a stream and horizon, whatever they
# gave (StreamModel._withInputs). Measured at once a week.
CHRONOS_INPUTS_EVERY = 24 * 3600
# After a start the other streams come on hand one by one (the neuron's first
# step of exploring is up to 10 minutes in), and a search before that would
# miss them for a day: none is made this long.
CHRONOS_INPUTS_WAIT = 30 * 60

# Universal minimum-observations threshold. Any stream with fewer than this
# many rows is forced onto StarterAdapter regardless of user preference or
# any per-adapter condition() opinion. This is the single source of truth —
# new adapters should not duplicate this check.
MIN_OBSERVATIONS_FOR_TRAINED_MODEL = 10

# What central judges a prediction against: the stream's first value at or after
# the top of the predicted value's clock hour plus this (central-lite
# src/scripts/games.py, DAILY.target_delay).
CENTRAL_HORIZON_SECONDS = 24 * 3600

# A model with a horizon trains only once its history spans this many of them.
MIN_HORIZONS_FOR_TRAINED_MODEL = 3

# Where each stream's model files are, in a folder named by its prediction stream's uuid.
MODELS = '/Satori/Neuron/models/veda'

# How many of its newest values a stream held as an input alone keeps on hand
# (Engine.holdInput): what a model reads of a stream (interface.CHECK_HISTORY).
INPUT_VALUES = 5000

# The most predictions one request to Central carries. A poll asks Central for
# 100 observations and makes at most one prediction a stream, so what one poll
# queues goes in one request.
PREDICTIONS_A_REQUEST = 100
SECONDS_BETWEEN_REQUESTS = 1

# A request is let go at this many answers in a row that saved none of it. A
# flush follows a poll, 11 hours apart, so three span most of a day.
SAVED_NONE_LIMIT = 3


def _getPreferredAdapterSetting() -> str:
    """'auto', whatever was once chosen on the page (engine.preferred_adapter in
    the config, no longer read). For development alone, SATORI_ADAPTER in the
    environment names one of ADAPTER_REGISTRY."""
    return os.environ.get('SATORI_ADAPTER') or 'auto'


def buildPreferredAdapters() -> list:
    """
    Resolve the preferredAdapters list (_getPreferredAdapterSetting).

    - 'auto'  → ETS → XGBoost → Starter (skipping any None entries)
    - explicit key → that one first, Starter appended as a safety net
    """
    choice = _getPreferredAdapterSetting()
    auto = [a for a in AUTO_ADAPTERS if a is not None]
    if choice == 'auto':
        return auto or [StarterAdapter]
    chosen = ADAPTER_REGISTRY.get(choice)
    if chosen is None:
        return auto or [StarterAdapter]
    # Chosen first, then the auto chain (XGBoost -> Starter) as a fallback so a
    # stream the chosen adapter declines (e.g. TimesFM below its 350 values, or on
    # a machine that cannot hold it) lands on a real trained adapter instead of being forced back
    # onto the chosen one by chooseAdapter's condition-agnostic fallback loop.
    result = [chosen]
    for a in auto:
        if a is not None and a is not chosen and a not in result:
            result.append(a)
    if StarterAdapter is not None and StarterAdapter not in result:
        result.append(StarterAdapter)
    return result

warnings.filterwarnings('ignore')

setup(level=INFO)



class Engine:

    @classmethod
    def createFromNeuron(cls, server: SatoriServerClient) -> 'Engine':
        """The Neuron's Engine, with its server: no stream till its values come."""
        engine = cls()
        engine.server = server
        return engine

    def __init__(self):
        self.streamModels: dict[str, StreamModel] = {}
        self.server: Union[SatoriServerClient, None] = None
        # SQLite storage manager for local data persistence
        self.storage: EngineStorageManager = EngineStorageManager.getInstance()
        # Prediction queue for batch submission
        self.predictionQueue: list[dict] = []
        self.predictionQueueLock: threading.Lock = threading.Lock()
        # Answers that saved none of the oldest request (SAVED_NONE_LIMIT).
        self.savedNoneInARow = 0
        # The values of streams held as inputs alone, by uuid: no model and no
        # forecast of them (holdInput).
        self.inputs: dict[str, pd.DataFrame] = {}
        if NeighboursAdapter is not None:
            NeighboursAdapter.others = self.otherStreams
        if ChronosAdapter is not None:
            ChronosAdapter.others = self.otherStreams
        StreamModel.inputsFrom = time.time() + CHRONOS_INPUTS_WAIT

    def holdInput(self, streamUuid: str) -> int:
        """Keeps a stream's values on hand as an input of the other streams'
        models, with no model of its own: the newest INPUT_VALUES of what the
        store holds of it, read again at each call (after values were stored).
        Returns how many."""
        values = self.storage.getStreamDataForEngine(streamUuid)
        self.inputs[streamUuid] = values.tail(INPUT_VALUES).reset_index(drop=True)
        return len(self.inputs[streamUuid])

    def dropInput(self, streamUuid: str) -> None:
        self.inputs.pop(streamUuid, None)

    def otherStreams(self, streamUuid: str) -> dict:
        """The values of the other streams this neuron holds, as {uuid:
        DataFrame with date_time and value}: what a model that takes other
        streams as inputs may read (NeighboursAdapter, ChronosAdapter). Those
        with a model, and those held as inputs alone."""
        held = {
            uuid: values for uuid, values in list(self.inputs.items())
            if uuid != streamUuid and len(values) > 0}
        held.update({
            uuid: model.data for uuid, model in list(self.streamModels.items())
            if uuid != streamUuid and len(getattr(model, 'data', ())) > 0})
        return held

    def forget(self, streamUuid: str, predictionStreamUuid: str) -> None:
        """Takes one stream out whole (a Wipe of the phone's location): its model in memory, its files and its place
        in the training queue, its stored values and forecasts, and every other model that took it as an input, which
        is made again without it. A stream already gone is nothing to do."""
        self.inputs.pop(streamUuid, None)
        model = self.streamModels.pop(streamUuid, None)
        if model is not None:
            with model._modelLock:      # after what it is doing now; nothing it does later writes
                model.retired = True
        for other in list(self.streamModels.values()):
            other.forgetInput(streamUuid)
        folder = os.path.join(MODELS, predictionStreamUuid)
        if os.path.isdir(folder):
            shutil.rmtree(folder)
        # Models on disk that took it, of streams not heard from since the start.
        for name in os.listdir(MODELS) if os.path.isdir(MODELS) else ():
            for adapter in (NeighboursAdapter, *AUTO_FIRST):
                path = os.path.join(MODELS, name, f'{adapter.__name__}.joblib')
                try:
                    if adapter is NeighboursAdapter:
                        taken = joblib.load(path).get('neighbours', ())
                    else:
                        taken = adapter().load(path, inputs=True).neighbours
                except Exception:
                    continue            # no file, or one no model loads
                if streamUuid in taken:
                    os.remove(path)
                    passed = os.path.join(MODELS, name, f'{adapter.__name__}.passed')
                    if os.path.isfile(passed):
                        os.remove(passed)
        self.storage.forget(streamUuid, predictionStreamUuid)

    def queuePrediction(self, stream_uuid: str, stream_name: str, value: str, observed_at: str, hash_val: str, t1_value: str = None):
        """Add a prediction to the queue for batch submission."""
        with self.predictionQueueLock:
            self.predictionQueue.append({
                'stream_uuid': stream_uuid,
                'stream_name': stream_name,
                'value': value,
                't1_value': t1_value,
                'observed_at': observed_at,
                'hash': hash_val
            })
            debug(f"Queued prediction for {stream_name} (queue size: {len(self.predictionQueue)})")

    def flushPredictionQueue(self) -> Union[dict, None]:
        """Submit the queued predictions, oldest first, at most
        PREDICTIONS_A_REQUEST a request.

        A request's predictions leave the queue once Central has answered it.
        One that failed, or that Central answered having saved none of it,
        keeps them and those behind for the next flush, and ends this one.
        The SAVED_NONE_LIMIT-th such answer lets the request go instead,
        and the rest follow. Predictions queued while this runs wait for the
        next flush.

        Returns:
            None where nothing left the queue, else how many did
            ('total_submitted'), how many of those Central took ('successful')
            and how many are still to go ('kept').
        """
        with self.predictionQueueLock:
            waiting = self.predictionQueue.copy()
        if not waiting:
            return None
        if self.server is None:
            warning("Server not initialized, cannot submit batch predictions")
            return None

        info(f"Submitting batch of {len(waiting)} predictions to server...", color='cyan')
        sent = successful = 0
        for first in range(0, len(waiting), PREDICTIONS_A_REQUEST):
            if first:
                time.sleep(SECONDS_BETWEEN_REQUESTS)
            part = waiting[first:first + PREDICTIONS_A_REQUEST]
            result = self.server.publishPredictionsBatch(part)
            if not result:
                break
            if self._savedNone(result):
                self.savedNoneInARow += 1
                if self.savedNoneInARow < SAVED_NONE_LIMIT:
                    break
                warning(f"Central saved none of {len(part)} predictions {SAVED_NONE_LIMIT} flushes in a row, letting them go")
            self.savedNoneInARow = 0
            # Only this thread takes from the queue, and others add at its end.
            with self.predictionQueueLock:
                del self.predictionQueue[:len(part)]
            sent += len(part)
            successful += result.get('successful', 0)

        if sent:
            info(f"✓ Batch submitted: {successful}/{sent} successful", color='green')
        if sent > successful:
            warning(f"Central did not take {sent - successful} of them, they are not sent again")
        kept = len(waiting) - sent
        if kept:
            warning(f"Batch prediction submission failed, keeping {kept} predictions in queue for retry")
        return {'total_submitted': sent, 'successful': successful, 'kept': kept} if sent else None

    @staticmethod
    def _savedNone(result: dict) -> bool:
        """An answer that took nothing because Central could not save, which
        may pass. Its other refusal, a stream it does not know, is for good."""
        return not result.get('successful') and any(
            str(e).startswith('Failed to save') for e in result.get('errors') or [])


class StreamModel:

    # How far ahead it forecasts; None is the next value. createFromServer sets it.
    horizonSeconds: Union[int, None] = None
    # In the training queue, which holds a model from then on (run_forever).
    _queued: bool = False
    # The adapter whose forecasts beat the last value on this stream's past
    # (_checkStable). An adapter that does not check itself is used only then.
    # Kept over a restart by a file (_passedPath).
    _passedCheck: Union[type, None] = None
    # The default model, for a stream whose adapter does not check itself: it
    # forecasts until that adapter has passed (_forecaster). Trained beside
    # the check, and it gives the last value unless it passed its own.
    fallback: Union[XgbAdapter, None] = None
    # For a stream on Automatic: the adapter that beat the last value on its
    # past, one of AUTO_FIRST or, where the default model gives the last value,
    # of AUTO_EXTRAS, and the horizon it did so at (_tryExtras), or one of those
    # kept since (_mayStay). It forecasts then (_forecaster). Kept over a restart by its model file and its
    # _passedPath file.
    extra: Union[ModelAdapter, None] = None
    _extraHorizon: Union[int, None] = None
    # The one of AUTO_FIRST that failed the check and passed by its longer
    # record instead (_byRecord), and the horizon it did so at. It forecasts
    # only where the extra does not, the default model gives the last value and
    # the stream moves (_usesRecord). Kept over a restart in its record's file.
    recordPass: Union[ModelAdapter, None] = None
    _recordHorizon: Union[int, None] = None
    # The extra, or the record's pass, raised at the last forecast, so the
    # default model gave that one (_runForecast).
    _extraRaised: bool = False
    # The one of AUTO_FIRST that was still loading at the last check: the
    # stream has one more turn once it is in (_awaitedIsIn).
    _awaits: Union[type, None] = None
    # {horizon: (time.time(), the inputs that did better)} of the last search
    # for inputs of this run (_withInputs); the extra's model file keeps it
    # over a restart.
    _searched: Union[dict, None] = None
    # When inputs may first be searched for (Engine), and whether this stream's
    # search waits for that: it has one more turn then (_awaitedIsIn).
    inputsFrom: float = 0.0
    _searchWaits: bool = False
    # {(adapter, horizon): Record} of those asked by one (_byRecord), each
    # loaded at its first use.
    _records: Union[dict, None] = None
    # The range of the chosen adapter's misses in its check (_checkStable), for
    # one that does not check itself: each training makes it a new model.
    _checkedRange: Union[tuple, None] = None
    # (low, high): the 80% range around the forecast predictForRelay last gave,
    # None where it has none (_rangeAround).
    relayRange: Union[tuple, None] = None
    # The correlation profile of this stream and the other streams the neuron
    # holds, made anew at each training turn (_profileInputs): what the neuron
    # tells central of the streams that go with this one. It forecasts nothing.
    inputsProfile: tuple = ()
    # What the last training turn that finished trained on: how many values,
    # the newest one's time, the horizon and the pilot
    # (_single_training_iteration).
    _turnDone: Union[tuple, None] = None
    # Forgotten (Engine.forget): it stores, trains and saves nothing more.
    retired: bool = False
    # How many streams have been forgotten beside it: a search under way at
    # one of them read that stream, so what it found is dropped (_tryExtras).
    _forgot: int = 0

    def forgetInput(self, streamUuid: str) -> None:
        """Drops every use of a forgotten stream: a model that takes it as an input is unmade, and trains again."""
        with self._modelLock:
            self._forgot += 1
            for name in ('pilot', 'stable', 'extra'):
                model = getattr(self, name, None)
                if streamUuid in getattr(model, 'neighbours', ()):
                    setattr(self, name, None if name == 'extra' else type(model)(uid=self.streamUuid))
                    self._turnDone = None
            self.inputsProfile = tuple(e for e in self.inputsProfile if e['uuid'] != streamUuid)
            self._searched = {h: s for h, s in (self._searched or {}).items() if streamUuid not in s[1]}

    @classmethod
    def createFromServer(
        cls,
        streamUuid: str,
        predictionStreamUuid: str,
        server: SatoriServerClient,
        subscriptionStream: Stream,
        storage: EngineStorageManager = None,
        sink: str = 'central',
        horizonSeconds: Union[int, None] = CENTRAL_HORIZON_SECONDS,
    ):
        """Factory method for creating StreamModel that uses Central Server directly

        ``sink`` identifies where this model's predictions go: ``'central'`` (the
        default) means the neuron batch-submits them over HTTP; ``'relay'`` means
        the relay path reads the value back via ``predictForRelay`` and publishes
        it to Nostr itself (it never enters the central batch).

        ``horizonSeconds`` is how far ahead the model forecasts; None is the
        stream's next value.
        """
        streamModel = cls()
        streamModel.horizonSeconds = horizonSeconds
        # Serializes onDataReceived / predictForRelay against the shared training
        # worker (which swaps self.stable/self.pilot) and against concurrent
        # same-stream observations. Reentrant because producePrediction may recurse
        # via fallback_prediction while the lock is held.
        streamModel._modelLock = threading.RLock()
        streamModel.sink = sink
        streamModel.cpu = getProcessorCount()
        # Automatic, unless SATORI_ADAPTER names another (_getPreferredAdapterSetting).
        streamModel.preferredAdapters = buildPreferredAdapters()
        streamModel.defaultAdapters = buildPreferredAdapters()
        streamModel.failedAdapters = []
        streamModel.streamUuid = streamUuid
        streamModel.predictionStreamUuid = predictionStreamUuid
        streamModel.subscriptionStream = subscriptionStream
        streamModel.server = server
        # SQLite storage manager for local persistence
        streamModel.storage = storage or EngineStorageManager.getInstance()
        streamModel.trainingDelay = streamModel._loadTrainingDelay()  # Load from config
        streamModel.initializeFromServer()
        return streamModel

    def initializeFromServer(self):
        """Initialize model when using Central Server directly"""
        self.data: pd.DataFrame = self.loadDataFromServer()
        self.adapter: ModelAdapter = self.chooseAdapter()
        self.pilot: ModelAdapter = self.adapter(uid=self.streamUuid)
        self.pilot.load(self.modelPath())
        self.stable: ModelAdapter = copy.deepcopy(self.pilot)
        if not getattr(self.adapter, 'checksItself', False):
            if os.path.isfile(self._passedPath(self.adapter)):
                self._passedCheck = self.adapter
            self.fallback = XgbAdapter(uid=self.streamUuid)
            self.fallback.load(self._fallbackPath())
        elif self._automatic():
            self._loadExtra()
        debug(f'AI Engine: stream id {self.streamUuid} using {self.adapter.__name__} (Central Server mode)', color='teal')

    def _loadTrainingDelay(self) -> int:
        """Load training delay from config file.

        Returns:
            int: Delay in seconds (default 0: the queue's own short wait)
        """
        try:
            from satorineuron import config
            delay = config.get().get('training_delay', 0)
            return int(delay)
        except Exception as e:
            warning(f"Failed to load training delay from config: {e}")
            return 0

    def loadDataFromServer(self) -> pd.DataFrame:
        """Load historical data - currently loads from local SQLite only."""
        # TODO: Implement fetching from Central Server when API is ready
        # For now, load from local SQLite if available
        localData = self._finite(self.storage.getStreamDataForEngine(self.streamUuid))
        if not localData.empty:
            info(f"Loaded {len(localData)} rows from local SQLite for stream {self.streamUuid}", color='green')
            return localData
        info(f"No local data for stream {self.streamUuid}, starting fresh", color='yellow')
        return pd.DataFrame(columns=["date_time", "value", "id"])

    @staticmethod
    def _finite(data: pd.DataFrame) -> pd.DataFrame:
        """The rows whose value is a finite number: one nan or inf in the
        history made every forecast after it nan or inf."""
        if data.empty:
            return data
        finite = np.isfinite(pd.to_numeric(data['value'], errors='coerce').to_numpy(dtype=float))
        return data if finite.all() else data[finite].reset_index(drop=True)

    def _ingestData(self, data: pd.DataFrame) -> int:
        """Store new observations, update in-memory history, (re)choose adapter.

        Shared by the central poll path (onDataReceived) and the relay path
        (predictForRelay). Returns the number of newly stored rows. Callers hold
        ``self._modelLock``.

        Args:
            data: DataFrame with columns [date_time (datetime64 UTC), value, id]
        """
        data = self._finite(data)
        if data.empty or self.retired:
            return 0

        # Build storage frame [epoch, value, id] from the datetime64 column.
        # This is the only epoch extraction point — no string round-trips.
        storageDf = pd.DataFrame({
            'epoch': data['date_time'].astype('int64') // 10 ** 9,
            'value': data['value'],
            'id': data['id'],
        })
        insertedRows = self.storage.storeStreamData(self.streamUuid, storageDf)
        if insertedRows > 0:
            info(f"Stored {insertedRows} new rows for stream {self.streamUuid}", color='green')

        # Update in-memory history — append only rows not already present.
        new_rows = data[~data['date_time'].isin(self.data['date_time'])]
        if not new_rows.empty:
            self.data = pd.concat([self.data, new_rows], ignore_index=True)
            # A value that arrives late is not the newest: the models read the
            # last row as the last value (and the store returns them in order
            # after a restart).
            if not self.data['date_time'].is_monotonic_increasing:
                self.data = self.data.sort_values(
                    'date_time', kind='stable').reset_index(drop=True)

        # Check if adapter should be upgraded (e.g., StarterAdapter -> XgbAdapter)
        previousAdapter = self.adapter.__name__
        self.chooseAdapter(inplace=True)

        # If upgraded from StarterAdapter to a real adapter, join the training queue
        if previousAdapter == 'StarterAdapter' and self.adapter.__name__ != 'StarterAdapter':
            info(f"Stream {self.streamUuid[:8]} upgraded from StarterAdapter to {self.adapter.__name__}, joining training queue", color='green')
            self.run_forever()

        return insertedRows

    def onDataReceived(self, data: pd.DataFrame):
        """
        Called when new data is received from Central Server.

        Args:
            data: DataFrame with columns [date_time (datetime64 UTC), value, id]
        """
        try:
            # Prediction first: a search steps aside from here to the forecast (priority.py).
            with predicting(), self._modelLock:
                insertedRows = self._ingestData(data)

                # Trigger prediction when new observation arrives
                if insertedRows > 0:
                    info(f"New observation received, triggering prediction for stream {self.streamUuid}", color='blue')
                    self.producePrediction()

        except Exception as e:
            error(f"Error storing received data: {e}")

    def predictForRelay(self, data: pd.DataFrame) -> Union[str, None]:
        """Relay entry point: ingest a frame and RETURN the forecast value string.

        Unlike onDataReceived, this does NOT route the prediction into the central
        batch-submission channel (``_pending_prediction``) — the relay caller
        publishes the returned value to Nostr itself. It predicts on every call
        (not gated on newly-stored rows) so the relay always emits one prediction
        per observation, even when an observation collides with an existing
        integer-second epoch in storage.

        Args:
            data: 1-row DataFrame with columns [date_time (datetime64 UTC), value, id]

        Returns:
            The forecast value as a string, or None if no forecast could be made.
            Its 80% range is left in relayRange.
        """
        try:
            # Prediction first: a search steps aside from here to the forecast (priority.py).
            with predicting(), self._modelLock:
                self.relayRange = None
                self._ingestData(data)
                forecast = self._runForecast(self.stable)
                if isinstance(forecast, pd.DataFrame):
                    value = str(StreamForecast.firstPredictionOf(forecast))
                    self._keepPrediction(value, str(datetimeToUnixTimestamp(now())))
                    self.relayRange = self._rangeAround(float(value))
                    return value
                return None
        except Exception as e:
            error(f"Relay prediction failed for stream {self.streamUuid}: {e}")
            return None

    def _rangeAround(self, forecast: float) -> Union[tuple, None]:
        """The 80% range around the forecast the stable model just gave
        (ranges.py): from its own misses at this horizon, else (the last value,
        or a model loaded with none) from the stream's changes over the
        horizon. Callers hold self._modelLock. A range that cannot be made
        never costs the forecast."""
        try:
            misses = None
            if self.forecastsWith() is not None:
                model = self._forecaster(self.stable)
                misses = (model.missRange if model.checksItself or model is self.extra or model is self.recordPass
                          else self._checkedRange)
                if getattr(model, 'horizonSeconds', self.horizonSeconds) != self.horizonSeconds:
                    misses = None       # it gives the last value there
            low, high = rangeAround(forecast, misses or changeRange(self.data, self.horizonSeconds)) or (None, None)
            if low is None:
                return None
            # A count or a price is not expected under zero: a stream that never was has no range there.
            if low < 0 <= forecast and not (pd.to_numeric(self.data['value'], errors='coerce') < 0).any():
                low = 0.0
            return low, high
        except Exception as e:
            warning(f"No range for stream {self.streamUuid}: {e}")
            return None

    def ingestForRelay(self, data: pd.DataFrame) -> None:
        """Relay entry point for a value the neuron does not predict on: store it
        for training, with no forecast (predictForRelay's ingest alone)."""
        try:
            with self._modelLock:
                self._ingestData(data)
        except Exception as e:
            error(f"Relay ingest failed for stream {self.streamUuid}: {e}")

    def passPredictionData(self, forecast: pd.DataFrame):
        """Store the prediction locally and leave it in _pending_prediction,
        which the neuron's collectAndSubmitPredictions batches to Central."""
        if self.server is None:
            error('Failed to send Prediction to server : no server')
            return
        try:
            predictionValue = str(forecast['value'].iloc[0])
            observationTime = str(forecast.index[0])
            observationHash = self._keepPrediction(predictionValue, observationTime)
            stream_name = getattr(self.subscriptionStream.streamId, 'stream', 'unknown')
            debug(f"Prediction ready for batching: {stream_name} = {predictionValue}")
            self._pending_prediction = {
                'stream_uuid': self.streamUuid,
                'stream_name': stream_name,
                'value': predictionValue,
                't1_value': None,
                'observed_at': observationTime,
                'hash': observationHash
            }
        except Exception as e:
            error(f"Error publishing prediction to Central Server: {e}")

    def _keepPrediction(self, predictionValue: str, observationTime: str) -> str:
        """Store a prediction in the engine's table of predictionStreamUuid,
        where the Local Predictions page reads it (web/routes.py
        get_engine_streams), on the central path and the relay path alike.
        Returns its hash."""
        observationHash = hashlib.sha256(
            f"{predictionValue}{observationTime}".encode()
        ).hexdigest()[:16]
        if getattr(self, 'storage', None) is not None:
            if self.storage.storePrediction(
                    predictionStreamUuid=self.predictionStreamUuid,
                    timestamp=observationTime,
                    value=float(predictionValue),
                    hash_val=observationHash,
                    provider='engine'):
                debug(f"Prediction stored locally for stream {self.predictionStreamUuid}")
        return observationHash

    def _runForecast(self, model) -> Union[pd.DataFrame, None]:
        """The model's forecast at this stream's horizon, or None without one.

        Shared by producePrediction (central sink) and predictForRelay (returns
        the value). Callers hold self._modelLock. An extra that raises costs
        the stream no forecast: the default model gives that one, and
        forecastsWith and _rangeAround say so till the next.
        """
        if model is None or self.retired:
            return None
        self._extraRaised = False
        forecaster = self._forecaster(model)
        try:
            forecast = forecaster.predict(
                data=self.data, horizonSeconds=self.horizonSeconds)
        except Exception as e:
            if forecaster is not self.extra and forecaster is not self.recordPass:
                raise
            warning(f"{type(forecaster).__name__} could not forecast for {self.streamUuid[:8]}, the default model does: {e}")
            self._extraRaised = True
            forecast = self._forecaster(model).predict(
                data=self.data, horizonSeconds=self.horizonSeconds)
        if not isinstance(forecast, pd.DataFrame):
            warning(f"Prediction returned {type(forecast).__name__} instead of DataFrame (value: {str(forecast)[:100]})")
            return None
        return forecast

    def producePrediction(self, updatedModel=None):
        """
        triggered by
            - model replaced with a better one
            - new observation on the stream
        """
        try:
            model = updatedModel or self.stable
            if model is None:
                return
            forecast = self._runForecast(model)
            if isinstance(forecast, pd.DataFrame):
                # Use Unix timestamp for consistency with observation storage
                predictionDf = pd.DataFrame({ 'value': [StreamForecast.firstPredictionOf(forecast)]
                                }, index=[datetimeToUnixTimestamp(now())])
                debug(predictionDf, print=True)
                self.passPredictionData(predictionDf)
            else:
                raise Exception(f'Forecast not in DataFrame format - got {type(forecast).__name__}')
        except Exception as e:
            error(f"Prediction failed for stream {self.streamUuid}: {type(e).__name__}: {e}")
            self.fallback_prediction()

    def fallback_prediction(self):
        """Fallback when prediction fails - use backup model without deleting existing model.

        The model file might be fine; the issue could be with prediction logic or data format.
        We'll let the normal training cycle replace the model if needed.
        """
        warning(f"Prediction failed for stream {self.streamUuid}, using fallback model (keeping existing model file)")
        backupModel = self.defaultAdapters[-1]()
        try:
            trainingResult = backupModel.fit(data=self.data)
            if abs(trainingResult.status) == 1:
                self.producePrediction(backupModel)
            else:
                warning(f"Fallback model training failed with status {trainingResult.status}")
        except Exception as e:
            error(f"Error training fallback model for stream {self.streamUuid}: {str(e)}")

    def modelPath(self) -> str:
        return (
            f'{MODELS}/'
            f'{self.predictionStreamUuid}/'
            f'{self.adapter.__name__}.joblib')

    def _forecaster(self, model: ModelAdapter) -> ModelAdapter:
        """The model whose forecast is given. An adapter that does not check
        itself forecasts only once it has passed the check against the last
        value (_checkStable); until then the default model does (fallback)."""
        if self._usesExtra(model):
            return self.extra
        if self._usesRecord(model):
            return self.recordPass
        if getattr(model, 'checksItself', False) or self._passedCheck is type(model):
            return model
        return self.fallback or StarterAdapter()

    def _automatic(self) -> bool:
        """Whether the stream is on Automatic: no adapter chosen in Settings
        (buildPreferredAdapters puts a chosen one first)."""
        return self.preferredAdapters[0] is XgbAdapter

    def _givesLastValue(self, model: XgbAdapter) -> bool:
        """Whether the default model's forecast at this stream's horizon is
        the last value (XgbAdapter.predict)."""
        return (
            model.model is None or model.belowFloor
            or model.horizonSeconds != self.horizonSeconds)

    def _usesExtra(self, model: ModelAdapter) -> bool:
        """Whether the extra forecasts in place of the default model: on
        Automatic, at the horizon the extra passed at. One of AUTO_FIRST once
        its model is loaded, whatever the default gives; one of AUTO_EXTRAS
        where the default gives the last value."""
        if not (
            self.extra is not None
            and not self._extraRaised
            and self._extraHorizon == self.horizonSeconds
            and type(model) is XgbAdapter
            and self._automatic()
        ):
            return False
        if type(self.extra) in AUTO_FIRST:
            return self.extra.model is not None
        return self._givesLastValue(model)

    def _usesRecord(self, model: ModelAdapter) -> bool:
        """Whether the record's pass forecasts in place of a default model the
        extra did not take the place of: on Automatic, where the default gives
        the last value, at the horizon it passed at, once its model is loaded
        and while the stream moves (_moves)."""
        return (
            self.recordPass is not None
            and not self._extraRaised
            and self._recordHorizon == self.horizonSeconds
            and type(model) is XgbAdapter
            and self._automatic()
            and self._givesLastValue(model)
            and self.recordPass.model is not None
            and self._moves())

    def _moves(self) -> bool:
        """Whether the stream moves at this horizon, by the values the forecast
        is made from (record.moves). Where that cannot be told, no."""
        try:
            return moves(self.data, self.horizonSeconds)
        except Exception as e:
            warning(f"Could not tell whether {self.streamUuid[:8]} moves: {e}")
            return False

    def _extraPath(self, adapter: type) -> str:
        """The model file of an extra for this stream, the one
        modelPath gives when it is the stream's adapter."""
        return os.path.join(os.path.dirname(self.modelPath()), f'{adapter.__name__}.joblib')

    def _loadExtra(self) -> None:
        """At a start: the extra in force at this stream's horizon,
        from its model file and its _passedPath file. And the record's pass,
        from its record's file."""
        self._loadRecordPass()
        for adapter in (*AUTO_FIRST, *AUTO_EXTRAS):
            try:
                with open(self._passedPath(adapter)) as passed:
                    if passed.read().strip() != str(self.horizonSeconds):
                        continue
                if not os.path.isfile(self._extraPath(adapter)):
                    continue
                model = adapter(uid=self.streamUuid)
                kept = {'inputs': True} if adapter in AUTO_FIRST else {}       # with the inputs it passed with
                if model.load(self._extraPath(adapter), **kept) is None:
                    continue
            except Exception:
                continue
            self.extra, self._extraHorizon = model, self.horizonSeconds
            adapter.readiness()     # a large model starts to load now, not at the first new value
            return

    def _keepExtra(self, model: Union[ModelAdapter, None], horizon: Union[int, None]) -> None:
        """Sets the extra (None: there is none), and keeps the verdict for a
        restart: the horizon it passed at in its _passedPath file, and no
        such file for the other extras."""
        with self._modelLock:
            if self.retired:
                return
            self.extra, self._extraHorizon = model, horizon
            self._extraRaised = False
            for adapter in (*AUTO_FIRST, *AUTO_EXTRAS):
                path = self._passedPath(adapter)
                try:
                    if type(model) is adapter:
                        model.save(self._extraPath(adapter))
                        with open(path, 'w') as passed:
                            passed.write(str(horizon))
                    elif os.path.isfile(path):
                        os.remove(path)
                except OSError as e:
                    warning(f"Could not keep the check's verdict for {self.streamUuid[:8]}: {e}")

    def _tryExtras(self, data: pd.DataFrame, horizon: Union[int, None], lastValue: bool = True) -> bool:
        """For a stream on Automatic: each of AUTO_FIRST and then, where the
        default model gives the last value (lastValue), each of AUTO_EXTRAS,
        newly fitted on the same values, until one beats the last value on the
        stream's past (its own check, or beatsLastValue on a copy). That one
        forecasts (_forecaster); with none the default model's forecast stands.
        Outside the lock, as the check of a chosen adapter is. One that raises,
        or whose condition the stream or the machine does not meet, is passed
        over. One of AUTO_FIRST that is still loading is passed over too, a
        download may take minutes, and tried once it is in (_awaits). The
        verdict of one of AUTO_FIRST that was not tried (kept from before a
        restart: it is loading, or the memory is short) is left till another
        passes; it does not speak before its model is loaded (_usesExtra).
        False while one of AUTO_EXTRAS is still loading: the turn is tried
        again, and nothing is changed but the verdict of one of AUTO_FIRST
        that just failed: what may stay of it takes its place, or none. One of
        AUTO_FIRST that takes other streams is tried with inputs too
        (_withInputs), and its verdict with inputs stands, unchecked, while it
        is fresh and just after a start. Where
        the turn would end with the last value, the extra in force is kept,
        newly fitted, if it may stay (_mayStay). Only where nothing passed and
        nothing stays is the record of the one of AUTO_FIRST that failed asked
        (_byRecord): its pass is not the extra and changes nothing about it."""
        found, tried, stay, failed, forgot = None, [], None, None, self._forgot
        # the extra in force, where it may stay: the default gives the last value
        inForce = self.extra if lastValue and self._extraHorizon == horizon else None
        self._awaits, self._searchWaits = None, False
        for adapter in (*AUTO_FIRST, *(AUTO_EXTRAS if lastValue else ())):
            try:
                if adapter.condition(data=data, cpu=self.cpu, horizonSeconds=horizon) != 1:
                    continue
                if adapter.readiness() is None:
                    if adapter in AUTO_FIRST:
                        self._awaits = adapter
                        continue
                    with self._modelLock:
                        if forgot != self._forgot:
                            return False
                        if type(self.extra) in AUTO_FIRST and type(self.extra).__name__ in tried:
                            self._keepExtra(stay, horizon)
                    if any(a.__name__ in tried for a in AUTO_FIRST):
                        inForce = self.extra is not None and self._extraHorizon == horizon
                        self._byRecord(None if inForce else failed, data, horizon)
                    return False
                tried.append(adapter.__name__)
                kept = self.extra
                if (adapter in AUTO_FIRST and type(kept) is adapter and getattr(kept, 'neighbours', None)
                        and self._extraHorizon == horizon and (lastValue or not kept.stayed)):
                    fresh = self._fresh(kept.searched) and not kept.stayed
                    if fresh or time.time() < self.inputsFrom:
                        self._searchWaits = not fresh
                        found, stay = kept, kept if kept.stayed else None
                        break
                model = adapter(uid=self.streamUuid)
                model.fit(data=data, horizonSeconds=horizon)
                candidate = None
                if getattr(adapter, 'checksItself', False):
                    passed = model.model is not None and not model.belowFloor
                else:
                    checked = copy.deepcopy(model)
                    passed = beatsLastValue(checked, data, horizon)
                    model.missRange, model.checkError = checked.missRange, checked.checkError
                    if adapter in AUTO_FIRST and getattr(adapter, 'others', None) is not None:
                        model, passed, candidate = self._withInputs(model, passed, data, horizon, inForce)
                    elif not passed and self._mayStay(model, inForce):
                        candidate = model
            except Exception as e:
                warning(f"{adapter.__name__} could not be tried for {self.streamUuid[:8]}: {e}")
                continue
            if passed:
                found = model
                break
            stay = stay or candidate
            if adapter in AUTO_FIRST:
                failed = model
        if found is None:
            found = stay
        # With its model loaded it could be asked, so one that was not tried is
        # not for this stream any more (condition).
        notAsked = (
            type(self.extra) in AUTO_FIRST and self._extraHorizon == horizon
            and type(self.extra).__name__ not in tried
            and (self.extra.model is None or self._awaits is type(self.extra)))
        with self._modelLock:
            if forgot != self._forgot:
                return False        # a stream it may have read is gone: the turn is tried again
            if found is not None or not notAsked:
                self._keepExtra(found, horizon)
        # the same for the record's pass: left where it could not be asked
        unasked = (
            self.recordPass is not None and type(self.recordPass).__name__ not in tried
            and (self.recordPass.model is None or self._awaits is type(self.recordPass)))
        passed = (found is not None or not unasked) and self._byRecord(
            failed if found is None and lastValue else None, data, horizon)
        if found is not None or lastValue and not passed:
            info(
                f"Stream {self.streamUuid[:8]}: "
                + ("the default model gives the last value; " if lastValue else "")
                + ((f"{type(found).__name__} did not beat it clearly this time and is kept"
                    f" (error {found.checkError:.2f} of the last value's)"
                    if found is stay else
                    f"{type(found).__name__} beat the last value on the stream's past and is used")
                   + (f", with {', '.join(u[:8] for u in found.neighbours)}" if getattr(found, 'neighbours', None) else "")
                   if found is not None else
                   (" and ".join(tried) or "no other model")
                   + " did not beat it on the stream's past, the last value is used"),
                color='green')
        return True

    def _recordOf(self, adapter: type, horizon: Union[int, None]) -> tuple:
        """(the record of the adapter at this horizon, loaded at its first use,
        and its file beside the model)."""
        if self._records is None:
            self._records = {}
        path = os.path.join(os.path.dirname(self.modelPath()), f'{adapter.__name__}.record')
        record = self._records.get((adapter, horizon))
        if record is None:
            record = self._records[(adapter, horizon)] = Record.load(path, horizon, adapter.weightsId)
        return record, path

    def _byRecord(self, model: Union[ModelAdapter, None], data: pd.DataFrame, horizon: Union[int, None]) -> bool:
        """A turn's say on the record's pass. The record of its past forecasts
        is asked of a model that failed today's check (recordBeatsLastValue),
        for one that keeps a record (keepsRecord), which is then left with the
        record's missRange and checkError: it is the pass where it passes, and
        the record's file says so. With None, or no pass, there is none. The
        file is written only here and in _dropRecordPass. Outside the lock, as
        the check is."""
        if horizon != self._recordHorizon:
            self._dropRecordPass()      # first: a file holds one horizon
        passed, adapter = False, type(model)
        if getattr(adapter, 'keepsRecord', False):
            try:
                record, path = self._recordOf(adapter, horizon)
                passed = recordBeatsLastValue(model, data, horizon, record)
                with self._modelLock:
                    if self.retired:
                        return False
                    if record.changed or passed or record.passed is not None:
                        record.passed = list(model.missRange or ()) if passed else None
                        if not record.save(path):
                            warning(f"Could not keep the record of {adapter.__name__} for {self.streamUuid[:8]}")
            except Exception as e:
                warning(f"No record of {adapter.__name__} for {self.streamUuid[:8]}: {e}")
                passed = False
        if not passed:
            self._dropRecordPass()
            return False
        with self._modelLock:
            if self.retired:
                return False
            self.recordPass, self._recordHorizon, self._extraRaised = model, horizon, False
        info(
            f"Stream {self.streamUuid[:8]}: {adapter.__name__} passed by its longer record, used while the stream moves",
            color='green')
        return True

    def _dropRecordPass(self) -> None:
        """There is no pass by the record any more, in its file either."""
        if self.recordPass is None:
            return
        with self._modelLock:
            adapter, self.recordPass = type(self.recordPass), None
            if self.retired:
                return
            try:
                record, path = self._recordOf(adapter, self._recordHorizon)
                if record.passed is not None:
                    record.passed = None
                    record.save(path)
            except Exception as e:
                warning(f"Could not keep the record of {adapter.__name__} for {self.streamUuid[:8]}: {e}")

    def _loadRecordPass(self) -> None:
        """At a start: the pass its record's file holds at this stream's horizon."""
        for adapter in AUTO_FIRST:
            if not getattr(adapter, 'keepsRecord', False):
                continue
            try:
                record, _ = self._recordOf(adapter, self.horizonSeconds)
                if record.passed is None:
                    continue
                model = adapter(uid=self.streamUuid)
                model.missRange = tuple(record.passed) or None
            except Exception:
                continue
            self.recordPass, self._recordHorizon = model, self.horizonSeconds
            adapter.readiness()     # as the extra's: it starts to load now

    @staticmethod
    def _fresh(searched: Union[float, None]) -> bool:
        """Whether a search for inputs at this time still counts."""
        return searched is not None and 0 <= time.time() - searched < CHRONOS_INPUTS_EVERY

    @staticmethod
    def _mayStay(model: ModelAdapter, inForce: Union[ModelAdapter, None]) -> bool:
        """Whether a model that did not pass the check may be kept in place of
        the last value: the adapter in force, its error now under
        CHECK_KEEP_ERROR of the last value's. With inputs, the same ones;
        without, where the one in force had none or had passed alone."""
        if type(model) is not type(inForce) or model.checkError is None or not model.checkError < CHECK_KEEP_ERROR:
            return False
        names = set(getattr(model, 'neighbours', None) or ())
        before = set(getattr(inForce, 'neighbours', None) or ())
        if names:
            return names == before
        return not before or inForce.alone

    def _withInputs(
        self, alone: ModelAdapter, passed: bool, data: pd.DataFrame, horizon: Union[int, None],
        inForce: Union[ModelAdapter, None],
    ) -> tuple:
        """For one of AUTO_FIRST that takes other streams, just checked alone:
        (the model, whether it passed, what may stay where it did not or None:
        of alone and with inputs, the lower error). Once in CHRONOS_INPUTS_EVERY, a
        NeighboursAdapter search says which streams to try, and the adapter
        with those is checked too: it is the model where it passed and either
        alone did not or its error is the lower one. Else alone is. Inputs
        that did better are checked again within that time where the model
        with them is not the extra any more (another took its place while
        this one was loading, or it could not be asked for a turn)."""
        adapter, path = type(alone), self._extraPath(type(alone))
        stay, forgot = None, self._forgot
        if self._searched is None:
            self._searched = {}
        searched, inputs = self._searched.get(horizon, (None, []))
        if searched is None and os.path.isfile(path):
            record = adapter(uid=self.streamUuid)
            if record.load(path, inputs=True) is not None and record.horizon == horizon:
                searched, inputs = record.searched, record.neighbours
        try:
            held = adapter.others(self.streamUuid)
            if self._fresh(searched):
                names = inputs if any(u in held for u in inputs) else []
            else:
                names = []
                if horizon is not None and held and NeighboursAdapter is not None and NeighboursAdapter.condition() == 1:
                    self._searchWaits = time.time() < self.inputsFrom
                    if not self._searchWaits:
                        searched, inputs = time.time(), []
                        search = NeighboursAdapter(uid=self.streamUuid)
                        search.fit(data=data, horizonSeconds=horizon)
                        if search.model is not None and not search.belowFloor:
                            names = list(search.neighbours)
            if names:
                inputs = []
                joint = adapter(uid=self.streamUuid)
                joint.neighbours = list(names)
                checked = copy.deepcopy(joint)
                better = beatsLastValue(checked, data, horizon)
                joint.missRange, joint.checkError = checked.missRange, checked.checkError
                joint.aloneError = alone.checkError
                if better and (not passed or joint.checkError < alone.checkError):
                    joint.alone = passed
                    alone, passed, inputs = joint, True, joint.neighbours
                elif not passed and self._mayStay(joint, inForce):
                    joint.alone = inForce.alone     # whether alone had passed: one turn does not change it
                    if not self._mayStay(alone, inForce) or joint.checkError < alone.checkError:
                        stay, inputs = joint, joint.neighbours
        except Exception as e:
            warning(f"No inputs for {adapter.__name__} on {self.streamUuid[:8]}: {e}")
        with self._modelLock:
            if self.retired or forgot != self._forgot:
                return alone, passed, stay      # a stream it may have read is gone: nothing is kept (_tryExtras)
            if searched is not None:
                self._searched[horizon] = searched, inputs
            alone.searched, alone.horizon = searched, horizon
            if not passed:
                if stay is None and self._mayStay(alone, inForce):
                    stay = alone
                if stay is not None:        # checked again at each turn (_tryExtras)
                    stay.stayed, stay.searched, stay.horizon = True, searched, horizon
                if searched is not None:    # no verdict: the file keeps when it was searched
                    (alone if stay is None else stay).save(path)
        return alone, passed, stay

    def _awaitedIsIn(self) -> bool:
        """Whether an adapter that was loading at the last check can be asked
        now, or will not load, or a search for inputs that waited may be made
        now: either way the stream has a turn."""
        return (
            (self._awaits is not None and self._awaits.readiness() is not None)
            or (self._searchWaits and time.time() >= self.inputsFrom))

    def _fallbackPath(self) -> str:
        """The default model's file for this stream, the one modelPath gives
        when the default is the stream's adapter."""
        return os.path.join(os.path.dirname(self.modelPath()), f'{XgbAdapter.__name__}.joblib')

    def _passedPath(self, adapter: type) -> str:
        """A file beside the model, there while the adapter passes the check
        against the last value on this stream (_checkStable), or is kept as
        the extra (_keepExtra)."""
        return os.path.join(os.path.dirname(self.modelPath()), f'{adapter.__name__}.passed')

    def _spansEnoughHorizons(self) -> bool:
        if self.horizonSeconds is None:
            return True
        times = self.data['date_time']
        return (times.max() - times.min()).total_seconds() >= (
            MIN_HORIZONS_FOR_TRAINED_MODEL * self.horizonSeconds)

    def chooseAdapter(self, inplace: bool = False) -> ModelAdapter:
        # TODO: this needs to be aultered. I think the logic is not right. we
        #       should gather a list of adapters that can be used in the
        #       current condition we're in. if we're already using one in that
        #       list, we should continue using it until it starts to make bad
        #       predictions. if not, we should then choose the best one from the
        #       list - we should optimize after we gather acceptable options.

        # Universal threshold: too little data for any trained model.
        # See MIN_OBSERVATIONS_FOR_TRAINED_MODEL at module top.
        if (
            len(self.data) < MIN_OBSERVATIONS_FOR_TRAINED_MODEL
            or not self._spansEnoughHorizons()
        ):
            adapter = StarterAdapter
        elif False: # for testing specific adapters
            adapter = XgbChronosAdapter
        else:
            import psutil
            availableRamGigs = psutil.virtual_memory().available / 1e9
            availableSwapGigs = psutil.swap_memory().free / 1e9
            totalAvailableRamGigs = availableRamGigs + availableSwapGigs
            adapter = None
            for p in self.preferredAdapters:
                if p in self.failedAdapters:
                    continue
                if p.condition(data=self.data, cpu=self.cpu, availableRamGigs=totalAvailableRamGigs) == 1:
                    adapter = p
                    break
            if adapter is None:
                for adapter in self.defaultAdapters:
                    if adapter not in self.failedAdapters:
                        break
                if adapter is None:
                    adapter = self.defaultAdapters[-1]
        if (
            inplace and (
                not hasattr(self, 'pilot') or
                type(self.pilot) is not adapter)
        ):
            info(
                f'AI Engine: stream id {self.streamUuid} '
                f'switching from {self.adapter.__name__} '
                f'to {adapter.__name__} on {self.streamUuid}',
                color='teal')
            self.adapter = adapter
            self.pilot = adapter(uid=self.streamUuid)
            self.pilot.load(self.modelPath())
            # A stream that began on the Starter has the Starter for its stable model: as at a restart
            # (initializeFromServer), a pilot with no model yet is the stable one, and _checkStable tries the extras.
            if type(getattr(self, 'stable', None)) is StarterAdapter and self.pilot.model is None:
                self.stable = copy.deepcopy(self.pilot)
        return adapter

    def _single_training_iteration(self):
        """One turn of the queue worker: train, then check against the last
        value. A turn with nothing new since the last one that finished does
        nothing: the same values at the same horizon give the same model, so
        a stream trains once for each new value, and once more when a model it
        could not yet ask is loaded (_awaitedIsIn)."""
        with self._modelLock:
            if len(self.data) == 0 or self.retired:
                return
            # First: a choice made in Settings gives another pilot, so a turn.
            self.chooseAdapter(inplace=True)
            turn = (
                len(self.data), self.data['date_time'].iloc[-1],
                self.horizonSeconds, self.pilot)
            if turn == self._turnDone and not self._awaitedIsIn():
                return
        finished = self._train()
        checked = self._checkStable()
        self._profileInputs()
        if finished and checked is not False:
            self._turnDone = turn

    def _profileInputs(self) -> None:
        """For a stream on Automatic: the correlation profile of the stream
        and the other streams this neuron holds (NeighboursAdapter.profileOf),
        kept in inputsProfile. Outside the lock, as the check is, and it
        steps aside for predictions. It changes no model and no forecast, and
        a profile that cannot be made leaves the last one."""
        if NeighboursAdapter is None or NeighboursAdapter.others is None:
            return
        with self._modelLock:
            if not self._automatic():
                return
            data, horizon = self.data, self.horizonSeconds
        try:
            self.inputsProfile = tuple(NeighboursAdapter(uid=self.streamUuid).profileOf(data, horizon))
        except Exception as e:
            warning(f"No profile of other streams for {self.streamUuid[:8]}: {e}")

    def _checkStable(self):
        """Whether the stable model's forecasts beat the last value on this
        stream's past (beatsLastValue), for an adapter that does not check
        itself, and a newly trained default model for where they did not
        (fallback). On a copy and outside the lock: it takes seconds, and its
        forecasts from the past must not change what the stable model
        remembers of the newest values. For a stream on Automatic it is the
        other way round: the default model checks itself, AUTO_FIRST are tried
        whatever it says, and AUTO_EXTRAS where it gives the last value
        (_tryExtras). False where it
        could not be told yet, a large model still loading: the turn is tried
        again (_single_training_iteration)."""
        with self._modelLock:
            model, data, horizon = self.stable, self.data, self.horizonSeconds
            if model is None:
                return
            if getattr(model, 'checksItself', False):
                tries = type(model) is XgbAdapter and self._automatic()
                needed = tries and self._givesLastValue(model)
            else:
                model = copy.deepcopy(model)
        if getattr(model, 'checksItself', False):
            # On Automatic: AUTO_FIRST are tried, then the default model
            # forecasts where it passed its own check, and the extras are
            # tried where it did not.
            if tries:
                return self._tryExtras(data, horizon, needed)
            self._awaits = None
            return
        if type(model).readiness() is None:
            return False
        try:
            passed = beatsLastValue(model, data, self.horizonSeconds)
        except Exception as e:
            warning(f"Check against the last value failed for {self.streamUuid[:8]}: {e}")
            passed = False
        fallback = XgbAdapter(uid=self.streamUuid)
        try:
            fallback.fit(data=data, horizonSeconds=self.horizonSeconds)
            with self._modelLock:
                if self.retired:
                    return
                if fallback.model is not None:
                    fallback.save(self._fallbackPath())
        except Exception as e:
            warning(f"The default model did not train for {self.streamUuid[:8]}: {e}")
            fallback = None
        with self._modelLock:
            if self.retired:
                return
            self._passedCheck = type(model) if passed else None
            self._checkedRange = model.missRange if passed else None
            self.fallback = fallback or self.fallback
            try:
                path = self._passedPath(type(model))
                if passed:
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    open(path, 'w').close()
                elif os.path.isfile(path):
                    os.remove(path)
            except OSError as e:
                warning(f"Could not keep the check's verdict for {self.streamUuid[:8]}: {e}")
        info(
            f"Stream {self.streamUuid[:8]}: {type(model).__name__} "
            + ("beat the last value on the stream's past and is used" if passed
               else "did not beat the last value on the stream's past, the default model is used"),
            color='green')

    def forecastsWith(self) -> Union[str, None]:
        """The name of the adapter whose model gives this stream's forecasts,
        None when they are the last value. For the UI."""
        stable = getattr(self, 'stable', None)
        model = None if stable is None else self._forecaster(stable)
        if isinstance(model, XgbAdapter):
            return type(model).__name__ if model.model is not None and not model.belowFloor else None
        if model is not None and (model is self.extra or model is self.recordPass):
            return type(model).__name__      # it forecasts only while it is one of them (_forecaster)
        return None if getattr(model, 'checksItself', True) else type(model).__name__

    def _train(self):
        """Execute one training iteration (called by queue worker).

        Held under self._modelLock for its full duration so the worker's mutation
        of self.pilot / self.stable / self.data cannot race a concurrent
        producePrediction or predictForRelay on the same model. The lock is
        per-model, so this only serializes a prediction against training of the
        SAME stream (and the single training worker trains one stream at a time
        regardless); other streams are unaffected.

        Returns whether the turn finished. One that did not (the fit failed
        or raised, the model was not saved) is tried again at the next turn.
        """
        with self._modelLock:
            # A Wipe may have come since the turn's own look, and took this lock to say so.
            if len(self.data) == 0 or self.retired:
                return True

            self.chooseAdapter(inplace=True)

            # Skip training for StarterAdapter (it doesn't actually train)
            if self.adapter.__name__ == 'StarterAdapter':
                return True

            try:
                trainingResult = self.pilot.fit(
                    data=self.data, stable=self.stable,
                    horizonSeconds=self.horizonSeconds)
                if trainingResult.status == 1:
                    if self.pilot.compare(self.stable):
                        # Model improved - save with retry logic
                        saveSuccess = False
                        for attempt in range(3):
                            if self.pilot.save(self.modelPath()):
                                saveSuccess = True
                                break
                            if attempt < 2:
                                warning(f"Model save attempt {attempt + 1}/3 failed, retrying...")
                                time.sleep(5)

                        if saveSuccess:
                            self.stable = copy.deepcopy(self.pilot)
                            info(f"Model improved and saved: {self.streamUuid[:8]}", color='green')
                        else:
                            error(f"Failed to save improved model after 3 attempts for {self.streamUuid[:8]}")
                            return False
                    return True
                else:
                    warning(f'Training failed for {self.streamUuid[:8]} (status={trainingResult.status})')
                    self.failedAdapters.append(self.pilot)
            except Exception as e:
                # Discard the broken pilot so we don't keep retrying with bad
                # state (e.g. a loaded model whose schema doesn't match current
                # data). The next training tick will construct a fresh adapter
                # and rebuild from current observations.
                error(
                    f"Training error for {self.streamUuid[:8]}: {e} "
                    f"— resetting pilot ({self.adapter.__name__})")
                try:
                    self.pilot = self.adapter(uid=self.streamUuid)
                except Exception as reset_err:
                    error(
                        f"Failed to reset pilot for {self.streamUuid[:8]}: "
                        f"{reset_err}")
            return False

    def run_forever(self):
        '''Register stream with training queue for efficient resource management'''
        # StarterAdapter (the last value) has nothing to train or check.
        # TimesFmAdapter does not train, but its turn checks it (_checkStable).
        if self._queued or self.adapter.__name__ == 'StarterAdapter':
            return
        self._queued = True

        # Import here to avoid circular dependency
        from satoriengine.veda.training.queue_manager import get_training_manager

        # Get global training queue manager
        manager = get_training_manager()

        # Queue this stream for training
        manager.queue_training(self)

        debug(f"Registered stream {self.streamUuid[:8]} with training queue", color='cyan')
