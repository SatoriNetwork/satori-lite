"""Ingest's private streams in the neuron (central ingest/SPEC.md part 6): start.py's wiring of satorineuron.ingest.

The ask (at start, hourly, after a new code, and each minute for the first hour after one until a stream comes), the
follow of (Ingest's key, label), the relay the rows keep, no `_pred` for an Ingest row, and the listen log that never
carries a private value. Then the whole way in: an event Ingest's own Signer makes goes to a relay (MiniRelay), the
neuron follows it, and `_networkListen` saves it as a private observation that is not predicted.

Everything of Ingest's is its own code (central ingest/satori_ingest), imported as tests/test_ingest.py does: the
suite skips without that checkout (SATORI_INGEST_DIR, else /code/Satori/central/ingest). Its FastAPI app is not run:
`FakeIngest` answers the neuron's post.
"""
import asyncio
import importlib.util
import json
import os
import threading
import time
import unittest.mock as mock

import pytest
import pytest_asyncio
from nostr_sdk import Keys
from websockets.asyncio.client import connect

import satorilib
from satorilib.satori_nostr import SatoriNostr, SatoriNostrConfig
from satorilib.satori_nostr.models import DatastreamObservation, InboundObservation
from satorineuron import ingest
from tests.neuron_start import start
from tests.test_ingest import BASE, FakeIngest, theirs  # noqa: F401  (theirs is a fixture)
from tests.test_network_pipeline import harness  # noqa: F401  (a fixture)

_relay_spec = importlib.util.spec_from_file_location(
    'mini_relay', os.path.join(os.path.dirname(satorilib.__file__), '..', '..', 'tests', 'mini_relay.py'))
_relay_mod = importlib.util.module_from_spec(_relay_spec)
_relay_spec.loader.exec_module(_relay_mod)
MiniRelay = _relay_mod.MiniRelay

NAME = "owntracks-ab-location"
POINT = {"_type": "location", "lat": 51.5, "lon": -0.1, "tst": 1765950000, "tid": "ab", "acc": 12, "batt": 81,
         "bs": 1, "conn": "w", "vel": 0, "topic": "owntracks/me/ab"}
RELAY = "wss://relay.satorinet.io"


# ── Fixtures ─────────────────────────────────────────────────────────

@pytest.fixture
def keys():
    return Keys.generate()


@pytest.fixture
def ingest_keys():
    return Keys.generate()


@pytest.fixture
def neuron(harness, keys):  # noqa: F811
    """The harness as a neuron with keys, and what the network loop would have made."""
    h = harness
    h.nostrPubkey = keys.public_key().to_hex()
    h._networkSecretHex = keys.secret_key().to_hex()
    h._networkPlanLock = asyncio.Lock()
    h._marketListeners, h._accessRequestListeners = {}, {}
    h.market = None
    h.localRelay = mock.MagicMock()
    h.localRelay.desired_mode.return_value = 'off'
    return h


@pytest.fixture
def server(theirs, ingest_keys, monkeypatch):  # noqa: F811
    """Ingest's /directory answering the neuron's post, on a relay that is nowhere."""
    s = FakeIngest(theirs, ingest_keys, relay="ws://127.0.0.1:1", now=int(time.time()))
    monkeypatch.setattr(ingest.requests, 'post', s.post)
    return s


def code(neuron):
    """The neuron makes its identity code: nothing is asked of Ingest before one."""
    return ingest.make_code(neuron.networkDB, neuron._networkSecretHex)


def stream_of(server, neuron, name=NAME):
    """The person's first point: Ingest puts the stream in its directory."""
    assert server.directory.add_stream(neuron.nostrPubkey, name)


def ingest_rows(neuron, server):
    return [r for r in neuron.networkDB.get_all() if r['provider_pubkey'] == server.public]


def run(coro):
    return asyncio.run(coro)


# ── The ask ──────────────────────────────────────────────────────────

