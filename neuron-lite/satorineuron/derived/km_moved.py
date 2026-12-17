"""km_moved, the first transform (skeleton)."""
from .base import Transform


def haversine_km(lat1, lon1, lat2, lon2):
    raise NotImplementedError


class KmMoved(Transform):
    name = "km_moved"
    arity = 1
    trigger = "day"
    defaults = {}

    def window(self, win, inputs, params):
        raise NotImplementedError
