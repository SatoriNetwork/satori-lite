import numpy as np
import pandas as pd
from typing import Union, Optional, Any
import joblib
import os
from satorilib.logging import error, debug, info
from satoriengine.veda.adapters.ranges import answersOf, missRange


def stepsAhead(data: pd.DataFrame, horizonSeconds: Optional[int]) -> int:
    """
    How many values ahead the horizon is, by the median time between values;
    1 (the next value) without a horizon. For adapters that forecast by steps.
    """
    if horizonSeconds is None or len(data) < 2 or 'date_time' not in data.columns:
        return 1
    spacing = pd.to_datetime(data['date_time']).diff().median().total_seconds()
    return max(1, round(horizonSeconds / spacing)) if spacing > 0 else 1


# The check against the last value. A model's forecast is used on a stream
# only if it beat repeating the last value on the stream's own past (or was in
# force and is kept, CHECK_KEEP_ERROR): over the
# newest half of its answered values, in CHECK_PERIODS parts, its error is at
# most CHECK_MAX_ERROR of the last value's, and lower in CHECK_MIN_WINS of them.
CHECK_MIN_ROWS = 400
CHECK_PERIODS = 5
CHECK_MAX_ERROR = 0.90           # 0.95 let lucky models through (tasks/todo.md, 2026-12-02)
CHECK_MIN_WINS = 4
# A model in force is kept, where the turn would end with the last value, while
# its error is under this share of the last value's (StreamModel._mayStay): one
# that only repeats the last value is not.
CHECK_KEEP_ERROR = 1.00
# For a model that does not check itself: the forecasts beatsLastValue makes,
# and the most values one of them is made from (40 fits of ETS on 100,000
# values took 14 s).
CHECK_FORECASTS = 40
CHECK_HISTORY = 5000
# Under CHECK_MIN_ROWS answered values the check is a short stream's, from
# SHORT_MIN_VALUES values: beatsLastValue's docstring says what it does.
SHORT_MIN_VALUES = 30
SHORT_MIN_PREFIX = 5
SHORT_MIN_WIN_SHARE = 0.60
# Minimum history (per stream) before TimesFM is eligible (TimesFmAdapter.condition):
# a long-context model, gated well above the universal MIN_OBSERVATIONS_FOR_TRAINED_MODEL
# floor. Its check against the last value is made from there, the short one
# under CHECK_MIN_ROWS answered values.
TIMESFM_MIN_POINTS = 350
# The same for Chronos (ChronosAdapter.condition): the full check then judges it, as in the tests of it.
CHRONOS_MIN_POINTS = 450


def _eachFitAnew(model: "ModelAdapter", frames: list, horizonSeconds: Optional[int]) -> list:
    """What a live turn makes from each of the frames, as numbers: the model
    fitted on the frame, then its forecast. A turn fits anew on every new
    value, and fit() trains from no earlier state (the same values give the
    same model), so a forecast does not lean on the one before it, as one
    that extends a cached state (ETS's, by up to 16 values) would. The model
    is left as the last frame's fit made it: pass a copy."""
    forecasts = []
    for frame in frames:
        model.fit(data=frame, horizonSeconds=horizonSeconds)
        forecasts.append(float(model.predict(data=frame, horizonSeconds=horizonSeconds)['pred'].iloc[0]))
    return forecasts