class TestAsk:

    def test_nothing_is_asked_before_a_code_is_made(self, neuron, server):
        assert run(neuron._networkIngestAsk(SatoriNostrConfig)) is False
        assert server.sent == []

    def test_the_directory_is_asked_at_ingests_address_with_the_neurons_counter(self, neuron, server):
        code(neuron)
        run(neuron._networkIngestAsk(SatoriNostrConfig))
        (url, body, _), = server.sent
        assert url == BASE + '/directory'
        assert json.loads(body) == {'counter': ingest.counter(neuron.networkDB)}

    def test_the_address_is_the_ingest_url_setting(self, neuron, server, monkeypatch):
        monkeypatch.setattr(start, 'config', mock.MagicMock(**{'get.return_value': {'ingest url': 'https://elsewhere.test'}}))
        server.theirs_url = lambda: 'https://elsewhere.test/directory'
        code(neuron)
        run(neuron._networkIngestAsk(SatoriNostrConfig))
        assert [u for u, _, _ in server.sent] == ['https://elsewhere.test/directory']

    def test_an_answer_with_no_stream_keeps_no_relay_and_connects_to_nothing(self, neuron, server):
        code(neuron)
        neuron._networkConnect = mock.AsyncMock()
        assert run(neuron._networkIngestAsk(SatoriNostrConfig)) is False
        assert ingest.ingest_pubkey(neuron.networkDB) == server.public
        assert neuron.networkDB.get_all() == []
        assert neuron._neededRelays() == set()
        neuron._networkConnect.assert_not_called()

    def test_a_stream_the_answer_names_is_followed_and_its_relay_connected(self, neuron, server):
        code(neuron)
        stream_of(server, neuron)
        neuron._networkConnect = mock.AsyncMock()
        neuron._networkRefreshFollowed = mock.AsyncMock()
        assert run(neuron._networkIngestAsk(SatoriNostrConfig)) is True
        neuron._networkConnect.assert_awaited_once_with("ws://127.0.0.1:1", SatoriNostrConfig)
        neuron._networkRefreshFollowed.assert_awaited_once()

    def test_the_relay_is_connected_under_the_plan_lock(self, neuron, server):
        code(neuron)
        stream_of(server, neuron)
        held = []

        async def connect_(relay_url, ConfigClass):
            held.append(neuron._networkPlanLock.locked())
        neuron._networkConnect = connect_
        neuron._networkRefreshFollowed = mock.AsyncMock()
        run(neuron._networkIngestAsk(SatoriNostrConfig))
        assert held == [True]

    def test_an_answer_that_changes_nothing_is_not_a_stream_found(self, neuron, server):
        """True is an ask that changed something: the fast asks end on it, not on any row known."""
        code(neuron)
        stream_of(server, neuron)
        neuron._networkConnect = mock.AsyncMock()
        neuron._networkRefreshFollowed = mock.AsyncMock()
        assert run(neuron._networkIngestAsk(SatoriNostrConfig)) is True
        assert run(neuron._networkIngestAsk(SatoriNostrConfig)) is False
        assert len(ingest_rows(neuron, server)) == 1

    def test_a_second_phone_is_a_change_while_the_first_is_known(self, neuron, server):
        """The old stream is in the rows; the new phone's stream is what the ask must wait for."""
        code(neuron)
        stream_of(server, neuron)
        neuron._networkConnect = mock.AsyncMock()
        neuron._networkRefreshFollowed = mock.AsyncMock()
        assert run(neuron._networkIngestAsk(SatoriNostrConfig)) is True
        code(neuron)                                           # a new code, for the second phone
        assert run(neuron._networkIngestAsk(SatoriNostrConfig)) is False   # its stream is not in yet
        stream_of(server, neuron, 'owntracks-cd-location')
        assert run(neuron._networkIngestAsk(SatoriNostrConfig)) is True
        assert len(ingest_rows(neuron, server)) == 2

    def test_the_follow_is_pushed_to_a_relay_already_connected(self, neuron, server):
        """A relay connected for an earlier stream is not told of a new one by connecting."""
        code(neuron)
        stream_of(server, neuron)
        neuron._networkConnect = mock.AsyncMock()
        neuron._networkRefreshFollowed = mock.AsyncMock()
        run(neuron._networkIngestAsk(SatoriNostrConfig))
        neuron._networkRefreshFollowed.assert_awaited_once()

    def test_a_stream_the_user_unsubscribed_is_known_but_its_relay_is_not_connected(self, neuron, server):
        code(neuron)
        stream_of(server, neuron)
        neuron._networkConnect = mock.AsyncMock()
        neuron._networkRefreshFollowed = mock.AsyncMock()
        run(neuron._networkIngestAsk(SatoriNostrConfig))
        neuron._networkConnect.reset_mock()
        neuron.networkDB.unsubscribe(NAME, server.public)
        assert run(neuron._networkIngestAsk(SatoriNostrConfig)) is False   # known, nothing changed
        neuron._networkConnect.assert_not_called()

    def test_the_relay_of_a_known_stream_is_connected_when_ingest_does_not_answer(self, neuron, server):
        """A restart with Ingest down: what was subscribed is read from its relay all the same."""
        code(neuron)
        stream_of(server, neuron)
        neuron._networkConnect = mock.AsyncMock()
        neuron._networkRefreshFollowed = mock.AsyncMock()
        run(neuron._networkIngestAsk(SatoriNostrConfig))
        neuron._networkConnect.reset_mock()
        server.override = (503, {'detail': 'down'})
        assert run(neuron._networkIngestAsk(SatoriNostrConfig)) is False   # nothing was learnt
        neuron._networkConnect.assert_awaited_once()

    @pytest.mark.parametrize('failure', [(503, {'detail': 'no relay'}), (200, {'ingest': 'x'}), (200, 'not json')])
    def test_an_answer_that_is_not_valid_is_logged_and_changes_nothing(self, neuron, server, failure, monkeypatch):
        code(neuron)
        server.override = failure
        log = mock.MagicMock()
        monkeypatch.setattr(start, 'logging', log)
        assert run(neuron._networkIngestAsk(SatoriNostrConfig)) is False
        assert neuron.networkDB.get_all() == []
        log.warning.assert_called_once()

    def test_ingest_not_reached_is_logged_and_does_not_raise(self, neuron, monkeypatch):
        code(neuron)

        def down(*a, **k):
            raise ConnectionError('no route')
        monkeypatch.setattr(ingest.requests, 'post', down)
        log = mock.MagicMock()
        monkeypatch.setattr(start, 'logging', log)
        assert run(neuron._networkIngestAsk(SatoriNostrConfig)) is False
        log.warning.assert_called_once()


