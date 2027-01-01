import ipaddress
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from satorineuron import config
from satorineuron import logging

RELAY_MODES = {"off", "public", "private"}
DEFAULT_PUBLIC_PORT = 7777
DEFAULT_PRIVATE_PORT = 7171
STARTUP_WAIT_SECONDS = 10
STOP_WAIT_SECONDS = 8
DEFAULT_STRFRY_BIN = '/usr/local/bin/strfry'
# strfry writes a line to its log for each event, taken or refused: past LOG_MAX_BYTES the log is cut to its last
# LOG_KEEP_BYTES (the relay bundle's limit: docker keeps 3 files of 10 MB a service), looked at every LOG_CHECK_SECONDS.
LOG_MAX_BYTES = 30 * 1024 * 1024
LOG_KEEP_BYTES = 10 * 1024 * 1024
LOG_CHECK_SECONDS = 60
LOG_TAIL_BYTES = 64 * 1024      # what a status reads of the log for the last event's time


class LocalRelayManager:
    def __init__(self, startup):
        self.startup = startup
        self._lock = threading.Lock()
        self._last_error = None
        self._last_status = 'idle'
        self.default_public_port = int(os.environ.get(
            'SATORI_RELAY_PUBLIC_PORT', DEFAULT_PUBLIC_PORT))
        self.default_private_port = int(os.environ.get(
            'SATORI_RELAY_PRIVATE_PORT', DEFAULT_PRIVATE_PORT))
        self.public_port = self.default_public_port
        self.private_port = self.default_private_port
        self.public_host = ''
        self.private_host = ''
        self._base_name = f"satori-local-relay-{startup.uiPort}"
        self._take_given()

    def _take_given(self) -> None:
        """A host given on the line that starts the neuron (SATORI_RELAY_PUBLIC_HOST) turns its public relay on, once for each
        new value: the container keeps its environment through restarts and updates, and what is changed in Settings stays."""
        given = os.environ.get('SATORI_RELAY_PUBLIC_HOST', '').strip()
        if not given:
            return
        host = self._coerce_host(given)
        if not host:
            logging.error(
                f'Relay: SATORI_RELAY_PUBLIC_HOST is "{given}", which is not an IP address or a domain name, so no relay '
                'was turned on. Start the node again with SATORI_RELAY_PUBLIC_HOST set to the public IPv4 address or domain '
                'of this machine.', print=True)
            sys.stdout.flush()      # to `docker logs` now
            return
        if host == config.get().get('nostr relay host given'):
            return
        self._refresh_ports()       # so that a saved private host is kept
        # the ports this container publishes are the only ones its relay can run on
        self.persist_mode('public', public_port=self.default_public_port,
                          private_port=self.default_private_port, public_host=host)
        config.add(data={'nostr relay host given': host})

    def _refresh_ports(self) -> None:
        cfg = config.get()
        self.public_port = self._coerce_port(
            cfg.get('nostr relay public port'), self.default_public_port)
        self.private_port = self._coerce_port(
            cfg.get('nostr relay private port'), self.default_private_port)
        self.public_host = self._coerce_host(cfg.get('nostr relay public host'))
        self.private_host = self._coerce_host(cfg.get('nostr relay private host'))

    @staticmethod
    def _coerce_port(value: Any, default: int) -> int:
        try:
            port = int(value)
        except (TypeError, ValueError):
            return default
        if 1 <= port <= 65535:
            return port
        return default

    @staticmethod
    def _coerce_host(value: Any) -> str:
        """The host in what was typed, as a URL takes it (an IPv6 address in brackets), or '' when there is none. A scheme,
        a port or a path typed with it is dropped: the relay's address is made of the host and the relay's own port. A host name has
        no underscore (RFC 1123), so a word still to be replaced, YOUR_IP, is no host."""
        typed = re.sub(r'^(wss?|https?)://', '', str(value or '').strip(), flags=re.IGNORECASE).split('/', 1)[0]
        if typed.count(':') > 1 and not typed.startswith('['):
            typed = f'[{typed}]'        # a bare IPv6 address
        # no %: ipaddress takes any text after it as an IPv6 zone id, and no address others dial has one
        found = re.fullmatch(r'(\[[^\]%]+\]|(?:[^\W_]|[.-])+)(:\d+)?', typed)
        if found is None:
            return ''
        host = found.group(1)
        if host.startswith('['):
            try:
                ipaddress.IPv6Address(host[1:-1])
            except ValueError:
                return ''
        return host

    def desired_mode(self) -> str:
        self._refresh_ports()
        cfg = config.get()
        mode = str(cfg.get('nostr relay mode', 'off')).strip().lower()
        enabled = bool(cfg.get('nostr relay enabled', False))
        if mode not in RELAY_MODES:
            mode = 'off'
        if not enabled and mode != 'off':
            return 'off'
        return mode

    def persist_mode(self, mode: str, public_port: int | None = None,
                     private_port: int | None = None, public_host: str | None = None,
                     private_host: str | None = None) -> None:
        mode = (mode or 'off').strip().lower()
        if mode not in RELAY_MODES:
            raise ValueError(f'invalid relay mode: {mode}')
        public_port = self._coerce_port(
            public_port if public_port is not None else self.public_port,
            self.default_public_port)
        private_port = self._coerce_port(
            private_port if private_port is not None else self.private_port,
            self.default_private_port)
        if public_port != self.default_public_port:
            raise ValueError(
                f'embedded public relay currently requires container restart to use port {public_port}; '
                f'this container publishes {self.default_public_port}')
        if private_port != self.default_private_port:
            raise ValueError(
                f'embedded private relay currently requires container restart to use port {private_port}; '
                f'this container publishes {self.default_private_port}')
        for typed in (public_host, private_host):
            if str(typed or '').strip() and not self._coerce_host(typed):
                raise ValueError(f'"{str(typed).strip()}" is not an IP address or a domain name. '
                                 'Enter only that in Advertised host / domain.')
        public_host = self._coerce_host(
            public_host if public_host is not None else self.public_host)
        private_host = self._coerce_host(
            private_host if private_host is not None else self.private_host)
        config.add(data={
            'nostr relay enabled': mode != 'off',
            'nostr relay mode': mode,
            'nostr relay public port': public_port,
            'nostr relay private port': private_port,
            'nostr relay public host': public_host,
            'nostr relay private host': private_host,
        })
        self.public_port = public_port
        self.private_port = private_port
        self.public_host = public_host
        self.private_host = private_host
        logging.info(
            f'Relay: persisted desired mode={mode} '
            f'public_port={public_port} private_port={private_port} '
            f'public_host={public_host or "-"} private_host={private_host or "-"}',
            color='blue')

    def ensure_state_async(self) -> None:
        def runner():
            try:
                self.ensure_state()
            except Exception as exc:
                logging.error(f'Relay: failed to reconcile relay state: {exc}')
        threading.Thread(target=runner, daemon=True).start()

    def ensure_state(self) -> dict[str, Any]:
        with self._lock:
            try:
                return self._ensure_state_locked()
            except Exception as exc:    # status() says it, to whoever waited and whoever did not
                self._last_error = str(exc)
                self._last_status = 'error'
                raise

    def stop_all(self) -> dict[str, Any]:
        with self._lock:
            return self._stop_all_locked()

    def delete_events(self, pubkeys) -> None:
        """Delete every event these keys signed from this neuron's own relay: from each mode's database that holds
        any, running or not. With no key or no database there is nothing to do; RuntimeError when strfry cannot."""
        if not pubkeys:
            return              # an empty author list is left to nobody's reading of it
        with self._lock:
            for mode in ('public', 'private'):
                if not (self._db_dir(mode) / 'data.mdb').exists():
                    continue
                done = subprocess.run(
                    [self._strfry_bin(), f'--config={self._conf_path(mode)}', 'delete',
                     '--filter=' + json.dumps({'authors': sorted(pubkeys)})],
                    cwd=str(self._mode_dir(mode)), capture_output=True, text=True, timeout=120)
                if done.returncode:
                    said = (done.stderr.strip().splitlines() or [f'exit {done.returncode}'])[-1]
                    raise RuntimeError(f"the {mode} relay's events could not be deleted: {said}")

    @staticmethod
    def _strfry_bin() -> str:
        found = shutil.which('strfry') or (
            DEFAULT_STRFRY_BIN if Path(DEFAULT_STRFRY_BIN).exists() else None)
        if found is None:
            raise RuntimeError('embedded strfry binary is missing from the node image')
        return found

    def status(self) -> dict[str, Any]:
        self._refresh_ports()
        desired_mode = self.desired_mode()
        public_status = self._service_status('public')
        private_status = self._service_status('private')
        running_mode = 'off'
        running = False
        if private_status.get('running'):
            running_mode = 'private'
            running = True
        elif public_status.get('running'):
            running_mode = 'public'
            running = True
        status = {
            'last_error': self._last_error,
            'last_status': self._last_status,
            'desired_mode': desired_mode,
            'running_mode': running_mode,
            'running': running,
            'public_port': self.public_port,
            'private_port': self.private_port,
            'public_host': self.public_host,
            'private_host': self.private_host,
            'nostr_pubkey': self.startup.nostrPubkey,
            'containers': {
                'public': {'strfry': public_status},
                'private': {'strfry': private_status},
            },
            'port_conflicts': self._port_conflicts(),
            'last_event_at': self._last_event_time({
                'public': {'strfry': public_status},
                'private': {'strfry': private_status},
            }),
            'last_health_check_at': self._last_healthcheck_time({
                'public': {'strfry': public_status},
                'private': {'strfry': private_status},
            }),
        }
        return status

    def local_url(self) -> str | None:
        """The websocket URL, on this machine, of the relay that runs, or None: what a direct link pipes to. The private mode
        first, as `status()` names it. Only whether the process is alive: `status()` also probes the relay over HTTP (seconds), and
        a link asks this on the event loop for each REQ."""
        for mode in ('private', 'public'):
            if self._is_process_alive(self._read_pid(mode)):
                return f'ws://127.0.0.1:{self._runtime_port(mode)}'
        return None

    def public_url(self) -> str | None:
        """The address this neuron lists its own public relay at without dialing it, or None: public mode, an advertised host
        given and the relay's process alive. Behind a host firewall or NAT a neuron cannot open its own published port while
        others can, so it cannot wait to have connected."""
        if self.desired_mode() != 'public' or not self.public_host:
            return None
        if not self._is_process_alive(self._read_pid('public')):
            return None
        return f'ws://{self.public_host}:{self._runtime_port("public")}'

    def _ensure_state_locked(self) -> dict[str, Any]:
        self._refresh_ports()
        mode = self.desired_mode()
        if mode == 'off':
            return self._stop_all_locked()
        if not self.startup.nostrPubkey:
            raise RuntimeError('cannot start local relay without nostr pubkey')
        if self._port_conflicts()[mode]:
            raise RuntimeError(self._port_conflicts()[mode])
        self._last_status = f'starting-{mode}'
        self._last_error = None
        logging.info(
            f'Relay: reconciling embedded mode={mode} public_port={self.public_port} '
            f'private_port={self.private_port}',
            color='blue')
        other_mode = 'private' if mode == 'public' else 'public'
        self._stop_mode_process(other_mode)
        # The wanted mode's own relay too, when it runs already: it holds the
        # port the new one must bind, and it reads its settings only at start.
        self._stop_mode_process(mode)
        self._write_mode_assets(mode)
        self._start_mode_process(mode)
        status = self.status()
        self._last_status = f'running-{mode}' if status['running'] else 'stopped'
        logging.info(
            f"Relay: active embedded mode={mode} running={status['running']} "
            f"public_port={self.public_port} private_port={self.private_port}",
            color='green')
        return status

    def _stop_all_locked(self) -> dict[str, Any]:
        stopped_any = False
        stopped_any |= bool(self._stop_mode_process('public'))
        stopped_any |= bool(self._stop_mode_process('private'))
        self._last_status = 'off'
        self._last_error = None
        if stopped_any:
            logging.info('Relay: stopped embedded relay runtime', color='yellow')
        return self.status()

    def _port_conflicts(self) -> dict[str, str | None]:
        conflicts = {'public': None, 'private': None}
        if self.public_port != self.default_public_port:
            conflicts['public'] = (
                f'embedded public relay port {self.public_port} requires recreating the node container; '
                f'current published port is {self.default_public_port}')
        if self.private_port != self.default_private_port:
            conflicts['private'] = (
                f'embedded private relay port {self.private_port} requires recreating the node container; '
                f'current published port is {self.default_private_port}')
        return conflicts

    def _mode_dir(self, mode: str) -> Path:
        engine_db = Path('/Satori/Engine/db')
        if engine_db.exists() and os.access(engine_db, os.W_OK):
            return engine_db / 'relay' / mode
        configured = Path(config.dataPath())
        if configured.exists() and os.access(configured, os.W_OK):
            return configured / 'relay' / mode
        return engine_db / 'relay' / mode

    def _db_dir(self, mode: str) -> Path:
        return self._mode_dir(mode) / 'strfry-db'

    def _conf_path(self, mode: str) -> Path:
        return self._mode_dir(mode) / 'strfry.conf'

    def _policy_path(self, mode: str) -> Path:
        return self._mode_dir(mode) / 'write-policy.py'

    def _log_path(self, mode: str) -> Path:
        return self._mode_dir(mode) / 'strfry.log'

    def _pid_path(self, mode: str) -> Path:
        return self._mode_dir(mode) / 'strfry.pid'

    def _runtime_port(self, mode: str) -> int:
        return self.default_public_port if mode == 'public' else self.default_private_port

    def _ensure_mode_dir(self, mode: str) -> Path:
        root = self._mode_dir(mode)
        root.mkdir(parents=True, exist_ok=True)
        self._db_dir(mode).mkdir(parents=True, exist_ok=True)
        return root

    def _mode_process_name(self, mode: str) -> str:
        return f'{self._base_name}-{mode}-embedded-strfry'

    def _read_pid(self, mode: str) -> int | None:
        path = self._pid_path(mode)
        if not path.exists():
            return None
        try:
            return int(path.read_text().strip())
        except Exception:
            return None

    def _write_pid(self, mode: str, pid: int) -> None:
        self._pid_path(mode).write_text(str(pid))

    def _clear_pid(self, mode: str) -> None:
        try:
            self._pid_path(mode).unlink(missing_ok=True)
        except Exception:
            pass

    @staticmethod
    def _is_process_alive(pid: int | None) -> bool:
        if not pid:
            return False
        # A relay this process started and that has exited stays a zombie
        # until it is waited for, and a zombie still answers a signal.
        try:
            if os.waitpid(pid, os.WNOHANG)[0] == pid:
                return False
        except OSError:
            pass  # not a child of this process (started before a restart)
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False

    def _stop_mode_process(self, mode: str) -> bool:
        pid = self._read_pid(mode)
        if not self._is_process_alive(pid):
            self._clear_pid(mode)
            return False
        try:
            os.killpg(pid, signal.SIGTERM)
        except ProcessLookupError:
            self._clear_pid(mode)
            return False
        deadline = time.time() + STOP_WAIT_SECONDS
        while time.time() < deadline:
            if not self._is_process_alive(pid):
                break
            time.sleep(0.2)
        if self._is_process_alive(pid):
            try:
                os.killpg(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        self._clear_pid(mode)
        logging.info(f'Relay: stopped embedded {mode} strfry process', color='yellow')
        return True

    def _start_mode_process(self, mode: str) -> None:
        strfry_bin = self._strfry_bin()
        self._ensure_mode_dir(mode)
        port = self._runtime_port(mode)
        if not self._can_bind_port(port):
            raise RuntimeError(f'embedded {mode} relay cannot bind to port {port}')
        log_path = self._log_path(mode)
        with open(log_path, 'ab') as log_file:
            process = subprocess.Popen(
                [strfry_bin, f'--config={self._conf_path(mode)}', 'relay'],
                cwd=str(self._mode_dir(mode)),
                stdout=log_file,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        self._write_pid(mode, process.pid)
        threading.Thread(target=self._keep_log_cut, args=(mode, process.pid), daemon=True).start()
        if not self._wait_for_relay(port):
            self._stop_mode_process(mode)
            raise RuntimeError(f'embedded {mode} relay failed health check on port {port}')
        logging.info(
            f'Relay: started embedded {mode} strfry process on port {port}',
            color='green')

    def _keep_log_cut(self, mode: str, pid: int) -> None:
        """For as long as the relay started as this process runs. A clock, since a relay nobody looks at is written to
        all the same."""
        while self._is_process_alive(pid):
            self._cut_log(mode)
            time.sleep(LOG_CHECK_SECONDS)

    def _cut_log(self, mode: str) -> None:
        """Cut in place: strfry holds the file open to append, so its next line lands at the new end."""
        try:
            with open(self._log_path(mode), 'r+b') as log:
                if log.seek(0, os.SEEK_END) <= LOG_MAX_BYTES:
                    return
                log.seek(-LOG_KEEP_BYTES, os.SEEK_END)
                log.readline()      # the rest of the line the cut lands in
                kept = log.read()
                log.seek(0)
                log.write(kept)
                log.truncate()
        except OSError:
            pass                    # no log yet, or one that cannot be written: the next look tries again

    @staticmethod
    def _can_bind_port(port: int) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(('0.0.0.0', port))
            except OSError:
                return False
        return True

    def _wait_for_relay(self, port: int) -> bool:
        deadline = time.time() + STARTUP_WAIT_SECONDS
        while time.time() < deadline:
            if self._probe_nip11(port):
                return True
            time.sleep(0.3)
        return False

    @staticmethod
    def _probe_nip11(port: int) -> bool:
        req = urllib.request.Request(
            f'http://127.0.0.1:{port}/',
            headers={'Accept': 'application/nostr+json'},
        )
        try:
            with urllib.request.urlopen(req, timeout=2) as resp:
                return resp.status == 200
        except Exception:
            return False

    def _service_status(self, mode: str) -> dict[str, Any]:
        pid = self._read_pid(mode)
        port = self._runtime_port(mode)
        running = self._is_process_alive(pid)
        health = None
        last_health = None
        if running:
            health = 'healthy' if self._probe_nip11(port) else 'starting'
            last_health = datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')
        return {
            'exists': self._conf_path(mode).exists() or self._db_dir(mode).exists(),
            'running': running,
            'status': 'running' if running else 'stopped',
            'name': self._mode_process_name(mode),
            'image': ['embedded:strfry'],
            'ports': {'tcp': [{'HostIp': '', 'HostPort': str(port)}]},
            'health': health,
            'last_health_check_at': last_health,
            'pid': pid,
            'backend': 'embedded',
        }

    @staticmethod
    def _last_healthcheck_time(containers: dict[str, Any]) -> str | None:
        values = []
        for mode_data in containers.values():
            for container_data in mode_data.values():
                value = container_data.get('last_health_check_at')
                if value:
                    values.append(value)
        return max(values) if values else None

    def _last_event_time(self, containers: dict[str, Any]) -> str | None:
        latest = None
        for mode in ('public', 'private'):
            strfry = containers.get(mode, {}).get('strfry', {})
            if not strfry.get('exists'):
                continue
            candidate = self._log_last_event_time(mode)
            if candidate and (latest is None or candidate > latest):
                latest = candidate
        if latest is None:
            return None
        return latest.isoformat().replace('+00:00', 'Z')

    def _log_last_event_time(self, mode: str) -> datetime | None:
        try:
            with open(self._log_path(mode), 'rb') as log:
                log.seek(max(0, log.seek(0, os.SEEK_END) - LOG_TAIL_BYTES))
                lines = log.read().decode(errors='ignore').splitlines()
        except OSError:
            return None
        for line in reversed(lines):
            if 'Inserted event.' not in line and 'Deleting event (d-tag).' not in line:
                continue
            try:
                stamp = line.split(' (', 1)[0]
                parsed = datetime.strptime(stamp, '%Y-%m-%d %H:%M:%S.%f')
                return parsed.replace(tzinfo=timezone.utc)
            except Exception:
                continue
        return None

    def _write_mode_assets(self, mode: str) -> None:
        self._ensure_mode_dir(mode)
        relay_name = f'Satori {mode.capitalize()} Relay'
        relay_description = (
            'A Satori Network relay managed by Satori Lite '
            f'({mode} mode)'
        )
        self._conf_path(mode).write_text(
            self._render_strfry_conf(mode, relay_name, relay_description)
        )
        policy_path = self._policy_path(mode)
        policy_path.write_text(
            self._render_private_policy(self.startup.nostrPubkey, self.startup.ingestPubkey)
            if mode == 'private' else self._render_public_policy())
        os.chmod(policy_path, 0o755)
        logging.info(f'Relay: wrote embedded {mode} relay assets', color='blue')

    def _render_strfry_conf(self, mode: str, relay_name: str, relay_description: str) -> str:
        return f'''##\n## Satori Lite managed embedded strfry configuration\n##\n\ndb = "{self._db_dir(mode)}/"\n\ndbParams {{\n    maxreaders = 256\n    mapsize = 8589934592\n    noReadAhead = false\n}}\n\nevents {{\n    maxEventSize = 65536\n    rejectEventsNewerThanSeconds = 900\n    rejectEventsOlderThanSeconds = 94608000\n    rejectEphemeralEventsOlderThanSeconds = 60\n    ephemeralEventsLifetimeSeconds = 300\n    maxNumTags = 2000\n    maxTagValSize = 1024\n}}\n\nrelay {{\n    bind = "0.0.0.0"\n    port = {self._runtime_port(mode)}\n    nofiles = 0\n    realIpHeader = "x-real-ip"\n\n    info {{\n        name = "{relay_name}"\n        description = "{relay_description}"\n        pubkey = "{self.startup.nostrPubkey or ''}"\n        contact = ""\n        icon = ""\n        nips = ""\n    }}\n\n    maxWebsocketPayloadSize = 131072\n    maxReqFilterSize = 200\n    autoPingSeconds = 55\n    enableTcpKeepalive = false\n    queryTimesliceBudgetMicroseconds = 10000\n    maxFilterLimit = 500\n    maxSubsPerConnection = 20\n\n    writePolicy {{\n        plugin = "{self._policy_path(mode)}"\n    }}\n\n    compression {{\n        enabled = true\n        slidingWindow = true\n    }}\n\n    logging {{\n        dumpInAll = false\n        dumpInEvents = false\n        dumpInReqs = false\n        dbScanPerf = false\n        invalidEvents = true\n    }}\n\n    numThreads {{\n        ingester = 3\n        reqWorker = 3\n        reqMonitor = 3\n        negentropy = 2\n    }}\n\n    negentropy {{\n        enabled = true\n        maxSyncEvents = 1000000\n    }}\n}}\n'''

    @staticmethod
    def _render_policy(constants: str, helpers: str, decide: str) -> str:
        """The write policy plugin strfry runs. Both modes read a request and answer it the same way; a mode gives
        what it knows (`constants`, `helpers`) and how it judges an event that has an id (`decide`, the end of
        handle_request)."""
        return f'''#!/usr/bin/env python3

import json
import subprocess
import sys
from typing import Any


{constants}def eprint(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def respond(event_id: str, action: str, msg: str | None = None) -> None:
    payload = {{
        "id": event_id,
        "action": action,
    }}
    if msg:
        payload["msg"] = msg
    print(json.dumps(payload, separators=(",", ":")), file=sys.stdout, flush=True)


{helpers}def accept(event_id: str, reason: str) -> None:
    eprint(f"accept: {{reason}}")
    respond(event_id, "accept")


def reject(event_id: str, reason: str) -> None:
    eprint(f"reject: {{reason}}")
    respond(event_id, "reject", reason)


def handle_request(request: dict[str, Any]) -> None:
    request_type = request.get("type")

    if request_type == "lookback":
        return

    if request_type != "new":
        eprint(f"ignore: unexpected request type={{request_type!r}}")
        return

    event = request.get("event")
    if not isinstance(event, dict):
        eprint("reject: malformed request without event object")
        return

    event_id = event.get("id")
    if not isinstance(event_id, str) or not event_id:
        eprint("reject: missing event id")
        return

{decide}def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue

        try:
            request = json.loads(line)
        except json.JSONDecodeError as exc:
            eprint(f"ignore: invalid json input: {{exc}}")
            continue

        if not isinstance(request, dict):
            eprint("ignore: request is not a JSON object")
            continue

        try:
            handle_request(request)
        except Exception as exc:
            event = request.get("event", {{}})
            event_id = event.get("id") if isinstance(event, dict) else None
            eprint(f"error: unexpected exception: {{exc}}")
            if isinstance(event_id, str) and event_id:
                reject(event_id, "blocked: internal write policy error")


if __name__ == "__main__":
    main()
'''

    def _render_private_policy(self, pubkey: str, ingest_pubkey: str | None = None) -> str:
        # Ingest's key (central ingest/SPEC.md part 4): its observation kind
        # only, from nothing else of its events. Not known yet: no key.
        ingest_keys = f'{{"{ingest_pubkey.lower()}"}}' if ingest_pubkey else 'set()'
        constants = f'''STRFRY_BIN = "{DEFAULT_STRFRY_BIN}"
MY_PUBKEYS = {{
    "{pubkey.lower()}",
}}

INGEST_PUBKEYS = {ingest_keys}
INGEST_KIND = 34601

ALLOWED_SOURCE_TYPES = {{
    "Stream",
    "Import",
    "Sync",
}}

ALLOWED_KINDS = {{
    10002,
}}


'''
        helpers = f'''def get_d_tag(event: dict[str, Any]) -> str | None:
    tags = event.get("tags")
    if not isinstance(tags, list):
        return None
    for tag in tags:
        if isinstance(tag, list) and len(tag) >= 2 and tag[0] == "d":
            return str(tag[1])
    return None


def is_prediction_event(event: dict[str, Any]) -> bool:
    d_tag = get_d_tag(event)
    return bool(d_tag and d_tag.endswith("_pred"))


def source_stream_from_prediction(d_tag: str | None) -> str | None:
    if not d_tag or not d_tag.endswith("_pred"):
        return None
    return d_tag[:-5]


def parse_kind(event: dict[str, Any]) -> int | None:
    kind = event.get("kind")
    try:
        return int(kind)
    except (TypeError, ValueError):
        return None


def relay_has_my_source_stream(source_stream: str) -> bool:
    try:
        raw = subprocess.check_output(
            [STRFRY_BIN, f"--config={self._conf_path('private')}", "export"],
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except Exception as exc:
        eprint(f"error: failed to query relay db: {{exc}}")
        return False

    for line in raw.splitlines():
        line = line.strip()
        if not line.startswith("{{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue

        event_pubkey = event.get("pubkey")
        kind = parse_kind(event)
        d_tag = get_d_tag(event)

        if event_pubkey not in MY_PUBKEYS:
            continue
        if d_tag != source_stream:
            continue
        if kind not in {{34600, 34601}}:
            continue

        return True

    return False


'''
        decide = f'''    event_pubkey = event.get("pubkey")
    if not isinstance(event_pubkey, str) or not event_pubkey:
        reject(event_id, "blocked: missing pubkey")
        return

    kind = parse_kind(event)
    d_tag = get_d_tag(event)
    source_type = request.get("sourceType")
    source_info = request.get("sourceInfo")

    if event_pubkey in MY_PUBKEYS:
        accept(event_id, f"own pubkey={{event_pubkey[:12]}}")
        return

    if event_pubkey in INGEST_PUBKEYS:
        if kind == INGEST_KIND:
            accept(event_id, f"Ingest observation pubkey={{event_pubkey[:12]}}")
        else:
            reject(event_id, f"blocked: Ingest may publish only kind {{INGEST_KIND}} (kind={{kind}})")
        return

    if kind in ALLOWED_KINDS:
        accept(event_id, f"allowed kind={{kind}}")
        return

    if source_type in ALLOWED_SOURCE_TYPES:
        accept(event_id, f"allowed sourceType={{source_type}}")
        return

    if is_prediction_event(event):
        source_stream = source_stream_from_prediction(d_tag)
        if source_stream and relay_has_my_source_stream(source_stream):
            accept(
                event_id,
                f"foreign prediction for owned source stream pubkey={{event_pubkey[:12]}} source={{source_stream}}",
            )
            return

        reject(
            event_id,
            (
                "blocked: foreign prediction does not target an owned source stream "
                f"(pubkey={{event_pubkey[:12]}}, d={{d_tag}}, source={{source_stream}}, "
                f"sourceType={{source_type}}, sourceInfo={{source_info}})"
            ),
        )
        return

    reject(
        event_id,
        (
            "blocked: foreign pubkey may not publish non-prediction streams "
            f"(pubkey={{event_pubkey[:12]}}, kind={{kind}}, d={{d_tag}}, "
            f"sourceType={{source_type}}, sourceInfo={{source_info}})"
        ),
    )


'''
        return self._render_policy(constants, helpers, decide)

    def _render_public_policy(self) -> str:
        """The public relay takes anyone's events of the kinds Satori's programs write to a relay, and no other. By
        kind alone: no kind here is one key's to sign."""
        from satorilib.satori_nostr import models as satori
        constants = f'''ALLOWED_KINDS = {{
    10002,  # a neuron's relay list
    {satori.KIND_DATASTREAM_ANNOUNCE},  # a stream's announcement
    {satori.KIND_DATASTREAM_DATA},  # an observation or a prediction
    {satori.KIND_SUBSCRIPTION_ANNOUNCE},  # a subscription
    {satori.KIND_PAYMENT},  # a payment to a stream's publisher
    {satori.KIND_ACCESS_REQUEST},  # a request for access to a stream
    {satori.KIND_STREAM_HISTORY},  # a stream's history
    {satori.KIND_SIGNAL},  # the setup of a direct link
    # Satori GO's notes (its src/services/nostr/kinds.ts)
    34620,  # a channel's payment
    34621,  # a shared wallet
    34622,  # a shared wallet's payment
    34623,  # a signature on it
    34624,  # a no to it
}}


'''
        decide = '''    kind = event.get("kind")
    if kind in ALLOWED_KINDS:
        accept(event_id, f"allowed kind={kind}")
    else:
        reject(event_id, f"blocked: this relay stores only Satori Network events, not kind {kind}")


'''
        return self._render_policy(constants, '', decide)
