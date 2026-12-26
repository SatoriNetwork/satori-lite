from satoriengine.veda.adapters.interface import ModelAdapter, TrainingResult, beatsLastValue
from satoriengine.veda.adapters.starter import StarterAdapter
from satoriengine.veda.adapters.xgboost import XgbAdapter, XgbTreesAdapter

# ETSAdapter wraps statsmodels ExponentialSmoothing — no extra deps.
try:
    from satoriengine.veda.adapters.ets import ETSAdapter
except ImportError:
    ETSAdapter = None

# XgbChronosAdapter requires torch - make it optional
try:
    from satoriengine.veda.adapters.xgbchronos import XgbChronosAdapter
except ImportError:
    XgbChronosAdapter = None

# TimesFmAdapter requires torch + the timesfm package - make it optional
try:
    from satoriengine.veda.adapters.timesfm import TimesFmAdapter
except ImportError:
    TimesFmAdapter = None

# ChronosAdapter requires onnxruntime + huggingface_hub - make it optional
try:
    from satoriengine.veda.adapters.chronos import ChronosAdapter
except ImportError:
    ChronosAdapter = None

# NeighboursAdapter: other streams as inputs. It needs nothing beyond numpy.
try:
    from satoriengine.veda.adapters.neighbours import NeighboursAdapter
except ImportError:
    NeighboursAdapter = None
