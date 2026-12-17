"""The shapes of a derived stream's transform: a Window in, a number (or None, or WAIT) out.

A transform is a pure function of stored points and its params: no clock, no DB, no network. The runner owns windows,
the cursor, backfill, publishing and privacy; a transform owns only its number.
"""
from dataclasses import dataclass
from typing import Any, List, Protocol, Tuple

from .windows import check_tz


class _Wait:
    """Not decidable yet: later points could change the number, so the runner holds the cursor."""

    def __repr__(self):
        return "WAIT"


WAIT = _Wait()


@dataclass(frozen=True)
class Window:
    """Half open [start, end) in UTC epoch seconds, cut in the zone `tz`."""

    start: int
    end: int
    tz: str
    known_until: int  # stored points up to here are final (the runner: now - grace); a silent day needs it


class Series(Protocol):
    """What a transform may read of one input stream; the framework backs it with networkDB. Times are whole
    seconds (observed_at), each list ordered by time."""

    def points(self, start: int, end: int) -> List[Tuple[int, Any]]:
        """(observed_at, value) in [start, end), oldest first."""

    def before(self, t: int, n: int = 20) -> List[Tuple[int, Any]]:
        """The newest n strictly before t, newest first."""

    def after(self, t: int, n: int = 1) -> List[Tuple[int, Any]]:
        """The oldest n at or after t, oldest first."""


class Transform:
    name = ""
    arity = None  # the number of inputs; None: any
    trigger = "day"
    defaults = {}  # every param and its default

    def validate(self, params):
        """The params whole (defaults filled in), or ValueError. A subclass checks its values after this."""
        if not isinstance(params, dict):
            raise ValueError(f"{self.name} params must be an object, not {type(params).__name__}")
        for key in params:
            if key not in self.defaults:
                raise ValueError(f"{self.name} has no param {key!r}")
        out = {**self.defaults, **params}
        if "tz" in out:
            check_tz(out["tz"])
        return out

    def window(self, win, inputs, params):
        """The number for this window, None for no value, or WAIT."""
        raise NotImplementedError
