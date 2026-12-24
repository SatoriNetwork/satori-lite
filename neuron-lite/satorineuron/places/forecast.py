"""Where a person will be, by hour, from their visits.

The history is a place for each local hour. The chance of a place at an hour starts from every day before and from how
often the person was still, at that hour, where they had been when asked; then come the days that were where they are now
when asked, those of them of the same kind (weekday or weekend), and those of the same weekday, each group blended with
the one before it as its prior (hierarchical Dirichlet smoothing, a first order Markov step): what few days say leans on
what many do. A nearer day weighs more.

The numbers are from GeoLife (60 people who carried a logger every day): the forecast of a day, made at its midnight, has
55 % of the hours right, where the place of a day before is right in 34 % and the place at midnight in 48 %; the visits
it says at 78 % come true 74 % of the time.
"""
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from ..derived.windows import hours
from .visits import QUIET_S, Visit

OUT = -1             # no place held most of the hour: on the road, or between places
READ_DAYS = 182      # how far back it reads: an older day would weigh under 2 %
HALF_LIFE_DAYS = 28
PRIOR = 4            # how many days a group's prior is worth
SAID = 0.5           # a visit less likely than this is not said
SKILL_DAYS = 28

Hours = Dict[date, Dict[int, int]]  # {local date: {hour: place, or OUT}}


@dataclass(frozen=True)
class Expected:
    place: int
    start: int  # UTC seconds, on a whole local hour
    end: int
    chance: float


@dataclass(frozen=True)
class Skill:
    right: float      # the share of hours the forecast of the midnight before had right
    yesterday: float  # and of those where they were a day before
    week: Optional[float]  # and, of the hours that have one, where they were a week before; None while none has
    hours: int


def _spans(visits, now):
    """[(start, end, place or OUT)] end to end but for the silences too long to know anything of."""
    spans = []
    for v in visits:
        if spans and 0 < v.start - spans[-1][1] <= QUIET_S:
            spans.append((spans[-1][1], v.start, OUT))
        spans.append((v.start, now if v.end is None else v.end, v.place))
    if spans and 0 < now - spans[-1][1] <= QUIET_S:
        spans.append((spans[-1][1], now, OUT))
    return spans


def by_hour(visits: List[Visit], now: int, tz: str) -> Hours:
    """The place that held most of each hour already over, in the last READ_DAYS; an hour nobody knows is not in it."""
    spans, seen, i = _spans(visits, now), {}, 0
    if not spans:
        return seen
    zone = ZoneInfo(tz)
    today = datetime.fromtimestamp(now, zone).date()
    day = max(datetime.fromtimestamp(spans[0][0], zone).date(), today - timedelta(days=READ_DAYS))
    while day <= today:
        for hour, start, end in hours(day, tz):
            if end > now:
                break
            while i < len(spans) and spans[i][1] <= start:
                i += 1
            held = defaultdict(int)
            for a, b, place in spans[i:]:
                if a >= end:
                    break
                held[place] += min(b, end) - max(a, start)
            most = max(held, key=held.get, default=OUT)
            if held[most] * 2 > end - start:
                seen.setdefault(day, {})[hour] = most
            elif sum(held.values()) == end - start:
                seen.setdefault(day, {})[hour] = OUT
        day += timedelta(days=1)
    return seen


def _count(days, hour):
    """{place: weight} at `hour` over [(that day's hours, its weight)]."""
    count = defaultdict(float)
    for held, w in days:
        if hour in held:
            count[held[hour]] += w
    return count


def _blend(prior, count):
    """The share of each place in `count`, with `prior`, itself such shares, worth PRIOR days."""
    total = sum(count.values()) + PRIOR
    return {place: (count.get(place, 0) + PRIOR * prior.get(place, 0)) / total for place in {**prior, **count}}


