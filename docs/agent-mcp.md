# An agent's access to the neuron

A person's agent (Claude Code, through an MCP server) reads this neuron's own streams: which there are, what a stream
holds, what the engine predicted and how those predictions have scored. This file is the neuron's side, as built
(sitting 1 of the MCP server). The tests are `tests/unit/test_own_routes.py`.

## The need

The person's streams hold their life (km moved a day, lunch, a phone's raw points) and the engine's forecasts of it. An
agent asked about that life needs to read it without holding the person's wallet. The neuron's other routes are the
wallet: they move money and hand out key files, and they need only the browser's session. So the agent gets its own
door with one key that opens only reads.

## The token

The person, in the unlocked browser, makes a token; it is shown once. The neuron keeps only its SHA-256, in
`config/agent-token.sha256` (mode 0600; `config/` is a mounted volume, so it survives an update). One token at a time:
making another replaces it. Revoking deletes the file. Code: `satorineuron/agent_token.py` (`issue`, `verify` in
constant time, `revoke`, `issued`).

The agent sends `Authorization: Bearer satori-agent-...`. It survives a restart of the neuron (the hash is on disk; the
session cookie is not).

Panel routes (the usual `login_required`: the unlocked browser, no token):

| Route | Answer |
|---|---|
| `GET /api/agent-token` | `{issued: bool}`, never the token |
| `POST /api/agent-token` | `{token}` with `Cache-Control: no-store`; replaces any token before it |
| `DELETE /api/agent-token` | `{issued: false}` (200 when there was none) |

The panel itself (the "Connect my agent" button in the page) is sitting 2.

## The wall

`agent_token_required` (`web/own.py`) is on every `/api/own/` rule and takes the token only: the browser's session is
not a token. No token, a wrong one, another scheme: 401 `{error}` that names the token, `WWW-Authenticate: Bearer`, no
redirect, no session touched. With the token and no neuron started: 503.

No rule outside `/api/own/` takes the token: it changes nothing on them. The test walks `app.url_map` and holds both
directions (a rule added later is held to it): every other rule answers a request with the token as it answers one
without; every `/api/own/` rule refuses with no token, a wrong one, the unlocked session, and a session with a
non-bearer header.

The reads touch only `startup.networkDB`, `nostrPubkey`, `_networkPlan`, `aiengine` and the token file: not the wallet.
So they answer on a neuron no browser has unlocked: `networkDB` and the neuron's key are made in `StartupDag.__init__`,
and the neuron starts its network client before the web UI with no wallet. (The test clears the session wallets and
proves it.) What an answer holds is stream names, public keys and values.

## `GET /api/own/streams?kind=`

`{streams: [{stream, provider, kind, private, values, last_observed_at, predicting, derived_from?}]}`, the active ones.

| kind | what | provider |
|---|---|---|
| `raw` | a subscription to Ingest's key (a phone's points) | Ingest's key |
| `derived` | a stream this neuron derives (the km a day), with `derived_from {transform, inputs: [{stream, provider}]}` | this neuron's key |
| `prediction` | a `_pred` of this neuron's (a publication that predicts another) | this neuron's key |
| `mine` | any other publication of this neuron's | this neuron's key |
| `subscribed` | a subscription that is neither Ingest's nor the Satori Network's | its provider |
| `network` | a subscription to the Satori Network's own publisher (many, and not the person's) | its key |

`network` is left out unless `kind=network` (then only those). Any other `kind`: 400 that lists the six. `values` and
`last_observed_at` are `NetworkDB.observed_extent` (the observed_at of the newest point). `predicting` is whether a
publication of this neuron's predicts the stream.

## `GET /api/own/history?stream=&provider=&limit=&before=`

`{stream, provider, observations: [{observed_at, received_at, seq, value}], truncated}`, newest `observed_at` first.
`value` is the stored text read one way, whichever way it was kept (`stored_value`, the twin of the page's
`readStoredValue`): the whole observation JSON gives its `value`, other JSON is itself, a bare number a number, else the
text. A point with no value gives `null`; a point with no `observed_at` is not read.

`limit`: default 100, a whole number of 1 or more, over 1000 is cut to 1000; anything else 400. `before`: a whole
number, exclusive, the cursor: the next page is `before=<the last observed_at given>` while `truncated` is true. Points
that share a second are not lost or repeated across pages: when the page would end in the middle of a second, it ends
before that second. (A page that is all one second keeps it, and `before` then passes the rest; a second with more
points than `limit` is the one case that loses.)

`provider` is the one given, else this neuron's own key if it publishes a stream of that name together with each provider
it is subscribed to by that name. None: 404. More than one: 400 that lists them. No `stream`: 400.

## `GET /api/own/predictions?stream=&provider=&limit=`

`{stream, provider, confidence, confidence_note, forecasts_with, track_record, predictions}`.

`predictions` is the newest `limit` (default 50, at most 1000, a whole number of 1 or more else 400), newest
`made_after` first: `{made_after, value, actual, error}`. `made_after` is the observed_at of the observation the forecast
followed. `actual` is the next observation strictly after it (a second value at the same second is not it), `null` for
the open one. `error` is `value - actual` when both are numbers, else `null` (a word stream has words and no error).

**There is no confidence number.** The engine keeps one point forecast per value and nothing of its spread, so
`confidence` is `null` and `confidence_note` says where "how sure" is read instead:

- `track_record {scored, mean_abs_error, last_value_mean_abs_error, skill}`: a pair is scored when the forecast, its
  actual and the value it followed (the observation at `made_after`) are all numbers. `skill = 1 - mean_abs_error /
  last_value_mean_abs_error`: above 0 the forecasts beat repeating the last value, 0 or below they do not. `skill` is
  `null` under 5 scored pairs or when the last value was never off. **The record is over every scored pair stored for the
  stream, whatever `limit` is**: `limit` governs only the list, so "how sure" does not change with how many rows the
  agent asked to see. (It reads every prediction row and the observations from the oldest: its cost grows with the stream.)
- `forecasts_with`: the engine's adapter for this stream (`XgbAdapter`, ...); `'last value'` when its model did not beat
  the last value (the forecast is the last value); `null` when that is not known (no engine yet, no model of this stream).

## What is not built

- `POST /api/own/log` (a value written by an agent) and the panel's button: sitting 2.
- The MCP server itself, on the host (`mcp-server/`): sitting 3.
- A confidence interval. The TimesFM adapter compiles with the continuous quantile head on, and `predictMany` keeps only
  the point forecast (`point, _ = model.forecast(...)`: the quantile forecast is dropped on that line). A quantile would be
  in the normalized units (the context's last value and step), so it would need `last + q * step` as the point does.
  Nothing keeps it today; a stored interval would let `confidence` be a number.
