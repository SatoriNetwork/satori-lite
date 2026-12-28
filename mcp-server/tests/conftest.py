"""Fixtures for the MCP server's tests: a stub neuron (plain or over TLS with a certificate made here), the
`docker` shim, and `call`, which runs a tool the way the MCP layer does and says what the agent would be told.

Nothing here touches a real neuron or a real docker: the stub answers the five /api/own routes the server calls and
records every request it gets, so a test can say what was asked and, as often, that nothing was."""
import asyncio
import datetime
import hashlib
import ipaddress
import json
import os
import socket
import ssl
import stat
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlsplit

import pytest

TOKEN = 'satori-agent-test-token'

ROUTES = {
    ('GET', '/api/own/streams'): (200, {'streams': [
        {'stream': 'km moved', 'provider': '02ab', 'kind': 'derived', 'private': True, 'values': 3,
         'last_observed_at': 1700000000, 'predicting': True,
         'derived_from': {'transform': 'km_moved_per_day', 'inputs': [{'stream': 'phone', 'provider': '03cd'}]}}]}),
    ('GET', '/api/own/history'): (200, {
        'stream': 'lunch', 'provider': '02ab', 'truncated': False,
        'observations': [{'observed_at': 1700000000, 'received_at': 1700000001, 'seq': 1, 'value': 'a burrito'}]}),
    ('GET', '/api/own/predictions'): (200, {
        'stream': 'km moved', 'provider': '02ab', 'confidence': None, 'confidence_note': 'no number',
        'forecasts_with': 'last value',
        'track_record': {'scored': 0, 'mean_abs_error': None, 'last_value_mean_abs_error': None, 'skill': None},
        'predictions': [{'made_after': 1700000000, 'value': 4.2, 'actual': None, 'error': None}]}),
    ('GET', '/api/own/places'): (200, {
        'stream': 'owntracks-ab-location', 'tz': 'Asia/Tokyo', 'now': {'at': 'place', 'name': 'Home', 'since': 1700000000},
        'today': [], 'tomorrow': [{'place': 0, 'name': 'Home', 'start': 1700060400, 'end': 1700092800, 'chance': 0.8}],
        'skill': None, 'places': [], 'visits': [], 'truncated': False}),
    ('POST', '/api/own/log'): (200, {
        'stream': 'lunch', 'seq': 1, 'observed_at': 1700000000, 'created': True, 'private': True}),
}


@dataclass
class Seen:
    method: str
    path: str
    query: dict
    headers: dict
    body: object


@dataclass
class StubNeuron:
    """A neuron's /api/own side: the token is checked, the five routes answer `replies` (else ROUTES), anything else
    is a 404. `requests` is every request it got, in order."""
    host: str = '127.0.0.1'
    certificate: tuple = None            # (cert path, key path): serve TLS
    token: str = TOKEN
    delay: float = 0.0
    replies: dict = field(default_factory=dict)   # (method, path) -> (status, body[, headers])
    requests: list = field(default_factory=list)

    def start(self):
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _answer(self):
                parts = urlsplit(self.path)
                length = int(self.headers.get('Content-Length') or 0)
                raw = self.rfile.read(length) if length else b''
                stub.requests.append(Seen(self.command, parts.path, dict(parse_qsl(parts.query, True)),
                                          dict(self.headers), json.loads(raw) if raw else None))
                if stub.delay:
                    time.sleep(stub.delay)
                if self.headers.get('Authorization') != 'Bearer ' + stub.token:
                    return self._send(401, {'error': 'An agent token is needed: send "Authorization: Bearer <token>".'},
                                      {'WWW-Authenticate': 'Bearer'})
                reply = stub.replies.get((self.command, parts.path)) or ROUTES.get(
                    (self.command, parts.path), (404, {'error': 'no such route'}))
                self._send(*reply)

            def _send(self, status, body, headers=None):
                data = (body if isinstance(body, str) else json.dumps(body)).encode()
                self.send_response(status)
                self.send_header('Content-Type', 'text/html' if isinstance(body, str) else 'application/json')
                self.send_header('Content-Length', str(len(data)))
                for name, value in (headers or {}).items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_DELETE = _answer

        self.server = ThreadingHTTPServer((self.host, 0), Handler)
        if self.certificate:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(*self.certificate)
            self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True).start()
        return self

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    def url(self, host=None):
        return f"{'https' if self.certificate else 'http'}://{host or self.host}:{self.port}"

    @property
    def paths(self):
        return [(r.method, r.path) for r in self.requests]


def make_certificate(folder):
    """A self-signed certificate like the neuron's (web/tls.py: SANs localhost, 127.0.0.1, ::1): the paths of its
    certificate and key, and its SHA-256 fingerprint as the neuron shows it (upper case, colons)."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'Satori Neuron')])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=30))
            .add_extension(x509.SubjectAlternativeName([
                x509.DNSName('localhost'), x509.IPAddress(ipaddress.ip_address('127.0.0.1')),
                x509.IPAddress(ipaddress.ip_address('::1'))]), critical=False)
            .sign(key, hashes.SHA256()))
    cert_path, key_path = str(folder / 'cert.pem'), str(folder / 'key.pem')
    with open(cert_path, 'wb') as f:
        f.write(cert.public_bytes(serialization.Encoding.PEM))
    with open(key_path, 'wb') as f:
        f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                  serialization.NoEncryption()))
    digest = hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest().upper()
    return cert_path, key_path, ':'.join(digest[i:i + 2] for i in range(0, 64, 2))


def own_address():
    """This computer's address on a network, not loopback: where a test can reach the stub as a remote neuron would be
    reached. None when there is none (a sandbox with no route)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(('192.0.2.1', 9))      # no packet is sent: this only picks the route
            address = s.getsockname()[0]
    except OSError:
        return None
    return None if ipaddress.ip_address(address).is_loopback else address


