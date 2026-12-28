# An agent's access to the neuron

A person's agent (Claude Code, through an MCP server) reads this neuron's own streams: which there are, what a stream
holds, what the engine predicted and how those predictions have scored, where the person is, was and will be; and logs a value to a private stream of the
person's. This file is the neuron's side (sittings 1 and 2 of the MCP server) and the server itself (sitting 3, "The MCP
server" below). The neuron's tests are `tests/unit/test_own_routes.py`, and `tests/test_network_db.py` for the two refusals
the log shares with the routes that add a stream; the server's are in `mcp-server/tests`.

## The need

The person's streams hold their life (a phone's raw points, lunch, a day's sleep) and the engine's forecasts of it. An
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
| `POST /api/agent-token` | `{token}` with `Cache-Control: no-store`; replaces any token before it. Over the neuron's own HTTPS it also has `fingerprint`, the SHA-256 of the certificate in the config folder (`web/tls.py`) as the log and `openssl` show it; over plain HTTP, or with no certificate of the neuron's there (a proxy's HTTPS), it has none |
| `DELETE /api/agent-token` | `{issued: false}` (200 when there was none) |

## The panel

The Pub/Sub page's Publications card has a "Connect my agent" button after "Show my code" (`web/templates/dashboard.html`,
`#agentPanel`). It opens a panel that:

- asks `GET /api/agent-token` on open and says whether a token is made ("No token yet: no agent can reach this neuron."
  or "A token is made."); it is never shown the token, only the state;
- makes one with the button (`POST`, "Make a token", "Make a new token" when one is made, with a note that a new token
  cuts off the agent holding the old one) and shows, once, the token in a box and the line to type in a terminal on this
  computer (below), each with a Copy button;
- revokes with "Revoke the token" (`DELETE`), which empties the boxes;
- holds the token only while it is open: closing the panel empties the token and the line off the page, and a reopened
  panel asks again and shows no token. A failed request shows its words in red (`#agentError`).

The line it gives, with the page's own address, the neuron's certificate fingerprint and the token it was just given:

```
claude mcp add satori -e SATORI_NEURON_URL=<page origin> -e SATORI_NEURON_FINGERPRINT=<fingerprint> -e SATORI_AGENT_TOKEN=<token> -- uvx --from "git+https://github.com/SatoriNetwork/satori-lite#subdirectory=mcp-server" satori-mcp
```

`SATORI_NEURON_URL`, `SATORI_NEURON_FINGERPRINT` and `SATORI_AGENT_TOKEN` are the three environment names the MCP server
reads: the neuron's address, the certificate it must have, and the token it sends as `Authorization: Bearer`. The panel is
the one place that gives them. The fingerprint is the `fingerprint` in the token's answer, so the neuron, which keeps its
own certificate, says it: the line is one shape, pinned to this neuron whether the page was opened at `localhost` or at a
network address (a home server, a VPS), and runs as pasted from either. Over plain HTTP (`ui https` off) the answer has no
fingerprint and the line leaves the part out. The rest of the line is the same for everyone, so there is nothing in it to
edit: `uvx` fetches `mcp-server/` from the repo's main branch, installs its two
dependencies in an isolated environment and starts it. The person needs `uv` and `git` on the computer (Python comes with
uv), and the panel's note says so.

Why `uvx` and not a file on the host: the host has only the `satori` wrapper (`install.sh` curls that one file; the wrapper
pulls the image), so there is no folder there to hold a server file and the line could not name one. Copying it out of the
image takes three steps and leaves a stale copy; a `satori mcp` command edits the one file every person runs and bootstraps
a venv inside it. `uvx` is one line, works with the image as it is, and always runs the repo's server. The page's own
function builds the line and a test runs it in node and holds it equal to this one (and its command to the README's).
Seen at 1280 wide (dark) and 390 wide (light) in a neuron started from the worktree: the token and the line wrap in their
boxes, the Copy buttons stay beside them, and the page does not scroll sideways.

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
followed. `actual` is the value the forecast aimed at: the first observation at or after the top of `made_after`'s clock
hour plus the horizon the forecast was made with, for a forecast with no horizon the next observation strictly after
`made_after` (a second value at the same second is not it), and `null` while it has not come or when the neuron
missed it (no value within a day of the time aimed at). A row from before the
horizon was kept is graded by the stream's horizon today. `error` is `value - actual` when both are numbers, else `null` (a word stream has words and no error).

**There is no confidence number.** The engine gives no probability with a forecast, so
`confidence` is `null` and `confidence_note` says where "how sure" is read instead:

- `track_record {scored, mean_abs_error, last_value_mean_abs_error, skill}`: a pair is scored when the forecast, its
  actual and the value it followed (the observation at `made_after`) are all numbers. `skill = 1 - mean_abs_error /
  last_value_mean_abs_error`: above 0 the forecasts beat repeating the last value, 0 or below they do not. `skill` is
  `null` under 5 scored pairs or when the last value was never off. **The record is over every scored pair stored for the
  stream, whatever `limit` is**: `limit` governs only the list, so "how sure" does not change with how many rows the
  agent asked to see. (It reads every prediction row and the observations from the oldest: its cost grows with the stream.)
- `forecasts_with`: the engine's adapter for this stream (`XgbAdapter`, ...); `'last value'` when its model did not beat
  the last value (the forecast is the last value), and for a stream the neuron predicts whose newest value the engine
  refuses (words, a Base bridge tick with no converted value), which no model takes (the neuron repeats its last value);
  a number's string form (`"42"`) and a bridge object with a `raw` are taken. `null` when that is not known (no engine yet, no model of this
  stream, or a stream the neuron does not predict). My life says the same, from the same function (`own._forecasts_with`).

## `GET /api/own/places?stream=&limit=&before=`

Where the person is, was and will be, from their phone's location stream: `places.life` (`satorineuron/places/`, whose
docstrings say how a visit is read and how the forecast is made) and the stream's name.
`{stream, tz, now, today, tomorrow, skill, places, visits, truncated}`. Nothing of it is stored but the names the person
gave their places on My life, which shows the same.

