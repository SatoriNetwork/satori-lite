"""The My life page: each private stream of the person's, its latest value and when, the next prediction, and how its
past predictions have scored. Behind the usual login (the agent's token is no login for it).

The numbers are not computed here. The pairing of a prediction with its answer (the next value, or the one its horizon aimed at), and the track
record over the pairs (skill against repeating the last value), are web/own.py's: `own.prediction_record`, the code
/api/own/predictions answers from. This file only puts them in words (`accuracy_words`) and a value in the way a person
reads it (`readable`); the template places them. A phone's location stream has its places instead (satorineuron.places):
where the person is, where they will be today and tomorrow, and how those forecasts did.
"""
import logging
import math
import time
from collections import Counter

from flask import Blueprint, Response, jsonify, render_template, request

from satorineuron import derived, ingest, places, relay_ids
from satorineuron.network_db import stored_value
from satorineuron.places import holding
from web import own, routes

my_life = Blueprint('my_life', __name__)
logger = logging.getLogger(__name__)

CUT = 200                      # a value is shown to this many characters, ending '…' when cut
BATTERY = {2: 'charging', 3: 'full'}                  # OwnTracks' `bs`: 1 is unplugged, nothing to say of it
CONNECTION = {'w': 'wifi', 'm': 'mobile data', 'o': 'offline'}


# ── A value, as a person reads it ───────────────────────────────────

def figure(x, digits):
    """A number as it reads: `digits` significant digits (never fewer whole digits than it has), thousands separators,
    no trailing zeros. 6.667241379 is '6.66724' at 6 and '6.67' at 3; 1234.5678 is '1,234.57'."""
    if x == 0:
        return '0'
    if abs(x) >= 1e15 or abs(x) < 1e-9:
        return f'{x:.{digits}g}'
    decimals = max(0, digits - 1 - math.floor(math.log10(abs(x))))
    text = f'{round(x, decimals):,.{decimals}f}'
    return text.rstrip('0').rstrip('.') if '.' in text else text


def cut(text):
    text = text.strip()
    return text if len(text) <= CUT else text[:CUT - 1].rstrip() + '…'


def _piece(value):
    """One value inside a longer text: a number as a figure, a flag as yes or no, text as it is. None for a value that
    has no place in a line of words (nothing, or something that holds more)."""
    if isinstance(value, bool):
        return 'yes' if value else 'no'
    if own.is_number(value):
        return figure(value, 6)
    if isinstance(value, str):
        return value.strip() or None
    return None


def coordinates(lat, lon):
    """'51.5000 N, 0.1000 W', as every place on the page reads."""
    return f'{abs(lat):.4f} {"N" if lat >= 0 else "S"}, {abs(lon):.4f} {"E" if lon >= 0 else "W"}'


def _place(point):
    """A location as words: '51.5000 N, 0.1000 W · battery 81%, charging · wifi', or None when it has no place."""
    lat, lon = point.get('lat'), point.get('lon')
    if not (own.is_number(lat) and own.is_number(lon)):
        return None
    parts = [coordinates(lat, lon)]
    battery = []
    if own.is_number(point.get('batt')):
        battery.append(f'battery {figure(point["batt"], 3)}%')
    if BATTERY.get(point.get('bs')):
        battery.append(BATTERY[point['bs']])
    if battery:
        parts.append(', '.join(battery))
    if CONNECTION.get(point.get('conn')):
        parts.append(CONNECTION[point['conn']])
    return ' · '.join(parts)


def _transition(point):
    """OwnTracks' entering or leaving a place, as words; None for any other event."""
    verb = {'enter': 'Entered', 'leave': 'Left'}.get(point.get('event'))
    if not verb:
        return None
    desc = point.get('desc')
    return f'{verb} {desc.strip() if isinstance(desc, str) and desc.strip() else "a place"}'


def _pieces(point):
    """Any other object as 'key: value, key: value': without the keys that start with _, a nested value or a nothing."""
    shown = []
    for key, value in point.items():
        text = None if str(key).startswith('_') else _piece(value)
        if text is not None:
            shown.append(f'{key}: {text}')
    return ', '.join(shown) or 'nothing to show'


def readable(value):
    """A stored value as a person reads it: a figure, some words, a place, a list's items or an object's pieces; never
    its JSON."""
    if isinstance(value, dict):
        kind = value.get('_type')
        text = (kind == 'location' and _place(value)) or (kind == 'transition' and _transition(value))
        return cut(text or _pieces(value))
    if isinstance(value, list):
        return cut(', '.join(filter(None, map(_piece, value))) or 'nothing to show')
    return cut(_piece(value) or str(value if value is not None else ''))