class TestRelayPolicy:
    """strfry reads its write policy only at start: a key of Ingest's that is new reloads the private relay's."""

    def test_the_manager_is_given_the_key_ingests_answer_kept(self, neuron, server):
        assert neuron.ingestPubkey is None
        code(neuron)
        run(neuron._networkIngestAsk(SatoriNostrConfig))
        assert neuron.ingestPubkey == server.public

    def test_a_new_key_reloads_the_relay_when_private_mode_is_on(self, neuron, server):
        neuron.localRelay.desired_mode.return_value = 'private'
        code(neuron)
        run(neuron._networkIngestAsk(SatoriNostrConfig))
        neuron.localRelay.ensure_state_async.assert_called_once_with()

    @pytest.mark.parametrize('mode', ['off', 'public'])
    def test_it_does_not_when_the_relay_is_not_private(self, neuron, server, mode):
        neuron.localRelay.desired_mode.return_value = mode
        code(neuron)
        run(neuron._networkIngestAsk(SatoriNostrConfig))
        neuron.localRelay.ensure_state_async.assert_not_called()

    def test_the_same_key_again_reloads_nothing(self, neuron, server):
        neuron.localRelay.desired_mode.return_value = 'private'
        code(neuron)
        for _ in range(3):
            run(neuron._networkIngestAsk(SatoriNostrConfig))
        neuron.localRelay.ensure_state_async.assert_called_once_with()

    def test_another_key_reloads_it_again(self, neuron, server):
        neuron.localRelay.desired_mode.return_value = 'private'
        code(neuron)
        run(neuron._networkIngestAsk(SatoriNostrConfig))
        server.public = Keys.generate().public_key().to_hex()
        run(neuron._networkIngestAsk(SatoriNostrConfig))
        assert neuron.localRelay.ensure_state_async.call_count == 2

    def test_an_answer_that_is_not_valid_reloads_nothing(self, neuron, server):
        neuron.localRelay.desired_mode.return_value = 'private'
        code(neuron)
        server.override = (200, {'ingest': 'x'})
        run(neuron._networkIngestAsk(SatoriNostrConfig))
        neuron.localRelay.ensure_state_async.assert_not_called()

    def test_no_code_no_ask_no_reload(self, neuron, server):
        neuron.localRelay.desired_mode.return_value = 'private'
        run(neuron._networkIngestAsk(SatoriNostrConfig))
        neuron.localRelay.ensure_state_async.assert_not_called()


