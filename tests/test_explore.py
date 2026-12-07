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
        explored = {'btc': {'next': NOW + WEEK}}
        for i, name in enumerate(others):
            assert self._next(explored=explored) == name
            explored[name] = {'next': NOW + WEEK}
        assert self._next(explored=explored) is None
        assert explore.order('b' * 64, LISTED) != explore.order(KEY, LISTED)    # another neuron, another order

    def test_a_stream_is_due_when_its_time_has_come(self):
        explored = {name: {'next': NOW + WEEK} for name in LISTED}
        explored['gold'] = {'next': NOW + DAY, 'used': NOW}
        assert self._next(explored=explored) is None
        assert self._next(explored=explored, now=NOW + DAY) == 'gold'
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
        assert explored == {'eth': {'next': NOW + DAY}}
        explore.noted(explored, 'eth', index, {'a': 500}, NOW)          # not all of it came
        assert explored['eth'] == {'next': NOW + DAY, 'seen': {'a': 500}}
        explore.noted(explored, 'eth', index, {'b': 37}, NOW)           # now all of it
        assert explored['eth'] == {'next': NOW + WEEK, 'seen': index}
        explore.noted(explored, 'eth', index, {}, NOW + WEEK)           # nothing changed: nothing asked, a week again
        assert explored['eth'] == {'next': NOW + 2 * WEEK, 'seen': index}
        explore.noted(explored, 'eth', {'b': 38, 'c': 1}, {'b': 38, 'c': 1}, NOW)   # a window left the index
        assert explored['eth']['seen'] == {'b': 38, 'c': 1}
        explore.noted(explored, 'eth', {'b': 38}, {'b': 30}, NOW)       # a piece older than its index: read again
        assert explored['eth'] == {'next': NOW + DAY, 'seen': {'b': 30}}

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
        assert publisher == PUBLISHER
        if name in self.missing:
            self.asked.append((name, None))
            return None, {}
        index = self.index(name)
        ask = explore.wanted(index, seen)
        self.asked.append((name, ask))
        return index, {p: [r for r in self.rows[name] if piece(name, r[0]) == p] for p in ask if p not in self.withheld}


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
        nostrPubkey=KEY, relays=Relays(), _networkExplored=None, _networkInputs=set(),
        _networkPlan={'publisher': PUBLISHER, 'streams': [{'name': n, 'cadence_seconds': 3600} for n in LISTED]},
        networkDB=types.SimpleNamespace(
            get_active=lambda: [{'stream_name': 'btc', 'provider_pubkey': PUBLISHER},
                                {'stream_name': 'eth', 'provider_pubkey': 'another'}],
            get_meta=meta.get, set_meta=meta.__setitem__),
        ensureEngine=lambda: engine, EXPLORE_META_KEY=StartupDag.EXPLORE_META_KEY,
        _numericObservationValue=StartupDag._numericObservationValue, _safeEpoch=StartupDag._safeEpoch)
    fake.overRelays = True
    fake._networkCentralsOverRelays = lambda: fake.overRelays
    fake._networkSetInputs = lambda names: StartupDag._networkSetInputs(fake, names)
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
        assert noted['gold'] == {'next': NOW + WEEK, 'seen': neuron.relays.index('gold')}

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
        assert neuron._networkExplored['gold'] == {'next': NOW + DAY}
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
        assert neuron._networkExplored['btc'] == {'next': NOW + DAY, 'seen': {}}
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