# ── How the past predictions scored, in words ───────────────────────

def accuracy_words(record, predicting, numeric):
    """The track record (own.prediction_record's), said plainly. `numeric` is whether the stream holds numbers (only
    those are scored). A state the page can place, a headline and a detail."""
    if not predicting:
        return {'state': 'not_predicted', 'headline': 'Not scored',
                'detail': 'The node does not predict this stream.', 'track_record': None}
    if not numeric:
        return {'state': 'only_numbers', 'headline': 'Not scored',
                'detail': 'Only streams of numbers are scored.', 'track_record': record}
    n = record['scored']
    if n < own.SKILL_MIN_SCORED:
        return {'state': 'too_few', 'headline': 'Too few predictions are scored yet',
                'detail': f'{n} of {own.SKILL_MIN_SCORED} scored so far', 'track_record': record}
    headline = f'Off by {figure(record["mean_abs_error"], 3)} on average'
    skill = record['skill']
    if skill is None:
        state, detail = 'unchanging', 'The value never changed, so repeating the last value was never off'
    else:
        percent = int(abs(skill) * 100 + 0.5)
        if percent == 0:
            state, detail = 'as_close', 'As close as repeating the last value'
        elif skill > 0:
            state, detail = 'closer', f'{percent}% closer than repeating the last value'
        else:
            state, detail = 'further', f'{percent}% further off than repeating the last value'
    return {'state': state, 'headline': headline, 'detail': f'{detail} ({n} predictions)', 'track_record': record}


def places_accuracy_words(skill):
    """How the forecasts of where the person would be did (places.life's `skill`), in the same shape."""
    if skill is None:
        return {'state': 'too_few', 'headline': 'No forecast is scored yet',
                'detail': 'The first is after two whole days of places', 'track_record': None}
    right, before, week = (v if v is None else int(v * 100 + 0.5) for v in map(skill.get, ('right', 'yesterday', 'week')))
    best = before if week is None else max(before, week)  # the forecast is held to the better of the two simple guesses
    return {'state': 'closer' if right > best else 'further' if right < best else 'as_close',
            'headline': f'{right}% of hours right',
            'detail': f'Guessing the place of a day before: {before}% ({skill["hours"]} hours, up to 28 days)'
                      + ('' if week is None else f', of a week before: {week}%'),
            'track_record': skill}


# ── What made the next prediction, in words ─────────────────────────

# What each adapter forecasts from, for 'Made with {this}: it beat repeating the last value on this stream's past'. True of
# any stream, the user's or the network's (the Engine line of Local predictions shows the same words for each). The engine
# names an adapter as forecasting a stream (StreamModel.forecastsWith) only once it has beaten the last value on the
# stream's own past. A name not here is shown as it is.
MADE_WITH = {
    'ETSAdapter': "smoothing of this stream's own past values",
    'XgbAdapter': "a model trained on this stream's own past values",
    'XgbTreesAdapter': "a model trained on this stream's own past values",
    'NeighboursAdapter': "the values of other streams as well as this one's",
    'TimesFmAdapter': 'a model trained beforehand on many other streams',
    'ChronosAdapter': 'a compact model trained beforehand on many other streams',
}


# The outside forecasts a model may take as an input (satorineuron/explore.py `sources`), by the first part of their name,
# with the credit their licence asks for. One not here is shown by its name.
SOURCES = {'ifs': "ECMWF's weather forecast (from ECMWF open data, CC BY 4.0)"}


def sources_by_uuid(startup):
    """{uuid in the engine: words} of the outside forecasts central lists for this neuron."""
    from satorineuron import explore
    plan = getattr(startup, '_networkPlan', None) or {}
    return {relay_ids.relay_uuid(name, key): SOURCES.get(name.split('.')[0], name)
            for name, (key, _) in explore.sources(plan.get('streams')).items()}


def helped_by(model, sources):
    """The words of the outside forecasts a model forecasts with now (`sources`: sources_by_uuid's), None for none."""
    if not sources or own.forecasts_with(model) not in ('NeighboursAdapter', 'ChronosAdapter'):
        return None
    used = getattr(getattr(model, 'extra', None), 'neighbours', ())
    return ' and '.join(dict.fromkeys(sources[uuid] for uuid in used if uuid in sources)) or None


