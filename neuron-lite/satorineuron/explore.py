"""Exploring central's other streams as inputs.

A neuron predicts some of central's streams and receives only those over the
relays. A model may also take other streams as inputs (the engine's
NeighboursAdapter), so the neuron gets to know the rest of central's list:

- it asks central for their past, one call at a time and slowly, and keeps it
  in the engine's store (and the older past of the streams it predicts);
- the engine's search tries them as inputs of each stream it predicts;
- a stream that a model in use takes as an input is followed on the relays as
  an input alone: its values are kept, with no model and no prediction of it.

Only the rules are here; start.py does the asking and the following.
"""

import hashlib

EXPLORE_EVERY = 600.0               # seconds between calls to central: the pace of the whole network's exploring
PAGE = 1000                         # values a call asks for (central's most)
VALUES = 5000                       # values of a stream to reach: what the engine reads of one (INPUT_VALUES)
AGAIN_AFTER = 7 * 86400.0           # an explored stream is brought up to date, and a call that gave nothing is tried again, this often
KEEP_FOLLOWING = 7 * 86400.0        # an input stays followed this long after a model last used it
SAME_VALUE = 30.0                   # central's row of a value and the publisher's own may be seconds apart: one value


def order(key: str, names) -> list:
    """The names in this neuron's own order, its key's, so the network's calls
    spread over central's streams."""
    return sorted(names, key=lambda name: hashlib.sha256(
        f'explore-stream|{key}|{name}'.encode()).digest())


def nextCall(key: str, listed, predicted, held: dict, explored: dict, now: float):
    """The next call to central, as (stream name, what to ask for), or None
    when there is nothing to ask.

    listed: the names on central's list. predicted: those this neuron
    predicts (it receives their values). held: {name: (how many values the
    store holds, the oldest's time, the newest's time)}. explored: {name:
    {'at': when its newest values were last asked for, 'older': when a call
    for older values last gave none}}.

    What to ask for: 'newest' (a stream never asked for), 'older' (the values
    before the oldest held), 'since' (the values after the newest held). In
    this order:
    1. a predicted stream short of VALUES: older;
    2. another stream never asked for: newest;
    3. another stream not asked for in AGAIN_AFTER: since (newest when the
       store holds none of it);
    4. another stream short of VALUES: older.
    A call for older values that gave none is tried again after AGAIN_AFTER.
    """
    names = order(key, listed)
    count = lambda name: (held.get(name) or (0, None, None))[0]

    def older(name):
        last = (explored.get(name) or {}).get('older')
        return 0 < count(name) < VALUES and (last is None or now - last >= AGAIN_AFTER)

    for name in names:
        if name in predicted and older(name):
            return name, 'older'
    others = [name for name in names if name not in predicted]
    for name in others:
        if name not in explored:
            return name, 'newest'
    for name in others:
        if now - (explored[name].get('at') or 0) >= AGAIN_AFTER:
            return name, ('since' if count(name) > 0 else 'newest')
    for name in others:
        if older(name):
            return name, 'older'
    return None


def keep(rows, kind: str, oldest, newest) -> list:
    """Of the rows a call gave ([{'epoch': ...}, ...] or a frame's records):
    those that are new to the store. Older than the oldest held for 'older',
    newer than the newest held for 'since' and 'newest', with SAME_VALUE
    between, so central's row of a value the publisher already sent is not
    kept as a second value."""
    if kind == 'older' and oldest is not None:
        return [r for r in rows if r['epoch'] < oldest - SAME_VALUE]
    if newest is not None:
        return [r for r in rows if r['epoch'] > newest + SAME_VALUE]
    return list(rows)


def noted(explored: dict, name: str, kind: str, given: int, kept: int, now: float) -> None:
    """Writes into `explored` what a call that central answered gave: `given`
    rows, `kept` of them new to the store."""
    entry = explored.setdefault(name, {})
    if kind in ('newest', 'since'):
        entry['at'] = now
    if (kind == 'older' and kept == 0) or (kind == 'newest' and given < PAGE):
        entry['older'] = now        # central has no older values (or does not know the word): not asked again soon


def followed(explored: dict, predicted, now: float) -> set:
    """The names followed on the relays as inputs alone: those a model used
    within KEEP_FOLLOWING, that this neuron does not predict."""
    return {name for name, entry in explored.items()
            if name not in predicted and now - (entry.get('used') or 0) < KEEP_FOLLOWING}