class TestHourly:

    def test_the_reconcile_loop_asks_ingest_before_it_pushes_the_follow(self, neuron):
        calls = []

        def note(name, value=None):
            async def f(*a, **k):
                calls.append(name)
                return value
            return f
        for name in ('_networkRefreshPlan', '_networkFollowAssigned', '_networkHoldPlan', '_networkReconcile',
                     '_networkEnsureBaseStreams', '_networkRefreshFollowed', '_networkEnsurePublisherConnections',
                     '_networkPrune', '_networkWatchLoop', '_networkExploreLoop', '_networkDataSourceManager',
                     '_networkPublishRelayList', '_networkIngestAsk'):
            setattr(neuron, name, note(name))
        neuron._networkConnectedRelays = note('_networkConnectedRelays', [])
        neuron._networkCreateMarket = lambda: None
        neuron._dataSourceTasks = {}

        async def one_pass():
            task = asyncio.ensure_future(neuron._networkReconcileLoop())
            while '_networkPublishRelayList' not in calls:
                await asyncio.sleep(0.01)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        run(one_pass())
        assert calls.count('_networkIngestAsk') == 1
        assert calls.index('_networkIngestAsk') < calls.index('_networkRefreshFollowed')

    def test_a_loop_that_fails_its_ask_goes_on(self, neuron):
        calls = []

        def note(name, error=None):
            async def f(*a, **k):
                calls.append(name)
                if error:
                    raise error
            return f
        for name in ('_networkRefreshPlan', '_networkFollowAssigned', '_networkHoldPlan', '_networkReconcile',
                     '_networkEnsureBaseStreams', '_networkRefreshFollowed', '_networkEnsurePublisherConnections',
                     '_networkPrune', '_networkWatchLoop', '_networkExploreLoop', '_networkDataSourceManager',
                     '_networkPublishRelayList'):
            setattr(neuron, name, note(name))
        neuron._networkIngestAsk = note('_networkIngestAsk', RuntimeError('unforeseen'))
        neuron._networkConnectedRelays = lambda: asyncio.sleep(0, [])
        neuron._networkCreateMarket = lambda: None
        neuron._dataSourceTasks = {}

        async def one_pass():
            task = asyncio.ensure_future(neuron._networkReconcileLoop())
            while '_networkPublishRelayList' not in calls:
                await asyncio.sleep(0.01)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        run(one_pass())
        assert '_networkIngestAsk' in calls and '_networkRefreshFollowed' in calls


# ── After a new code ─────────────────────────────────────────────────

class TestNewCode:

    def test_a_new_code_is_the_one_make_code_makes_and_its_counter_is_kept(self, neuron):
        username, password = neuron.ingestMakeCode()
        assert username == neuron.nostrPubkey
        n = ingest.counter(neuron.networkDB)
        assert password.startswith(f'{n}.')

    def test_a_second_code_has_a_later_counter(self, neuron):
        neuron.ingestMakeCode()
        first = ingest.counter(neuron.networkDB)
        neuron.ingestMakeCode()
        assert ingest.counter(neuron.networkDB) > first

    def test_a_neuron_with_no_network_key_makes_no_code(self, harness):  # noqa: F811
        with pytest.raises(RuntimeError):
            harness.ingestMakeCode()

    def test_the_fast_asks_are_scheduled_on_the_network_loop(self, neuron):
        loop = asyncio.new_event_loop()
        thread = threading.Thread(target=loop.run_forever, daemon=True)
        thread.start()
        started = threading.Event()

        async def fast(ConfigClass):
            started.set()
        neuron._networkLoop = loop
        neuron._networkIngestFast = fast
        try:
            neuron.ingestMakeCode()
            assert started.wait(5)
        finally:
            loop.call_soon_threadsafe(loop.stop)
            thread.join(5)
            loop.close()

    def test_with_no_loop_yet_the_code_is_made_and_the_start_asks(self, neuron):
        assert not hasattr(neuron, '_networkLoop')
        neuron.ingestMakeCode()
        assert ingest.counter(neuron.networkDB) is not None

    def test_a_newer_code_starts_the_hour_again_in_place_of_the_earlier_ones(self, neuron):
        events = []

        async def go():
            async def fast(ConfigClass):
                events.append('started')
                try:
                    await asyncio.sleep(3600)
                except asyncio.CancelledError:
                    events.append('cancelled')
                    raise
            neuron._networkIngestFast = fast
            neuron._networkIngestFollow(SatoriNostrConfig)
            await asyncio.sleep(0)
            neuron._networkIngestFollow(SatoriNostrConfig)
            await asyncio.sleep(0)
            await asyncio.sleep(0)
        run(go())   # its end cancels the one still asking
        assert events == ['started', 'cancelled', 'started', 'cancelled']


