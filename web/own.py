"""An agent's access to this neuron (docs/agent-mcp.md).

Two parts, kept apart:
  - the panel's routes (/api/agent-token): the person, in the unlocked browser, makes, sees the state of, and revokes the
    agent token (satorineuron/agent_token.py); the usual login_required;
  - the agent's routes (/api/own/...): the streams, a stream's history, a stream's predictions and how they have
    scored. Every one is behind `agent_token_required` and answers to nothing else: the browser's session is no token,
    and a token is no session (no other route takes it).

The reads touch only startup.networkDB, startup.nostrPubkey, startup._networkPlan, startup.aiengine and the token file in
the config folder: not the wallet, so they answer on a neuron no browser has unlocked. A route added here later is held
to the token by the test that walks the url_map (tests/unit/test_own_routes.py).
"""
import functools
import math
import re
from bisect import bisect_right

from flask import Blueprint, jsonify, request

from satorineuron import agent_token, ingest, relay_ids
from satorineuron.network_db import is_private, stored_value
from web import routes

own = Blueprint('own', __name__)

KINDS = ('raw', 'derived', 'mine', 'prediction', 'subscribed', 'network')
HISTORY_DEFAULT, HISTORY_MAX = 100, 1000
PREDICTIONS_DEFAULT, PREDICTIONS_MAX = 50, 1000
SKILL_MIN_SCORED = 5      # skill is not given on fewer scored pairs than this: a mean of two says nothing

CONFIDENCE_NOTE = (
    "There is no confidence number: the engine keeps one point forecast per value and nothing of its spread. How sure "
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


@own.route('/api/agent-token', methods=['POST'])
@routes.login_required
def agent_token_make():
    """Make a token, replacing any before it. It is in this answer and nowhere else: only its hash is kept."""
    response = jsonify({'token': agent_token.issue(_config_folder())})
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

@own.route('/api/own/streams', methods=['GET'])
@agent_token_required
def own_streams(startup):
    """Every stream this neuron publishes or is subscribed to, with what it holds. The Satori Network's own streams
    (many, and not the person's) only when kind=network."""
    kind = request.args.get('kind')
    if kind is not None and kind not in KINDS:
        raise _Refused(f'kind must be one of: {", ".join(KINDS)}')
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
    return jsonify({'streams': streams})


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

def _number(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def _forecasts_with(startup, stream, provider):
    """The adapter whose model forecasts this stream, 'last value' when its model did not beat the last value (the
    forecast is the last value), None when that is not known: no engine yet, or none of this stream."""
    models = getattr(getattr(startup, 'aiengine', None), 'streamModels', None) or {}
    method = getattr(models.get(relay_ids.relay_uuid(stream, provider)), 'forecastsWith', None)
    return None if method is None else (method() or 'last value')


def _track_record(scored):
    """How the forecasts did against the value they followed, over `scored` [(value, actual, last value)]."""
    n = len(scored)
    if not n:
        return {'scored': 0, 'mean_abs_error': None, 'last_value_mean_abs_error': None, 'skill': None}
    mae = sum(abs(v - a) for v, a, _ in scored) / n
    last_mae = sum(abs(last - a) for _, a, last in scored) / n
    skill = 1 - mae / last_mae if n >= SKILL_MIN_SCORED and last_mae else None
    return {'scored': n, 'mean_abs_error': mae, 'last_value_mean_abs_error': last_mae, 'skill': skill}


@own.route('/api/own/predictions', methods=['GET'])
@agent_token_required
def own_predictions(startup):
    """The newest `limit` predictions (50, at most 1000), each with the next observation after the one it followed
    (null for the open one), and the track record: over every scored pair stored for the stream, whatever the limit, so
    "how sure" does not change with how many were asked to see."""
    limit = _whole('limit', PREDICTIONS_DEFAULT, PREDICTIONS_MAX)
    stream = request.args.get('stream')
    provider = _provider(startup, stream, request.args.get('provider'))
    db = startup.networkDB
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
            actual = values[after] if after < len(times) else None
            last = values[after - 1] if after and times[after - 1] == at else None
        error = value - actual if _number(value) and _number(actual) else None
        if error is not None and _number(last):
            scored.append((value, actual, last))
        pairs.append({'made_after': at, 'value': value, 'actual': actual, 'error': error})
    shown = sorted(pairs[:limit], key=lambda p: (p['made_after'] is not None, p['made_after'] or 0), reverse=True)
    return jsonify({'stream': stream, 'provider': provider, 'confidence': None, 'confidence_note': CONFIDENCE_NOTE,
                    'forecasts_with': _forecasts_with(startup, stream, provider),
                    'track_record': _track_record(scored), 'predictions': shown})
