#!/usr/bin/env python3
"""
Satori Neuron: MCP server.

Gives a person's agent (Claude Code, Claude Desktop, ...) six tools on the person's own neuron:

    change_neuron_code    tells the agent it may change the neuron's own code, and how, from what docker shows
    list_streams          the streams the neuron holds
    stream_history        what a stream holds, newest first
    stream_predictions    what the neuron predicted of a stream, and how those predictions scored
    places                where the person is, was and will be, from their phone's location
    log_value             one value into a private stream of the person's

The five that call the neuron make one request each to one fixed route under /api/own, with the agent token
(`Authorization: Bearer`). The token is the only door: it opens those routes and nothing else of the neuron, not
the wallet. No tool takes a path, an address or a method, so nothing an agent passes reaches another route.

Config (environment, read at each call):
    SATORI_NEURON_URL          the neuron's address (default https://localhost:24601)
    SATORI_AGENT_TOKEN         the token the person made with "Connect my agent" on the Pub/Sub page
    SATORI_NEURON_FINGERPRINT  the neuron's certificate SHA-256, when the neuron is not on this computer
    SATORI_MCP_TIMEOUT         seconds a read waits for the neuron (default 30)

HTTPS: the neuron's certificate is its own, so no authority can vouch for it. With a fingerprint set the
connection holds only if the certificate has that SHA-256; with none set only a loopback address is trusted, and
any other is refused before a byte is sent.

Runs over stdio only. stdout carries the JSON-RPC protocol: never print() to stdout from this process. All
logging goes to stderr.
"""
import asyncio
import ipaddress
import json
import logging
import os
import re
import shlex
import subprocess
import sys
from typing import Annotated, Any, Optional, Union
from urllib.parse import urlsplit

import requests
import urllib3
from mcp.server.fastmcp import FastMCP
from pydantic import Field, StrictFloat, StrictInt, StrictStr
from requests.adapters import HTTPAdapter

__version__ = "0.2.0"      # the one version: pyproject.toml reads it from here

logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="satori-mcp: %(levelname)s %(message)s")
logger = logging.getLogger("satori-mcp")

DEFAULT_URL = "https://localhost:24601"
DEFAULT_TIMEOUT = 30
LOG_TIMEOUT = 130           # a log waits longer than the neuron does for the save (its LOG_WAIT, 120 s)
DOCKER_TIMEOUT = 20
CODE_PATHS = ("/Satori/Neuron", "/Satori/Engine", "/Satori/web", "/Satori/Lib/satorilib")
KEY_FOLDERS = ["/Satori/Neuron/wallet", "/Satori/Neuron/config"]

mcp = FastMCP("satori-neuron")


class NeuronError(Exception):
    """What went wrong, in words the agent can act on. FastMCP gives it to the agent as an error result."""


# ── Config ──────────────────────────────────────────────────────────

def trusted_without_fingerprint(url: str) -> bool:
    """Loopback only: `localhost` or an address that is 127.x or ::1. The host is what urlsplit reads as the host,
    so `localhost.evil.example` and `user@evil.example` are not."""
    host = urlsplit(url).hostname
    if not host:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _address() -> str:
    """The neuron's address, as scheme://host:port with nothing after it."""
    url = os.environ.get("SATORI_NEURON_URL", "").strip() or DEFAULT_URL
    try:
        parts = urlsplit(url)
        parts.port          # a bad port raises here
        ok = (parts.scheme in ("http", "https") and parts.hostname and "@" not in parts.netloc
              and not parts.path.strip("/") and not parts.query and not parts.fragment)
    except ValueError:
        ok = False
    if not ok:
        raise NeuronError("SATORI_NEURON_URL must be the neuron's address like https://localhost:24601: http or "
                          "https, a host and a port, nothing else (no name or password in it, no path).")
    return f"{parts.scheme}://{parts.netloc}"


def _fingerprint() -> Optional[str]:
    """The pinned SHA-256 as 64 lower-case hex, or None when none is set."""
    raw = os.environ.get("SATORI_NEURON_FINGERPRINT", "").strip()
    if not raw:
        return None
    hexed = raw.replace(":", "")
    if not re.fullmatch(r"[0-9a-fA-F]{64}", hexed):
        raise NeuronError("SATORI_NEURON_FINGERPRINT is not a SHA-256 fingerprint: it is 64 hex digits, with or "
                          "without colons: the neuron logs it at start, and its /remote-access page says how to read it. Nothing "
                          "was sent.")
    return hexed.lower()


