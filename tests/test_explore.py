"""Exploring central's other streams as inputs: the rules (satorineuron/explore.py) and the neuron's step
(StartupDag._networkExploreOnce and what it calls), against a fake self. A stream's past is read from the
relays, where its publisher keeps it as an index and pieces (satorilib KIND_STREAM_HISTORY)."""

import asyncio
import json
import types

import pandas as pd
import pytest

from satorilib.satori_nostr.models import pack_history, pack_history_index
from satorineuron import explore
from satorineuron.relay_ids import relay_stream_ids
from tests.neuron_start import start

StartupDag = start.StartupDag
KEY, PUBLISHER = 'a' * 64, 'central-pub'
NOW = 1_800_000_000.0
HOUR, DAY, WEEK = 3600.0, 86400.0, 7 * 86400.0
WIDTH = 500 * HOUR                  # the publisher's window of an hourly stream
LISTED = ['btc', 'eth', 'gold', 'silver']
SOURCE, SOURCE_KEY = 'ifs.btc.86400', 'source-pub'      # an outside forecast of btc, under a key of its own


def uuid(name):
    return relay_stream_ids(name, PUBLISHER)[0].uuid


def piece(name, epoch):
    return f'{name}:{int(WIDTH)}:{int(epoch // WIDTH)}'


# ── The rules ────────────────────────────────────────────────────────

class TestTheNextLook:

    def _next(self, predicted=('btc',), explored=None, now=NOW):
        return explore.nextLook(KEY, LISTED, set(predicted), explored or {}, now)

    def test_first_a_stream_it_predicts(self):
        assert self._next() == 'btc'
        assert self._next(predicted=('gold', 'silver')) == explore.order(KEY, ['gold', 'silver'])[0]

    def test_then_each_other_stream_in_the_neurons_own_order(self):
        others = explore.order(KEY, ['eth', 'gold', 'silver'])
        explored = {'btc': {'next': NOW + WEEK, 'looked': NOW}}
        for i, name in enumerate(others):
            assert self._next(explored=explored) == name
            explored[name] = {'next': NOW + WEEK, 'looked': NOW}
        assert self._next(explored=explored) is None
        assert explore.order('b' * 64, LISTED) != explore.order(KEY, LISTED)    # another neuron, another order

    def test_the_inputs_central_hints_for_its_streams_come_before_the_others(self):
        others = explore.order(KEY, ['eth', 'gold', 'silver'])
        last = others[-1]
        explored = {'btc': {'next': NOW + WEEK}}
        assert self._next(explored=explored) == others[0]
        assert explore.nextLook(KEY, LISTED, {'btc'}, explored, NOW, hinted=[{last}]) == last
        assert explore.nextLook(KEY, LISTED, {'btc'}, {}, NOW, hinted=[{last}]) == 'btc'      # its own streams still first
        explored[last] = {'next': NOW + WEEK}                                               # a hinted one not due
        assert explore.nextLook(KEY, LISTED, {'btc'}, explored, NOW, hinted=[{last}]) == others[0]

    def test_the_hints_are_those_of_the_streams_it_predicts(self):
        streams = [{'name': 'btc', 'cadence_seconds': 3600, 'games': [], 'inputs': ['gold', 'eth', 'btc']},
                   {'name': 'eth', 'inputs': ['silver']}, {'name': 'gold'}, 'not a stream', {'name': 'silver', 'inputs': None}]
        assert explore.hints(streams, {'btc'})[0] == {'gold', 'eth'}
        assert explore.hints(streams, {'btc', 'eth'})[0] == {'gold', 'silver'}  # one it predicts is read anyway
        assert explore.hints(streams, {'silver'}) == (set(), {'eth'}) and explore.hints(None, {'btc'}) == (set(), set())

    def test_then_the_hints_one_step_further(self):
        streams = [{'name': 'btc', 'inputs': ['gold']}, {'name': 'gold', 'inputs': ['oil', 'btc', 'rain']},
                   {'name': 'wheat', 'inputs': ['btc', 'rain']}, {'name': 'rain', 'inputs': ['sun']}, {'name': 'oil'}]
        # gold is hinted for btc; oil and rain are gold's inputs, wheat takes btc as an input. Not sun: two steps.
        assert explore.hints(streams, {'btc'}) == ({'gold'}, {'oil', 'rain', 'wheat'})
        assert explore.hints(streams, {'btc', 'oil'}) == ({'gold'}, {'rain', 'wheat'})
        listed = ['btc', 'gold', 'oil', 'rain', 'wheat', 'sun', 'tin']
        explored, looks = {}, []
        for _ in listed:
            looks.append(explore.nextLook(KEY, listed, {'btc'}, explored, NOW, explore.hints(streams, {'btc'})))
            explored[looks[-1]] = {'next': NOW + WEEK}
        assert looks[:2] == ['btc', 'gold'] and set(looks[2:5]) == {'oil', 'rain', 'wheat'}
        assert looks[2:5] == explore.order(KEY, ['oil', 'rain', 'wheat']) and looks[5:] == explore.order(KEY, ['sun', 'tin'])

    def test_of_the_hinted_the_highest_score_is_read_first(self):
        """Central tells each hint's score (`input_scores`). Of the hinted streams that are due, the one with the
        highest score is read first; where no score is told, or two are level, the neuron's own order stands."""
        streams = [{'name': 'btc', 'inputs': ['eth', 'gold', 'silver'],
                    'input_scores': {'eth': {'score': 0.1}, 'gold': {'score': 0.4, 'lead': 2, 'sign': -1}, 'silver': {'score': 0.25}}}]
        assert explore.scores(streams, {'btc'}) == {'eth': 0.1, 'gold': 0.4, 'silver': 0.25}
        explored, looks = {'btc': {'next': NOW + WEEK}}, []
        for _ in range(3):
            looks.append(explore.nextLook(KEY, LISTED, {'btc'}, explored, NOW, explore.hints(streams, {'btc'}),
                                          explore.scores(streams, {'btc'})))
            explored[looks[-1]] = {'next': NOW + WEEK}
        assert looks == ['gold', 'silver', 'eth']
        # An older central names the hints and no score: the neuron's own order, as before.
        older = [{'name': 'btc', 'inputs': ['eth', 'gold', 'silver']}]
        assert explore.scores(older, {'btc'}) == {}
        explored = {'btc': {'next': NOW + WEEK}}
        assert explore.nextLook(KEY, LISTED, {'btc'}, explored, NOW, explore.hints(older, {'btc'}),
                                explore.scores(older, {'btc'})) == explore.order(KEY, ['eth', 'gold', 'silver'])[0]

    def test_a_score_is_the_highest_any_of_its_streams_gives_and_only_a_number_counts(self):
        streams = [{'name': 'btc', 'input_scores': {'gold': {'score': 0.1}, 'oil': {'score': -0.3}, 'tin': {'score': 'high'},
                                                    'rain': {'score': True}, 'sun': 0.9, 7: {'score': 0.5}, 'zinc': {'score': float('nan')}}},
                   {'name': 'eth', 'input_scores': {'gold': {'score': 0.6}, 'oil': {'score': -0.1}}},
                   {'name': 'wheat', 'input_scores': {'gold': {'score': 0.99}}}, 'not a stream', {'name': 'corn', 'input_scores': None}]
        assert explore.scores(streams, {'btc', 'eth', 'corn'}) == {'gold': 0.6, 'oil': -0.1}
        assert explore.scores(None, {'btc'}) == {}

    def test_a_stream_with_a_score_under_nothing_is_read_last_and_still_read(self):
        """An input that lost live (central's own record) is read after every other stream, never left out."""
        others = explore.order(KEY, ['eth', 'gold', 'silver'])
        first = others[0]
        explored, looks = {'btc': {'next': NOW + WEEK}}, []
        for _ in range(3):
            looks.append(explore.nextLook(KEY, LISTED, {'btc'}, explored, NOW, scores={first: -0.2}))
            explored[looks[-1]] = {'next': NOW + WEEK}
        assert looks == [others[1], others[2], first]
        # One it predicts, or one a model of its own uses, is read first whatever its score.
        assert explore.nextLook(KEY, LISTED, {'btc'}, {}, NOW, scores={'btc': -1.0}) == 'btc'
        explored = {'btc': {'next': NOW + WEEK}, first: {'used': NOW - HOUR}}
        assert explore.nextLook(KEY, LISTED, {'btc'}, explored, NOW, scores={first: -1.0}) == first

    def test_one_under_nothing_is_last_also_where_it_is_hinted_a_step_further(self):
        """Found on a real central (12-20): an input that lost for this neuron's stream was still an input hinted
        for one of its hints, and so was read before the streams no one hints."""
        streams = [{'name': 'btc', 'inputs': ['eth'], 'input_scores': {'eth': {'score': 0.3}, 'gold': {'score': -0.4}}},
                   {'name': 'eth', 'inputs': ['gold'], 'input_scores': {'gold': {'score': 0.2}}}]
        hinted, scores = explore.hints(streams, {'btc'}), explore.scores(streams, {'btc'})
        assert hinted == ({'eth'}, {'gold'}) and scores == {'eth': 0.3, 'gold': -0.4}
        explored, looks = {'btc': {'next': NOW + WEEK}}, []
        for _ in range(3):
            looks.append(explore.nextLook(KEY, LISTED, {'btc'}, explored, NOW, hinted, scores))
            explored[looks[-1]] = {'next': NOW + WEEK}
        assert looks == ['eth', 'silver', 'gold']

    def test_an_input_a_model_uses_comes_before_the_hinted(self):
        explored = {'btc': {'next': NOW + WEEK}, 'gold': {'used': NOW - HOUR}}
        assert explore.nextLook(KEY, LISTED, {'btc'}, explored, NOW, hinted=[{'eth', 'silver'}]) == 'gold'
        explored['gold']['used'] = NOW - WEEK                                   # no longer followed
        assert explore.nextLook(KEY, LISTED, {'btc'}, explored, NOW, hinted=[{'silver'}]) == 'silver'

    def test_with_none_due_the_one_looked_at_longest_ago_once_that_is_a_day(self):
        explored = {name: {'next': NOW + WEEK, 'looked': NOW} for name in LISTED}
        assert self._next(explored=explored, now=NOW + DAY - 1) is None
        explored['gold']['looked'] = NOW - HOUR
        explored['btc']['looked'] = NOW - 2 * HOUR                              # one it predicts as well
        assert self._next(explored=explored, now=NOW + DAY - 2 * HOUR) == 'btc'
        explored['btc']['looked'] = NOW + DAY - 2 * HOUR
        assert self._next(explored=explored, now=NOW + DAY - 2 * HOUR) is None  # gold: 23 hours ago
        assert self._next(explored=explored, now=NOW + DAY - HOUR) == 'gold'
        # A due stream comes first, so a long list is read on as before.
        explored['silver'] = {'next': NOW, 'looked': NOW}
        assert self._next(explored=explored, now=NOW + DAY - HOUR) == 'silver'
        # Looked at before the time of a look was noted: longest ago, in the neuron's own order.
        old = {name: {'next': NOW + WEEK} for name in LISTED}
        assert self._next(explored=old) == explore.order(KEY, LISTED)[0]

    def test_a_stream_is_due_when_its_time_has_come(self):
        explored = {name: {'next': NOW + WEEK, 'looked': NOW} for name in LISTED}
        explored['gold'] = {'next': NOW + HOUR, 'looked': NOW, 'used': NOW}
        assert self._next(explored=explored) is None
        assert self._next(explored=explored, now=NOW + HOUR) == 'gold'
        assert self._next(explored=explored, now=NOW + WEEK) == 'btc'
        assert self._next(explored={**explored, 'eth': {'used': NOW}}) == 'eth'     # never looked at: due