class TestShowCode:
    """'Show my code' makes no new code (each one retires every older), but starts the minute asks as a new one does."""

    def test_with_none_made_the_first_code_is_made(self, neuron):
        username, password = neuron.ingestShowCode()
        n = ingest.counter(neuron.networkDB)
        assert n is not None and username == neuron.nostrPubkey and password.startswith(f'{n}.')

    def test_with_one_made_it_is_shown_again_with_the_same_counter(self, neuron):
        neuron.ingestMakeCode()
        n = ingest.counter(neuron.networkDB)
        neuron.ingestShowCode()
        neuron.ingestShowCode()
        assert ingest.counter(neuron.networkDB) == n

    def test_a_new_code_after_showing_is_a_later_counter(self, neuron):
        neuron.ingestShowCode()
        first = ingest.counter(neuron.networkDB)
        neuron.ingestMakeCode()
        assert ingest.counter(neuron.networkDB) > first

    def test_a_neuron_with_no_network_key_shows_no_code(self, harness):  # noqa: F811
        with pytest.raises(RuntimeError):
            harness.ingestShowCode()

    @pytest.mark.parametrize('call', ['ingestShowCode', 'ingestMakeCode'])
    def test_each_starts_the_fast_asks_on_the_network_loop(self, neuron, call):
        loop = asyncio.new_event_loop()
        thread = threading.Thread(target=loop.run_forever, daemon=True)
        thread.start()
        started = threading.Event()

        async def fast(ConfigClass):
            started.set()
        neuron._networkLoop = loop
        neuron._networkIngestFast = fast
        try:
            getattr(neuron, call)()
            assert started.wait(5)
        finally:
            loop.call_soon_threadsafe(loop.stop)
            thread.join(5)
            loop.close()

    def test_the_ingest_url_is_the_setting_else_ingests_own_address(self, neuron, monkeypatch):
        assert neuron.ingestUrl == BASE
        monkeypatch.setattr(start, 'config', mock.MagicMock(**{'get.return_value': {'ingest url': 'https://elsewhere.test'}}))
        assert neuron.ingestUrl == 'https://elsewhere.test'


class TestFast:
    """After a new code: an ask each minute until an answer changes something, for an hour at most."""

    @staticmethod
    def _fast(neuron, answers):
        """_networkIngestFast with each ask answering from `answers`; the minutes it waited."""
        waited, asked = [], []

        async def ask(ConfigClass):
            asked.append(1)
            return answers[len(asked) - 1] if len(asked) <= len(answers) else False

        async def sleep(seconds):
            waited.append(seconds)
        neuron._networkIngestAsk = ask
        with mock.patch.object(start.asyncio, 'sleep', sleep):
            run(neuron._networkIngestFast(SatoriNostrConfig))
        return asked, waited

    def test_it_asks_at_once_and_each_minute_until_a_stream_comes(self, neuron):
        asked, waited = self._fast(neuron, [False, False, True])
        assert len(asked) == 3
        assert waited == [60, 60]

    def test_a_stream_the_first_ask_names_ends_it_there(self, neuron):
        asked, waited = self._fast(neuron, [True])
        assert (len(asked), waited) == (1, [])

    def test_it_ends_at_the_hour_with_no_stream(self, neuron):
        asked, waited = self._fast(neuron, [])
        assert len(asked) == 60
        assert waited == [60] * 59

    def test_the_task_follows_the_code_it_was_made_for(self, neuron):
        async def go():
            neuron._networkIngestFast = mock.AsyncMock()
            neuron._networkIngestFollow(SatoriNostrConfig)
            await neuron._networkIngestTask
            neuron._networkIngestFast.assert_awaited_once_with(SatoriNostrConfig)
        run(go())


# ── The follow ───────────────────────────────────────────────────────