def _timeout() -> float:
    raw = os.environ.get("SATORI_MCP_TIMEOUT", "").strip()
    if not raw:
        return DEFAULT_TIMEOUT
    try:
        seconds = float(raw)
        if seconds > 0:
            return seconds
    except ValueError:
        pass
    raise NeuronError(f"SATORI_MCP_TIMEOUT is a number of seconds above 0, not {raw[:40]!r}. Nothing was sent.")


def _token() -> str:
    token = os.environ.get("SATORI_AGENT_TOKEN", "").strip()
    if not token:
        raise NeuronError('No agent token is set, so no request was made. The person makes one with "Connect my '
                          "agent\" on the neuron's Pub/Sub page and gives it to this MCP server as "
                          "SATORI_AGENT_TOKEN.")
    return token


# ── The request ─────────────────────────────────────────────────────

class _PinnedAdapter(HTTPAdapter):
    """HTTPS that holds only for a certificate with the given SHA-256. urllib3 then checks that and nothing else
    (not the chain, not the name): the neuron's certificate is its own, and a neuron reached by its network
    address has a certificate that does not name that address. A mismatch ends the handshake, before any
    request, so the token is never sent."""

    def __init__(self, fingerprint: str):
        self._fingerprint = fingerprint
        super().__init__()

    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        super().init_poolmanager(connections, maxsize, block, assert_fingerprint=self._fingerprint,
                                 cert_reqs="CERT_NONE", **pool_kwargs)


def _session(address: str, fingerprint: Optional[str]) -> requests.Session:
    """A session that sends the token to this address and nowhere else, or raises before anything is sent."""
    parts = urlsplit(address)
    loopback = trusted_without_fingerprint(address)
    if parts.scheme == "http" and not loopback:
        raise NeuronError(f"SATORI_NEURON_URL is http:// to {parts.hostname}: the token would cross the network "
                          "in the clear. The neuron serves https: use https:// and set SATORI_NEURON_FINGERPRINT. "
                          "Nothing was sent.")
    if parts.scheme == "https" and not fingerprint and not loopback:
        raise NeuronError(f"The neuron at {address} is not on this computer and its certificate is its own, so it "
                          "cannot be checked without its fingerprint. Set SATORI_NEURON_FINGERPRINT to its certificate's "
                          "SHA-256: the neuron logs it at start, and its /remote-access page says how to read it. "
                          "Nothing was sent.")
    session = requests.Session()
    session.trust_env = False        # no proxy and no .netrc: the token goes to the address and nowhere else
    if parts.scheme == "https":
        session.verify = False       # the pin below, or loopback, stands in for the chain
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        if fingerprint:
            session.mount("https://", _PinnedAdapter(fingerprint))
    return session


def _words(data: dict, status: int) -> str:
    sentence = data.get("error")
    return sentence.strip()[:500] if isinstance(sentence, str) and sentence.strip() else f"answered {status}"