class TestWhatALookGave:

    def test_the_pieces_asked_for_are_those_that_changed_the_newest_first(self):
        index = {'btc:1800000:998': 500, 'btc:1800000:999': 500, 'btc:1800000:1000': 37}
        assert explore.wanted(index, {}) == ['btc:1800000:1000', 'btc:1800000:999', 'btc:1800000:998']
        assert explore.wanted({'a name of another kind': 1, 'btc:1800000:7': 2}, {}) == ['btc:1800000:7', 'a name of another kind']
        seen = {'btc:1800000:998': 500, 'btc:1800000:999': 500, 'btc:1800000:1000': 36}
        assert explore.wanted(index, seen) == ['btc:1800000:1000']
        assert explore.wanted(index, dict(index)) == []
        many = {f'btc:1800000:{n}': 500 for n in range(100, 140)}
        asked = explore.wanted(many, {})
        assert len(asked) == explore.PIECES_A_LOOK and asked[0] == 'btc:1800000:139'

    def test_only_what_is_new_to_the_store_is_kept(self):
        rows = [(NOW - 3 * HOUR, 1.0), (NOW - 2 * HOUR, 2.0), (NOW - HOUR, 3.0), (NOW, 4.0)]
        assert explore.keep(rows, []) == rows
        assert explore.keep(rows, [NOW - 3 * HOUR, NOW]) == rows[1:3]               # the hole between is filled
        assert explore.keep(rows, [r[0] for r in rows]) == []

    def test_a_value_held_at_the_publishers_time_is_not_kept_again_at_centrals(self):
        rows = [(NOW + 0.4, 1.0)]
        assert explore.keep(rows, [NOW]) == [] and explore.keep(rows, [NOW + 30.0]) == []
        assert explore.keep(rows, [NOW - 30.0]) == rows and explore.keep(rows, [NOW + 31.0]) == rows
        assert explore.keep(rows, [NOW - HOUR, NOW + HOUR]) == rows

    def test_what_is_noted(self):
        index = {'a': 500, 'b': 37}
        explored = {}
        explore.noted(explored, 'eth', None, {}, NOW)                   # no relay held has its history
        assert explored == {'eth': {'next': NOW + DAY, 'looked': NOW}}
        explore.noted(explored, 'eth', index, {'a': 500}, NOW)          # not all of it came
        assert explored['eth'] == {'next': NOW + DAY, 'looked': NOW, 'seen': {'a': 500}}
        explore.noted(explored, 'eth', index, {'b': 37}, NOW)           # now all of it
        assert explored['eth'] == {'next': NOW + WEEK, 'looked': NOW, 'seen': index}
        explore.noted(explored, 'eth', index, {}, NOW + WEEK)           # nothing changed: nothing asked, a week again
        assert explored['eth'] == {'next': NOW + 2 * WEEK, 'looked': NOW + WEEK, 'seen': index}
        explore.noted(explored, 'eth', {'b': 38, 'c': 1}, {'b': 38, 'c': 1}, NOW)   # a window left the index
        assert explored['eth']['seen'] == {'b': 38, 'c': 1}
        explore.noted(explored, 'eth', {'b': 38}, {'b': 30}, NOW)       # a piece older than its index: read again
        assert explored['eth'] == {'next': NOW + DAY, 'looked': NOW, 'seen': {'b': 30}}

    def test_what_is_in_use_now(self):
        told = {'uses': {'btc': ['gold'], 'eth': ['rain'], 'oil': ['wheat']}}
        predicted = {'btc', 'eth', 'silver'}
        # After a start no stream has a model yet: what was reported stands (but not of a stream it left).
        assert explore.inUse({}, predicted, told) == {'btc': ['gold'], 'eth': ['rain']}
        # btc's model is there and takes none any more; eth's is not there yet; silver's takes one.
        assert explore.inUse({'btc': [], 'silver': ['gold']}, predicted, told) == {'eth': ['rain'], 'silver': ['gold']}
        assert explore.inUse({'btc': ['oil']}, {'btc'}, {}) == {'btc': ['oil']}
        assert explore.inUse({'btc': []}, {'btc'}, {}) == {}

    def test_a_change_of_inputs_is_told_when_it_happens(self):
        assert explore.toReport({}, {}, NOW) is None                                # nothing in use, nothing said
        assert explore.toReport({'btc': ['gold']}, {}, NOW) == {'btc': ['gold']}
        told = {}
        explore.reportNoted(told, {'btc': ['gold']}, True, NOW)
        assert told == {'uses': {'btc': ['gold']}, 'again': NOW + WEEK, 'next': 0}
        assert explore.toReport({'btc': ['gold']}, told, NOW + HOUR) is None        # no change: not said again
        assert explore.toReport({'btc': ['gold', 'oil']}, told, NOW + HOUR) == {'btc': ['gold', 'oil']}
        assert explore.toReport({'btc': ['gold'], 'eth': ['rain']}, told, NOW + HOUR) == {'eth': ['rain']}
        assert explore.toReport({}, told, NOW + HOUR) == {'btc': []}                # the model gives it up
        assert explore.toReport({'eth': ['rain']}, told, NOW + HOUR) == {'btc': [], 'eth': ['rain']}

    def test_what_is_still_in_use_is_told_again_each_week(self):
        told = {'uses': {'btc': ['gold'], 'eth': ['rain']}, 'again': NOW + WEEK, 'next': 0}
        uses = {'btc': ['gold'], 'eth': ['rain']}
        assert explore.toReport(uses, told, NOW + WEEK - HOUR) is None
        assert explore.toReport(uses, told, NOW + WEEK) == uses
        assert explore.toReport({'btc': ['gold']}, told, NOW + WEEK) == {'btc': ['gold'], 'eth': []}
        explore.reportNoted(told, {}, True, NOW + WEEK)
        assert told['uses'] == {} and explore.toReport({}, told, NOW + 3 * WEEK) is None    # nothing in use: nothing said

    def test_a_stream_with_a_profile_is_told_once_and_again_each_week(self):
        """What goes with a stream (its correlation profile) is told though no model uses an input."""
        assert explore.toReport({}, {}, NOW, profiled={'btc'}) == {'btc': []}
        told = {}
        explore.reportNoted(told, {}, True, NOW, profiled={'btc'})
        assert explore.toReport({}, told, NOW + HOUR, profiled={'btc'}) is None
        assert explore.toReport({}, told, NOW + HOUR, profiled={'btc', 'eth'}) == {'eth': []}       # a new one
        assert explore.toReport({'btc': ['gold']}, told, NOW + HOUR, profiled={'btc'}) == {'btc': ['gold']}
        assert explore.toReport({}, told, NOW + WEEK, profiled={'btc'}) == {'btc': []}
        explore.reportNoted(told, {}, False, NOW + WEEK, profiled={'btc'})                           # central is down
        assert explore.toReport({}, told, NOW + WEEK + HOUR, profiled={'btc'}) is None
        assert explore.toReport({}, told, NOW + WEEK + DAY, profiled={'btc'}) == {'btc': []}
        # A profile that is gone says nothing, and what was noted of it does not stay for ever.
        explore.reportNoted(told, {}, True, NOW + 3 * WEEK, profiled={'eth'})
        assert set(told['profiled']) == {'eth'} and explore.toReport({}, told, NOW + 3 * WEEK, profiled=()) is None
        explore.reportNoted(told, {}, True, NOW + 5 * WEEK)
        assert 'profiled' not in told

    def test_a_report_central_did_not_take_is_tried_again_in_a_day(self):
        told = {'uses': {'btc': ['gold']}, 'again': NOW + WEEK, 'next': 0}
        explore.reportNoted(told, {'btc': ['oil']}, False, NOW)
        assert told == {'uses': {'btc': ['gold']}, 'again': NOW + WEEK, 'next': NOW + DAY}
        assert explore.toReport({'btc': ['oil']}, told, NOW + HOUR) is None
        assert explore.toReport({'btc': ['oil']}, told, NOW + DAY) == {'btc': ['oil']}

    def test_an_input_is_followed_for_a_week_after_a_model_last_used_it(self):
        explored = {'eth': {'used': NOW - HOUR}, 'gold': {'used': NOW - WEEK}, 'silver': {'next': NOW},
                    'btc': {'used': NOW}}
        assert explore.followed(explored, {'btc'}, NOW) == {'eth'}


