"""km_moved, the first transform: the kilometres a person's phone moved in a day.

Input: one location stream, whose values are OwnTracks location objects. The rules, with the reasons, are in
docs/derived-streams.md ("km_moved", "What a silence is"); in short:

- Walk the day's usable fixes from an anchor, the newest usable fix before the day. A fix within the larger of the two
  accuracies (and `min_move_m`) of the anchor is jitter: it moves nothing and the anchor stays, so a slow drift never
  sums up. Any other fix is a leg from the anchor and becomes the anchor.
- A leg belongs to the day of its later fix. A phone at rest posts nothing, so the silence before a leg of up to
  `quiet_days` is rest and the leg counts; after a longer one the leg is unknown and adds nothing.
- A day that cannot be known has no value (None), never a 0.0.
"""
import math

from .base import WAIT, Transform

R_KM = 6371.0088  # the mean earth radius
DAY = 86400
PAGE = 20  # how many points one read of the series asks for


def haversine_km(lat1, lon1, lat2, lon2):
    """The great-circle distance in km between two points in degrees."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 2 * R_KM * math.asin(math.sqrt(min(1.0, a)))  # rounding can push a a hair over 1


def _number(x):
    """x as a finite float, or None if it is not a plain finite number."""
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return None
    try:
        x = float(x)
    except OverflowError:
        return None
    return x if math.isfinite(x) else None


def _fix(value, acc_max_m):
    """(lat, lon, acc) of a stored point if it has a usable fix, else None. Absent accuracy counts as 0."""
    if not isinstance(value, dict):
        return None
    lat, lon = _number(value.get("lat")), _number(value.get("lon"))
    if lat is None or lon is None or not -90 <= lat <= 90 or not -180 <= lon <= 180:
        return None
    if "acc" not in value:
        return lat, lon, 0.0
    acc = _number(value["acc"])
    if acc is None or not 0 <= acc <= acc_max_m:
        return None
    return lat, lon, acc


def _newest_usable_before(series, t, acc_max_m):
    """(time, fix) of the newest usable fix strictly before t, or None."""
    while True:
        page = series.before(t, PAGE)
        for at, value in page:
            fix = _fix(value, acc_max_m)
            if fix:
                return at, fix
        if len(page) < PAGE:
            return None
        t = page[-1][0]


def _oldest_usable_from(series, t, acc_max_m):
    """(time, fix) of the oldest usable fix at or after t, or None."""
    while True:
        page = series.after(t, PAGE)
        for at, value in page:
            fix = _fix(value, acc_max_m)
            if fix:
                return at, fix
        if len(page) < PAGE:
            return None
        t = page[-1][0] + 1


def _positive(name, x):
    x = _number(x)
    if x is None or x <= 0:
        raise ValueError(f"{name} must be a number above 0")


class KmMoved(Transform):
    name = "km_moved"
    arity = 1
    trigger = "day"
    defaults = {"tz": "UTC", "acc_max_m": 100, "quiet_days": 3, "min_move_m": 20}

    def validate(self, params):
        out = super().validate(params)
        _positive("acc_max_m", out["acc_max_m"])
        _positive("quiet_days", out["quiet_days"])
        move = _number(out["min_move_m"])
        if move is None or move < 0:
            raise ValueError("min_move_m must be a number from 0")
        return out

    def window(self, win, inputs, params):
        series = inputs[0]
        acc_max, quiet, min_move = params["acc_max_m"], params["quiet_days"] * DAY, params["min_move_m"]
        points = series.points(win.start, win.end)
        fixes = [(t, _fix(value, acc_max)) for t, value in points]
        fixes = [(t, fix) for t, fix in fixes if fix]
        before = _newest_usable_before(series, win.start, acc_max)
        if not points:  # a day with points none of which is usable is not silent: it walks, and has no value
            return self._silent(win, series, before, quiet, acc_max)
        anchor, last_seen = (before[1], before[0]) if before else (None, None)
        total, known = 0.0, False
        for t, fix in fixes:
            if anchor is None:  # no earlier fix: the first one starts the track
                anchor, last_seen = fix, t
                continue
            km = haversine_km(anchor[0], anchor[1], fix[0], fix[1])
            if km * 1000 <= max(anchor[2], fix[2], min_move):
                known = True  # jitter: the anchor stays
            else:
                if t - last_seen <= quiet:
                    total += km
                    known = True
                anchor = fix
            last_seen = t
        return round(total, 3) if known else None

    @staticmethod
    def _silent(win, series, before, quiet, acc_max):
        """A day with no point: rest (0.0) if the phone was last seen, and next seen, within `quiet`."""
        if before is None:
            return None
        later = _oldest_usable_from(series, win.end, acc_max)
        if later:
            return 0.0 if later[0] - before[0] <= quiet else None
        return None if win.known_until - before[0] > quiet else WAIT
