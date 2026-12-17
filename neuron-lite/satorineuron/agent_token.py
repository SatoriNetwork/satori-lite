"""The agent token (docs/agent-mcp.md): the one secret an agent holds to read this neuron's own streams.

The person makes it in the unlocked browser; it is shown once. Only its SHA-256 is kept, in the config folder (a
mounted volume, so it survives an update), mode 0600. One token at a time: making another replaces it. It is accepted
by the /api/own/ routes only (web/own.py), never by a route that moves money or hands out a key.
"""
import hashlib
import hmac
import os
import secrets

FILE = 'agent-token.sha256'
PREFIX = 'satori-agent-'


def _path(folder: str) -> str:
    return os.path.join(folder, FILE)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def issue(folder: str) -> str:
    """Make a token, keep its hash in place of any before it, and give the token (the only time it exists whole)."""
    token = PREFIX + secrets.token_urlsafe(32)
    os.makedirs(folder, exist_ok=True)
    tmp = _path(folder) + '.tmp'
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f:
        f.write(_hash(token) + '\n')
    os.replace(tmp, _path(folder))
    return token


def _kept(folder: str) -> str:
    try:
        with open(_path(folder)) as f:
            return f.read().strip()
    except OSError:
        return ''


def verify(folder: str, token) -> bool:
    """Whether `token` is the one issued: False when none was, or it was revoked."""
    kept = _kept(folder)
    if not kept or not isinstance(token, str) or not token:
        return False
    return hmac.compare_digest(kept, _hash(token))


def revoke(folder: str) -> None:
    try:
        os.remove(_path(folder))
    except FileNotFoundError:
        pass


def issued(folder: str) -> bool:
    return bool(_kept(folder))