def _ask(method: str, path: str, *, params: Optional[dict] = None, body: Optional[dict] = None,
         timeout: Optional[float] = None) -> dict:
    """One request to one fixed route, with the token. Returns the neuron's answer, an object, whole; raises
    NeuronError in the neuron's own words (or ours) for anything else. Blocking: tools run it in a thread."""
    address, fingerprint, token = _address(), _fingerprint(), _token()
    read_timeout = timeout if timeout is not None else _timeout()
    session = _session(address, fingerprint)
    try:
        response = session.request(
            method, address + path, params={k: v for k, v in (params or {}).items() if v is not None},
            json=body, headers={"Authorization": "Bearer " + token}, timeout=read_timeout, allow_redirects=False)
    except requests.exceptions.SSLError as e:
        if "did not match" in str(e):
            raise NeuronError(f"The certificate of the neuron at {address} does not match "
                              "SATORI_NEURON_FINGERPRINT. It is not the neuron the fingerprint is of (or its "
                              "certificate was made again). Nothing was sent, so the token did not leave.") from None
        raise NeuronError(f"Could not make a secure connection to the neuron at {address} ({type(e).__name__}). "
                          "Nothing was sent.") from None
    except requests.exceptions.Timeout:
        if method == "POST":
            raise NeuronError(f"The neuron did not answer in {read_timeout:g} s. The value may still land: look at "
                              "stream_history before logging it again.") from None
        raise NeuronError(f"The neuron at {address} did not answer in {read_timeout:g} s "
                          "(SATORI_MCP_TIMEOUT sets the wait).") from None
    except requests.exceptions.ConnectionError:
        raise NeuronError(f"Could not reach the neuron at {address}: is it running, and is SATORI_NEURON_URL the "
                          "address it has?") from None
    except requests.exceptions.RequestException as e:
        raise NeuronError(f"The request to the neuron at {address} failed ({type(e).__name__}).") from None
    finally:
        session.close()

    if 300 <= response.status_code < 400:
        raise NeuronError(f"The neuron answered {response.status_code}, a redirect, and it was not followed: the "
                          "token goes to the address in SATORI_NEURON_URL and nowhere else. Check that address "
                          "(http where the neuron serves https?).")
    try:
        data = response.json()
    except ValueError:
        raise NeuronError(f"The neuron at {address} answered {response.status_code} with something that is not "
                          "JSON: is SATORI_NEURON_URL the neuron's address?") from None
    if not isinstance(data, dict):
        raise NeuronError(f"The neuron answered {response.status_code} with JSON that is not an object.")
    if response.status_code == 401:
        raise NeuronError(f"The neuron refused the token ({_words(data, 401)}). The person makes a new one with "
                          '"Connect my agent" on the neuron\'s Pub/Sub page and gives it to this MCP server as '
                          "SATORI_AGENT_TOKEN.")
    if response.status_code >= 400:
        raise NeuronError(_words(data, response.status_code))
    return data


# ── Tool 1: the neuron's own code ───────────────────────────────────

def _docker(*args: str) -> subprocess.CompletedProcess:
    # stdin is closed: a child that inherited it would read the protocol off it
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=DOCKER_TIMEOUT,
                          stdin=subprocess.DEVNULL)


def _covering_mount(path: str, mounts: list) -> Optional[dict]:
    """The mount that holds `path`: its destination is the path or a folder above it (the longest wins). A mount
    inside the path does not count, and `/Satori/webextra` is not under `/Satori/web`."""
    best = None
    for mount in mounts:
        destination = str(mount.get("Destination") or "").rstrip("/")
        if (path == destination or path.startswith(destination + "/")) and (
                best is None or len(destination) > len(str(best["Destination"]).rstrip("/"))):
            best = mount
    return best


def _code_facts(mounts: list) -> list:
    code = []
    for path in CODE_PATHS:
        mount = _covering_mount(path, mounts)
        if mount is None:
            code.append({"path": path, "where": "baked"})
        else:
            rest = path[len(str(mount["Destination"]).rstrip("/")):]
            code.append({"path": path, "where": "mounted", "host_source": str(mount.get("Source") or "") + rest})
    return code


def _instructions(container: str, image: str, policy: str, code: list) -> str:
    name = shlex.quote(container)
    lines = [f"You may change this neuron's own code. It runs in the container {name} "
             f"(image {image}, restart policy {policy or 'none'}).", "", "Its code, and where each part is:"]
    for part in code:
        lines.append(f"  {part['path']}: " + (f"mounted from the host folder {part['host_source']}"
                                              if part["where"] == "mounted" else "baked into the image"))
    lines += ["",
              f"Read a file: docker exec {name} cat <file>. Change baked code: docker cp {name}:<file> out of the "
              f"container, edit it, docker cp it back. Mounted code is edited in its host folder. Then docker "
              f"restart {name}, and call list_streams to see the neuron answer on the new code. Straight after a "
              "restart the neuron may take up to 10 minutes to answer: it waits out its last connection to the Satori "
              "Service first, and until then list_streams says it could not reach the neuron, which is not a break. "
              f"docker logs {name} shows \"Server connected recently, waiting N minutes\" while it waits.", ""]
    if any(part["where"] == "baked" for part in code):
        lines.append(f"What lasts: an edit to baked code survives docker restart {name} and is lost when the "
                     "container is made again, which satori restart, satori stop and an update all do. Tell the "
                     "person this when you change baked code, and keep your change so it can be put back.")
    if any(part["where"] == "mounted" for part in code):
        lines.append("An edit to mounted code lasts: it is the host's own folder.")
    lines += ["", f"Never read, copy or print {KEY_FOLDERS[0]} or {KEY_FOLDERS[1]}: they hold the person's keys. "
                  "Keep a change small, say what you changed, and touch nothing else."]
    return "\n".join(lines)