- `now`: `{at, name, since}`: `at` is `place`, `moving` or `unknown` (not heard from for over 3 days); `null` before the
  first place.
- `today` (what is left after this hour) and `tomorrow`: `[{place, name, start, end, chance}]`, whole hours in `tz`.
  An hour with no place at a chance of 0.5 or more is left out.
- `skill`: `{right, yesterday, week, hours}`, the share of hours the forecast made at each midnight of the last 28 days had
  right, beside the place of a day before (`yesterday`) and of the same weekday a week before (`week`: over those of the
  hours that have one, `null` until one has); `null` until there are two whole days.
- `places`: `[{place, name, lat, lon, visits, last}]`; `visits`: `[{place, name, start, end}]`, newest first, `limit` and
  `before` (a visit's start) as in history; `end` is `null` for the one that goes on.

`stream` is needed only when several phones send theirs: without it that is a 400 that lists them. No phone: 404.

## `POST /api/own/log`

An agent's value into a private stream of the person's: `{"stream": "lunch", "value": "a burrito"}`, and `at` when it
did not happen now. Behind the token like the reads. The first log to a name makes the stream and, with it, its `_pred`
("Predictions for lunch", private, predicting the stream); every log after goes to the stream already there. The neuron
saves the value and forecasts the next (echo until the engine has a model); the stream is private, so nothing leaves the
neuron: no relay, no buyer, not Central. Code: `own_log` in `web/own.py`.

Answer, 200, after the save (so a read after it sees the value): `{stream, seq, observed_at, created, private: true}`.
`created` is true on the log that made the stream. A save that landed is a 200 whatever the engine did after it.

**The body.** `stream`: the neuron's own rule, a text stripped of its edges, not empty, not ending `_pred`; no other rule
on characters or length. `value`: a finite number, or text with something in it (not a list, an object, true/false, NaN,
infinity or blank text). `at`: whole seconds since 1970 (`time.time()`'s), a number and not a bool, 0 or more, and at
most 60 s ahead of the neuron's clock (`LOG_AHEAD`); left out, it is now. Milliseconds are refused as the future, with a
sentence that asks "is it in milliseconds?".

**What is refused.** Each is a 400 with a sentence an agent can act on, and writes nothing. In this order: the body is
not a JSON object; no `stream`; a `_pred` name; no `value`; a bad `at`; then, for a name the neuron has a publication of:

| the name is | refused because |
|---|---|
| deleted | the person chose that, so it is not made again: "Pick another name, or the person makes it again on the Pub/Sub page" |
| a derived stream's | the neuron computes it (the derived check runs before the public one, so a derived stream is told it is derived) |
| public | a value logged would go to the network |
| a prediction of another stream | the neuron makes its values |
| a data source with an address (`url`) | the neuron fetches its values from it; a data source with no `url` is a manual stream, and is logged to |

then, for any name, one the neuron is subscribed to (it fills it); then, for a name with no publication, the two sentences
the routes that add a stream say, from `network_db.stream_cap_refusal` (the combined publication and subscription cap) and
`foreign_prediction_refusal` (the `_pred` already predicts another provider's stream of that name). Those two live in
`satorineuron/network_db.py` and the subscribe, predict, data-source and derived routes say them through the same
functions, so the words are one.

**Other answers.** 503 "the neuron's network is not running" when it has no nostr key, or no network loop (`_networkLoop`
is None), or the loop is closed or not running: it says so after the refusals above, and writes nothing. The wait for the
save is `LOG_WAIT` 120 s (the engine may be training): past it, 504 "may still land: look at `/api/own/history`" before
logging again. 500 "not saved" when nothing was saved and the wait did not run out. One log at a time (`_log_lock`): the
sequence number read back after the save is the log's own.

**No wallet.** The private publish needs the database, the neuron's key and the network loop, not the wallet, so it
answers on a neuron no browser has unlocked (the test proves it, as for the reads). The loop is set at the top of its
reconcile, before any call to Central, so a log works with Central unreachable: it was run so, with nothing reaching a
relay.

## The MCP server

`mcp-server/satori_mcp_server.py`: runs on the person's computer, not in the neuron, over stdio only (the old server's HTTP
mode, bound to every address with no password, is gone). FastMCP from `mcp` 1.30.0, pinned in `requirements.txt` (the 2.x
line has no `mcp.server.fastmcp`), and `requests`. `pyproject.toml` makes it the package `satori-mcp` with one script, which
is what `uvx` runs; its version is the module's `__version__` and its dependencies are `requirements.txt` (one source for
each). The Dockerfile copies the folder to `/Satori/mcp-server`. The manual way to install it (clone, venv, `pip install`)
and its tests are `mcp-server/README.md`. Its tests run against a stub neuron (plain and over TLS) and a stand-in
`docker`, and `tests/unit/test_mcp_server_files.py` holds the Dockerfile's lines.

**Six tools.** No tool takes a path, an address, a method or a file, and an argument a tool does not have is ignored, so
nothing an agent passes reaches a route but the five.

| Tool | Request | Arguments |
|---|---|---|
| `list_streams` | `GET /api/own/streams` | `kind` |
| `stream_history` | `GET /api/own/history` | `stream`, `provider`, `limit`, `before` |
| `stream_predictions` | `GET /api/own/predictions` | `stream`, `provider`, `limit` |
| `places` | `GET /api/own/places` | `stream`, `limit`, `before` |
| `log_value` | `POST /api/own/log` | `stream`, `value` (a number or text; a bool is refused by the schema, nothing sent), `at` |
| `change_neuron_code` | none: `docker ps` and `docker inspect` | none |

Each of the five makes one request with `Authorization: Bearer <token>` and gives the agent the neuron's answer whole.
A refusal is an error result carrying the neuron's own `{error}` sentence; a 401 adds how to make a new token and never
prints the token; an answer that is not a JSON object is said, not dumped. A redirect is never followed, so the token goes
to the address in `SATORI_NEURON_URL` and nowhere else (no proxy and no `.netrc` are read either). Reads wait
`SATORI_MCP_TIMEOUT` seconds (30); a log waits 130, past the neuron's `LOG_WAIT` of 120, and a timeout says the value
may still land and to look at `stream_history`.

**Settings**, read at each call, no others: `SATORI_NEURON_URL` (default `https://localhost:24601`: scheme, host and port,
nothing else), `SATORI_AGENT_TOKEN` (blank: no request is made), `SATORI_NEURON_FINGERPRINT`, `SATORI_MCP_TIMEOUT`.

**HTTPS.** The neuron's certificate is its own (self-signed: `web/tls.py`), so there is no authority to check it against.
With `SATORI_NEURON_FINGERPRINT` set (the SHA-256 the neuron logs at start and `/remote-access` says how to read, any case,
with or without colons) the connection is always pinned to it, loopback too: urllib3 checks that and nothing else, and a mismatch
ends the handshake before a request, so the token is never sent. With none set, only `localhost` and a loopback address
are trusted without it; any other address is refused before a connection, and `http://` to another address is refused
(the token would cross the network in the clear). The panel's line carries `SATORI_NEURON_FINGERPRINT`, so it runs as
pasted from any address; a line written by hand for a network address is refused at the first call until the fingerprint
is set, and the README says so.

**`change_neuron_code`.** It finds the neuron's container by `docker ps --filter publish=<the port of SATORI_NEURON_URL>`
(the container's own port, the same as the host's in the `satori` wrapper's `-p P:P`) and reads it with `docker inspect`:
only those two commands, as a list of arguments, never a shell. It returns `{instructions, facts}`: `facts` has the
container, image, restart policy and, for `/Satori/Neuron`, `/Satori/Engine`, `/Satori/web` and `/Satori/Lib/satorilib`,
whether each is `baked` or `mounted` (a mount whose destination is the path or above it; one inside it, like config in
`/Satori/Neuron`, does not count) with the host folder of a mounted one. `instructions` (under 3000 characters) says the
agent may change the code, how to read, edit and restart it, that a restarted neuron may take up to 10 minutes to answer
(a prod neuron waits out 10 minutes since its last connection to the Satori Service before its web page opens,
`neuron-lite/start.py`, so until then `list_streams` says it could not reach the neuron; `docker logs` shows "Server
connected recently, waiting N minutes" while it waits, and the wait stays: it protects the Service), what lasts (an edit to baked code survives `docker restart`
and is lost by `satori restart`, `satori stop` and an update, so the agent tells the person; an edit to mounted code
lasts), and never to read, copy or print `/Satori/Neuron/wallet` and `/Satori/Neuron/config`. The host folders of those two
are never named. With no docker, no container, several, or a docker that errs, `facts.found` is false with a `reason` and
the text says what to set. This is a permission in words: the server changes nothing, and an agent that may `docker exec`
could read the key folders anyway, so the keys line is a rule and not a wall.

**A limit.** A text value for `log_value` that is itself a JSON list, object or `null` (`"[1, 2]"`) is refused by the MCP
library's own argument pre-parse, before the server runs. Other text, `"12"` included, is sent as text.

## What is not built

- A confidence interval. The TimesFM adapter compiles with the continuous quantile head on, and `predictMany` keeps only
  the point forecast (`point, _ = model.forecast(...)`: the quantile forecast is dropped on that line). A quantile would be
  in the normalized units (the context's last value and step), so it would need `last + q * step` as the point does.
  What the neuron keeps is the 80% range of a prediction of one of central's streams (`low` and `high` in
  `predictions`, engine-lite/adapters/ranges.py), made of past misses; giving it here would let `confidence` be a number.