@pytest.fixture
def stub():
    s = StubNeuron().start()
    yield s
    s.stop()


@pytest.fixture
def tls_stub(tmp_path):
    cert_path, key_path, fingerprint = make_certificate(tmp_path)
    s = StubNeuron(certificate=(cert_path, key_path))
    s.fingerprint = fingerprint
    s.start()
    yield s
    s.stop()


@pytest.fixture
def tls_stub_everywhere(tmp_path):
    """The TLS stub listening on every address, for the test that reaches it by this computer's own network address."""
    address = own_address()
    if address is None:
        pytest.skip('this computer has no address but loopback')
    cert_path, key_path, fingerprint = make_certificate(tmp_path)
    s = StubNeuron(host='0.0.0.0', certificate=(cert_path, key_path))
    s.fingerprint, s.address = fingerprint, address
    s.start()
    yield s
    s.stop()


@pytest.fixture
def neuron(monkeypatch, stub):
    """Points the server at `stub` with the token: the common start of a tool test. Returns `use`, to point it
    elsewhere or take a variable away (use(None) leaves the name unset)."""
    def use(target=stub, *, url=None, token=TOKEN, fingerprint=None, timeout=None):
        for name in ('SATORI_NEURON_URL', 'SATORI_AGENT_TOKEN', 'SATORI_NEURON_FINGERPRINT', 'SATORI_MCP_TIMEOUT'):
            monkeypatch.delenv(name, raising=False)
        if target is not None or url:
            monkeypatch.setenv('SATORI_NEURON_URL', url or target.url())
        for name, value in (('SATORI_AGENT_TOKEN', token), ('SATORI_NEURON_FINGERPRINT', fingerprint),
                            ('SATORI_MCP_TIMEOUT', timeout)):
            if value is not None:
                monkeypatch.setenv(name, str(value))
    use()
    return use


@dataclass
class Result:
    ok: bool
    text: str          # what the agent reads
    data: object       # the structured answer, None on an error


def call(tool, **arguments):
    """Runs a tool through the MCP layer (argument checking, the error wrapping) and returns what an agent gets."""
    import satori_mcp_server as server
    from mcp.server.fastmcp.exceptions import ToolError
    try:
        content, structured = asyncio.run(server.mcp.call_tool(tool, arguments))
    except ToolError as e:
        return Result(False, str(e), None)
    return Result(True, '\n'.join(c.text for c in content), structured)


class DockerShim:
    """A `docker` on PATH that answers `ps` and `inspect` from what a test sets, and writes every command it was run
    with to a log: the test asserts which commands the server ran (it must run only these two)."""

    def __init__(self, folder):
        self.folder = folder
        self.bin = folder / 'bin'
        self.bin.mkdir()
        self.log = folder / 'calls.log'
        script = self.bin / 'docker'
        script.write_text(
            '#!/bin/sh\n'
            f'D={folder}\n'
            'echo "$*" >> "$D/calls.log"\n'
            'case "$1" in\n'
            '  ps) [ -f "$D/ps.err" ] && cat "$D/ps.err" >&2; [ -f "$D/ps.out" ] && cat "$D/ps.out"; '
            '[ -f "$D/ps.rc" ] && exit "$(cat "$D/ps.rc")"; exit 0 ;;\n'
            '  inspect) [ -f "$D/inspect.out" ] && cat "$D/inspect.out"; '
            '[ -f "$D/inspect.rc" ] && exit "$(cat "$D/inspect.rc")"; exit 0 ;;\n'
            '  *) echo "the shim answers ps and inspect only" >&2; exit 2 ;;\n'
            'esac\n')
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
        self.ps()

    def ps(self, *names, rc=0, err=''):
        (self.folder / 'ps.out').write_text(''.join(n + '\n' for n in names))
        (self.folder / 'ps.rc').write_text(str(rc))
        (self.folder / 'ps.err').write_text(err)

    def inspect(self, mounts=(), name='satori-1', image='satorinet/satori-lite:latest', image_id='sha256:abc123',
                restart='unless-stopped', raw=None):
        """What `docker inspect NAME` prints: a list of one container (only the fields the server reads)."""
        (self.folder / 'inspect.out').write_text(raw if raw is not None else json.dumps([{
            'Name': '/' + name, 'Image': image_id, 'Config': {'Image': image},
            'HostConfig': {'RestartPolicy': {'Name': restart}},
            'Mounts': [{'Type': 'bind', 'Source': source, 'Destination': destination, 'RW': True}
                       for source, destination in mounts]}]))

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []


# what `satori` (the wrapper) mounts in production: only these four; the code is baked into the image
PRODUCTION_MOUNTS = (
    ('/home/p/satori/1/config', '/Satori/Neuron/config'), ('/home/p/satori/1/wallet', '/Satori/Neuron/wallet'),
    ('/home/p/satori/1/models', '/Satori/models'), ('/home/p/satori/1/data', '/Satori/Engine/db'))


@pytest.fixture
def docker(tmp_path, monkeypatch):
    """The shim first on PATH, with nothing else a command could be found in but the shell's own dirs."""
    folder = tmp_path / 'shim'
    folder.mkdir()
    shim = DockerShim(folder)
    monkeypatch.setenv('PATH', str(shim.bin) + os.pathsep + '/usr/bin' + os.pathsep + '/bin')
    return shim