def made_with_words(adapter, values, numeric=True):
    """What forecasts the stream, said plainly: `adapter` is own._forecasts_with's answer (own.LAST_VALUE, an adapter's
    name, or None when it is not known), `values` how many values the stream holds, `numeric` whether the engine takes its
    values (numbers, a number's string form, a Base bridge's object).
    None when it is not known. A stream on the last value that holds fewer values than the engine's check starts from
    says it is waiting for them; one that holds words says no model takes them (it is the last value whatever it holds)."""
    if adapter is None:
        return None
    if adapter == own.LAST_VALUE:
        if not numeric:
            return {'adapter': adapter,
                    'text': 'Next prediction is repeating the last value: only streams of numbers have a model'}
        from satoriengine.veda.adapters import interface          # the engine's count, read when it is asked for
        needed = interface.SHORT_MIN_VALUES
        why = (f'waiting for {needed} values ({values} so far)' if values < needed
               else "no model beats it on this stream's past right now")
        return {'adapter': adapter, 'text': f'Next prediction is repeating the last value: {why}'}
    return {'adapter': adapter,
            'text': f"Made with {MADE_WITH.get(adapter, adapter)}: it beat repeating the last value on this stream's past"}


def made_with_model(model):
    """made_with_words for one engine model of a stream, by the values it holds (its data): what Local predictions' Engine
    line says, in the words My life has. None when the model cannot say what forecasts or holds no data."""
    data = getattr(model, 'data', None)
    return None if data is None else made_with_words(own.forecasts_with(model), len(data))


# ── The wait for a daily stream's first value, in words ─────────────

def _span(seconds):
    """A wait as a person says it: whole hours when it is (3 hours, 1 hour), else minutes (90 minutes)."""
    hours, spare = divmod(seconds, 3600)
    count, unit = (hours, 'hour') if hours and not spare else (round(seconds / 60), 'minute')
    return f'{count} {unit}' + ('' if count == 1 else 's')


def waiting_words(rules):
    """What the first value of a derived stream waits for, from its rules (derived.rules): the first window is the first
    whole one (the part day of its first point has no value, which cannot be amended), and it is made `grace` after it
    ends. The runner's own numbers, so the words cannot differ from what it does."""
    unit = rules['unit']
    return f"The first number is for the first whole {unit}. It comes {_span(rules['grace'])} after that {unit} ends."


# ── What a card is headed with ──────────────────────────────────────

PHONE_HEADINGS = {'location': 'Where you are', 'transition': 'Places entered and left'}     # by Ingest's kinds of point
KM_HEADING = 'Kilometres a day'
# The ways a km_moved stream's name says no more than its heading: `<input>-km-moved` is what the neuron calls one
# made with no name (/api/network/derived), and the others are km a day in other words.
KM_NAMES = ('km-moved', 'km-a-day', 'km-per-day')


def _plain_heading(stream):
    """(heading, phone or None) in plain words for a stream (own.stream_entries') the neuron named itself; else None:
    the person or their agent named it, and it is headed with that."""
    name = stream['stream']
    if stream['kind'] == 'raw':                                     # Ingest's: a phone's
        found = ingest.phone_of(name)
        return (PHONE_HEADINGS[found[1]], found[0]) if found and found[1] in PHONE_HEADINGS else None
    derived_from = stream.get('derived_from')
    if not derived_from or derived_from['transform'] != 'km_moved':
        return None
    source = derived_from['inputs'][0]['stream']
    found = ingest.phone_of(source)
    before = ('', f'{source}-') + ((f'owntracks-{found[0]}-',) if found else ())
    if name not in {start + words for start in before for words in KM_NAMES}:
        return None
    return KM_HEADING, found[0] if found else None


def headings(streams):
    """What the card of each of `streams` is headed with, in their order: plain words for one the neuron named, with
    the phone's name when there are two phones', else its own name. No two cards are headed alike: two that would be
    keep their names."""
    plain = [_plain_heading(s) for s in streams]
    phones = {found[1] for found in plain if found and found[1]}
    words = [s['stream'] if not found else f'{found[0]} ({found[1]})' if found[1] and len(phones) > 1 else found[0]
             for s, found in zip(streams, plain)]
    times = Counter(words)
    return [w if times[w] == 1 else s['stream'] for s, w in zip(streams, words)]


# ── The streams ─────────────────────────────────────────────────────

