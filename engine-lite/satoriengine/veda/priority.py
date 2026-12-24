"""Prediction first.

A new value is predicted at once, with the model the stream has. Looking for a
better model (a training turn, the search for other streams as inputs) is work
for the time between predictions: it runs outside every model's lock, and it
steps aside for the processor too.

    with predicting():      the engine, around the making of a prediction
        ...
    stepAside()             a search, between its candidates: waits while a
                            prediction is being made

One count for the whole engine: a search of one stream steps aside for the
prediction of any stream.
"""
import threading
from contextlib import contextmanager

# The longest a search waits at one step. A prediction takes milliseconds; one
# that hangs must not stop the search for good.
STEP_ASIDE_LIMIT = 30.0

_lock = threading.Lock()
_predicting = 0
_none = threading.Event()       # set while no prediction is being made
_none.set()


@contextmanager
def predicting():
    """Around the making of a prediction, from the new value's arrival to the
    forecast: searches wait meanwhile (stepAside)."""
    global _predicting
    with _lock:
        _predicting += 1
        _none.clear()
    try:
        yield
    finally:
        with _lock:
            _predicting -= 1
            if _predicting == 0:
                _none.set()


def waiting() -> bool:
    """Whether a prediction is being made now."""
    return not _none.is_set()


def stepAside(limit: float = STEP_ASIDE_LIMIT) -> None:
    """Called by a search between two candidates. Returns at once with no
    prediction being made; else when the last one is done, or after `limit`
    seconds. It changes nothing a search finds, only when it finds it."""
    if not _none.is_set():
        _none.wait(limit)