class TestFollow:

    @staticmethod
    def _subscribe(neuron, name, pubkey, privacy=None, relay='ws://relay-a'):
        neuron.networkDB.subscribe({'stream_name': name, 'nostr_pubkey': pubkey, 'name': name,
                                    'privacy': privacy}, relay)

    def test_an_ingest_stream_is_followed_by_ingests_key_and_its_label_not_its_name(self, neuron, server, theirs, ingest_keys):  # noqa: F811
        code(neuron)
        stream_of(server, neuron)
        neuron._networkConnect = mock.AsyncMock()
        neuron._networkRefreshFollowed = mock.AsyncMock()
        run(neuron._networkIngestAsk(SatoriNostrConfig))
        label = theirs.crypto.label(theirs.crypto.conversation_key(
            ingest_keys.secret_key().to_hex(), neuron.nostrPubkey), NAME)
        assert run(neuron._networkFollowed()) == [(server.public, label)]

    def test_each_stream_has_its_own_label(self, neuron, server):
        code(neuron)
        for name in ('owntracks-ab-location', 'owntracks-ab-transition'):
            stream_of(server, neuron, name)
        neuron._networkConnect = mock.AsyncMock()
        neuron._networkRefreshFollowed = mock.AsyncMock()
        run(neuron._networkIngestAsk(SatoriNostrConfig))
        followed = run(neuron._networkFollowed())
        assert len({label for _, label in followed}) == 2
        assert {key for key, _ in followed} == {server.public}
        assert all(len(label) == 64 for _, label in followed)

    def test_a_stream_the_user_unsubscribed_is_not_followed(self, neuron, server):
        code(neuron)
        stream_of(server, neuron)
        neuron._networkConnect = mock.AsyncMock()
        neuron._networkRefreshFollowed = mock.AsyncMock()
        run(neuron._networkIngestAsk(SatoriNostrConfig))
        neuron.networkDB.unsubscribe(NAME, server.public)
        assert run(neuron._networkFollowed()) == []

    def test_the_others_are_followed_as_they_were(self, neuron, server):
        code(neuron)
        stream_of(server, neuron)
        neuron._networkConnect = mock.AsyncMock()
        neuron._networkRefreshFollowed = mock.AsyncMock()
        run(neuron._networkIngestAsk(SatoriNostrConfig))
        self._subscribe(neuron, 'gold', 'pub123')
        self._subscribe(neuron, 'mine', 'pub456', 'private')   # a private one is not asked for by name
        followed = run(neuron._networkFollowed())
        assert ('pub123', 'gold') in followed
        assert not any(key == 'pub456' for key, _ in followed)
        assert len(followed) == 2

    def test_a_neuron_that_never_asked_follows_as_before_and_needs_no_secret(self, harness):  # noqa: F811
        harness.networkDB.subscribe({'stream_name': 'gold', 'nostr_pubkey': 'pub123', 'name': 'gold'}, 'ws://a')
        assert run(harness._networkFollowed()) == [('pub123', 'gold')]

    def test_the_rows_keep_their_relay(self, neuron, server):
        code(neuron)
        stream_of(server, neuron)
        neuron._networkConnect = mock.AsyncMock()
        neuron._networkRefreshFollowed = mock.AsyncMock()
        run(neuron._networkIngestAsk(SatoriNostrConfig))
        assert neuron._neededRelays() == {"ws://127.0.0.1:1"}

    def test_the_rows_keep_their_relay_with_central_s_plan_too(self, neuron, server):
        code(neuron)
        stream_of(server, neuron)
        neuron._networkConnect = mock.AsyncMock()
        neuron._networkRefreshFollowed = mock.AsyncMock()
        run(neuron._networkIngestAsk(SatoriNostrConfig))
        neuron._networkPlan = {'relays': ['ws://relay-a'], 'keep': 1, 'publisher': 'c' * 64}
        neuron._networkHeld = ['ws://relay-a']
        assert neuron._neededRelays() == {'ws://relay-a', "ws://127.0.0.1:1"}


# ── No prediction ────────────────────────────────────────────────────

class TestNotPredicted:

    def test_an_ingest_row_has_no_prediction_stream(self, neuron, server):
        code(neuron)
        stream_of(server, neuron)
        neuron._networkConnect = mock.AsyncMock()
        neuron._networkRefreshFollowed = mock.AsyncMock()
        run(neuron._networkIngestAsk(SatoriNostrConfig))
        db = neuron.networkDB
        assert db.get_all_publications() == []      # no stream is made of it by itself
        assert db.is_predicting(NAME, server.public) is False

    def test_a_point_of_an_ingest_row_is_saved_and_not_run_by_the_engine(self, neuron, server):
        code(neuron)
        stream_of(server, neuron)
        neuron._networkConnect = mock.AsyncMock()
        neuron._networkRefreshFollowed = mock.AsyncMock()
        run(neuron._networkIngestAsk(SatoriNostrConfig))
        neuron._networkRunEngine = mock.AsyncMock()
        neuron._relayPredict = mock.MagicMock()
        obs = InboundObservation(
            stream_name=NAME, nostr_pubkey=server.public, event_id='e1',
            observation=DatastreamObservation(stream_name=NAME, timestamp=POINT['tst'], value=POINT, seq_num=POINT['tst']))
        run(neuron._networkProcessObservation(obs))
        neuron._networkRunEngine.assert_not_called()
        neuron._relayPredict.assert_not_called()
        assert neuron.networkDB.get_predictions(NAME, server.public) == []
        (row,) = neuron.networkDB.get_observations(NAME, server.public)
        assert json.loads(row['value'])['value'] == POINT


# ── The listen log ───────────────────────────────────────────────────

class _Relay:
    def __init__(self, observations):
        self._observations = observations

    async def observations(self):
        for obs in self._observations:
            yield obs


