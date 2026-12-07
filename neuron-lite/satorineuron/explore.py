"""Exploring central's other streams as inputs.

A neuron predicts some of central's streams and receives only those over the
relays. A model may also take other streams as inputs (the engine's
NeighboursAdapter), so the neuron gets to know the rest of central's list:

- it reads their past from the relays it holds, one stream at a time and
  slowly, and keeps it in the engine's store (and the past of the streams it
  predicts). The streams' publisher stores that past there as an index and
  pieces it signs (satorilib KIND_STREAM_HISTORY), so central is not asked;
- the engine's search tries them as inputs of each stream it predicts;
- a stream that a model in use takes as an input is followed on the relays as
  an input alone: its values are kept, with no model and no prediction of it.

Only the rules are here; start.py does the reading and the following.
"""

import bisect
import hashlib

EXPLORE_EVERY = 600.0               # seconds between looks at a stream: the pace of the whole network's reading of history
AGAIN_AFTER = 7 * 86400.0           # a stream is looked at again this long after a look that took all there was
SOON = 86400.0                      # and this long after one that found no history of it, or not all of it
PIECES_A_LOOK = 20                  # pieces a look asks for: one request to a relay
KEEP_FOLLOWING = 7 * 86400.0        # an input stays followed this long after a model last used it
SAME_VALUE = 30.0                   # central's time of a value and the publisher's own may be seconds apart: one value


def order(key: str, names) -> list:
    """The names in this neuron's own order, its key's, so the network's looks
    spread over central's streams."""
    return sorted(names, key=lambda name: hashlib.sha256(
        f'explore-stream|{key}|{name}'.encode()).digest())


def nextLook(key: str, listed, predicted, explored: dict, now: float):
    """The stream to look at now, or None when none is due.

    listed: the names on central's list. predicted: those this neuron
    predicts. explored: {name: {'next': when it is looked at again, 'seen':
    {piece: the values it held when taken}}}. A stream never looked at is
    due. First those it predicts, then the others, each in the neuron's own
    order."""
    names = order(key, listed)
    due = [name for name in names if now >= ((explored.get(name) or {}).get('next') or 0)]
    return next((name for name in due if name in predicted), due[0] if due else None)


def wanted(index: dict, seen: dict) -> list:
    """The pieces to ask a relay for: those of the stream's index ({piece: the
    values in it}) that do not hold what they held when last taken, the
    newest windows first, PIECES_A_LOOK at most."""
    def window(piece: str) -> int:
        number = piece.rsplit(':', 1)[-1]       # a piece is named stream:window seconds:window number
        return int(number) if number.isdigit() else -1
    return sorted((piece for piece, count in index.items() if seen.get(piece) != count),
                  key=lambda piece: (window(piece), piece), reverse=True)[:PIECES_A_LOOK]


def keep(rows, held: list) -> list:
    """Of the rows a look gave ([(epoch, value), ...]): those with no value
    held within SAME_VALUE of them (`held`: the store's epochs, sorted). So a
    value that came over a relay is not kept a second time at central's time
    of it, and a hole in what is held (hours the neuron was off) is filled."""
    new = []
    for epoch, value in rows:
        at = bisect.bisect_left(held, epoch)
        if all(abs(held[i] - epoch) > SAME_VALUE for i in (at - 1, at) if 0 <= i < len(held)):
            new.append((epoch, value))
    return new


def noted(explored: dict, name: str, index, taken: dict, now: float) -> None:
    """Writes into `explored` what a look gave. index: the stream's index as a
    held relay had it (None or empty: none had one). taken: {piece: the
    values in it} of the pieces received and kept."""
    entry = explored.setdefault(name, {})
    if not index:
        entry['next'] = now + SOON
        return
    seen = {piece: count for piece, count in {**(entry.get('seen') or {}), **taken}.items() if piece in index}
    entry['seen'] = seen
    entry['next'] = now + (AGAIN_AFTER if seen == index else SOON)


def followed(explored: dict, predicted, now: float) -> set:
    """The names followed on the relays as inputs alone: those a model used
    within KEEP_FOLLOWING, that this neuron does not predict."""
    return {name for name, entry in explored.items()
            if name not in predicted and now - (entry.get('used') or 0) < KEEP_FOLLOWING}