def _entry(startup, stream):
    db = startup.networkDB
    name, provider, predicted = stream['stream'], stream['provider'], stream['predicting']
    newest = db.observed_page(name, provider, None, 1)
    raw = stored_value(newest[0][3]) if newest else None
    numeric = raw is None or own.is_number(raw)           # what own scores
    made_with = None
    if predicted:                                         # what the engine models is its own rule, asked, not copied
        taken = raw is None or startup._numericObservationValue(raw) is not None
        made_with = made_with_words(own._forecasts_with(startup, name, provider), db.observed_extent(name, provider)[0],
                                    taken)
    latest = {'text': readable(raw), 'at': newest[0][0]} if newest and raw is not None else None
    rules = derived.rules(db, name)                       # a derived stream's value is stamped at its window's end
    if latest and rules:
        latest['day'] = derived.day_of(latest['at'], rules['tz'])
    where = None
    if places.is_location(name, provider, ingest.ingest_pubkey(db)):
        now = int(time.time())
        where = places.life(db, name, provider, now)
        del where['visits']                               # the page says each place's last, the agent's route has them all
        for place in where['places']:
            place['where'] = coordinates(place['lat'], place['lon'])
        if not places.left_today(now, where['tz']):
            where['today'] = None                         # none of today is left to say anything of
    pairs, record = own.prediction_record(startup, name, provider) if predicted else ([], None)
    open_one = pairs[0] if pairs and pairs[0]['actual'] is None else None
    return {'stream': name, 'provider': provider, 'predicted': predicted, 'latest': latest,
            'waiting': waiting_words(rules) if rules and not latest else None,
            'next': {'text': readable(open_one['value']), 'made_at': open_one['made_at']} if open_one else None,
            'made_with': made_with, 'places': where,
            'accuracy': places_accuracy_words(where['skill']) if where else accuracy_words(record, predicted, numeric)}


def private_streams(startup):
    """Each private stream of the person's, by name: not a stream's own predictions, nor a public stream, nor the Satori
    Network's."""
    mine = sorted((s for s in own.stream_entries(startup) if s['private'] and s['kind'] != 'prediction'),
                  key=lambda s: s['stream'].lower())
    return [{**_entry(startup, s), 'heading': heading} for s, heading in zip(mine, headings(mine))]


@my_life.route('/my-life')
@routes.login_required
def page():
    from satorineuron import VERSION
    return render_template('my_life.html', version=VERSION)


@my_life.route('/api/my-life')
@routes.login_required
def data():
    startup = routes.get_startup()
    if startup is None:
        return jsonify({'error': 'The node has not started yet; try again in a minute.'}), 503
    try:
        return jsonify({'streams': private_streams(startup), 'phone': holding.holds(startup.networkDB)})
    except Exception:
        logger.exception('My life could not read the streams')
        return jsonify({'error': "Your streams could not be read. The node's log says why."}), 500


@my_life.route('/api/my-life/place', methods=['POST'])
@routes.login_required
def name_place():
    """The person's name for the place at `lat`, `lon`; an empty `name` takes it away."""
    startup = routes.get_startup()
    if startup is None:
        return jsonify({'error': 'The node has not started yet; try again in a minute.'}), 503
    body = request.get_json(silent=True)
    lat, lon, name = (body.get(k) if isinstance(body, dict) else None for k in ('lat', 'lon', 'name'))
    if not (own.is_number(lat) and own.is_number(lon) and abs(lat) <= 90 and abs(lon) <= 180 and isinstance(name, str)):
        return jsonify({'error': 'lat, lon and name are needed: a place and what to call it'}), 400
    try:
        places.name_place(startup.networkDB, lat, lon, name)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    return jsonify({'success': True})


# ── Your phone's location: Download and Wipe (satorineuron.places.holding) ──

@my_life.route('/api/my-life/location')
@routes.login_required
def location_file():
    """Every point held here from the person's phones, their places' names and daily kilometres, as one JSON file."""
    startup = routes.get_startup()
    if startup is None:
        return jsonify({'error': 'The node has not started yet; try again in a minute.'}), 503
    response = Response(holding.export(startup.networkDB, startup.nostrPubkey), mimetype='application/json')
    day = time.strftime('%Y-%m-%d', time.gmtime())
    response.headers['Content-Disposition'] = f'attachment; filename="phone-location-{day}.json"'
    response.headers['Cache-Control'] = 'no-store'
    return response


@my_life.route('/api/my-life/location/wipe', methods=['POST'])
@routes.login_required
def location_wipe():
    """Delete it all, here and on the relay; `relay_replaced` False says the relay's copy is still there. A JSON body,
    which a form on another site cannot send."""
    if not isinstance(request.get_json(silent=True), dict):
        return jsonify({'error': 'A JSON body is needed'}), 400
    startup = routes.get_startup()
    if startup is None:
        return jsonify({'error': 'The node has not started yet; try again in a minute.'}), 503
    try:
        replaced = holding.wipe(startup)
    except holding.NotWiped as e:
        logger.exception('The phone location was not wiped')
        return jsonify({'error': f'Not wiped: {e}. Press Wipe again.'}), 500
    return jsonify({'success': True, 'relay_replaced': replaced})
