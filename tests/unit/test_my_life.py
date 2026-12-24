"""The My life page (tree/own-data.md, Decided 6): each private stream of the person's, its latest value and when, the
next prediction, and how its past predictions have scored. Behind the usual login, in the nav.

The numbers are not computed here. The pairing of a prediction with the value after the one it followed, and the track
record over the pairs, are web/own.py's (prediction_record), the code /api/own/predictions answers from: the page gives
the record that route gives, and these tests hold the two to each other. The words around the numbers are this page's,
built where they can be tested (web/my_life.py); the template only places them.
"""
import json
import re
import shutil
import subprocess
from datetime import datetime
from html import unescape
from types import SimpleNamespace
from unittest import mock

import pytest
from zoneinfo import ZoneInfo

from satorineuron import derived, ingest
from satorineuron.derived import Transform
from satorineuron.relay_ids import relay_uuid
from tests.unit.test_derived_page import function_source
from tests.unit.test_own_routes import (  # noqa: F401  (the fixtures, and the builders of the world the reads are made on)
    INGEST, KM, LOC, ME, RELAY, agent, app, browser, folder, get, neuron, token, _obs, _predict, _predictions, _series,
    _world)
from tests.unit.test_words import NEVER, TEMPLATES, visible_text


needs_node = pytest.mark.skipif(shutil.which('node') is None, reason="no node here to run the page's function")
DASHES = (chr(0x2014), chr(0x2013))                  # an em dash and an en dash: no word the page says has one


def streams(browser):
    r = browser.get('/api/my-life')
    assert r.status_code == 200
    return {s['stream']: s for s in r.get_json()['streams']}


def predicted(db, stream):
    """The stream's `_pred` publication, as the neuron makes it on a stream it predicts."""
    db.add_publication(stream + '_pred', source_stream_name=stream, source_provider_pubkey=ME, privacy='private')


def lunch(db, values, forecast, stream='lunch'):
    """A predicted private stream of `values`, a forecast made after each value but the last (forecast(i, values) is the
    one made after value i), and an open one after the last."""
    t = _series(db, stream, values)
    predicted(db, stream)
    for i in range(len(values) - 1):
        _predict(db, stream, t[i], forecast(i, values))
    _predict(db, stream, t[-1], values[-1])
    return t


# ── Behind the login, in the nav ────────────────────────────────────

@pytest.mark.parametrize('path', ['/my-life', '/api/my-life'])
def test_the_page_and_its_data_need_the_login(agent, path):
    r = agent.get(path)
    assert r.status_code == 302 and '/my-life' not in r.headers['Location']


def test_the_agents_token_is_no_login_for_the_page(agent, token):
    assert agent.get('/api/my-life', headers={'Authorization': f'Bearer {token}'}).status_code == 302


def test_the_page_is_in_the_nav_of_the_other_pages_and_active_on_its_own(browser):
    other = browser.get('/access').get_data(as_text=True)
    assert 'href="/my-life"' in other and 'My life' in other
    mine = browser.get('/my-life')
    assert mine.status_code == 200
    html = mine.get_data(as_text=True)
    assert re.search(r'<a href="/my-life"\s+class="snp-item snp-active">', html)
    assert '<title>My life | Satori</title>' in html


def test_the_data_is_a_503_not_a_crash_before_the_neuron_has_started(browser):
    from unittest import mock
    import web.routes as routes
    with mock.patch.object(routes, 'get_startup', return_value=None):
        assert browser.get('/api/my-life').status_code == 503


# ── Which streams ───────────────────────────────────────────────────

def test_it_lists_each_private_stream_and_nothing_else(neuron, browser):
    _world(neuron)             # the raw location stream, the km a day, lunch (each private); gold; sat-1 of the Satori Network
    listed = streams(browser)
    assert set(listed) == {LOC, KM, 'lunch'}     # not a stream's own _pred, not a public one, not the Network's
    assert [s['stream'] for s in browser.get('/api/my-life').get_json()['streams']] == sorted(listed, key=str.lower)


def test_no_private_stream_is_an_empty_list(neuron, browser):
    neuron.networkDB.add_publication('rain', privacy='public')
    assert browser.get('/api/my-life').get_json() == {'streams': []}


# ── The latest value, as a person reads it ──────────────────────────

LOCATION = {'_type': 'location', 'lat': 51.5, 'lon': -0.1, 'tst': 400, 'tid': 'ab', 'acc': 12, 'batt': 81, 'bs': 1,
            'conn': 'w', 'vel': 0, 'topic': 'owntracks/u/d'}


@pytest.mark.parametrize('point, text', [
    (LOCATION, '51.5000 N, 0.1000 W · battery 81% · wifi'),
    ({**LOCATION, 'lat': -33.8688, 'lon': 151.2093, 'bs': 2, 'conn': 'm'}, '33.8688 S, 151.2093 E · battery 81%, charging · mobile data'),
    ({**LOCATION, 'bs': 3, 'conn': 'o'}, '51.5000 N, 0.1000 W · battery 81%, full · offline'),
    ({'_type': 'location', 'lat': 0, 'lon': 0, 'tst': 400}, '0.0000 N, 0.0000 E'),
    ({**LOCATION, 'batt': None, 'conn': 'x'}, '51.5000 N, 0.1000 W'),
    ({'_type': 'transition', 'event': 'leave', 'desc': 'Home', 'lat': 51.5, 'lon': -0.1, 'tst': 400}, 'Left Home'),
    ({'_type': 'transition', 'event': 'enter', 'desc': 'Work', 'tst': 400}, 'Entered Work'),
    ({'_type': 'transition', 'event': 'enter', 'tst': 400}, 'Entered a place'),
])
def test_a_raw_location_stream_shows_what_a_person_reads_and_not_its_json(neuron, browser, point, text):
    db = neuron.networkDB
    _world(neuron)
    _obs(db, LOC, INGEST, 400, point)
    latest = streams(browser)[LOC]['latest']
    assert latest == {'text': text, 'at': 400}
    assert not set('{}"[]') & set(latest['text'])


def test_a_stream_of_something_else_is_shown_as_its_pieces_and_never_as_json(neuron, browser):
    db = neuron.networkDB
    db.add_publication('sleep', privacy='private')
    _obs(db, 'sleep', ME, 500, {'hours': 7.25, 'woke': 'late', 'notes': {'a': 1}, 'quiet': True, '_type': 'night'})
    text = streams(browser)['sleep']['latest']['text']
    assert text == 'hours: 7.25, woke: late, quiet: yes'
    assert not set('{}"[]') & set(text)


@pytest.mark.parametrize('value, text', [
    (4.5, '4.5'), (12, '12'), (6.667241379, '6.66724'), (1234.5678, '1,234.57'), (0.000123456, '0.000123456'),
    (-3.2, '-3.2'), ('a burrito', 'a burrito'), ('  ok  ', 'ok'), (['a', 2], 'a, 2'),
])
def test_a_number_or_some_text_is_shown_as_it_reads(neuron, browser, value, text):
    db = neuron.networkDB
    db.add_publication('lunch', privacy='private')
    _obs(db, 'lunch', ME, 500, value)
    assert streams(browser)['lunch']['latest'] == {'text': text, 'at': 500}


def test_the_latest_is_the_newest_value_and_a_stream_with_none_has_none(neuron, browser):
    db = neuron.networkDB
    _world(neuron)
    listed = streams(browser)
    assert listed[KM]['latest'] == {'text': '4.5', 'at': 2000, 'day': '1970-01-01'}      # a derived stream's: see below
    assert listed[LOC]['latest']['at'] == 300
    assert listed['lunch']['latest'] is None


def test_a_long_text_is_cut(neuron, browser):
    db = neuron.networkDB
    db.add_publication('lunch', privacy='private')
    _obs(db, 'lunch', ME, 500, 'x' * 500)
    text = streams(browser)['lunch']['latest']['text']
    assert len(text) <= 200 and text.endswith('…')


# ── A daily stream's value is dated by the day it covers ────────────
# The runner stamps a day's value at its window's end, the next local midnight, so its `at` reads as the next day. The page
# says the day the value is of: the date of the window's last second, in the zone the stream cuts its days in.

def epoch(y, mo, d, h=0, tz='UTC'):
    return int(datetime(y, mo, d, h, tzinfo=ZoneInfo(tz)).timestamp())


def test_a_daily_streams_value_is_dated_by_the_day_it_covers_and_not_by_the_midnight_it_is_stamped_at(neuron, browser):
    db = neuron.networkDB
    _world(neuron)
    derived.update(db, KM, {'tz': 'Asia/Tokyo'})
    stamped = epoch(2026, 12, 18, tz='Asia/Tokyo')                       # the 17th's km, stamped at the end of the 17th
    _obs(db, KM, ME, stamped, 14.09)
    assert streams(browser)[KM]['latest'] == {'text': '14.09', 'at': stamped, 'day': '2026-12-17'}


