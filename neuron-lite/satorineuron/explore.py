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
  an input alone: its values are kept, with no model and no prediction of it;
- the neuron tells central which inputs its models use, and central hands
  back, with its stream list, the inputs enough neurons reported for a stream:
  hints, which only decide what is read first.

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


def nextLook(key: str, listed, predicted, explored: dict, now: float, hinted=()):
    """The stream to look at now, or None when none is due.

    listed: the names on central's list. predicted: those this neuron
    predicts. explored: {name: {'next': when it is looked at again, 'seen':
    {piece: the values it held when taken}}}. hinted: the inputs central
    hints for the streams it predicts. A stream never looked at is due.
    First those it predicts, then the hinted, then the others, each in the
    neuron's own order."""
    names = order(key, listed)
    due = [name for name in names if now >= ((explored.get(name) or {}).get('next') or 0)]
    for first in (predicted, hinted):
        for name in due:
            if name in first:
                return name
    return due[0] if due else None


def hints(streams, predicted) -> set:
    """The inputs central hints for the streams this neuron predicts, from
    central's stream list ([{'name': ..., 'inputs': [...]}, ...]; an older
    central names none)."""
    return {name for stream in streams or () if isinstance(stream, dict) and stream.get('name') in predicted
            for name in stream.get('inputs') or () if isinstance(name, str)} - set(predicted)


def inUse(known: dict, predicted, reported: dict) -> dict:
    """{stream: [inputs]} as it stands now, to compare with what central was
    told. known: the streams this neuron predicts that have a model now,
    each with the inputs the model forecasts with ([] where it takes none).
    A stream it predicts that has no model yet (the first hour after a
    start) stays as reported: only a model that is there and takes no input
    takes a report back. One it no longer predicts is not in use."""
    before = reported.get('uses') or {}
    uses = {stream: inputs for stream, inputs in before.items() if stream in predicted and stream not in known}
    uses.update({stream: inputs for stream, inputs in known.items() if inputs})
    return uses


def toReport(uses: dict, reported: dict, now: float):
    """What to tell central now of the inputs this neuron's models use, as
    {stream: [inputs]} (an empty list: none any more), or None for nothing.

    uses: {stream: [inputs]} now. reported: {'uses': what central last took,
    'again': when all of it is said again, 'next': no call before this}.
    A change is told when it happens; what is still in use is told again
    every AGAIN_AFTER, since central counts a report for two weeks."""
    if now < (reported.get('next') or 0):
        return None
    before = reported.get('uses') or {}
    changed = {stream: uses.get(stream, []) for stream in {*uses, *before}
               if uses.get(stream, []) != before.get(stream, [])}
    if uses and now >= (reported.get('again') or 0):
        return dict(uses, **changed)
    return changed or None


def reportNoted(reported: dict, uses: dict, taken: bool, now: float) -> None:
    """Writes into `reported` how a report went: central took it, or did not
    (central down, or an older central that does not know the call), which
    is tried again after SOON."""
    if taken:
        reported.update(uses={stream: list(inputs) for stream, inputs in uses.items() if inputs},
                        again=now + AGAIN_AFTER, next=0)
    else:
        reported['next'] = now + SOON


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
