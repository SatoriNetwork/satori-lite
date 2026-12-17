"""The shapes of a derived stream's transform (skeleton: the red commit has no behaviour yet)."""
from dataclasses import dataclass


class _Wait:
    pass


WAIT = _Wait()


@dataclass(frozen=True)
class Window:
    start: int
    end: int
    tz: str
    known_until: int


class Transform:
    name = ""
    arity = None
    trigger = "day"
    defaults = {}

    def validate(self, params):
        raise NotImplementedError

    def window(self, win, inputs, params):
        raise NotImplementedError
