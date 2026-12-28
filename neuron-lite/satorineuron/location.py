"""A phone's location points as every reader of them takes them: a usable fix, and the distance between two."""
import math

R_KM = 6371.0088  # the mean earth radius


def haversine_km(lat1, lon1, lat2, lon2):
    """The great-circle distance in km between two points in degrees."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 2 * R_KM * math.asin(math.sqrt(min(1.0, a)))  # rounding can push a a hair over 1


def number(x):
    """x as a finite float, or None if it is not a plain finite number."""
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return None
    try:
        x = float(x)
    except OverflowError:
        return None
    return x if math.isfinite(x) else None


def fix(value, acc_max_m):
    """(lat, lon, acc) of a stored point if it has a usable fix, else None. Absent accuracy counts as 0."""
    if not isinstance(value, dict):
        return None
    lat, lon = number(value.get("lat")), number(value.get("lon"))
    if lat is None or lon is None or not -90 <= lat <= 90 or not -180 <= lon <= 180:
        return None
    if "acc" not in value:
        return lat, lon, 0.0
    acc = number(value["acc"])
    if acc is None or not 0 <= acc <= acc_max_m:
        return None
    return lat, lon, acc
