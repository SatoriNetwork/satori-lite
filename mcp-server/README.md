# Satori neuron MCP server

Lets your agent (Claude Code, Claude Desktop, any MCP client) read your own neuron's streams and predictions, log a
value to a private stream, and change the neuron's own code. It runs on the computer the agent runs on, over stdio.
The neuron's side of it (the token, the five routes) is `docs/agent-mcp.md`.

## The six tools

| Tool | What it does |
|---|---|
| `list_streams` | the streams the neuron holds: kind, private or not, how many values, when the newest was, whether the neuron predicts it. The Satori Network's own streams are left out unless `kind` is `network` |
| `stream_history` | what a stream holds, newest first, a page at a time |
| `stream_predictions` | what the neuron predicted of a stream, the value each aimed at (the next one, or the one its horizon reached), and a track record against repeating the last value. There is no confidence number: `confidence` is `null` and says where "how sure" is read instead |
| `places` | where you are, were and will be, from your phone's location: the place now, the visits to expect today and tomorrow with their chance and how such forecasts did, your places by name, and your past visits |
| `log_value` | one value (a number or text) into a private stream of yours, now or `at` a time; the first log to a new name makes the stream. Nothing leaves your neuron |
| `change_neuron_code` | tells the agent it may change the neuron's own code, and how: the container, where each part of the code lives (baked into the image, or mounted), how to read, edit and restart it, and what lasts an update |

All but the last make one request each to one fixed route under `/api/own`, with your agent token. No tool takes a path,
an address or a method, so nothing an agent passes reaches another route; the token opens those routes and nothing
else of the neuron, not the wallet. A redirect is never followed, so the token goes only to the address you set. When
the neuron refuses, the agent is given the neuron's own sentence.

## Connect it

Needs `uv` and `git` on your computer (uv brings its own Python). In your neuron's Pub/Sub page, "Connect my agent"
makes a token and gives you this line, with your address, your neuron's certificate fingerprint and the token in it.
Paste it in a terminal:

```
claude mcp add satori -e SATORI_NEURON_URL=<your neuron's address> -e SATORI_NEURON_FINGERPRINT=<its fingerprint> -e SATORI_AGENT_TOKEN=<the token> -- uvx --from "git+https://github.com/SatoriNetwork/satori-lite#subdirectory=mcp-server" satori-mcp
```

It runs as pasted on `localhost` or at your neuron's network address alike: the fingerprint pins the line to your neuron.

`uvx` fetches this folder from the repo, installs its two dependencies in an isolated environment and starts it. It
runs the repo's current server each time it is started; to pin one, put `@<commit>` after `satori-lite`.

### The manual way

Without uv: Python 3.10 or later.

```
git clone https://github.com/SatoriNetwork/satori-lite
cd satori-lite/mcp-server
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
claude mcp add satori -e SATORI_NEURON_URL=<address> -e SATORI_AGENT_TOKEN=<token> -- "$PWD/.venv/bin/python" "$PWD/satori_mcp_server.py"
```

## Settings (environment)

| Name | |
|---|---|
| `SATORI_AGENT_TOKEN` | the token from "Connect my agent". Blank: no request is made. A new token cuts off the one before it |
| `SATORI_NEURON_URL` | the neuron's address: `https://localhost:24601` when left out. Scheme, host and port, nothing else |
| `SATORI_NEURON_FINGERPRINT` | the neuron's certificate SHA-256, 64 hex digits (colons and case do not matter): the neuron logs it at start, and its `/remote-access` page says how to read it |
| `SATORI_MCP_TIMEOUT` | seconds a read waits for the neuron (30 when left out). A log waits 130 s: the neuron may be training |

Nothing else is read. Settings are read at each call, and the token is never printed.

### The fingerprint

The neuron's certificate is its own, so no authority can vouch for it. With `SATORI_NEURON_FINGERPRINT` set, the
connection holds only if the certificate has that SHA-256, on any address, and the token is sent only then (a mismatch
ends the handshake before a request). With none set, only `localhost` and loopback addresses are trusted; the neuron
at any other address is refused before a connection is made, and `http://` to another address is refused too, since
the token would cross the network in the clear.

The line the panel gives has it, so that line runs as pasted from any address. A line you write yourself for a network
address (not `localhost`), the manual way included, is refused at the first call until you set
`SATORI_NEURON_FINGERPRINT`: add `-e SATORI_NEURON_FINGERPRINT=<the fingerprint>` to it.

## `change_neuron_code`

It looks for the neuron's container with `docker ps --filter publish=<the port of SATORI_NEURON_URL>` and reads it with
`docker inspect`; it runs those two commands and nothing else, never through a shell. The filter matches the port the
container listens on, which the `satori` command also publishes on the same port of your computer, so the port in
`SATORI_NEURON_URL` finds it. A neuron published on another port of your computer than it listens on is not found,
and the agent is told what to set. It tells the agent the container, the image, the restart policy and whether each of the
neuron's code folders is baked into the image (an edit survives `docker restart` and is lost when the container is
made again, by `satori restart`, `satori stop` or an update) or mounted from a folder on your computer (an edit
lasts). It also tells the agent that a restarted neuron may take up to 10 minutes to answer (it waits out its last
connection to the Satori Service first, and until then the tools say they could not reach it) and that `docker logs`
shows it waiting. It never prints the host folders of your wallet and config.

What it is, and is not: it gives the agent a permission in words. It changes nothing itself, and the neuron's keys
(`/Satori/Neuron/wallet`, `/Satori/Neuron/config`) are named to the agent as never to be read. An agent that is
allowed to run `docker exec` could read them anyway: that line is a rule, not a wall. Connect only an agent you would
let use docker on this computer.

## Notes

- `requirements.txt` pins `mcp` to 1.30.0. The 2.x line has no `mcp.server.fastmcp`, which this server is written on;
  moving to it is a change of its own (raise the pin, run the tests).
- A text value for `log_value` that is itself a JSON list, object or `null` (`"[1, 2]"`) is refused by the MCP library
  before the server sees it. Any other text, a number as text (`"12"`) included, is sent as it is.
- stdio only. The old server's HTTP mode, open on every address with no password, is gone.

## Tests

```
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt pytest
.venv/bin/python -m pytest tests -q
```

They run against a stub neuron (plain and over TLS, with a certificate made in the test) and a stand-in `docker`; no
real neuron or docker is touched. `tests/test_stdio.py` starts the server as a client would; run it with `-s` to see
the answers.
