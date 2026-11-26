"""Paths, the enrol config, the per-machine policy, and the hub HTTP client.

Everything the agent and the CLI keep lives in one directory,
`~/.claude/fleet-mesh/` (override with FLEETMESH_HOME):

    config.json   hub URL, pinned TLS fingerprint, machine name and token
    policy.json   what this machine lets the fleet do to it (see POLICY_DEFAULTS)
    mail/         the mailbox transport's spool
    backups/      files replaced by a sync, kept before being overwritten
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import socket
import ssl
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

# Enforced by this machine's own agent, so neither the hub nor a peer can exceed
# it. Messaging and read-only search are on; anything that writes or runs is off
# until the machine's owner turns it on here.
POLICY_DEFAULTS = {
    "allow_messages": True,
    "allow_search": True,
    "allow_sync_in": False,
    "allow_spawn": False,
    "spawn_dirs": [],
    "spawn_permission_mode": "default",
}


def claude_home() -> Path:
    override = os.environ.get("FLEETMESH_CLAUDE_HOME")
    return Path(override) if override else Path.home() / ".claude"


def state_dir() -> Path:
    override = os.environ.get("FLEETMESH_HOME")
    path = Path(override) if override else claude_home() / "fleet-mesh"
    path.mkdir(parents=True, exist_ok=True)
    return path


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def default_machine_name() -> str:
    name = os.environ.get("FLEETMESH_NAME") or socket.gethostname()
    return name.split(".")[0].strip().lower()


# --------------------------------------------------------------------------
# Small file helpers
# --------------------------------------------------------------------------


def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return default


def atomic_write(path, data, mode=None) -> None:
    """Write bytes or text so a reader sees the old file or the new one."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / (".%s.%s.tmp" % (path.name, uuid.uuid4().hex[:8]))
    raw = data.encode("utf-8") if isinstance(data, str) else data
    # Created with its final mode, so a private file is never briefly readable.
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(str(tmp), flags, 0o666 if mode is None else mode), "wb") as fh:
        fh.write(raw)
        fh.flush()
        os.fsync(fh.fileno())
    last = None
    # Windows refuses to replace a file another process has open; retry briefly.
    for delay in (0, 0.02, 0.05, 0.1, 0.2):
        if delay:
            time.sleep(delay)
        try:
            os.replace(tmp, path)
            return
        except PermissionError as exc:
            last = exc
        except OSError as exc:
            last = exc
            break
    try:
        tmp.unlink()
    except OSError:
        pass
    raise last if last else OSError("could not write %s" % path)


def atomic_write_json(path, obj, mode=None) -> None:
    atomic_write(path, json.dumps(obj, ensure_ascii=False), mode=mode)


# --------------------------------------------------------------------------
# Enrol config and policy
# --------------------------------------------------------------------------


class NotEnrolled(Exception):
    pass


def config_path() -> Path:
    return state_dir() / "config.json"


def load_config(required=True) -> dict:
    cfg = read_json(config_path(), default=None)
    if not isinstance(cfg, dict) or not cfg.get("hub") or not cfg.get("token"):
        if required:
            raise NotEnrolled(
                "this machine is not enrolled with a fleet-mesh hub. "
                "Run `fleet enroll --hub URL --enroll-token TOKEN` first."
            )
        return cfg if isinstance(cfg, dict) else {}
    return cfg


def save_config(cfg: dict) -> None:
    atomic_write_json(config_path(), cfg, mode=0o600)


def policy() -> dict:
    merged = dict(POLICY_DEFAULTS)
    stored = read_json(state_dir() / "policy.json", default=None)
    if isinstance(stored, dict):
        merged.update({k: v for k, v in stored.items() if k in POLICY_DEFAULTS})
    return merged


def cli_cmd() -> str:
    """How a session should invoke the CLI on this machine."""
    cfg = read_json(config_path(), default=None) or {}
    return cfg.get("cli") or "fleet"


# --------------------------------------------------------------------------
# Hub client
# --------------------------------------------------------------------------


class HubError(Exception):
    def __init__(self, status: int, message: str, payload=None):
        super().__init__(message)
        self.status = status
        self.payload = payload


def norm_fp(fp: str) -> str:
    return (fp or "").replace(":", "").replace(" ", "").lower()


def _plain_http_ok(host: str) -> bool:
    if host in ("127.0.0.1", "localhost", "::1"):
        return True
    return os.environ.get("FLEETMESH_ALLOW_HTTP", "") not in ("", "0")


def request(cfg: dict, method: str, path: str, body=None, timeout: float = 30, auth: bool = True):
    """Call the hub and return the decoded JSON body.

    HTTPS uses a self-signed certificate trusted by its SHA-256 fingerprint,
    which is checked before the token is sent. Plain HTTP is refused except to
    localhost, because the bearer token would cross the LAN in the clear.
    """
    url = urlsplit(cfg["hub"])
    host = url.hostname or ""
    if url.scheme == "https":
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE  # trust comes from the pinned fingerprint
        conn = http.client.HTTPSConnection(host, url.port or 443, timeout=timeout, context=ctx)
    elif url.scheme == "http":
        if not _plain_http_ok(host):
            raise HubError(0, "refusing plain http:// to %s (use https, or FLEETMESH_ALLOW_HTTP=1)" % host)
        conn = http.client.HTTPConnection(host, url.port or 80, timeout=timeout)
    else:
        raise HubError(0, "hub URL must start with https:// or http://")

    try:
        try:
            conn.connect()
            if url.scheme == "https":
                want = norm_fp(cfg.get("fingerprint", ""))
                got = hashlib.sha256(conn.sock.getpeercert(binary_form=True)).hexdigest()
                if not want or got != want:
                    raise HubError(0, "hub TLS fingerprint mismatch (got %s)" % got)
            headers = {"Accept": "application/json"}
            raw = None
            if body is not None:
                raw = json.dumps(body).encode("utf-8")
                headers["Content-Type"] = "application/json"
            if auth:
                headers["Authorization"] = "Bearer %s" % cfg.get("token", "")
            conn.request(method, path, body=raw, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
        except (OSError, http.client.HTTPException) as exc:
            raise HubError(0, "cannot reach hub %s: %s" % (cfg["hub"], exc))
    finally:
        conn.close()

    try:
        payload = json.loads(data.decode("utf-8")) if data else None
    except ValueError:
        payload = None
    if resp.status >= 400:
        detail = payload.get("detail") if isinstance(payload, dict) else None
        if isinstance(detail, dict):
            message = detail.get("message") or json.dumps(detail)
        else:
            message = detail or data[:200].decode("utf-8", "replace") or resp.reason
        raise HubError(resp.status, str(message), detail if isinstance(detail, dict) else payload)
    return payload
