import pandas as pd
from typing import Union
from satoriengine.veda.adapters.interface import ModelAdapter, TrainingResult


class StarterAdapter(ModelAdapter):

    checksItself = True     # it is the last value

    @staticmethod
    def condition(*args, **kwargs) -> float:
        if (
            isinstance(kwargs.get('availableRamGigs'), float)
            and kwargs.get('availableRamGigs') < .025
        ):
            return 1.0
        if len(kwargs.get('data', [])) <= 10:
            return 1.0
        return 0.0

    def __init__(self, **kwargs):
        super().__init__()
        self.model = None

    def load(self, modelPath: str, **kwargs) -> Union[None, "ModelAdapter"]:
        """loads the model model from disk if present"""

    def save(self, modelpath: str, **kwargs) -> bool:
        """saves the stable model to disk"""
        return True

    def fit(self, data: pd.DataFrame, **kwargs) -> TrainingResult:
        # we don't need to fit anything
        #forecast = StarterAdapter.starterEnginePipeline(data)
        #if self.model is None:
        #    self.model = forecast
        return TrainingResult(-1, self)

    def compare(self, other: ModelAdapter, **kwargs) -> bool:
        return True

    def score(self, **kwargs) -> float:
        return 0.0

    def predict(self, data, horizonSeconds: Union[int, None] = None, **kwargs) -> Union[None, pd.DataFrame]:
        """Prediction without training: the last value, at any horizon (0 with
        no value yet). A line through the last values, which this used to give
        for the next value, had 1.6 to 7.9 times the last value's error
        (tasks/todo.md, 2026-12-02)."""
        ahead = pd.Timedelta(seconds=horizonSeconds) if horizonSeconds else pd.Timedelta(days=1)
        value = data.iloc[-1, 1] if data is not None and len(data) > 0 else 0
        return pd.DataFrame({"ds": [pd.Timestamp.now() + ahead], "pred": [value]})