@pytest.mark.parametrize('tz, stamped, day', [
    ('UTC', epoch(2026, 12, 18), '2026-12-17'),
    ('America/New_York', epoch(2026, 12, 18, tz='America/New_York'), '2026-12-17'),
    ('Europe/London', epoch(2026, 3, 30, tz='Europe/London'), '2026-03-29'),         # the 23 hour day
    ('Europe/London', epoch(2026, 10, 26, tz='Europe/London'), '2026-10-25'),        # the 25 hour day
])
def test_the_day_is_in_the_zone_the_stream_cuts_its_days_in(neuron, browser, tz, stamped, day):
    db = neuron.networkDB
    _world(neuron)
    derived.update(db, KM, {'tz': tz})
    _obs(db, KM, ME, stamped, 3.2)
    assert streams(browser)[KM]['latest']['day'] == day


def test_every_windowed_derived_stream_is_dated_by_its_day_and_not_only_the_km_one(neuron, browser, monkeypatch):
    class Steps(Transform):
        name, arity, trigger, defaults = 'steps_a_day', 1, 'day', {'tz': 'UTC'}

    monkeypatch.setitem(derived.REGISTRY, 'steps_a_day', Steps())
    db = neuron.networkDB
    _world(neuron)
    derived.create(db, 'steps_a_day', [{'stream_name': LOC, 'provider_pubkey': INGEST}], ME, 'steps-a-day',
                   params={'tz': 'America/New_York'})
    stamped = epoch(2026, 12, 18, tz='America/New_York')
    _obs(db, 'steps-a-day', ME, stamped, 8000)
    assert streams(browser)['steps-a-day']['latest'] == {'text': '8,000', 'at': stamped, 'day': '2026-12-17'}


@pytest.mark.parametrize('stream', [LOC, 'lunch'])
def test_a_stream_that_is_not_derived_is_dated_by_its_time_and_has_no_day(neuron, browser, stream):
    _world(neuron)
    _obs(neuron.networkDB, 'lunch', ME, 500, 'a burrito')
    assert 'day' not in streams(browser)[stream]['latest']


# ── The wait for a daily stream's first value ───────────────────────
# A person who scans the code on day 1 sees "No value yet" until the first whole day is over and the runner's grace has
# passed. The card says so, in the runner's own numbers.

FIRST = 'The first number is for the first whole day. It comes 3 hours after that day ends.'


def km_with_no_value(neuron):
    """A phone's location stream with points, and the km a day derived from it, which has no value yet."""
    db = neuron.networkDB
    db.set_meta(ingest.META_PUBKEY, INGEST)
    db.subscribe({'stream_name': LOC, 'nostr_pubkey': INGEST, 'privacy': 'private'}, RELAY)
    db.add_derived(KM, 'km_moved', [{'stream_name': LOC, 'provider_pubkey': INGEST}], {}, 'default', ME)
    for at in (100, 200, 300):
        _obs(db, LOC, INGEST, at, {'_type': 'location', 'lat': 1.0, 'lon': 2.0, 'tst': at})


def test_a_daily_stream_with_no_value_says_when_its_first_one_comes(neuron, browser):
    km_with_no_value(neuron)
    km = streams(browser)[KM]
    assert km['latest'] is None
    assert km['waiting'] == FIRST


@pytest.mark.parametrize('grace, span', [(2 * 3600, '2 hours'), (3600, '1 hour'), (5400, '90 minutes')])
def test_the_wait_is_the_runners_grace_and_not_a_second_3_hours(neuron, browser, monkeypatch, grace, span):
    from satorineuron.derived import runner
    monkeypatch.setattr(runner, 'GRACE', grace)
    km_with_no_value(neuron)
    assert streams(browser)[KM]['waiting'] == f'The first number is for the first whole day. It comes {span} after that day ends.'


def test_the_wait_names_the_window_the_transform_declares_and_not_a_second_day(neuron, browser, monkeypatch):
    monkeypatch.setattr(derived.get('km_moved'), 'trigger', 'week')
    km_with_no_value(neuron)
    assert streams(browser)[KM]['waiting'] == (
        'The first number is for the first whole week. It comes 3 hours after that week ends.')


def test_a_daily_stream_with_a_value_says_nothing_of_waiting(neuron, browser):
    _world(neuron)
    assert streams(browser)[KM]['waiting'] is None


def test_a_stream_that_is_not_derived_says_nothing_of_waiting_with_no_value_or_with_one(neuron, browser):
    db = neuron.networkDB
    _world(neuron)
    db.add_publication('note', privacy='private')
    listed = streams(browser)
    assert listed['lunch']['latest'] is None and listed['lunch']['waiting'] is None
    assert listed['note']['latest'] is None and listed['note']['waiting'] is None
    assert listed[LOC]['waiting'] is None


def test_the_words_of_the_wait_avoid_the_never_say_words_and_have_no_dash(neuron, browser):
    km_with_no_value(neuron)
    text = streams(browser)[KM]['waiting']
    assert not [label for label, pattern in NEVER.items() if re.search(pattern, text, flags=re.I)]
    assert not any(dash in text for dash in DASHES)


# ── The next prediction ─────────────────────────────────────────────

def test_a_stream_the_neuron_does_not_predict_says_so(neuron, browser):
    neuron.networkDB.add_publication('mood', privacy='private')
    raw = streams(browser)['mood']
    assert (raw['predicted'], raw['next']) == (False, None)
    assert raw['accuracy']['state'] == 'not_predicted'
    assert raw['accuracy']['track_record'] is None


def test_the_next_prediction_is_the_open_one_and_the_time_it_was_made(neuron, browser):
    db = neuron.networkDB
    t = _series(db, 'lunch', [10, 12, 11])
    predicted(db, 'lunch')
    _predict(db, 'lunch', t[0], 13)
    _predict(db, 'lunch', t[1], 12)
    _predict(db, 'lunch', t[2], 9.5)                 # not yet followed by a value: the next one
    entry = streams(browser)['lunch']
    assert entry['predicted'] is True
    assert entry['next'] == {'text': '9.5', 'made_at': t[2] + 1}


def test_the_next_prediction_is_the_one_the_prediction_route_gives_open(neuron, browser, agent, token):
    t = lunch(neuron.networkDB, [10, 12, 11, 13, 12, 14], lambda i, v: v[i] + 1)
    open_one = _predictions(agent, token, stream='lunch')[1]['predictions'][0]
    assert open_one['actual'] is None
    assert streams(browser)['lunch']['next']['text'] == str(open_one['value'])


def test_a_predicted_stream_with_no_open_prediction_has_no_next_one_yet(neuron, browser):
    db = neuron.networkDB
    t = _series(db, 'lunch', [10, 12])
    predicted(db, 'lunch')
    assert streams(browser)['lunch']['next'] is None            # none stored at all
    _predict(db, 'lunch', t[0], 13)                              # one, and the value after it has come
    entry = streams(browser)['lunch']
    assert (entry['predicted'], entry['next']) == (True, None)


def test_a_words_prediction_is_shown_as_the_words(neuron, browser):
    db = neuron.networkDB
    t = _series(db, 'mood', ['good', 'ok'])
    predicted(db, 'mood')
    _predict(db, 'mood', t[1], 'good')
    assert streams(browser)['mood']['next']['text'] == 'good'


# ── How the past predictions scored: the route's numbers, in words ──

def test_the_record_is_the_one_the_prediction_route_gives_for_the_same_stream(neuron, browser, agent, token):
    values = [3, 9, 4, 8, 5, 7, 6, 12, 2, 10]
    lunch(neuron.networkDB, values, lambda i, v: v[i + 1] + (i % 3) - 1)
    route = _predictions(agent, token, stream='lunch')[1]['track_record']
    assert route['scored'] == 9 and route['skill'] is not None
    assert streams(browser)['lunch']['accuracy']['track_record'] == route


def test_the_record_is_the_routes_with_the_limit_it_does_not_have_and_for_each_stream(neuron, browser, agent, token):
    db = neuron.networkDB
    _world(neuron)
    lunch(db, [0, 1, 2, 3, 4, 5, 6, 7], lambda i, v: v[i] - 2, stream='climb')
    for stream in ('climb', KM, 'lunch'):
        route = _predictions(agent, token, stream=stream)[1]['track_record']
        assert streams(browser)[stream]['accuracy']['track_record'] == route


@pytest.mark.parametrize('scored', [0, 1, 4])
def test_under_five_scored_it_says_so_plainly_and_how_many_there_are(neuron, browser, scored):
    db = neuron.networkDB
    values = [10, 12, 11, 13, 12, 14][:scored + 1]
    if scored:
        lunch(db, values, lambda i, v: v[i + 1])
    else:
        _series(db, 'lunch', [10])
        predicted(db, 'lunch')
    acc = streams(browser)['lunch']['accuracy']
    assert acc['state'] == 'too_few'
    assert acc['headline'] == 'Too few predictions are scored yet'
    assert acc['detail'] == f'{scored} of 5 scored so far'
    assert acc['track_record']['scored'] == scored