def _not_found(reason: str, words: str) -> dict:
    return {"instructions": words, "facts": {"found": False, "reason": reason, "key_folders": KEY_FOLDERS,
                                             "server_version": __version__}}


def _neuron_code() -> dict:
    address = _address()
    parts = urlsplit(address)
    port = parts.port or (443 if parts.scheme == "https" else 80)
    try:
        ps = _docker("ps", "--filter", f"publish={port}", "--format", "{{.Names}}")
    except FileNotFoundError:
        return _not_found("no_docker", f"docker is not on this computer's PATH, so the container the neuron runs "
                          f"in cannot be looked up. If the neuron runs in docker, put docker on PATH. If it runs "
                          f"another way or on another computer, there is no container to change here. Check "
                          f"SATORI_NEURON_URL: it is {address}.")
    except subprocess.TimeoutExpired:
        return _not_found("docker_error", f"docker did not answer in {DOCKER_TIMEOUT} s.")
    if ps.returncode != 0:
        return _not_found("docker_error", "docker could not look up the container: "
                          + (ps.stderr.strip() or ps.stdout.strip() or f"it exited {ps.returncode}")[:300])
    names = [line.strip() for line in ps.stdout.splitlines() if line.strip()]
    if not names:
        return _not_found("no_container", f"No docker container publishes port {port}, the port of "
                          f"SATORI_NEURON_URL ({address}), so the neuron's container was not found. If the neuron "
                          "runs in a container on another port, set SATORI_NEURON_URL to its address.")
    if len(names) > 1:
        return _not_found("several", f"Several containers publish port {port}: {', '.join(names)}. None was "
                          "chosen: ask the person which one is the neuron, and set SATORI_NEURON_URL to the "
                          "address of that one.")
    name = names[0]
    try:
        inspected = _docker("inspect", name)
        if inspected.returncode != 0:
            return _not_found("docker_error", f"docker could not inspect {name}: "
                              + (inspected.stderr.strip() or f"it exited {inspected.returncode}")[:300])
        info = json.loads(inspected.stdout)
        if not (isinstance(info, list) and len(info) == 1 and isinstance(info[0], dict)):
            raise ValueError("not a list of one container")
        info = info[0]
        image = str((info.get("Config") or {}).get("Image") or "")
        policy = str(((info.get("HostConfig") or {}).get("RestartPolicy") or {}).get("Name") or "")
        mounts = [m for m in (info.get("Mounts") or []) if isinstance(m, dict) and m.get("Destination")]
        facts = {"found": True, "container": name, "image": image, "image_id": str(info.get("Image") or ""),
                 "restart_policy": policy, "code": _code_facts(mounts), "key_folders": KEY_FOLDERS,
                 "server_version": __version__}
    except subprocess.TimeoutExpired:
        return _not_found("docker_error", f"docker did not answer in {DOCKER_TIMEOUT} s.")
    except (ValueError, AttributeError, TypeError):
        return _not_found("docker_error", f"docker inspect {name} did not give one container as JSON.")
    return {"instructions": _instructions(name, image, policy, facts["code"]), "facts": facts}


@mcp.tool()
async def change_neuron_code() -> dict[str, Any]:
    """Says whether you may change this neuron's own code, and how: which docker container it runs in, where each
    part of its code lives (baked into the image, or mounted from a host folder), how to read, edit and restart it,
    and what lasts an update. Read it before you change the neuron's code. It asks docker on this computer and the
    neuron nothing, and it needs no token."""
    return await asyncio.to_thread(_neuron_code)


# ── Tools 2 to 6: the five routes ───────────────────────────────────

@mcp.tool()
async def list_streams(
        kind: Annotated[Optional[str], Field(description="Only streams of this kind: raw, derived, prediction, "
                                             "mine, subscribed or network. Leave out for the person's own.")] = None
) -> dict[str, Any]:
    """List the streams this person's neuron holds: for each, its name, who provides it, its kind, whether it is
    private, how many values it holds, when the newest was observed, and whether the neuron predicts it (a derived
    stream says what it is derived from). The Satori Network's own streams are many and not the person's, so they
    are left out unless kind is network."""
    return await asyncio.to_thread(_ask, "GET", "/api/own/streams", params={"kind": kind})