def chances(seen: Hours, day: date, at: Tuple[date, int, Optional[int]]) -> Dict[int, Dict[int, float]]:
    """{hour: {place or OUT: chance}} of `day` from the days before it, asked `at` a (date, hour) from the place they were
    then, or None if nobody knows. The chances of an hour sum to under 1: the rest is a place not seen at that hour."""
    asked, hour_asked, here = at
    past = [(d, held, 0.5 ** ((day - d).days / HALF_LIFE_DAYS), seen.get(d - (day - asked), {}).get(hour_asked))
            for d, held in seen.items() if d < day]
    every = [(held, w) for _, held, w, _ in past]
    # The same days as whether they were still where they had been when asked: True or False for each hour.
    still = [({hour: place == was for hour, place in held.items()}, w) for _, held, w, was in past if was not in (None, OUT)]
    alike = [(d, held, w) for d, held, w, was in past if here is None or was == here]
    kind = [(d, held, w) for d, held, w in alike if (d.weekday() < 5) == (day.weekday() < 5)]
    groups = [[(held, w) for _, held, w in days] for days in (alike, kind, [x for x in kind if x[0].weekday() == day.weekday()])]
    out = {}
    for hour in range(24):
        chance = {} if here is None else _blend({}, _count(every, hour))
        if here not in (None, OUT):
            usual = chance.pop(here, 0)
            stay = _blend({True: usual}, _count(still, hour))[True]
            chance = {place: c * (1 - stay) / (1 - usual) for place, c in chance.items()}
            chance[here] = stay
        for days in groups:
            chance = _blend(chance, _count(days, hour))
        if chance:
            out[hour] = chance
    return out


def _visits_of(chance, slots):
    """The hours whose place has a chance of SAID or more, each run of one place as one visit with its mean chance."""
    runs = []  # [place, start, end, [chances]]
    for hour, start, end in slots:
        place, c = max(chance.get(hour, {}).items(), key=lambda pc: pc[1], default=(OUT, 0))
        if place == OUT or c < SAID:
            continue
        if runs and runs[-1][0] == place and runs[-1][2] == start:
            runs[-1][2] = end
            runs[-1][3].append(c)
        else:
            runs.append([place, start, end, [c]])
    return [Expected(place, start, end, sum(c) / len(c)) for place, start, end, c in runs]


def left_today(now: int, tz: str) -> list:
    """The hours of today still to begin on the clocks of zone `tz`, [(hour, start, end)]: none from 23:00 on."""
    today = datetime.fromtimestamp(now, ZoneInfo(tz)).date()
    return [s for s in hours(today, tz) if s[1] > now]


def expect(visits: List[Visit], now: int, tz: str) -> Tuple[List[Expected], List[Expected]]:
    """The visits to expect in what is left of today after this hour, and tomorrow, on the clocks of zone `tz`."""
    spans, seen = _spans(visits, now), by_hour(visits, now, tz)
    here = datetime.fromtimestamp(now, ZoneInfo(tz))
    today, at = here.date(), (here.date(), here.hour, spans[-1][2] if spans and spans[-1][1] == now else None)
    tomorrow = today + timedelta(days=1)
    return (_visits_of(chances(seen, today, at), left_today(now, tz)),
            _visits_of(chances(seen, tomorrow, at), hours(tomorrow, tz)))


def skill(visits: List[Visit], now: int, tz: str) -> Optional[Skill]:
    """How the forecasts made at each midnight of the last SKILL_DAYS whole days did, beside where they were at the same
    hour a day before and, the guess that knows a Monday from a Sunday, a week before; None while there is no hour to
    compare."""
    seen = by_hour(visits, now, tz)
    today = datetime.fromtimestamp(now, ZoneInfo(tz)).date()
    right = yesterday = n = week = weeks = 0
    for day in (today - timedelta(days=d) for d in range(SKILL_DAYS, 0, -1)):
        eve = day - timedelta(days=1)
        before, week_before = seen.get(eve, {}), seen.get(day - timedelta(days=7), {})
        chance = chances(seen, day, (eve, 23, before.get(23)))
        for hour, place in seen.get(day, {}).items():
            if hour in before:
                n += 1
                right += max(chance[hour], key=chance[hour].get) == place
                yesterday += before[hour] == place
                if hour in week_before:
                    weeks += 1
                    week += week_before[hour] == place
    return Skill(right / n, yesterday / n, week / weeks if weeks else None, n) if n else None