# ── The neuron's step ────────────────────────────────────────────────

class Storage:
    def __init__(self):
        self.rows = {}      # uuid -> {epoch: value}

    def storeStreamData(self, uuid, df, provider='central'):
        mine = self.rows.setdefault(uuid, {})
        before = len(mine)
        for r in df.itertuples(index=False):
            mine.setdefault(float(r.epoch), float(r.value))
        return len(mine) - before

    def getStreamRowCount(self, uuid):
        return len(self.rows.get(uuid, {}))

    def getStreamData(self, uuid):
        mine = sorted(self.rows.get(uuid, {}).items())
        return pd.DataFrame({'value': [v for _, v in mine]}, index=pd.Index([e for e, _ in mine], name='ts'))


class Relays:
    """What the publisher keeps on the relays held: each stream's hourly values, `hours` of them up to NOW,
    as an index and pieces. `missing`: streams with no history there. `withheld`: pieces a relay does not send."""

    def __init__(self, hours=3000, missing=(), withheld=()):
        self.rows = {name: [(NOW - h * HOUR, float(h)) for h in range(hours)][::-1] for name in LISTED}
        self.missing, self.withheld, self.asked = set(missing), set(withheld), []

    def index(self, name):
        index = {}
        for epoch, _ in self.rows[name]:
            index[piece(name, epoch)] = index.get(piece(name, epoch), 0) + 1
        return index

    def of(self, publisher, name, seen):
        assert publisher == (SOURCE_KEY if name == SOURCE else PUBLISHER)
        if name in self.missing:
            self.asked.append((name, None))
            return None, {}
        index = self.index(name)
        ask = explore.wanted(index, seen)
        self.asked.append((name, ask))
        return index, {p: [r for r in self.rows[name] if piece(name, r[0]) == p] for p in ask if p not in self.withheld}


