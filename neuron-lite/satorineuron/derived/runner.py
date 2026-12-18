"""The runner: the windows of one derived stream that are due, computed and published in order.

State is the row's `cursor` alone, the UTC end of the last window looked at, so nothing is lost by a restart. A window
is identified by its end, which is the `round` its value is saved under, so a window is never written twice.
"""
from . import get, validate
from .base import WAIT, Window
from .series import DbSeries
from .windows import next_boundary

GRACE = 3 * 3600  # a window is due this long after it ends, so the points a phone posts when it lands are in


def _first_point(db, inputs):
    """The earliest observed_at in any input, or None."""
    firsts = [at for i in inputs for at, _ in db.observed_range(i["stream_name"], i["provider_pubkey"], limit=1)]
    return min(firsts) if firsts else None


def _start(db, row, tz):
    """Where the next window of `row` begins: its cursor, else the first whole day after its first point (the first day
    is partial: its number would be wrong, and cannot be amended). None while there is no point."""
    if row["cursor"] is not None:
        return row["cursor"]
    first = _first_point(db, row["inputs"])
    return None if first is None else next_boundary(first, tz)


def next_due(db, stream_name, grace=GRACE):
    """The UTC second at which the next window of `stream_name` is due (the end of the window plus `grace`, the test
    `run_pass` makes), or None for a stream with no points yet, one that was removed and one that is unknown."""
    row = db.get_derived(stream_name)
    if row is None or not row["active"]:
        return None
    tz = validate(row["transform"], len(row["inputs"]), row["params"])["tz"]
    start = _start(db, row, tz)
    return None if start is None else next_boundary(start, tz) + grace


def rules(db, stream_name):
    """How the windows of `stream_name` are made, for the page that tells a person what a value is of and when one is
    due: {'unit': the transform's trigger ('day'), 'tz': the zone its windows are cut in, 'grace': GRACE, how long after
    a window ends it is made}. None for a stream that is not derived. A removed stream has them too: its values stay."""
    row = db.get_derived(stream_name)
    if row is None:
        return None
    params = validate(row["transform"], len(row["inputs"]), row["params"])
    return {"unit": get(row["transform"]).trigger, "tz": params["tz"], "grace": GRACE}


def run_pass(db, stream_name, now, publish, pubkey, grace=GRACE):
    """Look at every window of `stream_name` due at `now` (its end + `grace` has passed), in order from the cursor, and
    publish the values. Returns how many windows it went past (looked at and final).

    `publish(stream_name, value, *, timestamp, round_num, predict)` is the neuron's private publish path: it saves the
    value dated `timestamp` (the window's end) under `round_num`, and forecasts only if `predict`. It may return
    anything: the saved round is the proof it took, since the real path returns 0 for a private stream and for one it
    does not know alike.

    All the due windows are computed before one is published: only the last value is predicted (a week back costs one
    forecast), and a transform that raises then changes nothing. A window with no value is final and moves the cursor;
    WAIT stops the pass before it (later points could change it), and so does a publish that saved nothing."""
    row = db.get_derived(stream_name)
    if row is None or not row["active"]:
        return 0
    transform = get(row["transform"])
    params = validate(row["transform"], len(row["inputs"]), row["params"])
    tz = params["tz"]
    inputs = [DbSeries(db, i["stream_name"], i["provider_pubkey"]) for i in row["inputs"]]
    start = _start(db, row, tz)
    if start is None:
        return 0

    windows = []  # (window, number or None)
    while True:
        end = next_boundary(start, tz)
        if end + grace > now:
            break
        win = Window(start, end, tz, now - grace)
        number = transform.window(win, inputs, params)
        if number is WAIT:
            break
        windows.append((win, number))
        start = end

    last_valued = max((n for n, (_, number) in enumerate(windows) if number is not None), default=None)
    passed = 0
    for n, (win, number) in enumerate(windows):
        # A round already saved (a crash between the save and the cursor) is not published again: seq is not bumped.
        if number is not None and not db.has_round(stream_name, pubkey, win.end):
            publish(stream_name, number, timestamp=win.end, round_num=win.end, predict=n == last_valued)
            if not db.has_round(stream_name, pubkey, win.end):
                break
        db.set_derived_cursor(stream_name, win.end)
        passed += 1
    return passed