@pytest.mark.parametrize('values, forecast, headline, detail', [
    # steps of 10: the last value is off by 10 every time; a forecast that is the next value is never off
    ([0, 10, 0, 10, 0, 10, 0, 10], lambda i, v: v[i + 1], 'Off by 0 on average',
     '100% closer than repeating the last value (7 predictions)'),
    # a rise of 1 a step, a forecast half a step short of the next value: off by 0.5, the last value by 1
    ([0, 1, 2, 3, 4, 5, 6, 7], lambda i, v: v[i + 1] - 0.5, 'Off by 0.5 on average',
     '50% closer than repeating the last value (7 predictions)'),
    # the forecast is the last value: exactly as close
    ([0, 10, 0, 10, 0, 10, 0, 10], lambda i, v: v[i], 'Off by 10 on average',
     'As close as repeating the last value (7 predictions)'),
    # a forecast 2 below the last value: off by 3, the last value by 1
    ([0, 1, 2, 3, 4, 5, 6, 7], lambda i, v: v[i] - 2, 'Off by 3 on average',
     '200% further off than repeating the last value (7 predictions)'),
])
def test_five_or_more_scored_says_how_far_off_and_against_repeating_the_last_value(
        neuron, browser, values, forecast, headline, detail):
    lunch(neuron.networkDB, values, forecast)
    acc = streams(browser)['lunch']['accuracy']
    assert (acc['headline'], acc['detail']) == (headline, detail)
    assert acc['state'] in ('closer', 'as_close', 'further')


def test_five_scored_is_enough(neuron, browser):
    lunch(neuron.networkDB, [0, 10, 0, 10, 0, 10], lambda i, v: v[i + 1])
    acc = streams(browser)['lunch']['accuracy']
    assert acc['track_record']['scored'] == 5 and acc['state'] == 'closer'


def test_a_value_that_never_changed_has_nothing_to_beat_and_says_so(neuron, browser):
    lunch(neuron.networkDB, [5] * 8, lambda i, v: 5)
    acc = streams(browser)['lunch']['accuracy']
    assert acc['state'] == 'unchanging'
    assert acc['headline'] == 'Off by 0 on average'
    assert acc['detail'] == 'The value never changed, so repeating the last value was never off (7 predictions)'


def test_a_stream_of_words_is_not_scored_and_the_page_says_that_and_not_too_few(neuron, browser):
    db = neuron.networkDB
    t = _series(db, 'mood', ['good', 'ok', 'good', 'ok', 'good', 'ok', 'good'])
    predicted(db, 'mood')
    for i in range(6):
        _predict(db, 'mood', t[i], 'good')
    acc = streams(browser)['mood']['accuracy']
    assert (acc['state'], acc['headline']) == ('only_numbers', 'Not scored')
    assert acc['detail'] == 'Only streams of numbers are scored.'


@pytest.mark.parametrize('skill, state, detail', [
    (0.004, 'as_close', 'As close as repeating the last value'),      # under half a percent either way is no difference
    (-0.004, 'as_close', 'As close as repeating the last value'),
    (0.006, 'closer', '1% closer than repeating the last value'),
    (-0.006, 'further', '1% further off than repeating the last value'),
    (0.999, 'closer', '100% closer than repeating the last value'),
])
def test_a_skill_that_rounds_to_nothing_is_as_close(skill, state, detail):
    from web import my_life
    record = {'scored': 9, 'mean_abs_error': 2.0, 'last_value_mean_abs_error': 2.0, 'skill': skill}
    words = my_life.accuracy_words(record, predicting=True, numeric=True)
    assert (words['state'], words['detail']) == (state, detail + ' (9 predictions)')


# ── What made the next prediction (short-series design, section 6) ──
# The one source is own._forecasts_with, the adapter that forecasts the stream: 'last value' when no model has beaten the
# last value on the stream's past, None when that is not known. The page only puts it in words.

LAST = "Next prediction is repeating the last value: no model beats it on this stream's past right now"
ETS = "Made with smoothing of this stream's own past values: it beat repeating the last value on this stream's past"


def a_stream(neuron, values, forecasts_with, stream='lunch'):
    """A predicted private stream of `values` values, and an engine whose model of it forecasts with `forecasts_with`
    (what StreamModel.forecastsWith says: an adapter's name, None for the last value)."""
    lunch(neuron.networkDB, list(range(values)), lambda i, v: v[i], stream=stream)
    neuron.aiengine = neuron.aiengine or SimpleNamespace(streamModels={})        # each stream a model of its own
    neuron.aiengine.streamModels[relay_uuid(stream, ME)] = SimpleNamespace(
        forecastsWith=lambda: forecasts_with, data=list(range(values)))


def made_with(browser, stream='lunch'):
    return streams(browser)[stream]['made_with']


def test_a_stream_on_the_last_value_says_no_model_has_beaten_it(neuron, browser):
    a_stream(neuron, 40, None)
    assert made_with(browser) == {'adapter': 'last value', 'text': LAST}


def test_the_last_value_words_are_true_for_a_stream_whose_model_passed_and_then_failed():
    """A model that beat the last value and then did not leaves the stream on the last value, with the same word the
    engine gives a stream no model ever beat (own.LAST_VALUE): 'yet' says a model may beat it later, which is false of the
    first. The words hold for both (the Engine line of Local predictions shows the same words)."""
    from web import my_life
    from web.own import LAST_VALUE
    said = my_life.made_with_words(LAST_VALUE, 40)['text']
    assert said == LAST
    assert 'yet' not in said and 'has beaten' not in said


def test_a_stream_on_ets_says_it_is_made_with_smoothing_and_that_it_beat_the_last_value(neuron, browser):
    a_stream(neuron, 40, 'ETSAdapter')
    assert made_with(browser) == {'adapter': 'ETSAdapter', 'text': ETS}


def test_the_page_takes_it_from_own_forecasts_with_and_not_from_a_copy_of_its_logic(neuron, browser):
    """The engine here knows nothing of these streams (a copy of the logic would say nothing), so what each says is what
    own._forecasts_with answered, asked as the route asks it: the neuron, the stream, its provider."""
    for stream in ('a', 'b', 'c'):
        lunch(neuron.networkDB, list(range(40)), lambda i, v: v[i], stream=stream)
    answers = {'a': 'ETSAdapter', 'b': 'last value', 'c': None}
    from web import own
    with mock.patch.object(own, '_forecasts_with', side_effect=lambda startup, stream, provider: answers[stream]) as asked:
        listed = streams(browser)
    assert sorted(asked.call_args_list, key=lambda c: c.args[1]) == [mock.call(neuron, s, ME) for s in 'abc']
    assert listed['a']['made_with'] == {'adapter': 'ETSAdapter', 'text': ETS}
    assert listed['b']['made_with'] == {'adapter': 'last value', 'text': LAST}
    assert listed['c']['made_with'] is None


@pytest.mark.parametrize('engine', [
    None,                                                                                   # no engine yet
    SimpleNamespace(streamModels={}),                                                       # no model of this stream
    SimpleNamespace(streamModels={relay_uuid('lunch', ME): SimpleNamespace(forecastsWith=lambda: 'XgbAdapter')}),
    SimpleNamespace(streamModels={relay_uuid('lunch', ME): SimpleNamespace(forecastsWith=lambda: None)}),
    SimpleNamespace(streamModels={relay_uuid('lunch', ME): SimpleNamespace()}),             # a model that cannot say
])
def test_the_page_and_the_prediction_route_say_the_same_of_a_stream(neuron, browser, agent, token, engine):
    lunch(neuron.networkDB, list(range(40)), lambda i, v: v[i])
    neuron.aiengine = engine
    route = _predictions(agent, token, stream='lunch')[1]['forecasts_with']
    said = made_with(browser)
    assert (said and said['adapter']) == route


def test_a_stream_the_engine_knows_nothing_of_says_nothing_of_what_made_it(neuron, browser):
    lunch(neuron.networkDB, list(range(40)), lambda i, v: v[i])
    assert made_with(browser) is None                      # no engine yet (the neuron fixture's)
    neuron.aiengine = SimpleNamespace(streamModels={})
    assert made_with(browser) is None                      # an engine with no model of it


def test_a_stream_the_neuron_does_not_predict_has_no_made_with(neuron, browser):
    _world(neuron)
    neuron.aiengine = SimpleNamespace(streamModels={relay_uuid(LOC, INGEST): SimpleNamespace(forecastsWith=lambda: None)})
    assert streams(browser)[LOC]['made_with'] is None


@pytest.mark.parametrize('values', [1, 12, 29])
def test_under_30_values_it_says_it_is_waiting_for_30_and_how_many_there_are(neuron, browser, values):
    a_stream(neuron, values, None)
    assert made_with(browser) == {
        'adapter': 'last value',
        'text': f'Next prediction is repeating the last value: waiting for 30 values ({values} so far)'}


LAST_WORDS = 'Next prediction is repeating the last value: only streams of numbers have a model'


