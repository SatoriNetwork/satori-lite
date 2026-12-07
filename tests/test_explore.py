"""Exploring central's other streams as inputs: the rules (satorineuron/explore.py) and the neuron's step
(StartupDag._networkExploreOnce and what it calls), against a fake self."""

import json
import types

import pandas as pd
import pytest

from satorineuron import explore
from satorineuron.relay_ids import relay_stream_ids
from tests.neuron_start import start

StartupDag = start.StartupDag
KEY, PUBLISHER = 'a' * 64, 'central-pub'
NOW = 1_800_000_000.0
HOUR, WEEK = 3600.0, 7 * 86400.0
LISTED = ['btc', 'eth', 'gold', 'silver']


def uuid(name):
    return relay_stream_ids(name, PUBLISHER)[0].uuid


# ── The rules ────────────────────────────────────────────────────────

class TestTheNextCall:

    def _next(self, predicted=('btc',), held=None, explored=None):
        return explore.nextCall(KEY, LISTED, set(predicted), held or {}, explored or {}, NOW)

    def test_first_the_older_past_of_a_predicted_stream(self):
        assert self._next(held={'btc': (1000, NOW - 1000 * HOUR, NOW)}) == ('btc', 'older')

    def test_a_predicted_stream_with_enough_or_with_no_values_yet_is_not_asked_for(self):
        other = explore.order(KEY, ['eth', 'gold', 'silver'])[0]
        assert self._next(held={'btc': (explore.VALUES, NOW - 5000 * HOUR, NOW)}) == (other, 'newest')
        assert self._next(held={'btc': (0, None, None)}) == (other, 'newest')

    def test_then_each_other_stream_once_in_the_neurons_own_order(self):
        others, explored, asked = explore.order(KEY, ['eth', 'gold', 'silver']), {}, []
        while True:
            call = self._next(predicted=('btc',), held={'btc': (explore.VALUES, 0, NOW)}, explored=explored)
            if call is None or call[1] != 'newest':
                break
            asked.append(call[0])
            explored[call[0]] = {'at': NOW, 'older': NOW}
        assert asked == others
        assert explore.order('b' * 64, LISTED) != explore.order(KEY, LISTED) or len(LISTED) < 3

    def test_then_what_came_since_for_one_not_asked_for_in_a_week(self):
        held = {'btc': (explore.VALUES, 0, NOW), 'eth': (1000, 1, 2), 'gold': (1000, 1, 2), 'silver': (0, None, None)}
        fresh = {'at': NOW - HOUR, 'older': NOW}
        explored = {'eth': {'at': NOW - WEEK, 'older': NOW}, 'gold': fresh, 'silver': fresh}
        assert self._next(held=held, explored=explored) == ('eth', 'since')
        explored = {'eth': fresh, 'gold': fresh, 'silver': {'at': NOW - WEEK}}
        assert self._next(held=held, explored=explored) == ('silver', 'newest')      # the store holds none of it

    def test_then_the_older_past_of_the_others_and_then_nothing(self):
        held = {'btc': (explore.VALUES, 0, NOW), 'eth': (1000, 1, 2), 'gold': (explore.VALUES, 1, 2), 'silver': (1000, 1, 2)}
        explored = {name: {'at': NOW} for name in ('eth', 'gold', 'silver')}
        explored['silver']['older'] = NOW - HOUR            # central had nothing older an hour ago
        assert self._next(held=held, explored=explored) == ('eth', 'older')
        explored['eth']['older'] = NOW
        assert self._next(held=held, explored=explored) is None
        explored['silver']['older'] = NOW - WEEK            # asked again after a week
        assert self._next(held=held, explored=explored) == ('silver', 'older')