class Central:
    """Central's taking of the reports of inputs: what it was told, in order. `down`: it takes none."""

    def __init__(self):
        self.told, self.more, self.down = [], [], False

    def reportInputs(self, uses, more=None):
        self.told.append(uses)
        self.more.append(more)
        return None if self.down else uses


class Model:
    """A stream's model in the engine: what it forecasts with, and the rows it was given, which it stores
    as a real one does (`stores` False: one that fails to)."""

    def __init__(self, storage=None, stream='btc', uses=(), name=None, stores=True):
        self.extra = types.SimpleNamespace(neighbours=[uuid(n) for n in uses])
        self.name, self.given, self.storage, self.stream, self.stores = name, [], storage, stream, stores

    def forecastsWith(self):
        return self.name

    def ingestForRelay(self, frame):
        self.given.append(frame)
        if self.stores and self.storage is not None:
            self.storage.storeStreamData(uuid(self.stream), pd.DataFrame({
                'epoch': [t.timestamp() for t in frame['date_time']], 'value': frame['value'], 'id': frame['id']}))


@pytest.fixture
def neuron(monkeypatch):
    """A fake self for the step: central's streams come over relays, the engine is on Automatic."""
    class Adapter:
        pass
    Adapter.__name__ = 'NeighboursAdapter'
    engines = types.SimpleNamespace(
        NeighboursAdapter=Adapter, AUTO_EXTRAS=[Adapter], _getPreferredAdapterSetting=lambda: 'auto')
    import sys
    monkeypatch.setitem(sys.modules, 'satoriengine.veda', types.SimpleNamespace(engine=engines))
    monkeypatch.setitem(sys.modules, 'satoriengine.veda.engine', engines)
    fake = types.SimpleNamespace(now=NOW)
    monkeypatch.setattr(start.time, 'time', lambda: fake.now)
    storage = Storage()
    engine = types.SimpleNamespace(storage=storage, streamModels={}, inputs={})
    engine.holdInput = lambda u: engine.inputs.__setitem__(u, sorted(storage.rows.get(u, {}))) or len(engine.inputs[u])
    engine.dropInput = lambda u: engine.inputs.pop(u, None)
    meta = {}
    fake.__dict__.update(
        nostrPubkey=KEY, relays=Relays(), server=Central(), _networkExplored=None, _networkInputs=set(),
        _networkPlan={'publisher': PUBLISHER, 'streams': [{'name': n, 'cadence_seconds': 3600} for n in LISTED]},
        networkDB=types.SimpleNamespace(
            get_active=lambda: [{'stream_name': 'btc', 'provider_pubkey': PUBLISHER},
                                {'stream_name': 'eth', 'provider_pubkey': 'another'}],
            get_meta=meta.get, set_meta=meta.__setitem__),
        ensureEngine=lambda: engine, EXPLORE_META_KEY=StartupDag.EXPLORE_META_KEY,
        REPORTED_META_KEY=StartupDag.REPORTED_META_KEY,
        _numericObservationValue=StartupDag._numericObservationValue, _safeEpoch=StartupDag._safeEpoch)
    fake.overRelays = True
    fake._networkCentralsOverRelays = lambda: fake.overRelays
    fake._networkSetInputs = lambda names: StartupDag._networkSetInputs(fake, names)
    fake._networkReportInputs = lambda *a: StartupDag._networkReportInputs(fake, *a)
    fake._networkHistoryOf = lambda *a: fake.relays.of(*a)
    fake._networkExploreLook = lambda *a: StartupDag._networkExploreLook(fake, *a)
    fake.step = lambda: StartupDag._networkExploreOnce(fake)
    fake.engine, fake.storage, fake.meta, fake.engines = engine, storage, meta, engines
    return fake


def _hold(storage, name, rows):
    storage.storeStreamData(uuid(name), pd.DataFrame({
        'epoch': [e for e, _ in rows], 'value': [v for _, v in rows], 'id': 'x'}))


