# Satori Lite

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

Satori Lite is a streamlined distribution of the Satori Network node, designed
to run a complete prediction node with a minimal footprint. It bundles a
forecasting engine, an Evrmore wallet, a stream relay, and a local web
interface into a single deployable unit suitable for individual operators,
research deployments, and integration testing.

The project is composed of two repositories that are intended to be used
together:

- [satori-lite](https://github.com/SatoriNetwork/satori-lite) — the node, the
  AI engine, the embedded relay tooling, and the operator-facing web and CLI
  interfaces.
- [satorilib](https://github.com/SatoriNetwork/satorilib) — the shared Python
  library providing wallets, server clients, datastream concepts, transport
  adapters, and the Nostr-based publish/subscribe stack used by the node.

## Overview

A Satori node consumes public datastreams, trains models against them, and
publishes its own predictions back to the network as new datastreams. Satori
Lite preserves this end-to-end behavior while removing infrastructure that is
not required for an individual node, producing a build that is easier to
operate, audit, and extend.

The node is organized as three cooperating components:

- **neuron-lite** — process supervisor, configuration, wallet management,
  scheduling, scoring, and the operator interfaces (CLI and web UI).
- **engine-lite** — the forecasting engine responsible for feature
  engineering, model training, evaluation, and prediction publication.
- **lib-lite / satorilib** — shared primitives for keys and signing, stream
  data structures, server communication, persistence, and transport.

## Repository Layout

```
satori-lite/
  neuron-lite/         Node runtime, CLI, scheduling, wallet, scoring
  engine-lite/         Forecasting engine, adapters, storage, model code
  lib-lite/            Vendored subset of satorilib used by the node
  web/                 Operator web interface (Flask application)
  docs/                Architecture, guides, and plans
  migrations/          Schema migrations for local persistence
  tests/               Unit, integration, and performance test suites
  Dockerfile           Container build for the full node
  docker-compose.local.yml
  requirements.txt
```

The companion `satorilib` repository provides the wider library surface,
including additional transports, the Nostr datastream stack
(`satorilib.satori_nostr`), payment-channel primitives, and modules that are
not required by the lightweight node build but are available for advanced
deployments.

## Key Components

### Node (`neuron-lite`)

- Startup orchestration via a directed acyclic graph of initialization steps.
- The two keys: the alias (made at startup) and the wallet (made at wallet
  setup, unlocked with its password), and the wallet's link to the alias.
- Local stream relay management and publication scheduling.
- Scoring and reward tracking against the central server.
- A Flask-based web interface served on port `24601`.
- An interactive terminal CLI for wallet and node operations.

### Engine (`engine-lite`)

- Model training and continuous retraining for assigned datastreams.
- Pluggable adapters for data acquisition and storage backends.
- Prediction emission as first-class datastreams consumable by other nodes.

### Shared Library (`satorilib`)

- **Keys**: Evrmore key classes, key derivation, and signing primitives.
- **Server**: Authenticated client for the Satori central server (checkin,
  balances, stream and subscription management).
- **Concepts**: Canonical data structures for streams, observations, and
  related domain objects.
- **Transports**: Nostr-based datastream pub/sub
  (`satorilib.satori_nostr`).
- **Persistence**: SQLite helpers, on-disk caching, and file utilities.

### The alias and the wallet

The node holds two keys:

- the **alias**: its automated signing key. It is made at startup with no
  input and kept unencrypted, so the node works with nobody present. It
  acts for the wallet with the Satori Network (register, login, predictions)
  and signs the node's Base predictions and payment-channel vouchers.
- the **wallet**: the person's own key, which holds the funds (the SATORI,
  the stake, the claims). It is made at wallet setup and encrypted with the
  person's password.

Key files, in the keys folder (`/Satori/Neuron/wallet` in the image): a new
install writes `alias.yaml` (the alias) and `wallet.yaml` (the wallet). An
install from before the rename keeps `wallet.yaml` (the alias) and
`vault.yaml` (the wallet), and the node never moves or renames them. The
two layouts are told apart only by `alias.yaml`: present, the new layout;
absent with `wallet.yaml` present, the older one (`config.keyFiles()`).
Download and import of the wallet zip carry both files of the layout in use,
named by that layout.

### The Satori Network: register, login and the link

When the wallet is unlocked (at wallet setup, and at login when no link is
stored yet), it signs a **link** to its alias: an EIP-191 (`personal_sign`)
signature by the wallet of exactly

```
Satori: link this alias to my wallet
alias: 0x<the alias's address, EIP-55>
wallet: 0x<the wallet's address, EIP-55>
issued: <unix seconds>
```

The link (the message and its signature; nothing secret) is kept in
`wallet-link.yaml` beside the keys and sent with every register.

- **Register** (`POST /api/v1/peer/register`) sends `alias-pubkey`,
  `nostr-pubkey`, `neuron-version` and, once a wallet exists, its link as
  `wallet-link` (base64 of the message's UTF-8) and `wallet-signature`.
  Before a wallet exists the alias registers alone. The answer's
  `wallet_address` is the linked wallet's Base address (or null), and
  `wallet_link_error` says why a link was not accepted. It also says what
  the alias is for: `alias-scoring: offchain,onchain` (the Satori Network and
  the Satori contract) and `alias-reported-by: neuron`. Each register carries
  the alias's proof, `message` (a fresh challenge from
  `GET /api/v1/auth/challenge`, used up by the register) and `signature` (the
  alias's EIP-191 signature of it); Central needs it to move the alias to
  another wallet or replace its Nostr key.
- **Another alias for the Satori contract** (optional): the Stake page's
  "Alias for the Satori contract" takes another alias's private key (such as
  a Satori app's) and the wallet password. It is kept in `onchain-alias.yaml`
  beside the keys, with the wallet's link to it in `onchain-wallet-link.yaml`;
  the wallet stakes with it and it sends the daily Base prediction and pays
  its gas, while the alias keeps the Satori Network. Register then reports
  the alias as `offchain` and that one as `onchain`, each with its link.
  "Use this node's alias" hands the job back; a replaced key is renamed
  `onchain-alias.retired-<time>.yaml`, never deleted. After a change, stake
  again (the stake is with the alias it had).
- **Login** (`POST /api/v1/auth/login`, satorilib's `SatoriServerClient` and
  the web UI's `get_auth_headers`) and the legacy header auth (`authPayload`)
  send `alias-pubkey` (compressed secp256k1 hex), `message` and `signature`,
  where `signature` is EIP-191 by the alias: `0x` + r‖s‖v hex. Central
  recovers the signer and compares it with the Ethereum address of
  `alias-pubkey`.

The node image must be built with satorilib `base-upgrade` (with
`satorilib.wallet.link`), and it needs a central that accepts this form of
register and login: central's `base-upgrade` branch. The two deploy
together: central first, or at the same time, never the node first.

## Installation

### From source

Clone both repositories side by side and install them into the same Python
environment:

```bash
git clone https://github.com/SatoriNetwork/satorilib.git
git clone https://github.com/SatoriNetwork/satori-lite.git

pip install -e ./satorilib
pip install -r ./satori-lite/requirements.txt
```

Python 3.10 or newer is recommended. A C toolchain and the development
headers for `libsecp256k1`, `libleveldb`, `liblmdb`, and `libssl` are
required to build the cryptography and storage dependencies on Linux.

### Using Docker

A reference container build is provided. The build expects `satorilib` to be
supplied as an external build context so the library can be installed into the
image without publishing it as a package:

```bash
docker build \
  --build-context satorilib=https://github.com/SatoriNetwork/satorilib.git \
  -t satori-lite:local \
  https://github.com/SatoriNetwork/satori-lite.git
```

A Compose file (`docker-compose.local.yml`) is included for local development
and exposes the web interface on port `24601`.

## Running the Node

After installation, start the node from the `neuron-lite` directory:

```bash
python neuron-lite/start.py
```

The process performs wallet initialization, registers with the central
server, starts the embedded relay, launches the engine, and serves the
operator web interface at `https://localhost:24601`.

### A public relay with one line

On a server with Docker, with TCP port 7777 open to everyone, put the server's
public IPv4 address or domain in place of `YOUR_IP`:

```bash
docker run -d --name satori-1 --restart unless-stopped -p 7777:7777 -e SATORI_RELAY_PUBLIC_HOST=YOUR_IP -v ~/satori/1/config:/Satori/Neuron/config -v ~/satori/1/wallet:/Satori/Neuron/wallet -v ~/satori/1/models:/Satori/models -v ~/satori/1/data:/Satori/Engine/db satorinet/satori-lite:latest
```

The node turns its public relay on and lists it as `ws://YOUR_IP:7777`. No
web page is published.

Nothing to set up: your relay's pay comes with your node's other rewards, at
the same address (your reward address if you set one, else your node's wallet).

Relay pay used to go to the relay key's own address. What was credited there
stays there, and you need the relay key to claim it. This prints that address
and the key (whoever has the key can take what is there; an older image calls it
the pay address):

```bash
docker exec satori-1 python /Satori/Neuron/relay_key.py
```

To claim it, see "How you are paid" in the
[relay bundle's README](https://github.com/SatoriNetwork/satori-relay#how-you-are-paid).

Keep `~/satori/1/wallet`: it is enough to get the key back, because the command
above prints it again from that folder. This line does not update itself:
`docker pull satorinet/satori-lite:latest && docker rm -f satori-1`, then the
line again.

The installer does the same and keeps the node updated (see below). Its web
page opens on the server's localhost only, unless `SATORI_UI_BIND` says
otherwise:

```bash
curl -fsSL https://raw.githubusercontent.com/SatoriNetwork/satori-lite/main/install.sh | SATORI_RELAY_PUBLIC_HOST=YOUR_IP bash
cd ~/satori && satori relay-key
```

`SATORI_RELAY_PUBLIC_HOST` is taken once for each new value, so what you change
in Settings afterwards stays. A value with no host in it, `YOUR_IP` left as it is
for one, turns nothing on, and `docker logs satori-1` says so. The `docker run`
line then needs `docker rm -f satori-1` before you run it again.
A node started again within 10 minutes of its last start waits out the rest of
them before it opens anything, and `docker logs satori-1` says how long.

### Updates

Nodes installed with `install.sh` or the `satori` command update themselves:
`satori` starts one small updater container, `satori-updater`
([Watchtower](https://github.com/nicholas-fedor/watchtower), the maintained
fork), which checks for a new image when it starts and then once a day. A new
image is only taken six hours after it appears, a window to pull a bad one back.
When there is one it pulls it, recreates the node with the same name, ports,
settings and data folders, and removes the old image. It only touches containers
`satori` labeled for it (scope `satori`), and one updater serves every instance.
To update at once, run `satori restart`. Updates are on or off per instance: run
`SATORI_AUTO_UPDATE=0 satori restart` to turn them off for that instance (the
choice is kept in `<instance>/auto-update` and holds on later runs; the shared
updater stays, it just has nothing of yours to update), and
`SATORI_AUTO_UPDATE=1 satori restart` to turn them back on. Local mode
(`satori local`) never auto-updates. To follow a different tag (`latest` by
default), set `SATORI_IMAGE_TAG` when you run `satori`. A node started by an
older `satori` shows a note in its notification bell: run `install.sh` again to
get the current launcher.

### Opening the web interface from another computer

The web interface is served over HTTPS, so the passphrase and keys cross the
network encrypted. The node makes its own certificate on its first start
(`config/ui-cert.pem`, kept through restarts and updates), so a browser warns
about it once. Plain HTTP on the same port is sent to the `https://` address.
The page `/remote-access` (linked from the login page) walks through both of
these:

- **Check the certificate, then go on.** On the machine the node runs on, in
  the folder you run
  `satori` from (`1` is the instance number):

  ```bash
  openssl x509 -in ./1/config/ui-cert.pem -noout -fingerprint -sha256
  ```

  The node also logs it at start (`docker logs satori-1 2>&1 | grep
  fingerprint`). Compare it with the SHA-256 fingerprint the browser shows for
  the certificate; if they match, go on. If the warning comes back later
  without the node's certificate having changed, don't enter the passphrase.
- **Or come through an SSH tunnel.** On your own computer:

  ```bash
  ssh -N -L 24601:localhost:24601 you@your-machine
  ```

  then open `https://localhost:24601`. With the tunnel the port can be closed
  to everyone else: `SATORI_UI_BIND=127.0.0.1 ./satori restart` publishes it
  on that machine's localhost only. `docker port
  satori-1` then shows `127.0.0.1:24601`; a `satori` script older than the
  setting ignores it and shows `0.0.0.0`. The setting is remembered in
  `./1/ui-bind`, so later restarts keep it, and `SATORI_UI_BIND=0.0.0.0` opens
  it again (an older `satori` script needs it on every restart).

A node behind a proxy of its own that already does HTTPS (nginx, Caddy) can
either point the proxy at `https://localhost:24601` without verifying the
certificate, or set `ui https: false` in `config/config.yaml` and restart to
serve plain HTTP to the proxy.

The login page asks for the wallet's passphrase. A node can be told to unlock
by itself instead: write the passphrase and `auto login: true` in
`config/config.yaml` and restart.

```yaml
wallet password: your passphrase
auto login: true
```

It is off unless both lines are there. With it on, anyone who can open the
page (everyone on the same network, unless the port is closed as above) has
the unlocked wallet, and the passphrase sits in a file in plain text. After a
Logout the page asks for the passphrase again in that browser.

The interactive CLI can be used for wallet inspection and management, and
operational commands:

```bash
python neuron-lite/cli.py
```

## Configuration

Configuration is layered and resolved in the following order:

1. Built-in defaults shipped with the node.
2. YAML configuration files under `neuron-lite/config/`.
3. Environment variables.
4. Command-line flags supplied to `start.py`.

The minimum configuration required for a working node is the central server
endpoint and a wallet location. Additional settings control the engine,
relay, scoring policy, and optional transports. See `docs/guides/` for
operator-focused documentation and `docs/architecture/` for design
references.

## Testing

```bash
pytest tests/                  # the suite
pytest tests/unit/             # fast, isolated tests (also `-m unit`)
```

The tests import satorilib, the node and the engine as the image does
(`PYTHONPATH` in `Dockerfile`): `../satorilib/src`, `neuron-lite` and
`engine-lite` on the path. Central's own suite tests its API in process.

## Documentation

In-tree documentation is organized under `docs/`:

- `docs/architecture/` — system design and component interactions.
- `docs/engine/` — forecasting engine internals and training pipeline.
- `docs/guides/` — operator and developer guides.
- `docs/plans/` — design and test plans.

## Contributing

Contributions are welcome. Before submitting a pull request, please:

1. Open an issue describing the proposed change.
2. Ensure the relevant test suites pass locally.
3. Follow the existing module layout and avoid introducing dependencies that
   would expand the lightweight footprint of the node.

For changes that affect shared primitives (wallets, server clients, stream
concepts, transports), please open the corresponding pull request against the
`satorilib` repository.

## License

Satori Lite is released under the MIT License. See `LICENSE` for the full
text.
