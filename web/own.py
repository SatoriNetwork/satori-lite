"""An agent's access to this neuron (docs/agent-mcp.md).

Two parts, kept apart:
  - the panel's routes (/api/agent-token): the person, in the unlocked browser, makes, sees the state of, and revokes the
    agent token (satorineuron/agent_token.py); the usual login_required;
  - the agent's routes (/api/own/...): the streams, a stream's history, a stream's predictions and how they have
    scored, the person's places (where they were, are and will be), and a value logged to a private stream of the person's. Every one is behind `agent_token_required` and
    answers to nothing else: the browser's session is no token, and a token is no session (no other route takes it).

The routes touch only startup.networkDB, startup.nostrPubkey, startup._networkPlan and _networkHorizon (which reads it),
startup.aiengine, the network loop
(startup._networkLoop) and the token file in the config folder: not the wallet, so they answer on a neuron no browser
has unlocked. A route added here later is held to the token by the test that walks the url_map
(tests/unit/test_own_routes.py).
"""
import asyncio
import concurrent.futures
import functools
import logging
import math
import os
import re
import threading
import time
from bisect import bisect_left, bisect_right

from flask import Blueprint, jsonify, request

from satorineuron import agent_token, ingest, places, relay_ids
from satorineuron.network_db import (
    foreign_prediction_refusal, is_private, stored_value, stream_cap_refusal)
from web import routes, tls

own = Blueprint('own', __name__)
logger = logging.getLogger(__name__)

KINDS = ('raw', 'derived', 'mine', 'prediction', 'subscribed', 'network')
HISTORY_DEFAULT, HISTORY_MAX = 100, 1000
PREDICTIONS_DEFAULT, PREDICTIONS_MAX = 50, 1000
SKILL_MIN_SCORED = 5      # skill is not given on fewer scored pairs than this: a mean of two says nothing
LOG_WAIT = 120            # seconds a log waits for the save: the engine may be training; past it the answer is a 504
LOG_AHEAD = 60            # a value may be dated this many seconds ahead of the clock, no more (the clocks differ)

CONFIDENCE_NOTE = (
    "There is no confidence number: the engine gives no probability with a forecast. How sure "
    "is read from track_record (skill is 1 - mean_abs_error / last_value_mean_abs_error over every scored pair stored "
    "for the stream: above 0 the forecasts beat repeating the last value, 0 or below they do not, null when under "
    f"{SKILL_MIN_SCORED} pairs are scored or the last value was never off) and from forecasts_with ('last value' means "
    "the model did not beat it, so the forecast is the last value).")


def _config_folder() -> str:
    """Where the token's hash is kept: the mounted config folder, so it survives an update."""
    from satorineuron import config
    return config.root('config')


