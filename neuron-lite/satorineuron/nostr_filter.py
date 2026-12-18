"""NIP-01 filters, as the app's src/nostr/filter.js reads them (the neuron's direct links answer a follower's REQ from the events
they keep, and must say yes and no as a relay does): `matches(filter, event)` and `select(filters, events)`, in the JavaScript's
way of counting a number, a list and a tag, which the helpers here say (a bool is no number, an integral float is as good as an
int, a list that holds a list or a dict never equals anything). Pure: no state, no I/O. The parity fixture is
tests/fixtures/direct_filter.json, the app's own cases."""
import math


# --- JavaScript's numbers and lists, as filter.js and direct.js read them --------------------------------------------------

def isNumber(x):
    """A number as JSON has one: a bool is not (Python's True is 1), and an integral float is as good as an int."""
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def isFinite(x):
    return isNumber(x) and (isinstance(x, int) or math.isfinite(x))


def _isInteger(x):
    """A limit's shape: past 2**53 it is no safe integer in JavaScript, but `select` keeps no more than `max` of it either way."""
    return isFinite(x) and x == int(x)


def isTag(t):
    return isinstance(t, list) and len(t) > 0


def tag(e, name):
    """The value of the event's first tag of that name (None when there is none, or it has no value)."""
    for t in e['tags']:
        if isTag(t) and t[0] == name:
            return t[1] if len(t) > 1 else None
    return None


# --- the filter (src/nostr/filter.js) ---------------------------------------------------------------------------------------

def _key(x):
    """What filter.js's `includes` takes for equal (1 is not True, 2 is 2.0, "1" is not 1), as a key a set can hold: a string is itself,
    a number and a bool are tagged, None is its own; a NaN equals nothing, and a list or a dict (equal only to itself) is no key: None."""
    if isinstance(x, bool):
        return ('bool', x)
    if isNumber(x):
        return ('number', x) if x == x else None
    if isinstance(x, str):
        return x
    return ('none',) if x is None else None


def _keys(items):
    return {k for k in map(_key, items) if k is not None}


def _compile(f):
    """The filter as a function of an event: its lists are sets, made once, so that a filter costs an event the length of its tags and
    not of its lists (a REQ of 10000 ids over 1000 events took 8 s as lists). The answer is a list's `includes`, as the app's filter.js has it."""
    if not isinstance(f, dict):
        return lambda e: False
    ids, authors, kinds = (_keys(f[k]) if isinstance(f.get(k), list) else None for k in ('ids', 'authors', 'kinds'))
    since = f['since'] if isFinite(f.get('since')) else None
    until = f['until'] if isFinite(f.get('until')) else None
    wanted = [(k[1], _keys(want)) for k, want in f.items() if isinstance(k, str) and len(k) == 2 and k[0] == '#' and isinstance(want, list)]

    def test(e):
        if ids is not None and _key(e.get('id')) not in ids:
            return False
        if authors is not None and _key(e.get('pubkey')) not in authors:
            return False
        if kinds is not None and _key(e.get('kind')) not in kinds:
            return False
        if since is not None and e['created_at'] < since:
            return False
        if until is not None and e['created_at'] > until:
            return False
        tags = e.get('tags') if isinstance(e.get('tags'), list) else []
        return all(any(isTag(t) and len(t) > 1 and t[0] == name and _key(t[1]) in values for t in tags) for name, values in wanted)
    return test


def matches(f, e):
    """A NIP-01 filter against an event, as a relay reads it: ids, authors, kinds, since, until and "#x" tag lists, each field
    AND-ed."""
    return _compile(f)(e)


def select(filters, events, max=500):
    """The events any filter takes (a REQ's filters are OR-ed), newest first, a tie in the order the events came, each filter's
    `limit` kept (a filter without a usable limit, or past `max`, gets `max`). The events and the filters are left as they are."""
    out = {}
    for f in filters:
        test = _compile(f)
        hit = sorted((e for e in events if test(e)), key=lambda e: e['created_at'], reverse=True)
        limit = f['limit'] if isinstance(f, dict) and _isInteger(f.get('limit')) and f['limit'] >= 0 else max
        for e in hit[:int(min(limit, max))]:
            out[e['id']] = e
    return sorted(out.values(), key=lambda e: e['created_at'], reverse=True)