@mcp.tool()
async def stream_history(
        stream: Annotated[str, Field(description="The stream's name, as list_streams gives it.")],
        provider: Annotated[Optional[str], Field(description="The provider's key, from list_streams. Needed only "
                                                 "when the neuron holds that name from more than one.")] = None,
        limit: Annotated[Optional[int], Field(description="How many values to return, 1 to 1000 (default 100).")] = None,
        before: Annotated[Optional[int], Field(description="Only values observed before this time (seconds since "
                                               "1970): the next page after one that was cut.")] = None
) -> dict[str, Any]:
    """Read what a stream holds, newest first: each value with when it was observed and received. When the answer
    says truncated, there is more: ask again with before set to the last observed_at you were given."""
    return await asyncio.to_thread(_ask, "GET", "/api/own/history",
                                   params={"stream": stream, "provider": provider, "limit": limit, "before": before})


@mcp.tool()
async def stream_predictions(
        stream: Annotated[str, Field(description="The stream's name, as list_streams gives it.")],
        provider: Annotated[Optional[str], Field(description="The provider's key, from list_streams. Needed only "
                                                 "when the neuron holds that name from more than one.")] = None,
        limit: Annotated[Optional[int], Field(description="How many predictions to return, 1 to 1000 "
                                              "(default 50).")] = None
) -> dict[str, Any]:
    """Read what the neuron predicted of a stream and how those predictions scored: each forecast with the value
    it aimed at (the next one, or for a stream judged further ahead, the first from the hour it followed plus that
    horizon; null while it has not come, or when the neuron missed it), and a track record against simply repeating the last value (skill above 0
    is better). There is no confidence number: confidence is null and confidence_note says where how sure is read instead. Do not
    make one up."""
    return await asyncio.to_thread(_ask, "GET", "/api/own/predictions",
                                   params={"stream": stream, "provider": provider, "limit": limit})


@mcp.tool()
async def places(
        stream: Annotated[Optional[str], Field(description="The phone's location stream, from list_streams. Needed only "
                                               "when several phones send theirs.")] = None,
        limit: Annotated[Optional[int], Field(description="How many visits to return, 1 to 1000 (default 100).")] = None,
        before: Annotated[Optional[int], Field(description="Only visits that began before this time (seconds since "
                                               "1970): the next page after one that was cut.")] = None
) -> dict[str, Any]:
    """Where the person is, was and will be, from their phone's location. now: the place they are at and since when, or
    moving, or unknown (not heard from for days). today and tomorrow: the visits to expect, each with its chance (0 to 1);
    an hour with no place at a chance of 0.5 or more is left out, so a gap means not sure. skill: the share of past hours
    those forecasts had right, beside guessing the place of a day before (yesterday) and of the same weekday a week before
    (week, null in the first week). places: each place by the name the person gave it, or Home, or Place N while it has
    none. visits: where they stayed 20 minutes or more, newest first. Times are seconds since 1970; tz is the zone their
    days are cut in."""
    return await asyncio.to_thread(_ask, "GET", "/api/own/places", params={"stream": stream, "limit": limit, "before": before})


@mcp.tool()
async def log_value(
        stream: Annotated[str, Field(description="The stream's name. A new name makes a private stream.")],
        value: Annotated[Union[StrictInt, StrictFloat, StrictStr],
                         Field(description="A number, or text with something in it. Not a list, an object or "
                               "true/false.")],
        at: Annotated[Union[StrictInt, StrictFloat, None],
                      Field(description="When it happened, in seconds since 1970. Leave out for now.")] = None
) -> dict[str, Any]:
    """Log one value into a private stream of the person's. The first log to a new name makes the stream, and the
    neuron then forecasts it; the stream is private, so nothing leaves the neuron. A name that is public, derived,
    deleted or one the neuron fills itself is refused, in words you can act on: pick another name. The answer can
    take minutes (the neuron may be training). If it times out the value may still land: look at stream_history
    before logging it again."""
    body = {"stream": stream, "value": value}
    if at is not None:
        body["at"] = at
    return await asyncio.to_thread(_log, body)


def _log(body: dict) -> dict:
    return _ask("POST", "/api/own/log", body=body, timeout=LOG_TIMEOUT)      # LOG_TIMEOUT read here, at call time


def main() -> None:
    logger.info("starting (version %s)", __version__)
    mcp.run()       # stdio


if __name__ == "__main__":
    main()
