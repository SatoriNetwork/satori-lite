from typing import Union
import os
import joblib
import numpy as np
import pandas as pd
import psutil
from xgboost import XGBRegressor
from satorilib.logging import info, debug, warning, error
from satoriengine.veda.adapters.xgboost.preprocess import XgbProcessedData, xgbDataPreprocess, _prepareTimeFeatures
from satoriengine.veda.adapters.interface import (
    ModelAdapter, TrainingResult,
    CHECK_MIN_ROWS as _MIN_ROWS, CHECK_PERIODS as _PERIODS,
    CHECK_MAX_ERROR as _MAX_ERROR, CHECK_MIN_WINS as _MIN_WINS)
from satoriengine.veda.adapters.ranges import missRange


# Bumped when the on-disk model semantics change. v4 = the change over the
# horizon in units of `scale`, from differences alone, with the verdict of its
# check. v3 = the change itself, from the raw values too. v2 = the change to
# the next value. v1 = legacy level target. Old files lack the marker entirely.
_XGB_SCHEMA_VERSION = 4

# The inputs are differences, the hour and the weekday: no raw value, date or
# percentage. So they work at zero and below, and a stream moved up or down by
# a constant gets the same forecast, moved as much.
_LAGS = (1, 2, 3, 5, 8, 13, 21, 34, 55)
_AVERAGES = {'day': '1D', 'week': '7D'}
# The value less the average of the values at the same time on the days before
# (up to _SAME_TIME_DAYS of them), by clock time, so at any cadence.
_SAME_TIME_DAYS = 7
_FEATURES = (
    [f'change{lag}' for lag in _LAGS]
    + [f'over_{name}' for name in _AVERAGES]
    + ['over_same_time', 'hour', 'day_of_week'])

# The setting of the XGBoost model, which is off (_KINDS). One fixed setting:
# trying random ones found better test scores, not better forecasts.
_PARAMS = {
    'n_estimators': 100,
    'max_depth': 2,
    'min_child_weight': 100,
    'learning_rate': 0.03,
    'subsample': 0.5,
    'colsample_bytree': 0.5,
    'reg_lambda': 10,
    'base_score': 0.0,          # no change: the last value
    'tree_method': 'hist'}
# One seed for every fit, so the same values give the same model. With a new
# one each fit a stream near the check's limits changed its model, or went
# to the last value and back, with no new value.
_SEED = 37

# A model is used only if it beats repeating the last value on the stream's own
# past (_check, by the rule in interface.py). Of those that pass, the lower
# error.
# The models a stream tries. 'xgboost' is off by default: on the same checks it
# added no gain to 'same time', all the models that passed by luck on random
# walks, and a small net loss on crypto (tasks/todo.md, 2026-12-02). A user
# turns it on by choosing XGBoost (XgbTreesAdapter).
_KINDS = ('same time',)


class _SameTime:
    """Part of the way back to the average of the same time on the days
    before: the change is one learned number times over_same_time. For a
    stream with a daily cycle whose swings fade, where a tree needs more data."""

    def fit(self, x: pd.DataFrame, y: np.ndarray, scale: float) -> '_SameTime':
        distance = x['over_same_time'].to_numpy() / scale
        known = np.isfinite(distance)
        self.weight = (
            float(np.dot(distance[known], y[known]) / np.dot(distance[known], distance[known]))
            if known.any() and np.dot(distance[known], distance[known]) > 0 else 0.0)
        self.scale = scale
        return self

    def predict(self, x: pd.DataFrame) -> np.ndarray:
        return self.weight * np.nan_to_num(x['over_same_time'].to_numpy() / self.scale)