class _Refused(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.message, self.status = message, status


@own.errorhandler(_Refused)
def _refused(e):
    return jsonify({'error': e.message}), e.status


# ── The panel: the person makes, sees and revokes the token ─────────

@own.route('/api/agent-token', methods=['GET'])
@routes.login_required
def agent_token_state():
    """Whether a token is issued (never the token)."""
    return jsonify({'issued': agent_token.issued(_config_folder())})


def _page_fingerprint():
    """The SHA-256 of the certificate this page was served with: the neuron's own, in its config folder (web/tls.py
    made it and start.py loaded that file), when this request came over the neuron's HTTPS. None over plain HTTP, and
    with no certificate there (an HTTPS a proxy gave the page is not the neuron's)."""
    if not request.is_secure:
        return None
    try:
        return tls.fingerprint(os.path.join(_config_folder(), tls.CERT_FILE))
    except (OSError, ValueError):
        return None


@own.route('/api/agent-token', methods=['POST'])
@routes.login_required
def agent_token_make():
    """Make a token, replacing any before it. It is in this answer and nowhere else: only its hash is kept. Over the
    neuron's HTTPS the answer also has the certificate's fingerprint, which the panel puts in the line it gives so
    that the line is pinned to this neuron and runs as pasted from any address."""
    answer = {'token': agent_token.issue(_config_folder())}
    fingerprint = _page_fingerprint()
    if fingerprint:
        answer['fingerprint'] = fingerprint
    response = jsonify(answer)
    response.headers['Cache-Control'] = 'no-store'
    return response


@own.route('/api/agent-token', methods=['DELETE'])
@routes.login_required
def agent_token_revoke():
    agent_token.revoke(_config_folder())
    return jsonify({'issued': False})


# ── The wall ────────────────────────────────────────────────────────

def agent_token_required(view):
    """The token or nothing: `Authorization: Bearer <token>`, never the session. A 401 that says what is needed, with
    no redirect (an agent follows none to a login page) and no session touched. With the token and no neuron started,
    a 503. The view gets the neuron's startup as its first argument."""
    @functools.wraps(view)
    def checked(*args, **kwargs):
        scheme, _, token = request.headers.get('Authorization', '').partition(' ')
        if scheme.lower() != 'bearer' or not agent_token.verify(_config_folder(), token.strip()):
            response = jsonify({'error': 'An agent token is needed: send "Authorization: Bearer <token>". The person '
                                         'makes one in the neuron\'s page, in the browser.'})
            response.status_code = 401
            response.headers['WWW-Authenticate'] = 'Bearer'
            return response
        startup = routes.get_startup()
        if startup is None:
            return jsonify({'error': 'The neuron has not started yet; try again in a minute.'}), 503
        return view(startup, *args, **kwargs)
    return checked


# ── What the query says ─────────────────────────────────────────────

def _whole(name, default, high=None):
    """The query's `name` as a whole number of at least 1 (cut to `high` if given), `default` when it is absent."""
    raw = request.args.get(name)
    if raw is None:
        return default
    if not re.fullmatch(r'[0-9]+', raw) or int(raw) < 1:
        raise _Refused(f'{name} must be a whole number of 1 or more')
    return min(int(raw), high) if high else int(raw)


def _cursor():
    """`before`: an observed_at, a whole number of seconds, or None."""
    raw = request.args.get('before')
    if raw is None:
        return None
    if not re.fullmatch(r'[0-9]+', raw):
        raise _Refused('before must be a whole number: an observed_at from this stream')
    return int(raw)


def _provider(startup, stream, given):
    """The provider of the stream asked for: the one given, else this neuron's own key if it publishes a stream of that
    name, together with each provider it is subscribed to by that name. None of them is a 404, more than one a 400
    that lists them."""
    if not stream:
        raise _Refused('stream is needed: a name from /api/own/streams')
    if given:
        return given
    db = startup.networkDB
    found = []
    if startup.nostrPubkey and any(p['stream_name'] == stream for p in db.get_active_publications()):
        found.append(startup.nostrPubkey)
    found += [s['provider_pubkey'] for s in db.get_active() if s['stream_name'] == stream]
    found = list(dict.fromkeys(found))
    if not found:
        raise _Refused(f'no stream named {stream!r}: /api/own/streams lists them', 404)
    if len(found) > 1:
        raise _Refused(f'{stream!r} has {len(found)} providers ({", ".join(found)}): pass provider=<one of them>')
    return found[0]


# ── The streams ─────────────────────────────────────────────────────

def stream_entries(startup, kind=None):
    """Every stream this neuron publishes or is subscribed to, with what it holds, of `kind` (the Satori Network's own
    streams, many and not the person's, only when kind is 'network'). The streams route and the My life page read it."""
    db = startup.networkDB
    me = startup.nostrPubkey
    derived = {d['stream_name']: d for d in db.get_active_derived()}
    ingest_key = ingest.ingest_pubkey(db)
    rows = []
    for pub in db.get_active_publications():
        name = pub['stream_name']
        entry_kind = ('derived' if name in derived else 'prediction' if pub.get('source_stream_name') else 'mine')
        rows.append((name, me, entry_kind, is_private(pub)))
    for sub in db.get_active():
        provider = sub['provider_pubkey']
        entry_kind = ('raw' if ingest_key and provider == ingest_key
                      else 'network' if routes._is_central_stream(startup, provider) else 'subscribed')
        rows.append((sub['stream_name'], provider, entry_kind, is_private(sub)))
    streams = []
    for name, provider, entry_kind, private in rows:
        if not (entry_kind == kind if kind else entry_kind != 'network'):
            continue
        values, last = db.observed_extent(name, provider)
        stream = {'stream': name, 'provider': provider, 'kind': entry_kind, 'private': private, 'values': values,
                  'last_observed_at': last, 'predicting': db.is_predicting(name, provider)}
        if entry_kind == 'derived':
            d = derived[name]
            stream['derived_from'] = {'transform': d['transform'],
                                      'inputs': [{'stream': i['stream_name'], 'provider': i['provider_pubkey']}
                                                 for i in d['inputs']]}
        streams.append(stream)
    return streams


@own.route('/api/own/streams', methods=['GET'])
@agent_token_required
def own_streams(startup):
    """Every stream this neuron publishes or is subscribed to, with what it holds. The Satori Network's own streams
    (many, and not the person's) only when kind=network."""
    kind = request.args.get('kind')
    if kind is not None and kind not in KINDS:
        raise _Refused(f'kind must be one of: {", ".join(KINDS)}')
    return jsonify({'streams': stream_entries(startup, kind)})


# ── A stream's history ──────────────────────────────────────────────

@own.route('/api/own/history', methods=['GET'])
@agent_token_required
def own_history(startup):
    """A stream's points, newest observed_at first, `limit` of them (100, at most 1000) older than `before`. The next
    page is `before=<the last observed_at given>`; `truncated` says there is one."""
    limit = _whole('limit', HISTORY_DEFAULT, HISTORY_MAX)
    before = _cursor()
    stream = request.args.get('stream')
    provider = _provider(startup, stream, request.args.get('provider'))
    rows = startup.networkDB.observed_page(stream, provider, before, limit + 1)
    truncated = len(rows) > limit
    if truncated:
        extra, rows = rows[limit], rows[:limit]
        # A second the page ends in and the rest of it is on the next: `before` is exclusive, so the next page would
        # lose what is left of that second. The page stops short of it instead (unless it is all of the page).
        if extra[0] == rows[-1][0]:
            kept = [r for r in rows if r[0] != rows[-1][0]]
            rows = kept or rows
    return jsonify({'stream': stream, 'provider': provider, 'truncated': truncated, 'observations': [
        {'observed_at': at, 'received_at': received, 'seq': seq, 'value': stored_value(value)}
        for at, received, seq, value in rows]})


# ── A stream's predictions, and how sure ────────────────────────────

def is_number(x):
    if not isinstance(x, (int, float)) or isinstance(x, bool):
        return False
    try:
        return math.isfinite(x)
    except OverflowError:                     # a whole number too big for a float is no number to log or to score
        return False


LAST_VALUE = 'last value'         # what _forecasts_with says of a stream whose forecast is the last value


def _forecasts_with(startup, stream, provider):
    """The adapter whose model forecasts this stream, LAST_VALUE when its model did not beat the last value (the
    forecast is the last value), None when that is not known: no engine yet, or none of this stream. A stream the neuron
    predicts whose newest value the engine refuses is LAST_VALUE whatever the engine holds: no model takes words, so the
    neuron echoes the last one (start.py _networkRunEngine). What the engine refuses is its own rule, the neuron's
    _numericObservationValue (a number's string form and a Base bridge's object it takes), asked here, not copied. The
    route, the MCP server and My life all read this."""
    db = startup.networkDB
    if db.is_predicting(stream, provider):
        newest = db.observed_page(stream, provider, None, 1)
        value = stored_value(newest[0][3]) if newest else None
        if value is not None and startup._numericObservationValue(value) is None:
            return LAST_VALUE
    models = getattr(getattr(startup, 'aiengine', None), 'streamModels', None) or {}
    return forecasts_with(models.get(relay_ids.relay_uuid(stream, provider)))


def forecasts_with(model):
    """_forecasts_with's answer for one engine model (None for no model, or one that cannot say)."""
    method = getattr(model, 'forecastsWith', None)
    return None if method is None else (method() or LAST_VALUE)


def _track_record(scored):
    """How the forecasts did against the value they followed, over `scored` [(value, actual, last value)]."""
    n = len(scored)
    if not n:
        return {'scored': 0, 'mean_abs_error': None, 'last_value_mean_abs_error': None, 'skill': None}
    mae = sum(abs(v - a) for v, a, _ in scored) / n
    last_mae = sum(abs(last - a) for _, a, last in scored) / n
    skill = 1 - mae / last_mae if n >= SKILL_MIN_SCORED and last_mae else None
    return {'scored': n, 'mean_abs_error': mae, 'last_value_mean_abs_error': last_mae, 'skill': skill}


ANSWER_LATE = 86400       # an answer this late is no answer: central's streams have a value a day at least, so ours was missed


def answer_index(times, at, horizon):
    """Which of `times` (seconds since 1970, oldest first) is the value a forecast is graded against, `at` being when the
    value it followed was observed: with no horizon (None or 0) the next one, else the first at or after the top of
    `at`'s clock hour plus the horizon (central's rule). len(times) when it has not come, or this neuron missed it (it
    was off): the next one it holds is ANSWER_LATE past the time aimed at."""
    after = bisect_right(times, at)
    if not horizon:
        return after
    aimed = at - at % 3600 + horizon
    answer = max(after, bisect_left(times, aimed))
    return answer if answer < len(times) and times[answer] < aimed + ANSWER_LATE else len(times)


def prediction_record(startup, stream, provider):
    """Each prediction stored for the stream, newest made first, paired with its answer (answer_index, by the horizon it
    was kept with; a row from before that takes the stream's horizon today; None while the answer has not come, or was missed), and the
    track record over every scored pair. The one pairing: the predictions route and the My life page both give what it
    gives. A pair is made_after (the observed_at it followed), value, actual, error, and made_at (when the neuron made
    it)."""
    db = startup.networkDB
    horizon_of = getattr(startup, '_networkHorizon', None)
    today = horizon_of(stream, provider) if horizon_of else None
    stored = db.get_predictions(stream, provider, limit=-1)           # newest created_at first; -1 is no limit
    made = [r['observed_at'] for r in stored if r['observed_at'] is not None]
    points = db.observed_range(stream, provider, lo=min(made)) if made else []
    times = [at for at, _ in points]
    values = [stored_value(v) for _, v in points]
    pairs, scored = [], []
    for row in stored:
        at, value = row['observed_at'], stored_value(row['value'])
        actual, last = None, None
        if at is not None:
            after = bisect_right(times, at)           # the first point strictly later: one at `at` is the value followed
            horizon = row.get('horizon_seconds')
            answer = answer_index(times, at, today if horizon is None else horizon)
            actual = values[answer] if answer < len(times) else None
            last = values[after - 1] if after and times[after - 1] == at else None
        error = value - actual if is_number(value) and is_number(actual) else None
        if error is not None and is_number(last):
            scored.append((value, actual, last))
        pairs.append({'made_after': at, 'value': value, 'actual': actual, 'error': error,
                      'made_at': row['created_at']})
    return pairs, _track_record(scored)


@own.route('/api/own/predictions', methods=['GET'])
@agent_token_required
def own_predictions(startup):
    """The newest `limit` predictions (50, at most 1000), each with its answer (the first observation at or after the top
    of the followed one's clock hour plus its horizon, else the next one; null while that has not come), and the track record: over every scored pair stored for the stream, whatever the limit, so
    "how sure" does not change with how many were asked to see."""
    limit = _whole('limit', PREDICTIONS_DEFAULT, PREDICTIONS_MAX)
    stream = request.args.get('stream')
    provider = _provider(startup, stream, request.args.get('provider'))
    pairs, track_record = prediction_record(startup, stream, provider)
    shown = sorted(({k: p[k] for k in ('made_after', 'value', 'actual', 'error')} for p in pairs[:limit]),
                   key=lambda p: (p['made_after'] is not None, p['made_after'] or 0), reverse=True)
    return jsonify({'stream': stream, 'provider': provider, 'confidence': None, 'confidence_note': CONFIDENCE_NOTE,
                    'forecasts_with': _forecasts_with(startup, stream, provider),
                    'track_record': track_record, 'predictions': shown})


# ── The person's places ─────────────────────────────────────────────

@own.route('/api/own/places', methods=['GET'])
@agent_token_required
def own_places(startup):
    """places.life of the phone's location stream (`stream`, needed only when there are several): where the person is, today's
    and tomorrow's visits to expect and how such forecasts did, their places by name, and their visits, newest first,
    `limit` of them (100, at most 1000) begun before `before`; `truncated` says there are more."""
    limit = _whole('limit', HISTORY_DEFAULT, HISTORY_MAX)
    before = _cursor()
    db = startup.networkDB
    key = ingest.ingest_pubkey(db)
    phones = [s['stream_name'] for s in db.get_active() if places.is_location(s['stream_name'], s['provider_pubkey'], key)]
    stream = request.args.get('stream') or (phones[0] if len(phones) == 1 else None)
    if stream not in phones:
        raise _Refused(f'{len(phones)} phones send their location ({", ".join(phones)}): pass stream=<one of them>' if phones
                       else 'no phone sends its location to this neuron yet: "Show my code" on the Pub/Sub page sets one up',
                       400 if phones else 404)
    found = places.life(db, stream, key, int(_now()))
    visits = [v for v in reversed(found['visits']) if before is None or v['start'] < before]
    return jsonify({'stream': stream, **found, 'visits': visits[:limit], 'truncated': len(visits) > limit})


# ── A value logged ──────────────────────────────────────────────────

_log_lock = threading.Lock()      # one log at a time: the seq a log reads back after its save is its own


def _now() -> float:
    return time.time()


def _logged_value(body):
    """The `value` of a log: a finite number, or text with something in it. Anything else is no value to keep."""
    value = body.get('value')
    if is_number(value) or (isinstance(value, str) and value.strip()):
        return value
    raise _Refused('value is needed: a number, or some text (not a list, an object, true/false, NaN or an empty text)')


def _logged_at(body):
    """When it happened, whole seconds since 1970: `at`, or now. A minute ahead of the clock at most."""
    at = body.get('at')
    now = _now()
    if at is None:
        return int(now)
    if not is_number(at) or at < 0:
        raise _Refused('at must be a number of seconds since 1970 (as time.time() gives), or left out for now')
    if at > now + LOG_AHEAD:
        raise _Refused(f'at is in the future (more than {LOG_AHEAD} seconds ahead of the neuron\'s clock): '
                       'is it in milliseconds? Seconds are wanted.')
    return int(at)


def _refused_stream(db, stream, pub):
    """Refuse, in words an agent can act on, a stream the neuron has that is not logged to. Only a stream that is
    private, the person's own, and filled by no one else is: not a deleted one, a derived one, a public one, one that
    predicts another, nor one the neuron fetches from an address (a data source with none is a manual stream)."""
    if not pub['active']:
        raise _Refused(f'{stream} was deleted: the person chose that, so it is not made again. Pick another name, or '
                       'the person makes it again on the Pub/Sub page.')
    derived = db.get_derived(stream)
    if derived and derived['active']:
        raise _Refused(f'{stream} is a derived stream: the neuron computes it from other streams. Log to a stream of '
                       'your own.')
    if not is_private(pub):
        raise _Refused(f'{stream} is a public stream: a value logged would go to the network. Only a private stream '
                       'is logged to; use another name.')
    if pub.get('source_stream_name'):
        raise _Refused(f'{stream} predicts another stream ({pub["source_stream_name"]}): the neuron makes its values. '
                       'Log to a stream of your own.')
    source = db.get_data_source(stream)
    if source and source['active'] and (source.get('url') or '').strip():
        raise _Refused(f'{stream} is a data source: the neuron fetches its values from an address. Log to a stream '
                       'with no address, or to another name.')


@own.route('/api/own/log', methods=['POST'])
@agent_token_required
def own_log(startup):
    """Log a value to a private stream of the person's, made on the first log: `{stream, value, at?}`. The neuron saves
    it and forecasts the next, and nothing leaves it: no relay, no buyer, not Central (a private stream is sent to
    none). The answer comes after the save, so a read after it sees the value.

    No wallet is needed: the private publish needs the database, the neuron's network key and the network loop, so it
    answers on a neuron no browser has unlocked. A refusal is a 400 that wrote nothing; the network not running is a
    503 that wrote nothing."""
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        raise _Refused('The body must be a JSON object: {"stream": "lunch", "value": "a burrito"} (and "at": seconds '
                       'since 1970, if it was not now).')
    stream = body.get('stream')
    stream = stream.strip() if isinstance(stream, str) else ''
    if not stream:
        raise _Refused('stream is needed: the name of the stream to log to, any text; made on the first log.')
    if stream.endswith('_pred'):
        raise _Refused('A name ending _pred is a prediction stream, which the neuron fills: pick another name.')
    value = _logged_value(body)
    at = _logged_at(body)

    db, me = startup.networkDB, startup.nostrPubkey
    pub = next((p for p in db.get_all_publications() if p['stream_name'] == stream), None)
    if pub:
        _refused_stream(db, stream, pub)
    if any(s['stream_name'] == stream for s in db.get_active()):
        raise _Refused(f'{stream} is a stream the neuron is subscribed to: it fills it. Log to a stream of your own.')
    if not pub:
        refusal = foreign_prediction_refusal(db, stream, me) or stream_cap_refusal(db)
        if refusal:
            raise _Refused(refusal)
    loop = getattr(startup, '_networkLoop', None)
    if not me or loop is None or loop.is_closed() or not loop.is_running():
        raise _Refused("The value was not saved: the neuron's network is not running (it is starting, or it was "
                       'started with no network). Try again in a minute.', 503)

    with _log_lock:
        created = not pub
        if created:
            db.add_publication(stream, privacy='private')
            db.add_publication(stream + '_pred', name='Predictions for ' + stream, source_stream_name=stream,
                               source_provider_pubkey=me, privacy='private')
        before = _last_seq(db, stream)
        waiting = False
        try:
            asyncio.run_coroutine_threadsafe(
                startup._networkPublishObservation(stream, value, timestamp=at), loop).result(LOG_WAIT)
        except concurrent.futures.TimeoutError:
            waiting = True
        except Exception as e:                    # what it was is the neuron's log, not the agent's answer
            logger.warning(f'log to {stream} failed after its save began: {e!r}')
        seq = _last_seq(db, stream)
        saved = seq > before and any(
            o['seq_num'] == seq and o['observed_at'] == at for o in db.get_observations(stream, me, 20))
    if saved:                                     # whatever the engine did after it
        return jsonify({'stream': stream, 'seq': seq, 'observed_at': at, 'created': created, 'private': True})
    if waiting:
        return jsonify({'error': f'The value is not saved yet: the neuron is still at it (waited {LOG_WAIT} seconds) '
                                 'and it may still land. Look at /api/own/history?stream=' + stream +
                                 ' before logging it again.'}), 504
    return jsonify({'error': 'The value was not saved: the neuron could not. Try again; if it keeps failing, the '
                             "person finds why in the neuron's log."}), 500


def _last_seq(db, stream):
    return next((p['last_seq_num'] for p in db.get_all_publications() if p['stream_name'] == stream), 0)