class TestListenLog:

    @staticmethod
    def _listen(harness, rows, monkeypatch):
        """Listen on a relay that delivers one value of each of the rows, and what was logged."""
        log = mock.MagicMock()
        monkeypatch.setattr(start, 'logging', log)
        harness._networkProcessObservation = mock.AsyncMock()
        harness._networkClients['ws://relay-a'] = _Relay([
            InboundObservation(
                stream_name=name, nostr_pubkey=pubkey, event_id=f'e-{name}',
                observation=DatastreamObservation(stream_name=name, timestamp=1, value=value, seq_num=1))
            for name, pubkey, value in rows])
        run(harness._networkListen('ws://relay-a'))
        return ' '.join(str(c.args[0]) for c in log.info.call_args_list)

    def test_a_value_of_a_private_subscription_is_not_logged(self, harness, monkeypatch):  # noqa: F811
        harness.networkDB.subscribe({'stream_name': NAME, 'nostr_pubkey': 'ingest', 'privacy': 'private'}, 'ws://relay-a')
        logged = self._listen(harness, [(NAME, 'ingest', POINT)], monkeypatch)
        assert NAME in logged
        assert '51.5' not in logged and 'value=' not in logged

    def test_a_value_of_a_public_one_is_logged_as_before(self, harness, monkeypatch):  # noqa: F811
        harness.networkDB.subscribe({'stream_name': 'gold', 'nostr_pubkey': 'pub123'}, 'ws://relay-a')
        logged = self._listen(harness, [('gold', 'pub123', '1900.5')], monkeypatch)
        assert 'stream=gold value=1900.5' in logged


# ── The whole way in ─────────────────────────────────────────────────

@pytest_asyncio.fixture
async def relay():
    r = MiniRelay()
    await r.start()
    yield r
    await r.stop()


async def post_event(relay, event):
    """What Ingest does: an event to the relay."""
    async with connect(relay.url) as ws:
        await ws.send(json.dumps(['EVENT', json.loads(event.as_json())]))
        await asyncio.wait_for(ws.recv(), 5)   # its OK


async def until(check, seconds=10):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return True
        await asyncio.sleep(0.05)
    return False