class XgbAdapter(ModelAdapter):

    checksItself = True     # _check
    kinds: tuple = _KINDS

    @staticmethod
    def condition(*args, **kwargs) -> float:
        # Data-length floor is enforced centrally — see
        # MIN_OBSERVATIONS_FOR_TRAINED_MODEL in engine.py.
        if (
            isinstance(kwargs.get('availableRamGigs'), float)
            and kwargs.get('availableRamGigs') < .025
        ):
            return 0
        return 1.0

    def __init__(self, **kwargs):
        super().__init__()
        self.uid: str = str(kwargs.get('uid') or '')
        self.model: XGBRegressor = None
        self.modelError: float = None
        self.dataset: pd.DataFrame = None
        # Most recent observed level — set by _manageData on every call,
        # used by predict() to convert the model's delta output back into a
        # level prediction. See _XGB_SCHEMA_VERSION above for the format.
        self._lastObservedValue: Union[float, None] = None
        # How far ahead the model predicts; None = the next value.
        self.horizonSeconds: Union[int, None] = None
        # For each row of the dataset, when its value and its target were
        # observed. NaT target: none to train on. Set by _setTarget.
        self._rowTimes: pd.Series = None
        self._targetTimes: pd.Series = None
        # What one unit of the model's output is: the average size of the
        # change in the rows it trained on.
        self.scale: float = 1.0
        # Which model it is (_KINDS), the one with the lower error in _check.
        self.kind: str = self.kinds[0]
        # It did not beat the last value (_check): it gives the last value.
        self.belowFloor: bool = False
        # The periods of the check in which it beat the last value.
        self.wins: int = 0

    # What is saved beside the model.
    _SAVED = ('modelError', 'horizonSeconds', 'scale', 'kind', 'belowFloor', 'wins')

    def load(self, modelPath: str, **kwargs) -> Union[None, XGBRegressor]:
        """loads the model model from disk if present"""
        try:
            saved = joblib.load(modelPath)
            # Refuse models of another schema: predict() would give them
            # other inputs, or read their output in other units.
            # Force a retrain by returning None.
            if saved.get('schema_version') != _XGB_SCHEMA_VERSION:
                warning(
                    f"Refusing to load model with incompatible schema "
                    f"(file={saved.get('schema_version', 'unmarked')}, "
                    f"expected={_XGB_SCHEMA_VERSION}). Will retrain. Path: {modelPath}"
                )
                return None
            if saved['features'] != _FEATURES:
                warning(f"Refusing to load model with other inputs. Will retrain. Path: {modelPath}")
                return None
            state = {name: saved[name] for name in self._SAVED}
            state['missRange'] = saved.get('missRange')     # none in a file from before it was saved
            self.model = saved['stableModel']
            for name, value in state.items():
                setattr(self, name, value)
            info(f"Successfully loaded model from {modelPath}", color='green')
            return self.model
        except Exception as e:
            if os.path.isfile(modelPath):
                # Only delete if file is actually corrupt
                if "pickle" in str(e).lower() or "corrupt" in str(e).lower() or "truncated" in str(e).lower():
                    warning(f"Model file appears corrupted, deleting: {modelPath}. Error: {e}")
                    try:
                        os.remove(modelPath)
                    except Exception as del_err:
                        error(f"Failed to delete corrupted model: {del_err}")
                else:
                    warning(f"Failed to load model (keeping file for retry): {e}")
            else:
                debug(f"Model file does not exist: {modelPath}")
            try:
                if 'XgbAdapter' not in modelPath:
                    modelPath = '/'.join(modelPath.split('/')[:-1]) + '/' + 'XgbAdapter.joblib'
                    return self.load(modelPath)
            except Exception as _:
                pass
            return None

    def save(self, modelpath: str, **kwargs) -> bool:
        """saves the stable model to disk"""
        try:
            os.makedirs(os.path.dirname(modelpath), exist_ok=True)
            state = {name: getattr(self, name) for name in (*self._SAVED, 'missRange')}
            state['stableModel'] = self.model
            state['features'] = _FEATURES
            state['schema_version'] = _XGB_SCHEMA_VERSION
            joblib.dump(state, modelpath)
            debug(f"Saved model to {modelpath}")
            return True
        except Exception as e:
            error(f"Failed to save model to {modelpath}: {e}")
            return False

    def compare(self, other: Union[ModelAdapter, None] = None, **kwargs) -> bool:
        """
        True with a model: the newest fit replaces the one before, as its check
        (_check) already decided whether it is used.
        """
        return self.model is not None

    def score(self, **kwargs) -> float:
        """ The error of its check over the last value's: below 1 is better. """
        return np.inf if self.modelError is None else self.modelError

    def fit(self, data: pd.DataFrame, horizonSeconds: Union[int, None] = None, **kwargs) -> TrainingResult:
        """
        Check a new model on the stream's own past, then train it on all of it.
        With too few answered values there is no model (compare).
        """
        self._manageData(data, horizonSeconds)
        answered = self._targetTimes.notna()
        rows = self.dataset[answered]
        times = self._rowTimes[answered]
        if len(rows) < _MIN_ROWS:
            self.model = None
            return TrainingResult(1, self)
        x, y = rows[_FEATURES], rows['tomorrow']
        misses = {kind: [] for kind in self.kinds}
        checked = {
            kind: self._check(x, y, times, self._targetTimes[answered], _SEED, kind, misses[kind])
            for kind in self.kinds}
        passed = [
            kind for kind, (error, wins) in checked.items()
            if error <= _MAX_ERROR and wins >= _MIN_WINS]
        self.belowFloor = not passed
        self.kind = min(passed or self.kinds, key=lambda kind: checked[kind][0])
        self.modelError, self.wins = checked[self.kind]
        self.missRange = missRange(misses[self.kind])
        self.model, self.scale = self._train(x, y, _SEED, self.kind)
        self.horizonSeconds = horizonSeconds
        info(
            f"Stream {self.uid[:8]} trained on {len(rows)} values: "
            + ", ".join(f"{kind} error {error:.3f} of the last value's, better in {wins} of {_PERIODS}"
                        for kind, (error, wins) in checked.items())
            + f"; uses {'the last value' if self.belowFloor else self.kind}",
            color='green')
        return TrainingResult(1, self)

    @staticmethod
    def _train(
        x: pd.DataFrame, y: pd.Series, seed: int, kind: str,
    ) -> tuple[Union[XGBRegressor, _SameTime], float]:
        """
        A model of y, and its scale. XGBoost refuses a split that gains under
        0.000001, so it learns nothing from small changes in their own units.
        """
        scale = float(y.abs().mean()) or 1.0    # 0: the stream never changed
        target = y / scale
        if kind == 'same time':
            return _SameTime().fit(x, target.to_numpy(), scale), scale
        model = XGBRegressor(
            **_PARAMS, random_state=seed,
            # All cores: the training queue has a single worker.
            n_jobs=psutil.cpu_count(logical=True) or -1)
        model.fit(x, target, verbose=False)
        return model, scale

    @staticmethod
    def _check(
        x: pd.DataFrame,
        y: pd.Series,
        times: pd.Series,
        targetTimes: pd.Series,
        seed: int,
        kind: str,
        misses: Union[list, None] = None,
    ) -> tuple[float, int]:
        """
        The error of forecasts made over the newest half of the rows, as a
        share of the last value's, and in how many of the periods it was lower.
        Each period is forecast by a model of only the rows whose targets were
        observed by its start. `misses` gets how far each forecast was off.
        """
        half = len(x) // 2
        error, lastValueError, wins = 0.0, 0.0, 0
        for period in np.array_split(np.arange(half, len(x)), _PERIODS):
            known = (targetTimes <= times.iloc[period[0]]).to_numpy()
            change = y.iloc[period].to_numpy()
            predicted = np.zeros(len(period))
            if known.any():
                model, scale = XgbAdapter._train(x[known], y[known], seed, kind)
                predicted = model.predict(x.iloc[period]) * scale
            # The target is a change, so the last value predicts 0.
            periodError = float(np.abs(change - predicted).sum())
            periodLast = float(np.abs(change).sum())
            if misses is not None:
                misses.extend(change - predicted)
            error += periodError
            lastValueError += periodLast
            wins += periodError < periodLast
        return (error / lastValueError if lastValueError > 0 else np.inf), wins

    def predict(self, data: pd.DataFrame, horizonSeconds: Union[int, None] = None, **kwargs) -> Union[pd.DataFrame, None]:
        """Make predictions using the stable model.

        The model emits a delta (the value at the horizon less the value now)
        in units of scale; we add the last observed level to convert it back
        into a level forecast. See _XGB_SCHEMA_VERSION for the format
        contract. With no model that beats it, the forecast is the last value.
        """
        usable = self.model is not None and self.horizonSeconds == horizonSeconds
        if len(data) == 0:
            return None
        if not usable or self.belowFloor:
            return pd.DataFrame({
                'date_time': [pd.Timestamp.now(tz='UTC') + pd.Timedelta(seconds=horizonSeconds or 0)],
                'pred': [float(data['value'].iloc[-1])]})
        _, samplingFrequency = self._manageData(data, horizonSeconds)
        if self.dataset is None or self._lastObservedValue is None:
            return None
        featureSet = self.dataset[_FEATURES].iloc[[-1]]
        deltaPred = float(self.model.predict(featureSet)[0]) * self.scale
        levelPred = self._lastObservedValue + deltaPred
        ahead = (
            pd.Timedelta(samplingFrequency) if horizonSeconds is None
            else pd.Timedelta(seconds=horizonSeconds))
        return pd.DataFrame({
            'date_time': [pd.Timestamp(self.dataset.index[-1]) + ahead],
            'pred': [levelPred]})

    def _setTarget(self, procData: XgbProcessedData, horizonSeconds: Union[int, None]) -> None:
        '''
        Adds the target column: the change from each row's value to the value
        predicted from it. That is the next row's or, with a horizon, what
        central judges it against: the first value observed at or after the top
        of the row's clock hour plus the horizon. A row that only fills a gap in
        the observations has no target then, as no prediction is made on it.
        '''
        value = self.dataset['value']
        if horizonSeconds is None:
            self._rowTimes = self.dataset.index.to_series()
            self._targetTimes = self._rowTimes.shift(-1)
            self.dataset['tomorrow'] = value.shift(-1) - value
            return
        raw, observed = procData.raw, procData.observed
        halfStep = pd.Timedelta(procData.sampling_frequency) / 2
        isObserved = (observed - observed.index).abs() <= halfStep
        at = raw.index.searchsorted(
            pd.DatetimeIndex(observed.dt.floor('H')) + pd.Timedelta(seconds=horizonSeconds))
        known = isObserved & (at < len(raw))
        at = np.minimum(at, len(raw) - 1)
        self._rowTimes = observed
        self._targetTimes = pd.Series(raw.index[at], index=observed.index).where(known)
        self.dataset['tomorrow'] = pd.Series(
            raw.to_numpy(dtype=float)[at], index=observed.index).where(known) - value

    def _manageData(
        self,
        data: pd.DataFrame,
        horizonSeconds: Union[int, None] = None,
    ) -> tuple[pd.DataFrame, str]:
        '''
        Builds self.dataset, the features and the target (last column), from
        the observations alone. Built anew each time: rows kept from an earlier
        call would stand in for the values observed since.
        '''

        # equally spaced grid

        procData = xgbDataPreprocess(data)
        samplingFrequency = procData.sampling_frequency
        self.dataset = procData.dataset.drop(['id'], axis=1)
        # Remember the most recent observed level BEFORE adding any
        # derived columns. predict() adds the model's delta output to this
        # to produce a level forecast (see _XGB_SCHEMA_VERSION).
        if 'value' in self.dataset.columns and len(self.dataset) > 0:
            try:
                self._lastObservedValue = float(self.dataset['value'].iloc[-1])
            except Exception:
                self._lastObservedValue = None
        self.dataset = _prepareTimeFeatures(self.dataset)
        value = self.dataset['value']
        for lag in _LAGS:
            self.dataset[f'change{lag}'] = value - value.shift(lag)
        for name, window in _AVERAGES.items():
            self.dataset[f'over_{name}'] = value - value.rolling(window).mean()
        perDay = max(1, round(pd.Timedelta('1D') / pd.Timedelta(samplingFrequency)))
        sameTime = pd.concat(
            [value.shift(day * perDay) for day in range(1, _SAME_TIME_DAYS + 1)], axis=1)
        self.dataset['over_same_time'] = value - sameTime.mean(axis=1)
        # Delta target: predict the change, not the level. Far easier for a
        # tree model (target is stationary, no extrapolation past observed
        # range). Validated on real engine.db streams: 18/20 streams improved,
        # -30% pooled MAE vs the level target.
        self._setTarget(procData, horizonSeconds)
        return self.dataset, samplingFrequency


    @staticmethod
    def _straight_line_interpolation(df, valueColumn, step='10T', scale=0.0, rng: Union[np.random.Generator, None] = None):
        """
        This would probably be better to use than the stepwise pattern as it
        atleast points in the direction of the trend.
        Performs straight line interpolation on missing timestamps.
        Parameters:
        - df: DataFrame with a datetime index and a column to interpolate.
        - valueColumn: The column name with values to interpolate.
        - step: The frequency to use for resampling (e.g., '10T' for 10 minutes).
        Returns:
        - DataFrame with interpolated values.
        """
        # Ensure the DataFrame has a DatetimeIndex
        if not isinstance(df.index, pd.DatetimeIndex):
            if 'date_time' in df.columns:
                df['date_time'] = pd.to_datetime(df['date_time'])
                df.set_index('date_time', inplace=True)
            else:
                raise ValueError("The DataFrame must have a DatetimeIndex or a 'date_time' column.")
        # Sort the index and resample
        df = df.sort_index()
        df = df.resample(step).mean()  # Resample to fill in missing timestamps with NaN
        # Perform fractal interpolation
        rng = rng or np.random.default_rng(seed=37)
        for _ in range(5):  # Number of fractal iterations
            filled = df[valueColumn].interpolate(method='linear')  # Linear interpolation
            perturbation = rng.normal(scale=scale, size=len(filled))  # Small random noise
            df[valueColumn] = filled + perturbation  # Add fractal-like noise
        return df

    @staticmethod
    def merge(dfs: list[pd.DataFrame], targetColumn: Union[str, tuple[str]]):
        ''' Layer 1
        combines multiple mutlicolumned dataframes.
        to support disparate frequencies,
        outter join fills in missing values with previous value.
        filters down to the target column observations.
        '''
        from functools import reduce
        import pandas as pd
        if len(dfs) == 0:
            return None
        if len(dfs) == 1:
            return dfs[0]
        for ix, item in enumerate(dfs):
            if targetColumn in item.columns:
                dfs.insert(0, dfs.pop(ix))
                break
            # if we get through this loop without hitting the if
            # we could possibly use that as a trigger to use the
            # other merge function, also if targetColumn is None
            # why would we make a dataset without target though?
        for df in dfs:
            df.index = pd.to_datetime(df.index)
        return reduce(
            lambda left, right:
                pd.merge_asof(left, right, left_index=True, right_index=True),
            dfs)


class XgbTreesAdapter(XgbAdapter):
    """What a user gets by choosing XGBoost: the XGBoost model beside the
    default one, under the same check."""
    kinds = ('same time', 'xgboost')
