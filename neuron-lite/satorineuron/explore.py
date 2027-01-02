"""Exploring central's other streams as inputs.

A neuron predicts some of central's streams and receives only those over the
relays. A model may also take other streams as inputs (the engine's
NeighboursAdapter), so the neuron gets to know the rest of central's list:

- it reads their past from the relays it holds, one stream at a time and
  slowly, and keeps it in the engine's store (and the past of the streams it
  predicts). The streams' publisher stores that past there as an index and
  pieces it signs (satorilib KIND_STREAM_HISTORY), so central is not asked.
  With no stream due, the one looked at longest ago is looked at again, so
  where the list is short what is held is at most about a day old;
- the engine's search tries them as inputs of each stream it predicts;
- a stream that a model in use takes as an input is followed on the relays as
  an input alone: its values are kept, with no model and no prediction of it;
- the neuron tells central which inputs its models use, and central hands
  back, with its stream list, the inputs neurons reported for a stream, each
  with a score: hints, which only decide what is read first. A score under 0
  (an input whose users did worse than the others, by central's own record)
  puts a stream last in the reading; it is still read and still searched;
- a stream on the list may name `sources`: outside forecasts of it, each
  published as a stream of its own under a key of its own. One of a stream
  this neuron predicts is an input like the others, read before the hinted:
  the engine's search says whether it is used. Not predicted, nor told to
  central.

Only the rules are here; start.py does the reading and the following.
"""

import bisect
import hashlib
import math

EXPLORE_EVERY = 600.0               # seconds between looks at a stream: the pace of the whole network's reading of history
AGAIN_AFTER = 7 * 86400.0           # a stream is looked at again this long after a look that took all there was
SOON = 86400.0                      # and this long after one that found no history of it, or not all of it;
                                    # with no stream due, one is looked at again once its last look is this old
PIECES_A_LOOK = 20                  # pieces a look asks for: one request to a relay
PROFILE_TOLD = 13                   # the streams of a stream's correlation profile told to central, the strongest
KEEP_FOLLOWING = 7 * 86400.0        # an input stays followed this long after a model last used it
SAME_VALUE = 30.0                   # central's time of a value and the publisher's own may be seconds apart: one value


def order(key: str, names) -> list:
    """The names in this neuron's own order, its key's, so the network's looks
    spread over central's streams."""
    return sorted(names, key=lambda name: hashlib.sha256(
        f'explore-stream|{key}|{name}'.encode()).digest())


def nextLook(key: str, listed, predicted, explored: dict, now: float, hinted=(), scores=None):
    """The stream to look at now, or None for none.

    listed: the names on central's list. predicted: those this neuron
    predicts. explored: {name: {'next': when it is due again, 'looked': when
    it was last looked at, 'seen': {piece: the values it held when taken},
    'used': when a model last took it as an input}}. hinted: central's
    hints, the nearest first (`hints`). scores: {name: the score central
    gives it as an input of this neuron's streams} (`scores`). A stream
    never looked at is due. Of the due: first those it predicts, then the
    inputs its models use, then the hinted, the highest score first, then
    the others, those with a score under 0 last (also one hinted a step
    further); each in the neuron's own order where nothing else tells them
    apart.
    With none due: the one looked at longest ago, once that is SOON ago. A
    look then costs a relay the index and the piece that grew, and a short
    list is kept about a day fresh, where a long one is still being read."""
    names = order(key, listed)
    due = [name for name in names if now >= ((explored.get(name) or {}).get('next') or 0)]
    scores = scores or {}
    for first in (predicted, followed(explored, predicted, now)):
        for name in due:
            if name in first:
                return name
    for first in hinted:
        of = [name for name in due if name in first and scores.get(name, 0.0) >= 0]    # one under 0 is no hint
        if of:
            return max(of, key=lambda name: scores.get(name, 0.0))      # the first of the highest
    if due:
        return min(due, key=lambda name: scores.get(name, 0.0) < 0)     # the first with no score under 0

    def looked(name: str) -> float:
        return (explored.get(name) or {}).get('looked') or 0
    oldest = min(names, key=looked, default=None)
    return oldest if oldest is not None and now - looked(oldest) >= SOON else None