class TestTheNeuronsStep:

    def test_each_step_reads_one_stream_until_all_are_read(self, neuron):
        others = explore.order(KEY, ['eth', 'gold', 'silver'])
        assert neuron.step() is False                               # nothing is followed yet
        assert [name for name, _ in neuron.relays.asked] == ['btc']  # the stream it predicts first
        for _ in range(10):
            neuron.step()
        assert [name for name, _ in neuron.relays.asked] == ['btc'] + others    # then nothing more is asked
        for name in LISTED:
            assert sorted(neuron.storage.rows[uuid(name)].items()) == neuron.relays.rows[name]
        # The streams it does not predict are on the engine's hands, with no model; the one it predicts is not.
        assert sorted(neuron.engine.inputs) == sorted(uuid(name) for name in others)
        assert all(len(held) == 3000 for held in neuron.engine.inputs.values())
        noted = json.loads(neuron.meta[StartupDag.EXPLORE_META_KEY])
        assert noted['gold'] == {'next': NOW + WEEK, 'looked': NOW, 'seen': neuron.relays.index('gold')}

    def test_the_past_of_a_predicted_stream_goes_through_its_model(self, neuron):
        _hold(neuron.storage, 'btc', neuron.relays.rows['btc'][-500:])
        model = neuron.engine.streamModels[uuid('btc')] = Model(neuron.storage)
        neuron.step()
        (frame,) = model.given
        assert len(frame) == 2500 and frame['date_time'].max().timestamp() < NOW - 499 * HOUR
        assert list(frame.columns) == ['date_time', 'value', 'id']
        assert neuron.storage.getStreamRowCount(uuid('btc')) == 3000 and uuid('btc') not in neuron.engine.inputs

    def test_a_hole_in_what_is_held_is_filled_and_no_value_is_kept_twice(self, neuron):
        rows = neuron.relays.rows['btc']
        # Held: all but 200 hours in the middle (the neuron was off), each at the publisher's time of it,
        # a few seconds before central's.
        _hold(neuron.storage, 'btc', [(e - 4.0, v) for e, v in rows[:1400] + rows[1600:]])
        neuron.step()
        held = sorted(neuron.storage.rows[uuid('btc')])
        assert len(held) == 3000 and held[1400:1600] == [e for e, _ in rows[1400:1600]]
        assert held[0] == rows[0][0] - 4.0 and held[-1] == rows[-1][0] - 4.0

    def test_a_stream_with_no_history_on_the_relays_is_looked_at_again_in_a_day(self, neuron):
        neuron.relays = Relays(missing=LISTED)
        for _ in range(6):
            neuron.step()
        assert sorted(name for name, _ in neuron.relays.asked) == sorted(LISTED)    # each once, not at every step
        assert neuron.storage.rows == {} and neuron.engine.inputs == {}
        assert neuron._networkExplored['gold'] == {'next': NOW + DAY, 'looked': NOW}
        neuron.relays, neuron.now = Relays(), NOW + DAY
        neuron.step()
        assert neuron.relays.asked[0][0] == 'btc' and neuron.storage.getStreamRowCount(uuid('btc')) == 3000

    def test_pieces_a_relay_did_not_send_are_asked_for_again_and_only_those(self, neuron):
        late = piece('btc', NOW - 1000 * HOUR)
        neuron.relays = Relays(withheld=[late])
        neuron.step()
        missing = sum(1 for e, _ in neuron.relays.rows['btc'] if piece('btc', e) == late)
        assert neuron.storage.getStreamRowCount(uuid('btc')) == 3000 - missing
        assert neuron._networkExplored['btc']['next'] == NOW + DAY
        neuron.relays.withheld, neuron.relays.asked, neuron.now = set(), [], NOW + DAY
        neuron.step()
        assert neuron.relays.asked == [('btc', [late])]
        assert neuron.storage.getStreamRowCount(uuid('btc')) == 3000
        assert neuron._networkExplored['btc']['next'] == NOW + DAY + WEEK

    def test_a_week_later_only_the_piece_that_grew_is_asked_for(self, neuron):
        for _ in range(4):
            neuron.step()
        neuron.relays.asked.clear()
        new = (NOW + HOUR, 7.0)
        neuron.relays.rows['gold'].append(new)
        neuron.now = NOW + WEEK
        for _ in range(4):
            neuron.step()
        asked = dict(neuron.relays.asked)
        assert asked['gold'] == [piece('gold', NOW + HOUR)] and asked['silver'] == []
        assert neuron.storage.rows[uuid('gold')][NOW + HOUR] == 7.0
        assert neuron.engine.inputs[uuid('gold')][-1] == NOW + HOUR        # and on the engine's hands

    def test_values_a_model_fails_to_keep_are_read_again_but_not_at_every_step(self, neuron):
        neuron.engine.streamModels[uuid('btc')] = Model(neuron.storage, stores=False)
        _hold(neuron.storage, 'btc', neuron.relays.rows['btc'][-10:])
        neuron.step()
        assert neuron._networkExplored['btc'] == {'next': NOW + DAY, 'looked': NOW, 'seen': {}}
        neuron.step()
        assert [name for name, _ in neuron.relays.asked].count('btc') == 1
        neuron.now = NOW + DAY
        for _ in range(4):
            neuron.step()
        assert [name for name, _ in neuron.relays.asked].count('btc') == 2

    def test_a_stream_whose_values_are_gone_from_the_store_is_read_afresh(self, neuron):
        for _ in range(4):
            neuron.step()
        neuron.storage.rows.pop(uuid('gold'))
        neuron.relays.asked.clear()
        neuron.step()
        assert neuron.relays.asked == [('gold', explore.wanted(neuron.relays.index('gold'), {}))]
        assert neuron.storage.getStreamRowCount(uuid('gold')) == 3000

    def test_a_stream_a_model_forecasts_with_is_followed_and_for_a_week_after(self, neuron):
        neuron.engine.streamModels[uuid('btc')] = Model(uses=['gold', 'btc'], name='NeighboursAdapter')
        assert neuron.step() is True
        assert neuron._networkInputs == {'gold'}            # not btc: it is predicted, its values come anyway
        assert neuron.step() is False                       # no change
        neuron.engine.streamModels[uuid('btc')].name = None  # the model gives the last value again
        neuron.now = NOW + WEEK - HOUR
        assert neuron.step() is False and neuron._networkInputs == {'gold'}
        neuron.now = NOW + WEEK + 2 * HOUR
        assert neuron.step() is True and neuron._networkInputs == set()

    def test_the_inputs_its_models_use_are_told_to_central_when_they_change(self, neuron):
        model = neuron.engine.streamModels[uuid('btc')] = Model(uses=['gold', 'btc', 'silver'], name='NeighboursAdapter')
        neuron.engine.streamModels['a stream of another publisher'] = Model(uses=['gold'], name='NeighboursAdapter')
        for _ in range(3):
            neuron.step()
        assert neuron.server.told == [{'btc': ['gold', 'silver']}]         # once, not at every step; never itself
        model.extra.neighbours = [uuid('gold')]
        neuron.step()
        assert neuron.server.told[1:] == [{'btc': ['gold']}]
        model.name = None                                                   # the last value again
        neuron.step()
        neuron.step()
        assert neuron.server.told[2:] == [{'btc': []}]
        # Kept over a restart: a new process does not say it all again.
        neuron._networkExplored = None
        neuron.step()
        assert len(neuron.server.told) == 3

    def test_the_inputs_of_chronos_are_noted_told_and_followed_as_the_neighbours_are(self, neuron):
        model = neuron.engine.streamModels[uuid('btc')] = Model(uses=['gold'], name='ChronosAdapter')
        model.extra.adds = lambda: 0.25
        neuron.step()
        assert neuron.server.told == [{'btc': ['gold']}] and neuron.server.more == [{'btc': {'error': 0.75}}]
        assert 'gold' in neuron._networkInputs
        assert json.loads(neuron.meta[StartupDag.EXPLORE_META_KEY])['gold']['used'] == NOW

    def test_one_that_raised_as_its_inputs_are_not_on_hand_yet_still_takes_them(self, neuron):
        model = neuron.engine.streamModels[uuid('btc')] = Model(uses=['gold'], name=None)
        model._extraRaised = True
        neuron.step()
        assert neuron.server.told == [{'btc': ['gold']}] and 'gold' in neuron._networkInputs

    def test_chronos_alone_takes_no_input(self, neuron):
        neuron.engine.streamModels[uuid('btc')] = Model(name='ChronosAdapter')
        neuron.step()
        assert neuron.server.told in ([], [{'btc': []}]) and neuron._networkInputs == set()

    def test_a_restart_does_not_take_a_report_back(self, neuron):
        model = neuron.engine.streamModels[uuid('btc')] = Model(uses=['gold'], name='NeighboursAdapter')
        neuron.step()
        assert neuron.server.told == [{'btc': ['gold']}]
        # A new process: no stream has a model until its next value comes.
        neuron.engine.streamModels.clear()
        neuron._networkExplored = None
        for _ in range(3):
            neuron.step()
        assert neuron.server.told == [{'btc': ['gold']}]
        neuron.engine.streamModels[uuid('btc')] = model                    # the model is back, as it was
        neuron.step()
        assert neuron.server.told == [{'btc': ['gold']}]
        # A stream it no longer predicts is taken back.
        neuron.networkDB.get_active = lambda: []
        neuron.step()
        assert neuron.server.told[1:] == [{'btc': []}]

    def test_a_report_central_does_not_take_is_told_again_a_day_later(self, neuron):
        neuron.engine.streamModels[uuid('btc')] = Model(uses=['gold'], name='NeighboursAdapter')
        neuron.server.down = True
        for _ in range(3):
            neuron.step()
        assert neuron.server.told == [{'btc': ['gold']}]                    # one try, not one a step
        neuron.server.down, neuron.now = False, NOW + DAY
        neuron.step()
        neuron.step()
        assert neuron.server.told == [{'btc': ['gold']}] * 2
        neuron.now = NOW + DAY + WEEK                                       # still in use a week on: said again
        neuron.step()
        assert neuron.server.told == [{'btc': ['gold']}] * 3

    def test_a_report_carries_what_the_inputs_add_and_the_streams_profile(self, neuron):
        """Beside the inputs in use: the model's check with them over its check without them, and what the
        neuron's correlation profile says of central's other streams, by name."""
        model = neuron.engine.streamModels[uuid('btc')] = Model(uses=['gold'], name='NeighboursAdapter')
        model.extra.adds = lambda: 0.25
        model.inputsProfile = (
            dict(uuid=uuid('gold'), score=0.31, strength=0.42, lead=2, sign=-1, steady=4, tries=24, rows=600),
            dict(uuid=uuid('silver'), score=0.0, strength=0.05, lead=0, sign=1, steady=1, tries=24, rows=600),  # chance
            dict(uuid=uuid('btc'), score=0.9, strength=0.9, lead=0, sign=1, steady=5, tries=24, rows=600),      # itself
            dict(uuid='not one of centrals', score=0.5, strength=0.6, lead=1, sign=1, steady=5, tries=24, rows=600))
        neuron.step()
        neuron.step()
        assert neuron.server.told == [{'btc': ['gold']}]
        assert neuron.server.more == [{'btc': {'error': 0.75, 'profile': [
            {'input': 'gold', 'score': 0.31, 'strength': 0.42, 'lead': 2, 'sign': -1, 'steady': 4, 'tries': 24, 'rows': 600}]}}]

    def test_a_profile_is_told_of_a_stream_whose_model_takes_no_input(self, neuron):
        model = neuron.engine.streamModels[uuid('btc')] = Model(name='XgbAdapter')
        model.inputsProfile = (
            dict(uuid=uuid('gold'), score=0.2, strength=0.3, lead=1, sign=1, steady=5, tries=24, rows=600),)
        for _ in range(3):
            neuron.step()
        assert neuron.server.told == [{'btc': []}]
        assert neuron.server.more == [{'btc': {'profile': [
            {'input': 'gold', 'score': 0.2, 'strength': 0.3, 'lead': 1, 'sign': 1, 'steady': 5, 'tries': 24, 'rows': 600}]}}]
        neuron.now = NOW + WEEK
        neuron.step()
        assert neuron.server.told == [{'btc': []}] * 2                     # again a week on

    def test_only_the_strongest_of_a_profile_are_told(self, neuron):
        model = neuron.engine.streamModels[uuid('btc')] = Model(name='XgbAdapter')
        neuron._networkPlan['streams'] += [{'name': f's{i:02d}', 'cadence_seconds': 3600} for i in range(20)]
        model.inputsProfile = tuple(
            dict(uuid=uuid(f's{i:02d}'), score=0.5 - i / 100, strength=0.6, lead=0, sign=1, steady=5, tries=160, rows=600)
            for i in range(20))
        neuron.step()
        assert [e['input'] for e in neuron.server.more[0]['btc']['profile']] == [f's{i:02d}' for i in range(explore.PROFILE_TOLD)]
        assert explore.PROFILE_TOLD == 13                                   # what central takes of one stream

    def test_a_model_with_nothing_more_to_say_is_told_as_before(self, neuron):
        """No number of what its inputs add (a model file from before) and no profile: the inputs alone, in the
        call an older satorilib knows too."""
        neuron.engine.streamModels[uuid('btc')] = Model(uses=['gold'], name='NeighboursAdapter')
        said = []
        neuron.server = types.SimpleNamespace(reportInputs=lambda uses: said.append(uses) or uses)
        neuron.step()
        assert said == [{'btc': ['gold']}]

    def test_a_satorilib_that_takes_the_inputs_alone_is_told_them(self, neuron):
        model = neuron.engine.streamModels[uuid('btc')] = Model(uses=['gold'], name='NeighboursAdapter')
        model.extra.adds = lambda: 0.25
        said = []
        neuron.server = types.SimpleNamespace(reportInputs=lambda uses: said.append(uses) or uses)
        neuron.step()
        neuron.step()
        assert said == [{'btc': ['gold']}]

    def test_with_a_satorilib_from_before_the_call_nothing_is_told_and_nothing_breaks(self, neuron):
        neuron.engine.streamModels[uuid('btc')] = Model(uses=['gold'], name='NeighboursAdapter')
        neuron.server = types.SimpleNamespace()
        assert neuron.step() is True and neuron._networkInputs == {'gold'}

    def test_a_hinted_input_is_read_before_the_other_streams(self, neuron):
        others = explore.order(KEY, ['eth', 'gold', 'silver'])
        neuron._networkPlan['streams'] = [
            {'name': n, 'cadence_seconds': 3600, **({'inputs': [others[-1]]} if n == 'btc' else {})} for n in LISTED]
        for _ in range(4):
            neuron.step()
        assert [name for name, _ in neuron.relays.asked] == ['btc', others[-1], others[0], others[1]]

    def test_a_day_later_each_stream_is_looked_at_again_one_a_step_and_only_what_grew_is_asked_for(self, neuron):
        for _ in range(4):
            neuron.step()
        neuron.relays.asked.clear()
        neuron.now = NOW + DAY - HOUR
        assert neuron.step() is False and neuron.relays.asked == []         # not a day yet: no look
        neuron.relays.rows['gold'].append((NOW + HOUR, 7.0))
        neuron.now = NOW + DAY
        for _ in range(6):
            neuron.step()
        asked = dict(neuron.relays.asked)
        assert len(neuron.relays.asked) == 4 and set(asked) == set(LISTED)  # each once, then none till the next day
        assert asked['gold'] == [piece('gold', NOW + HOUR)] and asked['silver'] == [] and asked['btc'] == []
        assert neuron.storage.rows[uuid('gold')][NOW + HOUR] == 7.0
        assert neuron.engine.inputs[uuid('gold')][-1] == NOW + HOUR         # and on the engine's hands
        assert neuron._networkExplored['gold']['next'] == NOW + DAY + WEEK

    def test_an_input_a_model_starts_to_use_is_looked_at_once_more_at_the_next_step(self, neuron):
        for _ in range(4):
            neuron.step()
        neuron.relays.asked.clear()
        neuron.now = NOW + 5 * HOUR                                         # gold's last look is 5 hours old
        neuron.relays.rows['gold'] += [(NOW + h * HOUR, 9.0) for h in range(1, 6)]
        neuron.engine.streamModels[uuid('btc')] = Model(uses=['gold'], name='NeighboursAdapter')
        assert neuron.step() is True and neuron.relays.asked == []          # followed from here on; no look yet
        _hold(neuron.storage, 'gold', [(NOW + 5 * HOUR + 1.0, 9.0)])        # its newest value comes over a relay
        assert neuron.step() is False
        assert neuron.relays.asked == [('gold', [piece('gold', NOW + HOUR)])]
        held = sorted(neuron.storage.rows[uuid('gold')])
        assert held[-5:] == [NOW + h * HOUR for h in range(1, 5)] + [NOW + 5 * HOUR + 1.0]     # the hole filled, none twice
        for _ in range(3):
            neuron.step()
        assert len(neuron.relays.asked) == 1                                # once, not at every step

    def test_what_was_explored_is_on_the_engines_hands_again_after_a_restart(self, neuron):
        _hold(neuron.storage, 'gold', neuron.relays.rows['gold'][-200:])
        neuron.meta[StartupDag.EXPLORE_META_KEY] = json.dumps(
            {'gold': {'next': NOW + WEEK, 'seen': {'x': 200}, 'used': NOW - HOUR}})
        assert neuron.step() is True
        assert len(neuron.engine.inputs[uuid('gold')]) >= 200 and neuron._networkInputs == {'gold'}

    @pytest.mark.parametrize('why', ['not over relays', 'another adapter chosen', 'no such model'])
    def test_nothing_is_read_or_followed_otherwise(self, neuron, why):
        neuron._networkInputs = {'gold'}
        if why == 'not over relays':
            neuron.overRelays = False
        elif why == 'another adapter chosen':
            neuron.engines._getPreferredAdapterSetting = lambda: 'ets'
        else:
            neuron.engines.AUTO_EXTRAS = []
        assert neuron.step() is True                        # the followed inputs changed: none now
        assert neuron._networkInputs == set() and neuron.relays.asked == []