class TestWhatACallGave:

    ROWS = [{'epoch': NOW + h * HOUR} for h in range(-3, 4)]

    def test_only_what_is_new_to_the_store_is_kept(self):
        assert explore.keep(self.ROWS, 'newest', None, None) == self.ROWS
        assert [r['epoch'] for r in explore.keep(self.ROWS, 'older', NOW, NOW + 3 * HOUR)] == [
            NOW - 3 * HOUR, NOW - 2 * HOUR, NOW - HOUR]
        assert [r['epoch'] for r in explore.keep(self.ROWS, 'since', NOW - 3 * HOUR, NOW)] == [
            NOW + HOUR, NOW + 2 * HOUR, NOW + 3 * HOUR]

    def test_centrals_row_of_a_value_the_publisher_sent_is_not_a_second_value(self):
        rows = [{'epoch': NOW + 20.0}, {'epoch': NOW - 20.0}]       # seconds from a held value
        assert explore.keep(rows, 'since', None, NOW) == []
        assert explore.keep(rows, 'older', NOW, None) == []

    def test_what_is_noted(self):
        explored = {}
        explore.noted(explored, 'eth', 'newest', explore.PAGE, explore.PAGE, NOW)
        assert explored == {'eth': {'at': NOW}}
        explore.noted(explored, 'gold', 'newest', 40, 40, NOW)      # fewer than asked for: central has no more
        assert explored['gold'] == {'at': NOW, 'older': NOW}
        explore.noted(explored, 'eth', 'older', explore.PAGE, explore.PAGE, NOW + 1)
        assert explored['eth'] == {'at': NOW}
        explore.noted(explored, 'eth', 'older', explore.PAGE, 0, NOW + 2)   # nothing older came
        assert explored['eth'] == {'at': NOW, 'older': NOW + 2}
        explore.noted(explored, 'eth', 'since', 3, 3, NOW + 3)
        assert explored['eth'] == {'at': NOW + 3, 'older': NOW + 2}

    def test_an_input_is_followed_for_a_week_after_a_model_last_used_it(self):
        explored = {'eth': {'used': NOW - HOUR}, 'gold': {'used': NOW - WEEK}, 'silver': {'at': NOW},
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

    def getOldestStreamTimestamp(self, uuid):
        return min(self.rows.get(uuid, {}), default=None)

    def getLatestStreamTimestamp(self, uuid):
        return max(self.rows.get(uuid, {}), default=None)


class Central:
    """Central's hourly rows of each stream, `hours` of them up to NOW; a stream it lists but has no rows of
    is left out of its batch."""

    def __init__(self, hours=3000, before=True, down=False, missing=()):
        self.hours, self.knowsBefore, self.down, self.missing, self.asked, self.batches = (
            hours, before, down, set(missing), [], 0)

    def getObservationsBatch(self, storage=None, limit=100):
        self.batches += 1
        return [{'stream': {'name': name, 'uuid': 'central-' + name}} for name in LISTED if name not in self.missing]

    def observationsHistory(self, streamUuid, limit=1000, since=None, before=None):
        self.asked.append((streamUuid, since, before))
        if self.down:
            return None
        epochs = [NOW - h * HOUR + 31.5 for h in range(self.hours)][::-1]
        if since is not None:
            epochs = [e for e in epochs if e > since]
        if before is not None and self.knowsBefore:
            epochs = [e for e in epochs if e < before]
        return [{'id': i, 'stream_uuid': streamUuid, 'observed_at': str(e), 'value': str(i), 'ts': '2026-01-01T00:00:00'}
                for i, e in enumerate(epochs[-limit:])]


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
    monkeypatch.setattr(start.time, 'time', lambda: NOW)
    storage = Storage()
    engine = types.SimpleNamespace(storage=storage, streamModels={}, inputs={})
    engine.holdInput = lambda u: engine.inputs.__setitem__(u, sorted(storage.rows.get(u, {}))) or len(engine.inputs[u])
    engine.dropInput = lambda u: engine.inputs.pop(u, None)
    meta = {}
    fake = types.SimpleNamespace(
        nostrPubkey=KEY, server=Central(), _centralStreamUuids={}, _networkExplored=None, _networkInputs=set(),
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
    fake._networkExploreAsk = lambda *a: StartupDag._networkExploreAsk(fake, *a)
    fake.step = lambda: StartupDag._networkExploreOnce(fake)
    fake.engine, fake.storage, fake.meta, fake.engines = engine, storage, meta, engines
    return fake


def _hourly(storage, name, count, newest=NOW):
    storage.storeStreamData(uuid(name), pd.DataFrame({
        'epoch': [newest - h * HOUR for h in range(count)], 'value': 1.0, 'id': 'x'}))


class TestTheNeuronsStep:

    def test_a_stream_it_does_not_predict_is_asked_for_and_put_on_the_engines_hands(self, neuron):
        first = explore.order(KEY, ['eth', 'gold', 'silver'])[0]
        assert neuron.step() is False                       # nothing is followed yet
        assert neuron.server.asked == [('central-' + first, None, None)]
        assert neuron.storage.getStreamRowCount(uuid(first)) == 1000
        assert len(neuron.engine.inputs[uuid(first)]) == 1000
        assert json.loads(neuron.meta[StartupDag.EXPLORE_META_KEY]) == {first: {'at': NOW}}

    def test_each_step_asks_one_thing_until_every_stream_holds_enough(self, neuron):
        _hourly(neuron.storage, 'btc', 1000, newest=NOW + 31.5)
        neuron.engine.streamModels[uuid('btc')] = Model(neuron.storage)
        steps = 0
        while steps < 100:
            before = len(neuron.server.asked)
            neuron.step()
            steps += 1
            if len(neuron.server.asked) == before:
                break
        # Central holds 3,000 values of each. btc first: its older past, through its model, until central has
        # no more. Then the three others: their newest, then their older past.
        names = [name for name, _, _ in neuron.server.asked]
        assert names[:3] == ['central-btc'] * 3 and 'central-btc' not in names[3:]
        assert len(neuron.engine.streamModels[uuid('btc')].given) == 2      # the third call gave nothing older
        for name in LISTED:
            assert neuron.storage.getStreamRowCount(uuid(name)) == 3000
        for name in ('eth', 'gold', 'silver'):
            assert len(neuron.engine.inputs[uuid(name)]) == 3000
        assert len(names) == 3 + 3 * 4              # each other stream: newest, older, older, and one that gives nothing
        assert steps < 100 and neuron.step() is False and len(neuron.server.asked) == len(names)

    def test_the_older_past_of_a_predicted_stream_goes_through_its_model(self, neuron):
        _hourly(neuron.storage, 'btc', 500)
        model = neuron.engine.streamModels[uuid('btc')] = Model(neuron.storage)
        neuron.step()
        oldest = NOW - 499 * HOUR
        assert neuron.server.asked == [('central-btc', None, oldest)]
        (frame,) = model.given
        assert len(frame) == 1000 and frame['date_time'].max().timestamp() < oldest
        assert list(frame.columns) == ['date_time', 'value', 'id']
        assert uuid('btc') not in neuron.engine.inputs

    def test_a_central_that_does_not_know_before_is_not_asked_again_for_a_week(self, neuron):
        neuron.server = Central(before=False)                # gives the newest 1,000 whatever is asked
        _hourly(neuron.storage, 'btc', 1000)
        neuron.engine.streamModels[uuid('btc')] = Model(neuron.storage)
        neuron.step()
        assert neuron.engine.streamModels[uuid('btc')].given == []      # nothing older came
        assert neuron._networkExplored['btc'] == {'older': NOW}
        neuron.step()
        assert [a[0] for a in neuron.server.asked].count('central-btc') == 1

    def test_older_values_a_model_fails_to_keep_are_not_asked_for_at_every_step(self, neuron):
        _hourly(neuron.storage, 'btc', 500)
        neuron.engine.streamModels[uuid('btc')] = Model(neuron.storage, stores=False)
        neuron.step()
        neuron.step()
        assert [a[0] for a in neuron.server.asked].count('central-btc') == 1

    def test_a_call_central_does_not_answer_changes_nothing_and_is_made_again(self, neuron):
        neuron.server = Central(down=True)
        neuron.step()
        neuron.step()
        assert len(neuron.server.asked) == 2 and neuron.server.asked[0] == neuron.server.asked[1]
        assert neuron._networkExplored == {} and neuron.storage.rows == {}

    def test_a_stream_central_lists_and_has_no_values_of_waits_a_week(self, neuron):
        first = explore.order(KEY, ['eth', 'gold', 'silver'])[0]
        neuron.server = Central(missing=[first])
        neuron.step()
        assert neuron.server.asked == [] and neuron._networkExplored == {first: {'at': NOW}}
        neuron.step()
        assert [a[0] for a in neuron.server.asked] != ['central-' + first] and neuron.server.batches == 1

    def test_a_stream_a_model_forecasts_with_is_followed_and_for_a_week_after(self, neuron, monkeypatch):
        neuron.engine.streamModels[uuid('btc')] = Model(uses=['gold', 'btc'], name='NeighboursAdapter')
        _hourly(neuron.storage, 'btc', explore.VALUES)
        assert neuron.step() is True
        assert neuron._networkInputs == {'gold'}            # not btc: it is predicted, its values come anyway
        assert neuron.step() is False                       # no change
        neuron.engine.streamModels[uuid('btc')].name = None  # the model gives the last value again
        monkeypatch.setattr(start.time, 'time', lambda: NOW + WEEK - HOUR)
        assert neuron.step() is False and neuron._networkInputs == {'gold'}
        monkeypatch.setattr(start.time, 'time', lambda: NOW + WEEK + HOUR)
        assert neuron.step() is True and neuron._networkInputs == set()

    def test_what_was_explored_is_on_the_engines_hands_again_after_a_restart(self, neuron):
        _hourly(neuron.storage, 'gold', 200)
        neuron.meta[StartupDag.EXPLORE_META_KEY] = json.dumps({'gold': {'at': NOW, 'used': NOW - HOUR}})
        assert neuron.step() is True
        assert len(neuron.engine.inputs[uuid('gold')]) >= 200 and neuron._networkInputs == {'gold'}

    @pytest.mark.parametrize('why', ['not over relays', 'another adapter chosen', 'no such model'])
    def test_nothing_is_asked_or_followed_otherwise(self, neuron, why):
        neuron._networkInputs = {'gold'}
        if why == 'not over relays':
            neuron.overRelays = False
        elif why == 'another adapter chosen':
            neuron.engines._getPreferredAdapterSetting = lambda: 'ets'
        else:
            neuron.engines.AUTO_EXTRAS = []
        assert neuron.step() is True                        # the followed inputs changed: none now
        assert neuron._networkInputs == set() and neuron.server.asked == []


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