@pytest.mark.parametrize('engine', [None, SimpleNamespace(streamModels={})])
def test_a_stream_of_words_says_its_next_prediction_is_the_last_value_repeated(neuron, browser, engine):
    """The neuron cannot give a model words: it echoes the last one (start.py _networkRunEngine), so that is true whether
    or not an engine has started, and the card says it as it does for a stream of numbers."""
    neuron.aiengine = engine
    lunch(neuron.networkDB, ['a salad', 'a burrito'], lambda i, v: v[i])
    lunch_ = streams(browser)['lunch']
    assert lunch_['next']['text'] == 'a burrito'
    assert lunch_['made_with'] == {'adapter': 'last value', 'text': LAST_WORDS}
    assert lunch_['accuracy']['state'] == 'only_numbers'           # the same cause as 'Only streams of numbers are scored'


@pytest.mark.parametrize('newest', ['42', {'chainId': 8453, 'streamId': 1, 'block': 45772737, 'round': 41373, 'raw': '1'}])
def test_a_stream_the_engine_models_is_never_told_only_streams_of_numbers_have_a_model(neuron, browser, newest):
    """A number's string form and a Base bridge stream's object are what the engine takes (start.py
    _numericObservationValue), so a model that has not beaten the last value on one is on the last value for that, not
    for being words: the page asks the engine's rule, not own.is_number."""
    lunch(neuron.networkDB, list(range(39)) + [newest], lambda i, v: v[i])
    neuron.aiengine = SimpleNamespace(streamModels={relay_uuid('lunch', ME): SimpleNamespace(forecastsWith=lambda: None)})
    assert made_with(browser) == {'adapter': 'last value', 'text': LAST}


def test_a_stream_of_words_no_one_predicts_says_nothing_of_what_made_it(neuron, browser):
    db = neuron.networkDB
    db.add_publication('note', privacy='private')
    _obs(db, 'note', ME, 500, 'hello')
    assert made_with(browser, 'note') is None


def test_a_stream_of_numbers_is_not_told_it_is_a_stream_of_words(neuron, browser):
    a_stream(neuron, 40, None)
    assert 'only streams of numbers' not in made_with(browser)['text']


def test_the_words_for_a_stream_of_words_avoid_the_never_say_words_and_have_no_dash():
    from web import my_life
    for values in (0, 2, 40):
        text = my_life.made_with_words('last value', values, numeric=False)['text']
        assert text == LAST_WORDS
        assert not [label for label, pattern in NEVER.items() if re.search(pattern, text, flags=re.I)]
        assert not any(dash in text for dash in DASHES)


def engine_streams(browser):
    """What Local predictions reads (/api/engine/streams), each model's stream by its observation stream's uuid."""
    r = browser.get('/api/engine/streams')
    assert r.status_code == 200
    return {s['observation_stream_uuid']: s for s in r.get_json()['streams'] if s['stream_type'] == 'active_model'}


def test_the_streams_route_gives_the_words_my_life_gives_for_each_stream(neuron, browser):
    """Local predictions' Engine line and My life said different things of weight (12 values): 'no model beats it on this
    stream right now' and 'waiting for 30 values (12 so far)'. The words are made once (my_life.made_with_words) and the
    route gives them as My life does, whichever the stream's forecast: the last value, waiting or not, or a model's."""
    a_stream(neuron, 12, None, stream='weight')
    a_stream(neuron, 45, 'ETSAdapter', stream='sleep-hours')
    a_stream(neuron, 39, None, stream='steps')
    mine, engine = streams(browser), engine_streams(browser)
    assert sorted(mine) == ['sleep-hours', 'steps', 'weight']
    for name in mine:
        assert engine[relay_uuid(name, ME)]['made_with'] == mine[name]['made_with'] is not None
    assert engine[relay_uuid('weight', ME)]['made_with']['text'] == (
        'Next prediction is repeating the last value: waiting for 30 values (12 so far)')
    assert engine[relay_uuid('steps', ME)]['made_with']['text'] == LAST
    assert engine[relay_uuid('sleep-hours', ME)]['made_with']['text'] == ETS


def test_the_streams_route_says_nothing_of_what_made_the_forecast_of_a_model_that_cannot_say(neuron, browser):
    neuron.aiengine = SimpleNamespace(streamModels={
        relay_uuid('a', ME): SimpleNamespace(data=[1, 2, 3]),                               # no forecastsWith
        relay_uuid('b', ME): SimpleNamespace(forecastsWith=lambda: None),                   # no data
    })
    engine = engine_streams(browser)
    assert engine[relay_uuid('a', ME)]['made_with'] is None
    assert engine[relay_uuid('b', ME)]['made_with'] is None


@pytest.mark.parametrize('values, text', [
    (12, 'Next prediction is repeating the last value: waiting for 30 values (12 so far)'), (40, LAST)])
def test_a_network_streams_row_says_nothing_of_your_past(neuron, browser, values, text):
    """The Engine line of Local predictions shows the route's words for every stream, a price stream of the network's
    included: 'on your past' is false of a stream that is not the user's. One sentence, true on both pages."""
    neuron.aiengine = SimpleNamespace(streamModels={'net-uuid': SimpleNamespace(
        forecastsWith=lambda: None, data=list(range(values)), predictionStreamUuid='net-pred',
        subscriptionStream=SimpleNamespace(streamId=SimpleNamespace(
            stream='bitcoin-price', source='satori', author='02abc', target='price')))})
    row = engine_streams(browser)['net-uuid']
    assert row['stream_name'] == 'bitcoin-price' and row['made_with']['text'] == text
    assert 'your' not in json.dumps(row).lower()


@pytest.mark.parametrize('adapter', ['ETSAdapter', 'XgbAdapter', 'XgbTreesAdapter', 'NeighboursAdapter', 'TimesFmAdapter',
                                     'FutureAdapter'])
def test_a_network_stream_on_a_model_says_nothing_of_your_past_or_your_streams(neuron, browser, adapter):
    """The words of a model are of any stream, the network's price streams too: 'your own past values', 'your other
    streams' and 'on your past' are false of a stream that is not the user's. They say this stream's own past values,
    other streams and this stream's past, whichever model made the forecast."""
    neuron.aiengine = SimpleNamespace(streamModels={'net-uuid': SimpleNamespace(
        forecastsWith=lambda: adapter, data=list(range(40)), predictionStreamUuid='net-pred',
        subscriptionStream=SimpleNamespace(streamId=SimpleNamespace(
            stream='bitcoin-price', source='satori', author='02abc', target='price')))})
    row = engine_streams(browser)['net-uuid']
    text = row['made_with']['text']
    assert row['stream_name'] == 'bitcoin-price' and text.startswith('Made with ') and text.endswith("on this stream's past")
    assert 'your' not in json.dumps(row).lower()