def sources(streams) -> dict:
    """{source: (the key that signs it, the stream it is of)} from central's
    stream list. One that bears the name of a stream on the list is none."""
    listed = {stream.get('name') for stream in streams or () if isinstance(stream, dict)}
    found = {}
    for stream in streams or ():
        given = stream.get('sources') if isinstance(stream, dict) else None
        for source in given if isinstance(given, list) else ():
            name, key = (source.get('name'), source.get('key')) if isinstance(source, dict) else (None, None)
            if isinstance(name, str) and isinstance(key, str) and name and key and name not in listed:
                found.setdefault(name, (key, stream.get('name')))
    return found


def hints(streams, predicted) -> tuple:
    """Central's hints for this neuron, from the whole of its stream list
    ([{'name': ..., 'inputs': [...]}, ...]; an older central names none),
    the nearest first: (the inputs hinted for the streams it predicts, the
    streams one step further: the inputs hinted for those inputs, and the
    streams hinted to take one of its streams as an input)."""
    mine = set(predicted)
    inputs = {stream['name']: {name for name in stream.get('inputs') or () if isinstance(name, str)}
              for stream in streams or () if isinstance(stream, dict) and isinstance(stream.get('name'), str)}
    near = {name for stream in mine for name in inputs.get(stream, ())} - mine
    further = ({name for stream in near for name in inputs.get(stream, ())}
               | {stream for stream, takes in inputs.items() if takes & mine}) - mine - near
    return near, further


def scores(streams, predicted) -> dict:
    """{input: its score} from central's stream list, for the streams this
    neuron predicts: each stream's `input_scores` ({input: {'score': ...}});
    where several of its streams name one input, the highest. An older
    central tells none."""
    mine, told = set(predicted), {}
    for stream in streams or ():
        if not isinstance(stream, dict) or stream.get('name') not in mine:
            continue
        given = stream.get('input_scores')
        for name, said in (given.items() if isinstance(given, dict) else ()):
            score = said.get('score') if isinstance(said, dict) else None
            if (isinstance(name, str) and isinstance(score, (int, float)) and not isinstance(score, bool)
                    and math.isfinite(score)):
                told[name] = max(told.get(name, -math.inf), float(score))
    return told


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


def toReport(uses: dict, reported: dict, now: float, profiled=()):
    """What to tell central now of the inputs this neuron's models use, as
    {stream: [inputs]} (an empty list: none any more), or None for nothing.

    uses: {stream: [inputs]} now. reported: {'uses': what central last took,
    'again': when all of it is said again, 'next': no call before this,
    'profiled': {stream: when its profile is said again}}.
    A change is told when it happens; what is still in use is told again
    every AGAIN_AFTER, since central counts a report for two weeks.
    profiled: the streams with a correlation profile to tell, which goes
    with whatever is said of its stream: one not told in the last
    AGAIN_AFTER is said, with the inputs its model uses (often none)."""
    if now < (reported.get('next') or 0):
        return None
    before = reported.get('uses') or {}
    report = {stream: uses.get(stream, []) for stream in {*uses, *before}
              if uses.get(stream, []) != before.get(stream, [])}
    if uses and now >= (reported.get('again') or 0):
        report = dict(uses, **report)
    again = reported.get('profiled') or {}
    report.update({stream: uses.get(stream, []) for stream in profiled
                   if stream not in report and now >= (again.get(stream) or 0)})
    return report or None


def reportNoted(reported: dict, uses: dict, taken: bool, now: float, profiled=()) -> None:
    """Writes into `reported` how a report went: central took it, or did not
    (central down, or an older central that does not know the call), which
    is tried again after SOON. profiled: the streams whose profile went
    with it."""
    if taken:
        again = {stream: when for stream, when in (reported.get('profiled') or {}).items() if when > now}
        again.update({stream: now + AGAIN_AFTER for stream in profiled})
        reported.update(uses={stream: list(inputs) for stream, inputs in uses.items() if inputs},
                        again=now + AGAIN_AFTER, next=0)
        reported.pop('profiled', None)
        if again:
            reported['profiled'] = again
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
    entry['looked'] = now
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