class TestEndToEnd:

    @pytest.mark.asyncio
    async def test_a_point_ingest_signs_comes_out_of_listen_as_a_private_saved_observation_not_predicted(
            self, neuron, relay, theirs, ingest_keys, monkeypatch):  # noqa: F811
        server = FakeIngest(theirs, ingest_keys, relay=relay.url, now=int(time.time()))
        monkeypatch.setattr(ingest.requests, 'post', server.post)
        neuron._networkRunEngine = mock.AsyncMock()
        neuron._relayPredict = mock.MagicMock()
        log = mock.MagicMock()
        monkeypatch.setattr(start, 'logging', log)
        db, ingest_pub = neuron.networkDB, ingest_keys.public_key().to_hex()
        try:
            # a first contact: the relay is chosen, no stream yet, nothing to read
            code(neuron)
            assert await neuron._networkIngestAsk(SatoriNostrConfig) is False
            assert neuron._networkClients == {}
            # the person's first point: the stream is in the directory, the next ask brings it
            stream_of(server, neuron)
            assert await neuron._networkIngestAsk(SatoriNostrConfig) is True
            assert list(neuron._networkClients) == [relay.url]
            (row,) = ingest_rows(neuron, server)
            assert (row['stream_name'], row['relay_url'], row['privacy']) == (NAME, relay.url, 'private')
            label = theirs.crypto.label(theirs.crypto.conversation_key(
                ingest_keys.secret_key().to_hex(), neuron.nostrPubkey), NAME)
            assert await neuron._networkFollowed() == [(ingest_pub, label)]
            await asyncio.sleep(0.3)   # the relay has the follow

            # Ingest's own Signer makes the event
            signer = theirs.event.Signer(ingest_keys, lambda: POINT['tst'] + 5)
            await post_event(relay, signer.observation(neuron.nostrPubkey, NAME, POINT))

            assert await until(lambda: db.get_observations(NAME, ingest_pub))
            (saved,) = db.get_observations(NAME, ingest_pub)
            assert json.loads(saved['value'])['value'] == POINT        # the raw point
            assert saved['seq_num'] == POINT['tst']
            assert db.is_private_subscription(NAME, ingest_pub)
            assert not db.is_predicting(NAME, ingest_pub)
            assert db.get_predictions(NAME, ingest_pub) == []
            assert db.get_all_publications() == []
            neuron._networkRunEngine.assert_not_called()
            neuron._relayPredict.assert_not_called()
            # nothing of it was said to a relay but Ingest's own event, or written to the log
            assert [e['pubkey'] for e in relay.events] == [ingest_pub]
            assert '51.5' not in ' '.join(str(c.args[0]) for c in log.info.call_args_list)
        finally:
            for task in list(neuron._networkListeners.values()) + list(neuron._marketListeners.values()):
                task.cancel()
            for client in list(neuron._networkClients.values()):
                await client.stop()

    @pytest.mark.asyncio
    async def test_a_later_point_of_the_same_stream_is_saved_too_and_one_for_another_neuron_is_not(
            self, neuron, relay, theirs, ingest_keys, monkeypatch):  # noqa: F811
        server = FakeIngest(theirs, ingest_keys, relay=relay.url, now=int(time.time()))
        monkeypatch.setattr(ingest.requests, 'post', server.post)
        db, ingest_pub = neuron.networkDB, ingest_keys.public_key().to_hex()
        try:
            code(neuron)
            stream_of(server, neuron)
            assert await neuron._networkIngestAsk(SatoriNostrConfig) is True
            await asyncio.sleep(0.3)
            signer = theirs.event.Signer(ingest_keys, lambda: POINT['tst'] + 5)
            await post_event(relay, signer.observation(Keys.generate().public_key().to_hex(), NAME, POINT))
            later = dict(POINT, tst=POINT['tst'] + 60, lat=51.6)
            await post_event(relay, signer.observation(neuron.nostrPubkey, NAME, later))
            assert await until(lambda: db.get_observations(NAME, ingest_pub))
            await asyncio.sleep(0.3)
            rows = db.get_observations(NAME, ingest_pub)
            assert [json.loads(r['value'])['value'] for r in rows] == [later]
        finally:
            for task in list(neuron._networkListeners.values()) + list(neuron._marketListeners.values()):
                task.cancel()
            for client in list(neuron._networkClients.values()):
                await client.stop()

    @pytest.mark.asyncio
    async def test_the_empty_event_a_wipe_leaves_makes_nothing_live_or_at_a_start(
            self, neuron, relay, theirs, ingest_keys, monkeypatch, capsys):  # noqa: F811
        """A Wipe has Ingest put an event with no content in the point's place (central ingest/SPEC.md part 7). The
        relay hands it to the neuron that is subscribed, and again to one that subscribes later."""
        server = FakeIngest(theirs, ingest_keys, relay=relay.url, now=int(time.time()))
        monkeypatch.setattr(ingest.requests, 'post', server.post)
        neuron._networkRunEngine = mock.AsyncMock()
        log = mock.MagicMock()
        monkeypatch.setattr(start, 'logging', log)
        handed, handle = [], SatoriNostr._handle_observation_event

        async def spy(client, event):
            handed.append(event.content())
            await handle(client, event)
        monkeypatch.setattr(SatoriNostr, '_handle_observation_event', spy)
        db, ingest_pub = neuron.networkDB, ingest_keys.public_key().to_hex()

        async def stop():
            for task in list(neuron._networkListeners.values()) + list(neuron._marketListeners.values()):
                task.cancel()
            for client in list(neuron._networkClients.values()):
                await client.stop()

        def nothing_said():
            assert log.warning.call_args_list == [] and log.error.call_args_list == []
            out = capsys.readouterr()
            assert 'Error' not in out.out + out.err and 'Failed' not in out.out + out.err

        try:
            code(neuron)
            stream_of(server, neuron)
            assert await neuron._networkIngestAsk(SatoriNostrConfig) is True
            await asyncio.sleep(0.3)
            signer = theirs.event.Signer(ingest_keys, lambda: POINT['tst'] + 5)
            await post_event(relay, signer.observation(neuron.nostrPubkey, NAME, POINT))
            assert await until(lambda: db.get_observations(NAME, ingest_pub))
            rows, saved = db.get_all(), db.get_observations(NAME, ingest_pub)
            capsys.readouterr()

            await post_event(relay, signer.empty(neuron.nostrPubkey, NAME))     # live
            assert await until(lambda: '' in handed)
            await asyncio.sleep(0.3)
            assert [e['content'] for e in relay.events] == ['']               # the point is off the relay
            assert db.get_observations(NAME, ingest_pub) == saved and db.get_all() == rows
            nothing_said()

            # a start after the Wipe: nothing held, and the relay hands a new subscriber what it holds
            await stop()
            db._get_conn().execute('DELETE FROM observations')
            db._get_conn().commit()
            neuron._networkClients, neuron._networkListeners = {}, {}
            neuron._networkSubscribed, neuron._networkRecentSeqs = {}, {}
            handed.clear()
            capsys.readouterr()
            log.reset_mock()
            await neuron._networkIngestAsk(SatoriNostrConfig)
            assert await until(lambda: handed)
            await asyncio.sleep(0.3)
            assert handed == ['']
            assert db.get_observations(NAME, ingest_pub) == [] and db.get_all() == rows
            neuron._networkRunEngine.assert_not_called()
            nothing_said()
        finally:
            await stop()