def engine_line(stream):
    """The page's own updateStreamMeta, run in node for one stream of the route's answer; the text it puts in the Engine
    line's place (its tags taken out)."""
    page = (TEMPLATES / 'local_predictions.html').read_text()
    script = '\n'.join([
        re.search(r'^const ADAPTER_CLASS_LABELS = \{.*?\};', page, re.M | re.S).group(0),
        'const meta = {innerHTML: ""};',
        'const document = {getElementById: () => meta, querySelector: () => null};',
        *(function_source(page, name) for name in
          ('esc', 'isUuidLike', 'shortUuid', 'getStreamDisplayName', 'updateStreamMeta')),
        f'updateStreamMeta({json.dumps(stream)}); console.log(JSON.stringify(meta.innerHTML));'])
    done = subprocess.run(['node', '-e', script], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return ' '.join(re.sub(r'<[^>]+>', ' ', json.loads(done.stdout)).split())


def a_model_of_the_route(**over):
    return {'stream_name': 'weight', 'stream_uuid': 'u', 'prediction_stream_uuid': 'p', 'active_adapter': 'XgbAdapter',
            'forecasts_with': '', 'made_with': None, **over}


@needs_node
def test_the_engine_line_shows_the_words_the_route_gives_and_has_none_of_its_own():
    template = (TEMPLATES / 'local_predictions.html').read_text()
    assert 'sending the last value' not in template and 'on this stream right now' not in template
    words = 'Next prediction is repeating the last value: waiting for 30 values (12 so far)'
    shown = engine_line(a_model_of_the_route(made_with={'adapter': 'last value', 'text': words}))
    assert f'Engine Automatic ({words})' in shown
    other = engine_line(a_model_of_the_route(made_with={'adapter': 'last value', 'text': 'Whatever the route says <b>x</b>'}))
    assert 'Engine Automatic (Whatever the route says &lt;b&gt;x&lt;/b&gt;)' in other


@needs_node
def test_the_engine_line_says_nothing_of_the_last_value_when_the_route_has_no_words():
    shown = engine_line(a_model_of_the_route(made_with=None))
    assert shown.endswith('Engine Automatic') and 'last value' not in shown


@pytest.mark.parametrize('values', [30, 31, 400])
def test_from_30_values_it_is_no_longer_waiting_and_says_no_model_has_beaten_it(neuron, browser, values):
    a_stream(neuron, values, None)
    assert made_with(browser) == {'adapter': 'last value', 'text': LAST}


def test_waiting_is_only_for_the_last_value_a_model_that_forecasts_is_named_whatever_the_count(neuron, browser):
    a_stream(neuron, 12, 'ETSAdapter')
    assert made_with(browser) == {'adapter': 'ETSAdapter', 'text': ETS}


def test_the_count_it_waits_for_is_the_engines_constant_and_not_a_second_30(neuron, browser, monkeypatch):
    from satoriengine.veda.adapters import interface
    monkeypatch.setattr(interface, 'SHORT_MIN_VALUES', 45)
    a_stream(neuron, 40, None, stream='a')
    a_stream(neuron, 50, None, stream='b')
    listed = streams(browser)
    assert listed['a']['made_with']['text'] == 'Next prediction is repeating the last value: waiting for 45 values (40 so far)'
    assert listed['b']['made_with']['text'] == LAST


def test_an_adapter_the_page_has_no_words_for_is_named_in_the_same_form(neuron, browser):
    a_stream(neuron, 40, 'FutureAdapter')
    assert made_with(browser) == {
        'adapter': 'FutureAdapter',
        'text': "Made with FutureAdapter: it beat repeating the last value on this stream's past"}


def test_every_adapter_the_engine_can_name_has_its_words_in_the_one_form():
    """A stream shows an adapter's name only if the engine says it forecasts with it (StreamModel.forecastsWith): each
    one it can say has words here, so no person reads a class name."""
    from satoriengine.veda import engine
    from satoriengine.veda.adapters import StarterAdapter, XgbAdapter
    from web import my_life
    adapters = {XgbAdapter, *engine.ADAPTER_REGISTRY.values(), *engine.AUTO_EXTRAS} - {None, StarterAdapter}   # the Starter is the last value
    assert {'ETSAdapter', 'XgbAdapter', 'XgbTreesAdapter', 'NeighboursAdapter'} <= {a.__name__ for a in adapters}
    for adapter in adapters:
        said = my_life.made_with_words(adapter.__name__, 40)
        assert said['adapter'] == adapter.__name__
        assert re.fullmatch(r"Made with .+: it beat repeating the last value on this stream's past", said['text'])
        assert adapter.__name__ not in said['text']


# ── The words ───────────────────────────────────────────────────────

def test_the_words_of_what_made_it_avoid_the_never_say_words():
    from satoriengine.veda import engine
    from web import my_life
    names = [None, 'last value', 'FutureAdapter', *(a.__name__ for a in engine.AUTO_EXTRAS), 'XgbAdapter', 'XgbTreesAdapter']
    for name in names:
        for values in (3, 40):
            said = my_life.made_with_words(name, values)
            for label, pattern in NEVER.items():
                assert not said or not re.search(pattern, said['text'], flags=re.I), (label, said)


def test_the_words_the_page_builds_avoid_the_never_say_words(neuron, browser):
    """test_words reads a template's text; these are built in python, so they are held to the same list here."""
    db = neuron.networkDB
    _world(neuron)
    db.add_publication('sleep', privacy='private')
    _obs(db, 'sleep', ME, 500, {'hours': 7, 'woke': 'late'})
    lunch(db, [0, 10, 0, 10, 0, 10, 0, 10], lambda i, v: v[i + 1], stream='a')
    lunch(db, [0, 1, 2, 3, 4, 5, 6, 7], lambda i, v: v[i] - 2, stream='b')
    lunch(db, [5] * 8, lambda i, v: 5, stream='c')
    lunch(db, [0, 10, 0], lambda i, v: v[i], stream='d')
    t = _series(db, 'mood', ['a', 'b'])
    predicted(db, 'mood')
    _predict(db, 'mood', t[0], 'a')
    seen = set()
    for s in streams(browser).values():
        seen.add(s['accuracy']['state'])
        pieces = [s['latest'] and s['latest']['text'], s['next'] and s['next']['text'],
                  s['accuracy']['headline'], s['accuracy']['detail']]
        for text in filter(None, pieces):
            for label, pattern in NEVER.items():
                assert not re.search(pattern, text, flags=re.I), (label, text)
    assert seen >= {'not_predicted', 'too_few', 'closer', 'further', 'unchanging', 'only_numbers'}


# ── The page ────────────────────────────────────────────────────────

def test_the_empty_state_says_how_a_person_gets_a_private_stream():
    text = ' '.join(visible_text(TEMPLATES / 'my_life.html'))
    assert 'No private streams yet' in text
    assert 'Show my code' in text and 'OwnTracks' in text            # the phone
    assert 'Connect my agent' in text and 'log a value' in text      # their agent
    assert 'Pub/Sub' in text                                         # the page those buttons are on


def test_the_page_names_each_of_the_three_things_it_shows_for_a_stream():
    text = ' '.join(visible_text(TEMPLATES / 'my_life.html'))
    for label in ('Latest', 'Next prediction', 'Past accuracy'):
        assert label in text


def test_the_empty_state_links_to_the_page_its_buttons_are_on(browser):
    assert 'href="/p2p"' in browser.get('/my-life').get_data(as_text=True).split('id="emptyState"')[1]


def render(page, stream, now=1_000_000):
    """The page's own renderStream, run in node, for one stream of the answer; the HTML it makes."""
    script = '\n'.join([
        'const timeText = (at) => "T" + at;', 'const dayText = (day) => "D" + day;', 'const placesOpen = new Set();',
        *(function_source(page, name) for name in
          ('esc', 'column', 'whenText', 'placesNext', 'placesNow', 'placesList', 'renderStream')),
        f'console.log(JSON.stringify(renderStream({json.dumps(stream)})));'])
    done = subprocess.run(['node', '-e', script], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def an_answer(**over):
    base = {'stream': 'lunch', 'provider': 'p', 'predicted': True,
            'latest': {'text': 'a burrito', 'at': 100},
            'next': {'text': '12', 'made_at': 101},
            'made_with': None,
            'accuracy': {'state': 'too_few', 'headline': 'Too few predictions are scored yet',
                         'detail': '2 of 5 scored so far', 'track_record': {'scored': 2}}}
    return {**base, **over}


@needs_node
def test_the_page_puts_a_streams_words_in_as_text_never_as_markup():
    page = (TEMPLATES / 'my_life.html').read_text()
    name = '<img src=x onerror=alert(1)>'
    html = render(page, an_answer(stream=name, latest={'text': '<b>x</b>', 'at': 100}))
    assert '<img' not in html and '<b>' not in html
    assert '&lt;img src=x onerror=alert(1)&gt;' in html and '&lt;b&gt;x&lt;/b&gt;' in html


@needs_node
def test_the_page_shows_not_predicted_and_no_value_in_words():
    page = (TEMPLATES / 'my_life.html').read_text()
    html = render(page, an_answer(predicted=False, latest=None, next=None, accuracy={
        'state': 'not_predicted', 'headline': 'Not scored', 'detail': 'The neuron does not predict this stream.',
        'track_record': None}))
    assert 'Not predicted' in html and 'No value yet' in html and 'Not scored' in html


@needs_node
def test_the_page_shows_a_predicted_stream_with_no_prediction_yet():
    page = (TEMPLATES / 'my_life.html').read_text()
    assert 'No prediction yet' in render(page, an_answer(next=None))
    shown = render(page, an_answer())
    assert 'a burrito' in shown and 'T100' in shown and '12' in shown and 'T101' in shown
    assert 'Too few predictions are scored yet' in shown and '2 of 5 scored so far' in shown


def column_of(shown, label):
    """The HTML of one column of a stream's row: from its label to the next column's (or the row's end)."""
    labels = ['Latest', 'Next prediction', 'Past accuracy']
    after = shown.split(f'>{label}</div>', 1)[1]
    ends = [after.index(f'>{other}</div>') for other in labels if other != label and f'>{other}</div>' in after]
    return after[:min(ends)] if ends else after


@needs_node
def test_the_page_dates_a_daily_streams_value_by_its_day_and_other_values_by_their_time():
    page = (TEMPLATES / 'my_life.html').read_text()
    daily = column_of(render(page, an_answer(latest={'text': '14.09', 'at': 100, 'day': '2026-12-17'})), 'Latest')
    assert '14.09' in daily and 'For D2026-12-17' in daily and 'T100' not in daily
    other = column_of(render(page, an_answer(latest={'text': '14.09', 'at': 100})), 'Latest')
    assert 'T100' in other and 'For' not in other and 'D2026' not in other


@needs_node
@pytest.mark.parametrize('tz', ['Pacific/Pago_Pago', 'UTC', 'Pacific/Kiritimati', 'America/Los_Angeles'])
def test_the_day_reads_as_the_day_it_is_in_any_browser_zone(tz):
    """'2026-12-17' made a Date at UTC midnight reads as the 16th west of Greenwich unless it is shown at UTC as well: the
    day reads '17 Dec', as the Pub/Sub drawer says a day, whatever zone the browser is in."""
    page = (TEMPLATES / 'my_life.html').read_text()
    script = '\n'.join([function_source(page, 'dayText'), "console.log(JSON.stringify(dayText('2026-12-17')));"])
    done = subprocess.run(['node', '-e', script], capture_output=True, text=True, timeout=60,
                          env={'TZ': tz, 'PATH': '/usr/bin:/bin:/usr/local/bin'})
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == '17 Dec'


@needs_node
def test_the_page_says_under_no_value_yet_what_the_first_value_waits_for():
    page = (TEMPLATES / 'my_life.html').read_text()
    shown = unescape(render(page, an_answer(latest=None, waiting=FIRST)))
    latest = column_of(shown, 'Latest')
    assert 'No value yet' in latest and FIRST in latest and latest.index('No value yet') < latest.index(FIRST)
    assert shown.count(FIRST) == 1


@needs_node
@pytest.mark.parametrize('answer', [an_answer(latest=None), an_answer(latest=None, waiting=None),
                                    an_answer(latest={'text': '4', 'at': 100}, waiting=FIRST)])
def test_the_page_says_nothing_of_waiting_without_words_for_it_or_once_there_is_a_value(answer):
    page = (TEMPLATES / 'my_life.html').read_text()
    latest = column_of(render(page, answer), 'Latest')
    assert 'first number' not in latest


@needs_node
def test_the_page_puts_the_waiting_words_in_as_text_never_as_markup():
    page = (TEMPLATES / 'my_life.html').read_text()
    shown = render(page, an_answer(latest=None, waiting='<b>soon</b>'))
    assert '<b>' not in shown and '&lt;b&gt;soon&lt;/b&gt;' in shown


@needs_node
@pytest.mark.parametrize('over, words', [({}, 'Made T101'), ({'next': None}, 'No prediction yet')])
def test_the_page_shows_what_made_the_next_prediction_under_next_prediction(over, words):
    """The words are of the next prediction ('Next prediction is repeating the last value: ...', 'Made with ...'), so they
    stand under it, after its own words, whether it has been made or not, and not under Past accuracy."""
    page = (TEMPLATES / 'my_life.html').read_text()
    shown = unescape(render(page, an_answer(made_with={'adapter': 'ETSAdapter', 'text': ETS}, **over)))   # the page escapes the apostrophe
    under = column_of(shown, 'Next prediction')
    assert words in under and ETS in under
    assert under.index(words) < under.index(ETS)
    accuracy = column_of(shown, 'Past accuracy')
    assert '2 of 5 scored so far' in accuracy and ETS not in accuracy
    assert shown.count(ETS) == 1


@needs_node
def test_the_page_says_nothing_of_what_made_it_under_a_stream_that_is_not_predicted():
    page = (TEMPLATES / 'my_life.html').read_text()
    shown = render(page, an_answer(predicted=False, latest=None, next=None, made_with=None, accuracy={
        'state': 'not_predicted', 'headline': 'Not scored', 'detail': 'The neuron does not predict this stream.',
        'track_record': None}))
    assert 'Not predicted' in column_of(shown, 'Next prediction') and 'Made with' not in shown
    assert 'ml-note' not in shown


@needs_node
def test_the_page_puts_what_made_it_in_as_text_never_as_markup():
    page = (TEMPLATES / 'my_life.html').read_text()
    shown = render(page, an_answer(made_with={'adapter': 'x', 'text': 'Made with <b>x</b>'}))
    assert '<b>' not in shown and 'Made with &lt;b&gt;x&lt;/b&gt;' in shown


@needs_node
@pytest.mark.parametrize('answer', [an_answer(made_with=None), {k: v for k, v in an_answer().items() if k != 'made_with'}])
def test_the_page_says_nothing_of_what_made_it_when_the_neuron_does_not_know(answer):
    page = (TEMPLATES / 'my_life.html').read_text()
    shown = render(page, answer)
    assert 'Made with' not in shown and 'repeating the last value' not in shown
    assert 'Too few predictions are scored yet' in shown and '2 of 5 scored so far' in shown


def test_the_page_says_how_many_values_each_model_needs_from_the_engines_constants_and_not_a_second_number(
        browser, monkeypatch):
    """Local predictions told a stream 'needs about 400 values before a model can be used' after the short check let ETS
    in from 30 (SHORT_MIN_VALUES), then 'about 30 values ... (TimesFM needs more)' when only ETS starts at 30: the daily
    pattern and Related streams fit from CHECK_MIN_ROWS (xgb.py, neighbours.py), TimesFM from TIMESFM_MIN_POINTS. Each has
    its own number, the engine's, handed to the template by the route."""
    from satoriengine.veda.adapters import interface

    def page():
        r = browser.get('/local-predictions')
        assert r.status_code == 200
        return ' '.join(r.get_data(as_text=True).split())

    def said(ets, timesfm, rest):
        return (f'A stream needs about {ets} values with known outcomes before ETS is tried on it, {timesfm} before TimesFM is, '
                f'and {rest} before the daily pattern and Related streams are. Until a model is tried on it, and while no '
                f'model beats it on the stream, it sends the last value.')

    assert (interface.SHORT_MIN_VALUES, interface.TIMESFM_MIN_POINTS, interface.CHECK_MIN_ROWS) == (30, 350, 400)
    assert said(30, 350, 400) in page()
    assert '(TimesFM needs more)' not in page() and 'before a model can be used on it' not in page()
    monkeypatch.setattr(interface, 'SHORT_MIN_VALUES', 45)
    monkeypatch.setattr(interface, 'TIMESFM_MIN_POINTS', 500)
    monkeypatch.setattr(interface, 'CHECK_MIN_ROWS', 600)
    assert said(45, 500, 600) in page()


def test_the_daily_pattern_and_related_streams_start_at_the_number_the_page_gives_them():
    """The page says 'CHECK_MIN_ROWS' for both: they take their floor from it."""
    from satoriengine.veda.adapters import interface
    from satoriengine.veda.adapters.neighbours import neighbours
    from satoriengine.veda.adapters.xgboost import xgb
    assert xgb._MIN_ROWS == neighbours._MIN_FIT == interface.CHECK_MIN_ROWS


def test_the_timesfm_card_says_how_many_values_it_needs_from_the_engines_constant_and_not_a_second_number(
        browser, monkeypatch):
    """The card said 'about 400 values with known outcomes' when TimesFM is eligible from TIMESFM_MIN_POINTS (350) and
    its check is made from there (the short check under 400 answered values): the number is the engine's, in
    interface beside SHORT_MIN_VALUES, handed to the template by the route as that one is. The page holds no second
    number for it."""
    from satoriengine.veda.adapters import interface

    def page():
        r = browser.get('/local-predictions')
        assert r.status_code == 200
        return ' '.join(r.get_data(as_text=True).split())

    assert interface.TIMESFM_MIN_POINTS == 350
    assert 'and at least 350 values per stream. Streams below that' in page()
    assert 'about 400 values' not in page()
    monkeypatch.setattr(interface, 'TIMESFM_MIN_POINTS', 500)
    assert 'and at least 500 values per stream. Streams below that' in page()


def test_the_engine_line_says_how_many_values_timesfm_needs_from_the_engines_constant_and_not_a_second_number(
        browser, monkeypatch):
    """updateStreamMeta said '(until 350 points and 4 GB of free memory)' of a stream TimesFM is chosen for and not running
    on: the 350 typed in the script, and 'points' where the page says values. It is the template's {{ timesfmMinValues }}."""
    from satoriengine.veda.adapters import interface

    def page():
        r = browser.get('/local-predictions')
        assert r.status_code == 200
        return ' '.join(r.get_data(as_text=True).split())

    assert interface.TIMESFM_MIN_POINTS == 350
    assert '(until 350 values and 4 GB of free memory)' in page() and 'until 350 points' not in page()
    monkeypatch.setattr(interface, 'TIMESFM_MIN_POINTS', 500)
    assert '(until 500 values and 4 GB of free memory)' in page()
    assert '350' not in page()


def a_card(card_id):
    """One card of Local predictions' adapter choice, as the template has it, in plain text (its tags taken out)."""
    page = (TEMPLATES / 'local_predictions.html').read_text()
    start = page.index(f'id="{card_id}"')
    ends = [page.find(after, start) for after in ('class="mode-card"', 'class="adapter-actions"')]      # the next card, or the last's end
    return ' '.join(re.sub(r'<[^>]+>', ' ', page[start:min(e for e in ends if e != -1)]).split())


def class_labels():
    """The page's own ADAPTER_CLASS_LABELS (the names the Engine line gives each model), by adapter class."""
    page = (TEMPLATES / 'local_predictions.html').read_text()
    literal = re.search(r'^const ADAPTER_CLASS_LABELS = \{(.*?)\};', page, re.M | re.S).group(1)
    return dict(re.findall(r"(\w+): '([^']*)'", literal))


def test_the_automatic_card_names_each_model_by_the_name_the_engine_line_gives_it():
    """The card said '(Neighbours)' for what the Engine line and Settings call Related streams. The name in brackets is the
    page's ADAPTER_CLASS_LABELS, the one list of them."""
    labels = class_labels()
    assert labels['NeighboursAdapter'] == 'Related streams'
    from web.my_life import MADE_WITH
    card = a_card('adapterCardAuto')
    for adapter in ('ETSAdapter', 'NeighboursAdapter', 'TimesFmAdapter'):
        assert f'{MADE_WITH[adapter]} ({labels[adapter]}' in card, (adapter, card)
    assert '(Neighbours)' not in card and 'Neighbours' not in card


def test_the_automatic_card_says_beaten_the_last_value_once_and_then_that_it_uses_the_first_that_does():
    """The card said 'has beaten the last value' of the daily pattern and again of the models tried after it: the second
    is 'and uses the first that does'."""
    card = a_card('adapterCardAuto')
    assert card.count('beaten the last value') == 1
    assert 'and uses the first that does ' in card + ' '
    assert 'uses it only where it has beaten the last value on that stream\'s own history' in card


def a_choice_in_settings(name):
    """The adapter class Settings' choice `name` gives (engine.ADAPTER_REGISTRY): where TimesFM cannot be imported (no torch
    in this environment) a stand-in that declines every stream, as the real one does below TIMESFM_MIN_POINTS values."""
    from satoriengine.veda.engine import ADAPTER_REGISTRY
    return ADAPTER_REGISTRY[name] or type('TimesFmAdapter', (), {'condition': staticmethod(lambda **kwargs: 0.0)})


def a_stream_model_under(chosen, values=100):
    """A StreamModel of `values` daily values whose Settings choice is `chosen` (an adapter class), the auto chain behind it
    as engine.buildPreferredAdapters puts it."""
    import pandas as pd
    from satoriengine.veda.adapters import StarterAdapter, XgbAdapter
    from satoriengine.veda.engine import StreamModel
    model = StreamModel()
    model.preferredAdapters = [chosen, XgbAdapter, StarterAdapter]
    model.defaultAdapters = [XgbAdapter, StarterAdapter]
    model.failedAdapters, model.cpu, model.horizonSeconds = [], 4, None
    model.data = pd.DataFrame({'date_time': pd.date_range('2026-01-01', periods=values, freq='D', tz='UTC'),
                               'value': range(values), 'id': [str(i) for i in range(values)]})
    return model


def an_extra_forecasts_in_place_of_the_default_model(model):
    """StreamModel._usesExtra for a default model that gives the last value, with an extra that passed at the stream's horizon."""
    from satoriengine.veda.adapters import XgbAdapter
    model.extra, model._extraHorizon = object(), model.horizonSeconds
    return model._usesExtra(XgbAdapter(uid='x'))


def test_the_ets_card_says_what_a_stream_does_where_ets_has_not_won_and_that_the_other_extras_are_not_tried():
    """The card said 'Everywhere else the stream runs as Automatic'. It does not: with ETS chosen in Settings the stream is
    not on Automatic (StreamModel._automatic), so where ETS has not won it forecasts with the daily pattern, or the last
    value where that has not won either (_forecaster), and the other extras (Related streams, TimesFM) are not tried:
    _tryExtras and _usesExtra need _automatic()."""
    from satoriengine.veda.adapters import ETSAdapter, XgbAdapter
    from satoriengine.veda.engine import AUTO_EXTRAS
    model = a_stream_model_under(ETSAdapter)                                      # ETS chosen in Settings
    assert not model._automatic() and not an_extra_forecasts_in_place_of_the_default_model(model)
    assert an_extra_forecasts_in_place_of_the_default_model(a_stream_model_under(XgbAdapter))    # on Automatic one does
    labels = class_labels()
    others = {a.__name__ for a in AUTO_EXTRAS} - {'ETSAdapter'}
    assert others <= {'NeighboursAdapter', 'TimesFmAdapter'}                   # the two the card names are all there are
    card = a_card('adapterCardEts')
    assert 'runs as Automatic' not in card and 'Everywhere else' not in card
    assert ('Where it has not, the stream uses the daily pattern where that has beaten the last value, and the last value '
            'where it has not') in card
    assert f"({labels['NeighboursAdapter']} and {labels['TimesFmAdapter']} are tried only on Automatic)" in card


def test_the_ets_card_gives_what_ets_was_tested_on_and_not_every_stream():
    """'In tests on prices and hourly temperature it almost never beat the last value a day ahead' is of the network's price
    and temperature streams, which are predicted CENTRAL_HORIZON_SECONDS ahead: a private stream has no horizon (its next
    value is predicted), and was not what was tested."""
    from satoriengine.veda.engine import CENTRAL_HORIZON_SECONDS
    assert CENTRAL_HORIZON_SECONDS == 24 * 3600
    card = a_card('adapterCardEts')
    assert ("In tests on the network's price and temperature streams, which are predicted a day ahead, it almost never beat "
            "the last value, so expect it to be used on few of them") in card
    assert 'expect nearly every stream' not in card and 'on prices and hourly temperature' not in card


@pytest.mark.parametrize('path', ['/my-life', '/local-predictions'])
def test_a_page_names_its_icon_and_the_icon_is_served(browser, path):
    """A browser asked the server for /favicon.ico on every page load, and got a 404 (base.html named no icon): the head
    names the logo the navbar shows, and the file is served."""
    r = browser.get(path)
    assert r.status_code == 200
    icon = re.search(r'<link rel="icon" type="image/svg\+xml" href="([^"]+)"', r.get_data(as_text=True))
    assert icon, 'the page names no icon'
    served = browser.get(icon.group(1))
    assert served.status_code == 200 and served.mimetype == 'image/svg+xml'
    assert b'<svg' in served.get_data()


def test_the_timesfm_card_says_what_a_stream_does_where_timesfm_has_not_won_or_cannot_be_used():
    """The card said 'Everywhere else the stream runs as Automatic' and 'use Automatic until they qualify'. With TimesFM
    chosen in Settings the stream is not on Automatic (StreamModel._automatic), so a stream TimesFM declines (under
    TIMESFM_MIN_POINTS values, or on a machine that cannot hold it: chooseAdapter goes on down the chain) or has not beaten
    the last value on is forecast with the daily pattern, or the last value where that has not won either, and the other
    extras (ETS, Related streams) are not tried: _tryExtras and _usesExtra need _automatic()."""
    from satoriengine.veda.adapters import XgbAdapter
    from satoriengine.veda.engine import AUTO_EXTRAS
    chosen = a_choice_in_settings('timesfm')
    model = a_stream_model_under(chosen)                                          # 100 values: under TIMESFM_MIN_POINTS
    assert chosen.condition(data=model.data) == 0
    assert model.chooseAdapter() is XgbAdapter                                    # the daily pattern, as the card says
    assert not model._automatic() and not an_extra_forecasts_in_place_of_the_default_model(model)
    labels = class_labels()
    others = {a.__name__ for a in AUTO_EXTRAS} - {'TimesFmAdapter'}
    assert others <= {'ETSAdapter', 'NeighboursAdapter'}                          # the two the card names are all there are
    card = a_card('adapterCardTimesfm')
    assert 'runs as Automatic' not in card and 'Everywhere else' not in card and 'use Automatic' not in card
    assert ("Where it has not, the stream uses the daily pattern where that has beaten the last value, and the last value "
            "where it has not") in card
    assert f"({labels['ETSAdapter']} and {labels['NeighboursAdapter']} are tried only on Automatic)" in card
    assert ('are not forecast with it until they qualify: they use the daily pattern or the last value, so you can select '
            'it safely now') in card


def test_the_automatic_card_names_what_it_tries_in_the_engines_order_and_my_lifes_words(browser):
    """The card said Automatic tries ETS and then TimesFM, when the engine tries ETS, Neighbours, TimesFM (engine.AUTO_EXTRAS,
    in that order): each is named in My life's words for it (my_life.MADE_WITH), in the engine's order. Where torch is not
    installed AUTO_EXTRAS has no TimesFM, but the card names it for the machines that can hold it, last."""
    from satoriengine.veda.engine import AUTO_EXTRAS
    from web.my_life import MADE_WITH
    names = [a.__name__ for a in AUTO_EXTRAS]
    if 'TimesFmAdapter' not in names:
        names.append('TimesFmAdapter')
    r = browser.get('/local-predictions')
    assert r.status_code == 200
    page = ' '.join(r.get_data(as_text=True).split())
    card = page[page.index('Where the pattern has not, it tries'):]
    card = card[:card.index('</li>')]
    places = [card.find(MADE_WITH[name]) for name in names]
    assert -1 not in places, f'the card does not say {[MADE_WITH[n] for n, p in zip(names, places) if p == -1]}'
    assert places == sorted(places)


# ── A phone's location stream: its person's places ──────────────────

HOME, WORK = (35.60, 139.70), (35.68, 139.76)


@pytest.fixture
def phone(neuron, monkeypatch):
    """A person at home, and at work on two weekdays from 9 to 17, in Tokyo; it is the evening of the second."""
    db = neuron.networkDB
    db.set_meta(ingest.META_PUBKEY, INGEST)
    db.subscribe({'stream_name': LOC, 'nostr_pubkey': INGEST, 'privacy': 'private'}, RELAY)
    derived.set_owner_tz(db, 'Asia/Tokyo')

    def post(day, hour, where):
        at = epoch(2026, 12, day, tz='Asia/Tokyo') + round(hour * 3600)
        _obs(db, LOC, INGEST, at, {**LOCATION, 'lat': where[0], 'lon': where[1], 'tst': at})
    post(14, 0, HOME)
    for day in (15, 16):
        for leaves, a, b in ((8.25, HOME, WORK), (17, WORK, HOME)):
            for k in range(6):
                post(day, leaves + k * 0.15, [x + (y - x) * (k + 1) / 6 for x, y in zip(a, b)])
    now = epoch(2026, 12, 16, 20, tz='Asia/Tokyo')
    monkeypatch.setattr('web.my_life.time', SimpleNamespace(time=lambda: now))
    monkeypatch.setattr('web.own._now', lambda: now)
    return neuron


def test_a_phones_location_shows_where_its_person_is_and_will_be(phone, browser):
    card = streams(browser)[LOC]
    assert card['latest']['text'] == '35.6000 N, 139.7000 E · battery 81% · wifi'
    assert card['places']['now'] == {'at': 'place', 'name': 'Home', 'since': epoch(2026, 12, 16, 17, tz='Asia/Tokyo') + 2700}
    assert [(p['name'], p['visits']) for p in card['places']['places']] == [('Home', 3), ('Place 2', 2)]
    assert [v['name'] for v in card['places']['tomorrow']] == ['Home', 'Place 2', 'Home']
    assert 'visits' not in card['places']
    assert streams(browser)[LOC]['accuracy']['headline'].endswith('% of hours right')


def test_only_a_phones_location_has_places(neuron, browser):
    _world(neuron)
    listed = streams(browser)
    assert listed[LOC]['places'] and listed[KM]['places'] is None and listed['lunch']['places'] is None


def test_a_place_takes_the_name_its_person_gives(phone, browser):
    place = streams(browser)[LOC]['places']['places'][1]
    said = {'lat': place['lat'], 'lon': place['lon']}
    assert browser.post('/api/my-life/place', json={**said, 'name': 'Work'}).get_json() == {'success': True}
    card = streams(browser)[LOC]['places']
    assert [p['name'] for p in card['places']] == ['Home', 'Work'] and card['tomorrow'][1]['name'] == 'Work'
    browser.post('/api/my-life/place', json={**said, 'name': ''})
    assert streams(browser)[LOC]['places']['places'][1]['name'] == 'Place 2'


@pytest.mark.parametrize('body', [None, [], {}, {'lat': 1, 'lon': 2}, {'lat': 'a', 'lon': 2, 'name': 'x'}, {'lat': 1, 'lon': True, 'name': 'x'},
                                  {'lat': 91, 'lon': 2, 'name': 'x'}, {'lat': 1, 'lon': 2, 'name': 'x' * 41}])
def test_a_name_that_cannot_be_kept_is_refused_in_words(phone, browser, body):
    r = browser.post('/api/my-life/place', json=body)
    assert r.status_code == 400 and r.get_json()['error']
    assert not phone.networkDB.get_meta('place_names')


def test_naming_a_place_needs_the_login(agent, phone):
    assert agent.post('/api/my-life/place', json={'lat': 1, 'lon': 2, 'name': 'x'}).status_code == 302


@pytest.mark.parametrize('skill, state, headline, detail', [
    (None, 'too_few', 'No forecast is scored yet', 'The first is after two whole days of places'),
    ({'right': 0.764, 'yesterday': 0.7, 'week': None, 'hours': 55}, 'closer', '76% of hours right',
     'Guessing the place of a day before: 70% (55 hours, up to 28 days)'),
    ({'right': 0.5, 'yesterday': 0.6, 'week': None, 'hours': 48}, 'further', '50% of hours right',
     'Guessing the place of a day before: 60% (48 hours, up to 28 days)'),
    ({'right': 0.501, 'yesterday': 0.5, 'week': None, 'hours': 48}, 'as_close', '50% of hours right',
     'Guessing the place of a day before: 50% (48 hours, up to 28 days)'),
    # The same weekday a week before is the harder guess after a weekend: the forecast is held to the better of the two.
    ({'right': 0.78, 'yesterday': 0.64, 'week': 0.7, 'hours': 600}, 'closer', '78% of hours right',
     'Guessing the place of a day before: 64% (600 hours, up to 28 days), of a week before: 70%'),
    ({'right': 0.78, 'yesterday': 0.64, 'week': 0.81, 'hours': 600}, 'further', '78% of hours right',
     'Guessing the place of a day before: 64% (600 hours, up to 28 days), of a week before: 81%'),
    ({'right': 0.78, 'yesterday': 0.64, 'week': 0.784, 'hours': 600}, 'as_close', '78% of hours right',
     'Guessing the place of a day before: 64% (600 hours, up to 28 days), of a week before: 78%')])
def test_how_the_forecasts_of_places_did_in_words(skill, state, headline, detail):
    from web.my_life import places_accuracy_words
    said = places_accuracy_words(skill)
    assert (said['state'], said['headline'], said['detail'], said['track_record']) == (state, headline, detail, skill)


def tokyo(day, hour):
    return epoch(2026, 12, day, tz='Asia/Tokyo') + hour * 3600


def a_phone(**over):
    """The page's answer for a phone, whose person is at home (over: what of its places differs)."""
    return an_answer(stream=LOC, predicted=False, next=None, latest={'text': 'the point', 'at': 7}, places={
        'tz': 'Asia/Tokyo', 'now': {'at': 'place', 'name': '<b>Home</b>', 'since': 5}, 'skill': None,
        'today': [], 'tomorrow': [
            {'place': 0, 'name': '<b>Home</b>', 'start': tokyo(17, 0), 'end': tokyo(17, 8), 'chance': 0.914},
            {'place': 1, 'name': 'Work', 'start': tokyo(17, 9), 'end': tokyo(17, 17), 'chance': 0.61},
            {'place': 0, 'name': '<b>Home</b>', 'start': tokyo(17, 18), 'end': tokyo(18, 0), 'chance': 0.8}],
        'places': [{'place': 0, 'name': '<b>Home</b>', 'lat': 35.6, 'lon': 139.7, 'visits': 1, 'last': 9}], **over})


def words(html):
    return ' '.join(unescape(re.sub(r'<[^>]+>', ' ', html)).split())


@needs_node
def test_the_card_of_a_phone_says_where_and_when_in_the_persons_own_hours():
    page = (TEMPLATES / 'my_life.html').read_text()
    html = render(page, a_phone())
    shown = words(html)
    assert '<b>' not in html
    assert 'Latest <b>Home</b> Since T5 the point, T7' in shown
    assert re.search(r'Today No place is likely enough to say Tomorrow <b>Home</b> Until 0?8:00( AM)?, 91% likely '
                     r'Work 0?9:00( AM)? to (17:00|0?5:00 PM), 61% likely <b>Home</b> From (18:00|0?6:00 PM), 80% likely', shown)
    assert '1 place <b>Home</b> 1 visit, last T9, at 35.6, 139.7 Rename' in shown
    assert 'Not predicted' not in shown


@needs_node
@pytest.mark.parametrize('places, latest', [
    ({'now': None, 'places': []}, 'No place yet A place is where the phone stays for 20 minutes the point, T7'),
    ({'now': {'at': 'moving', 'name': None, 'since': 6}}, 'On the move Since T6 the point, T7'),
    ({'now': {'at': 'unknown', 'name': None, 'since': 6}}, 'Not heard from Since T6 the point, T7')])
def test_the_card_of_a_phone_that_is_at_no_place_says_so(places, latest):
    page = (TEMPLATES / 'my_life.html').read_text()
    assert latest in words(render(page, a_phone(**places)))


@needs_node
@pytest.mark.parametrize('start, end, here, says', [
    ((17, 0), (18, 0), False, 'All day'), ((17, 21), (18, 0), True, 'For the rest of the day'), ((17, 13), (17, 17), True, 'Until')])
def test_when_a_visit_is(start, end, here, says):
    page = (TEMPLATES / 'my_life.html').read_text()
    visit = json.dumps({'start': tokyo(*start), 'end': tokyo(*end)})
    done = subprocess.run(['node', '-e', function_source(page, 'whenText')
                           + f'; console.log(whenText({visit}, "Asia/Tokyo", {json.dumps(here)}))'],
                          capture_output=True, text=True, timeout=60)
    assert done.stdout.strip().startswith(says), done.stderr