class Relay:
    """One held relay's client: the history events it holds, {d: content}."""

    def __init__(self, events=None, fails=False):
        self.events, self.fails, self.asked = events or {}, fails, []

    async def get_stream_history(self, author, ds):
        self.asked.append((author, list(ds)))
        if self.fails:
            raise RuntimeError('the relay is gone')
        return {d: self.events[d] for d in ds if d in self.events}


class TestAStreamsHistoryFromTheRelays:

    ROWS = {'gold:1800000:999': [(NOW - HOUR, 1.0), (NOW, 2.0)], 'gold:1800000:998': [(NOW - WIDTH, 3.0)]}

    def _events(self, pieces=ROWS):
        events = {d: pack_history(rows) for d, rows in pieces.items()}
        events['gold'] = pack_history_index({d: len(rows) for d, rows in self.ROWS.items()})
        return events

    def _read(self, clients, seen=None):
        fake = types.SimpleNamespace(_networkClients=clients)
        return asyncio.run(StartupDag._networkStreamHistory(fake, PUBLISHER, 'gold', seen or {}))

    def test_the_index_and_the_pieces_that_changed(self):
        relay = Relay(self._events())
        index, pieces = self._read({'ws://a': relay})
        assert index == {'gold:1800000:999': 2, 'gold:1800000:998': 1} and pieces == self.ROWS
        assert relay.asked == [(PUBLISHER, ['gold']), (PUBLISHER, ['gold:1800000:999', 'gold:1800000:998'])]
        index, pieces = self._read({'ws://a': relay}, seen={'gold:1800000:998': 1})
        assert pieces == {'gold:1800000:999': self.ROWS['gold:1800000:999']}
        relay.asked.clear()
        assert self._read({'ws://a': relay}, seen=index) == (index, {})
        assert relay.asked == [(PUBLISHER, ['gold'])]           # nothing changed: no second request

    def test_from_the_first_relay_held_that_has_it(self):
        empty, gone, has, last = Relay(), Relay(fails=True), Relay(self._events()), Relay(self._events())
        old = types.SimpleNamespace()                           # a client from before history was built
        index, pieces = self._read({'ws://a': empty, 'ws://b': gone, 'ws://c': old, 'ws://d': has, 'ws://e': last})
        assert len(index) == 2 and pieces == self.ROWS and last.asked == []

    def test_no_relay_held_has_it(self):
        assert self._read({'ws://a': Relay(), 'ws://b': Relay(fails=True)}) == (None, {})
        assert self._read({}) == (None, {})

    def test_a_piece_the_relay_does_not_send_is_just_not_there(self):
        events = self._events()
        del events['gold:1800000:998']
        index, pieces = self._read({'ws://a': Relay(events)})
        assert len(index) == 2 and list(pieces) == ['gold:1800000:999']

    def test_no_network_yet(self):
        assert StartupDag._networkHistoryOf(types.SimpleNamespace(), PUBLISHER, 'gold', {}) == (None, {})