def beatsLastValue(model: "ModelAdapter", data: pd.DataFrame, horizonSeconds: Optional[int]) -> bool:
    """
    The check for a model that does not check itself (ModelAdapter.checksItself).
    It makes CHECK_FORECASTS forecasts on the stream's past, each from only the
    values up to its own (the last CHECK_HISTORY of them), spread over the
    newest half of the answered values. Under CHECK_MIN_ROWS answered values
    they are the newest ones, each from at least SHORT_MIN_PREFIX values, and
    each is a part of its own (the check of a short stream), made as a live
    turn makes it: a fit on those values, then the forecast (_eachFitAnew),
    unless its fit does nothing (ModelAdapter.fitsAnew): then, as from
    CHECK_MIN_ROWS on, where the model's own state forecasts them all, its
    forecasts are asked for in one call. A short stream's check starts from
    SHORT_MIN_VALUES values (with a horizon, as many answered ones as that
    many values give with none): under SHORT_MIN_VALUES - 1 answered values
    the answer is False. It passes where the error over all the forecasts is
    at most CHECK_MAX_ERROR of the last value's, and lower than it in
    SHORT_MIN_WIN_SHARE of them (a long check: in CHECK_MIN_WINS of its
    CHECK_PERIODS parts). ETS fits from 5 values, hence SHORT_MIN_PREFIX.
    What the short check gives on real daily series (how often it passes, how
    the forecasts then compare with the last value) is measured by
    testground/short_series_measure.py.
    The answer is what a forecast is judged against: the next value or, with a
    horizon, the first value at or after the top of the clock hour plus the
    horizon. A forecast that is not a number fails it.
    The model given is left with the range of these forecasts' misses
    (missRange) and its error as a share of the last value's (checkError).
    """
    values = pd.to_numeric(data['value'], errors='coerce').to_numpy(dtype=float)
    answer = answersOf(pd.to_datetime(data['date_time']), horizonSeconds)
    answered = np.flatnonzero(answer < len(data))
    if len(answered) >= CHECK_MIN_ROWS:
        short = False
        picked = answered[np.linspace(
            len(answered) // 2, len(answered) - 1, CHECK_FORECASTS).astype(int)]
        periods = np.array_split(picked, CHECK_PERIODS)
        winsNeeded = CHECK_MIN_WINS
    elif len(answered) >= SHORT_MIN_VALUES - 1:
        short = True
        picked = answered[answered + 1 >= SHORT_MIN_PREFIX][-CHECK_FORECASTS:]
        periods = np.array_split(picked, len(picked))
        # whole numbers: 60 percent of 25 is 15 (0.6 * 25 may not be)
        winsNeeded = -(-len(picked) * round(SHORT_MIN_WIN_SHARE * 100) // 100)
    else:
        return False
    # Every forecast is asked for first: a model that can make them in one
    # call does (ModelAdapter.predictMany), but not one that fits anew on each
    # (ModelAdapter.fitsAnew).
    frames = [data.iloc[max(0, row + 1 - CHECK_HISTORY):row + 1] for row in picked]
    forecasts = iter(
        _eachFitAnew(model, frames, horizonSeconds) if short and model.fitsAnew
        else model.predictMany(frames, horizonSeconds))
    error, lastValueError, wins, misses = 0.0, 0.0, 0, []
    for period in periods:
        periodError, periodLast = 0.0, 0.0
        for row in period:
            misses.append(values[answer[row]] - next(forecasts))
            periodError += abs(misses[-1])
            periodLast += abs(values[answer[row]] - values[row])
        error += periodError
        lastValueError += periodLast
        wins += periodError < periodLast
    model.missRange = missRange(misses)
    model.checkError = float(error / lastValueError) if lastValueError > 0 else float('inf')
    return bool(error <= CHECK_MAX_ERROR * lastValueError and wins >= winsNeeded)


class TrainingResult:

    def __init__(self, status, model: "ModelAdapter"):
        self.status = status
        self.model = model
        self.modelError = None

class ModelAdapter:

    # It decides itself whether its forecast or the last value is given. The
    # engine checks every other adapter against the last value (beatsLastValue).
    checksItself: bool = False
    # Its fit trains it on the values it is given, so a live turn's forecast
    # is of a model fitted on them. False for one whose fit does nothing
    # (zero-shot): its forecasts are the same asked in one call, which the
    # check of a short stream then does (beatsLastValue).
    fitsAnew: bool = True
    # Its forecasts of the past never change (a model trained beforehand), so
    # where it failed beatsLastValue and the stream would be given the last
    # value, the engine asks a record of them (record.recordBeatsLastValue); a
    # pass by it speaks only while the stream moves (record.moves).
    # weightsId says which weights made them: a record of others is empty.
    keepsRecord: bool = False
    weightsId: str = ''
    # How far its forecasts missed in its check, as the 10% and 90% point
    # (ranges.py). None before a check. Saved with the model: a stream with a
    # value a day is forecast after a restart before it is checked again.
    missRange: Union[tuple, None] = None
    # The error of that check as a share of the last value's (beatsLastValue).
    checkError: Union[float, None] = None

    def __init__(self, *args, **kwargs):
        self.model = None
        self.modelError: float = None

    @staticmethod
    def condition(*args, **kwargs) -> float:
        """
        Defines the condition for the adapter to be executed.

        Args:
            accepts information about the environment (hardware specs, etc.)
            and data (length, entropy, etc.)

        Returns:
            float in [0, 1]. 0 = do not use this model under these conditions;
            1 = these conditions are ideal for this model.

        Guidelines for new adapters:
            - DO check adapter-specific requirements: RAM/CPU/GPU, optional
              dependencies (e.g. torch), data shape (univariate, sampling
              regularity), etc.
            - DO NOT gate on minimum data length. The engine enforces a
              universal floor via MIN_OBSERVATIONS_FOR_TRAINED_MODEL in
              engine.py (chooseAdapter forces StarterAdapter below it).
              Adapters can assume `len(data) >= MIN_OBSERVATIONS_FOR_TRAINED_MODEL`
              when their condition() is invoked.
            - Returning 1 unconditionally is fine if no adapter-specific
              concern applies — the central guard plus user preference order
              will handle the rest.
        """
        if (
            isinstance(kwargs.get('availableRamGigs'), float)
            and kwargs.get('availableRamGigs') < .1
        ):
            return 0
        return 1

    @classmethod
    def readiness(cls) -> Union[bool, None]:
        """Whether the adapter can forecast on this machine now. True: yes.
        None: not yet, ask again (a large model is loading). False: no."""
        return True

    def predictMany(self, frames: list, horizonSeconds: Optional[int] = None) -> list:
        """The forecast from each of the frames, as numbers, made in their
        order. One by one here; an adapter that can make them in one call
        does."""
        return [
            float(self.predict(data=data, horizonSeconds=horizonSeconds)['pred'].iloc[0])
            for data in frames]

    def load(self, modelPath: str, *args, **kwargs) -> Union[None, "ModelAdapter"]:
        """
        loads the model model from disk if present

        Args:
            modelpath: Path where the model should be loaded from

        Returns:
            ModelAdapter: Model if load successful, None otherwise
        """
        pass

    def save(self, modelpath: str, *args, **kwargs) -> bool:
        """
        Save the model to disk.

        Args:
            model: The model to save
            modelpath: Path where the model should be saved

        Returns:
            bool: True if save successful, False otherwise
        """
        pass

    def fit(self, *args, **kwargs) -> TrainingResult:
        """
        Train a new model.

        Args:
            **kwargs: Keyword arguments including datapath and stable model

        Returns:
            TrainingResult: Object containing training status and model
        """
        pass

    def compare(self, *args, **kwargs) -> bool:
        """
        Compare other (model) and pilot models based on their backtest error.
        Args:
            other: The model to compare against, typically the "stable" model
        Returns:
            bool: True if pilot should replace other, False otherwise
            this should return a comparison object which has a bool expression
        """
        pass

    def score(self, *args, **kwargs) -> float:
        """
        will score the model.
        """
        pass

    def predict(self, *args, **kwargs) -> Union[None, pd.DataFrame]:
        """
        Make predictions using the stable model

        Args:
            data: the stream's history
            horizonSeconds: how far ahead to predict; None is the next value

        Returns:
            Optional[pd.DataFrame]: Predictions if successful, None otherwise
        """
        pass