class TestAnOutsideForecast:
    """A stream of central's list may name sources: each an input like the others, signed by its own key."""

    @pytest.fixture
    def sourced(self, neuron):
        neuron._networkPlan['streams'][0]['sources'] = [{'name': SOURCE, 'key': SOURCE_KEY}]
        neuron.relays.rows[SOURCE] = [(NOW - h * HOUR, 1.0) for h in range(600)][::-1]
        neuron._networkInputKey = lambda name: StartupDag._networkInputKey(neuron, name)
        neuron.source = relay_stream_ids(SOURCE, SOURCE_KEY)[0].uuid
        return neuron

    def _uses(self, neuron, *names):
        model = Model(name='ChronosAdapter', uses=names)
        model.extra.neighbours.append(neuron.source)
        model.extra.adds = lambda: 0.4
        neuron.engine.streamModels[uuid('btc')] = model
        return model

    def test_it_is_read_right_after_the_stream_it_is_of_and_handed_to_the_engine(self, sourced):
        sourced._networkPlan['streams'][0]['inputs'] = ['gold']
        for _ in range(3):
            sourced.step()
        assert [name for name, _ in sourced.relays.asked] == ['btc', SOURCE, 'gold']
        assert len(sourced.engine.inputs[sourced.source]) == 600 and sourced._networkInputs == set()

    def test_one_of_a_stream_it_does_not_predict_is_left(self, sourced):
        sourced._networkPlan['streams'][2]['sources'] = [{'name': 'ifs.gold.86400', 'key': SOURCE_KEY}]
        for _ in range(8):
            sourced.step()
        assert 'ifs.gold.86400' not in [name for name, _ in sourced.relays.asked]

    def test_one_a_model_uses_is_followed_by_its_own_key_and_not_told_to_central(self, sourced):
        for _ in range(5):
            sourced.step()
        self._uses(sourced, 'gold')
        assert sourced.step() is True and sourced._networkInputs == {SOURCE, 'gold'}
        # Nor what the inputs add: with a source among them it is not gold's to claim.
        assert sourced.server.told[-1] == {'btc': ['gold']} and not sourced.server.more[-1]
        followed = asyncio.run(StartupDag._networkFollowed(types.SimpleNamespace(
            networkDB=sourced.networkDB, _networkPlan=sourced._networkPlan, _networkInputs=sourced._networkInputs,
            _networkInputKey=sourced._networkInputKey, _networkSecretHex=None)))
        assert (SOURCE_KEY, SOURCE) in followed and (PUBLISHER, 'gold') in followed
        assert (PUBLISHER, SOURCE) not in followed

    def test_one_central_takes_off_the_list_is_off_the_engines_hands_at_the_next_step(self, sourced):
        for _ in range(5):
            sourced.step()
        self._uses(sourced)
        sourced.step()
        assert sourced.source in sourced.engine.inputs
        del sourced._networkPlan['streams'][0]['sources']
        assert sourced.step() is True
        assert sourced.source not in sourced.engine.inputs and sourced._networkInputs == set()
        assert uuid('gold') in sourced.engine.inputs

    def test_one_the_user_subscribes_to_is_that_streams_models(self, sourced):
        active = sourced.networkDB.get_active() + [{'stream_name': SOURCE, 'provider_pubkey': SOURCE_KEY}]
        sourced.networkDB.get_active = lambda: active
        for _ in range(6):
            sourced.step()
        assert SOURCE not in [name for name, _ in sourced.relays.asked] and sourced.source not in sourced.engine.inputs

    @pytest.mark.parametrize('said', [None, 'x', [None], [{'name': SOURCE}], [{'name': 7, 'key': SOURCE_KEY}],
                                      [{'name': 'gold', 'key': SOURCE_KEY}]])
    def test_what_is_no_source_is_passed_over(self, said):
        assert explore.sources([{'name': 'btc', 'sources': said}, {'name': 'gold'}, 'x']) == {}
        assert explore.sources(None) == {}

    @pytest.mark.parametrize('name, key, taken', [
        (SOURCE, SOURCE_KEY, True), (SOURCE, PUBLISHER, False), (SOURCE, 'a stranger', False),
        ('gold', PUBLISHER, True), ('gold', SOURCE_KEY, False), ('ifs.other.86400', SOURCE_KEY, False)])
    def test_a_value_is_taken_only_from_the_key_central_names(self, sourced, name, key, taken):
        got = []

        class Client:
            async def observations(self):
                yield types.SimpleNamespace(stream_name=name, nostr_pubkey=key, observation=types.SimpleNamespace(
                    value='7.5', timestamp=NOW, seq_num=1))
        sourced._networkInputs = {SOURCE, 'gold'}
        sourced.networkDB.is_subscribed = lambda *a: False
        sourced._networkTakeInput = got.append
        asyncio.run(StartupDag._networkListen(sourced, 'ws://r', Client()))
        assert bool(got) is taken


class TestAValueOfAnInput:

    def _value(self, epoch=NOW, value='7.5', seq=3):
        return types.SimpleNamespace(
            stream_name='gold', nostr_pubkey=PUBLISHER,
            observation=types.SimpleNamespace(value=value, timestamp=epoch, seq_num=seq))

    def test_it_is_kept_and_on_the_engines_hands_once(self, neuron):
        held = []
        neuron.engine.holdInput = held.append
        StartupDag._networkTakeInput(neuron, self._value())
        StartupDag._networkTakeInput(neuron, self._value())         # the same value from another relay
        assert neuron.storage.rows == {uuid('gold'): {NOW: 7.5}} and held == [uuid('gold')]

    def test_one_that_is_not_a_number_or_has_no_time_is_left(self, neuron):
        StartupDag._networkTakeInput(neuron, self._value(value='up'))
        StartupDag._networkTakeInput(neuron, self._value(epoch='soon'))
        assert neuron.storage.rows == {}
