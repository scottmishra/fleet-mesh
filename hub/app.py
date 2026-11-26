"""fleet-mesh hub: the registry and relay every machine agent connects to.

One process, two listeners, one FastAPI app:

  API port   (8640, LAN, HTTPS + per-machine bearer token)  agents and the CLI
  dash port  (8641, localhost / Teleport sidecar only)      view-only dashboard

Routes check which listener a request arrived on, so nothing that changes state
is reachable through the dashboard port, and the dashboard is not served on the
LAN port.

Agents never accept connections. They long-poll `/api/agent/poll`; the hub
answers with commands (deliver this message, run this RPC) and the agent posts
each result to `/api/agent/result`.
"""

from __future__ import annotations

import asyncio
import collections
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import uuid
from pathlib import Path

import uvicorn
from fastapi import Body, Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse

DATA = Path(os.environ.get("FLEETMESH_DATA", "./data"))
API_HOST = os.environ.get("FLEETMESH_API_HOST", "0.0.0.0")
API_PORT = int(os.environ.get("FLEETMESH_API_PORT", "8640"))
DASH_HOST = os.environ.get("FLEETMESH_DASH_HOST", "127.0.0.1")
DASH_PORT = int(os.environ.get("FLEETMESH_DASH_PORT", "8641"))
ENROLL_TOKEN = os.environ.get("FLEETMESH_ENROLL_TOKEN", "")
USE_TLS = os.environ.get("FLEETMESH_TLS", "1") not in ("0", "false", "no")

ONLINE_S = 60                 # an agent that polled this recently is online
RESEND_MS = 30_000            # re-offer a delivery the agent never acknowledged
TTL_MS = 6 * 3600 * 1000
MAX_BODY = 8192
MAX_SUBJECT = 120
MAX_HOP = 6
RATE_BURST, RATE_HOURLY = 5, 30   # per sending machine -> target session
MAX_REQUEST = 8 * 1024 * 1024     # a synced skill is at most ~3 MB of JSON
MAX_ENROLL_REQUEST = 4096
ENROLL_FAILS, ENROLL_WINDOW_S = 10, 600
KEEP_MESSAGES_MS = 7 * 24 * 3600 * 1000
KEEP_AUDIT_MS = 90 * 24 * 3600 * 1000
SID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
STATIC = Path(__file__).parent / "static"

app = FastAPI(title="fleet-mesh hub", docs_url=None, redoc_url=None, openapi_url=None)


def now_ms() -> int:
    return time.time_ns() // 1_000_000


# --------------------------------------------------------------------------
# Storage
# --------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS machines (
    name TEXT PRIMARY KEY, token_hash TEXT NOT NULL, platform TEXT, version TEXT,
    transports TEXT, policy TEXT, sessions TEXT, inventory TEXT,
    enrolled_at INTEGER, last_seen INTEGER);
CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY, thread_id TEXT, in_reply_to TEXT, hop INTEGER, ts INTEGER,
    expires_at INTEGER, type TEXT, subject TEXT, body TEXT,
    from_machine TEXT, from_session TEXT, from_name TEXT,
    to_machine TEXT, to_session TEXT, to_name TEXT,
    status TEXT, sent_at INTEGER, delivered_at INTEGER, transport TEXT, error TEXT,
    reply_id TEXT);
CREATE INDEX IF NOT EXISTS messages_queue ON messages (to_machine, status);
CREATE INDEX IF NOT EXISTS messages_reply ON messages (in_reply_to);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER, machine TEXT, action TEXT, detail TEXT);
"""

_db = None
# One connection, shared. Route code runs on the event loop, but FastAPI runs
# any plain `def` dependency or route on a worker thread, and two threads inside
# one sqlite3 connection fail with "API misuse". Every dependency here is
# `async def` for that reason; the lock is there so a future slip cannot corrupt
# a query instead of merely being slow.
_db_lock = threading.RLock()


def db() -> sqlite3.Connection:
    global _db
    if _db is None:
        DATA.mkdir(parents=True, exist_ok=True)
        _db = sqlite3.connect(str(DATA / "hub.db"), check_same_thread=False, isolation_level=None)
        _db.row_factory = sqlite3.Row
        _db.execute("PRAGMA journal_mode=WAL")
        _db.executescript(SCHEMA)
    return _db


def rows(sql: str, *args) -> list:
    with _db_lock:
        return [dict(r) for r in db().execute(sql, args).fetchall()]


def one(sql: str, *args):
    with _db_lock:
        r = db().execute(sql, args).fetchone()
    return dict(r) if r else None


def run(sql: str, *args) -> None:
    with _db_lock:
        db().execute(sql, args)


def audit(machine: str, action: str, **detail) -> None:
    run("INSERT INTO audit (ts, machine, action, detail) VALUES (?,?,?,?)",
        now_ms(), machine, action, json.dumps(detail, ensure_ascii=False))


def _loads(text, default):
    try:
        return json.loads(text) if text else default
    except ValueError:
        return default


# --------------------------------------------------------------------------
# In-memory coordination (rebuilt from the database after a restart)
# --------------------------------------------------------------------------

wake = collections.defaultdict(asyncio.Event)   # machine -> "you have commands"
rpc_queue = collections.defaultdict(list)       # machine -> pending rpc commands
rpc_waiters = {}                                # command id -> (machine, Future)
enroll_failures = collections.defaultdict(list) # client address -> refusal times
last_prune = [0.0]
reply_waiters = collections.Counter()           # message id -> `fleet wait` calls in flight
rate_log = collections.defaultdict(list)        # (from, to) -> send times


# --------------------------------------------------------------------------
# Which listener, and who is calling
# --------------------------------------------------------------------------


async def on_api(request: Request) -> None:
    if request.scope["server"][1] != API_PORT:
        raise HTTPException(404, "not found")


async def on_dash(request: Request) -> None:
    if request.scope["server"][1] != DASH_PORT:
        raise HTTPException(404, "not found")


def machine_for(header: str):
    """The machine a bearer token belongs to, or None."""
    if not header.startswith("Bearer "):
        return None
    digest = hashlib.sha256(header[7:].strip().encode("utf-8", "replace")).hexdigest()
    row = one("SELECT name FROM machines WHERE token_hash=?", digest)
    return row["name"] if row else None


async def machine_auth(request: Request, _=Depends(on_api)) -> str:
    machine = machine_for(request.headers.get("authorization", ""))
    if machine is None:
        raise HTTPException(401, "missing or unknown machine token")
    return machine


class TooLarge(Exception):
    pass


class Guard:
    """Runs before routing, so nothing unauthenticated gets its body read.

    FastAPI parses a JSON body before it runs a route's dependencies, which
    would let any LAN host make the hub buffer whatever it sends. Here every
    /api request except enrolment must carry a valid token first, and every
    body is capped, both by its declared length and as it streams in.
    """

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.inner(scope, receive, send)

        started = [False]

        async def tracked(message):
            if message["type"] == "http.response.start":
                started[0] = True
            await send(message)

        async def reject(status: int, message: str):
            if started[0]:
                return
            body = json.dumps({"detail": message}).encode()
            await send({"type": "http.response.start", "status": status,
                        "headers": [(b"content-type", b"application/json"),
                                    (b"content-length", str(len(body)).encode())]})
            await send({"type": "http.response.body", "body": body})

        headers = dict(scope["headers"])
        limit = MAX_REQUEST
        path = scope["path"]
        if path.startswith("/api/"):
            if scope["server"][1] != API_PORT:
                return await reject(404, "not found")
            if path == "/api/enroll":
                limit = MAX_ENROLL_REQUEST
            elif machine_for(headers.get(b"authorization", b"").decode("latin-1")) is None:
                return await reject(401, "missing or unknown machine token")
        try:
            declared = int(headers.get(b"content-length", b"0") or 0)
        except ValueError:
            return await reject(400, "bad content-length")
        if declared > limit:
            return await reject(413, "request body too large")

        seen = [0]

        async def capped():
            message = await receive()
            if message["type"] == "http.request":
                seen[0] += len(message.get("body", b""))
                if seen[0] > limit:
                    raise TooLarge()
            return message

        try:
            await self.inner(scope, capped, tracked)
        except TooLarge:
            await reject(413, "request body too large")


def one_line(value, limit: int) -> str:
    """A reported value as one bounded line, or "" if it is not a scalar."""
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        return ""
    return " ".join(str(value).split())[:limit]


def label(value, limit: int = 80) -> str:
    """Like one_line(), minus brackets: for a name shown inside [...]."""
    return one_line(value, limit).replace("[", "(").replace("]", ")")


def number(value):
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def clean_session(s):
    """A reported session with every field checked, or None to drop it."""
    if not isinstance(s, dict) or not SID_RE.match(str(s.get("session_id") or "")):
        return None
    return {
        "session_id": s["session_id"],
        "pid": number(s.get("pid")),
        "name": label(s.get("name"), 120),
        "cwd": one_line(s.get("cwd"), 300),
        "started_at": number(s.get("started_at")),
        "version": one_line(s.get("version"), 32),
        "entrypoint": one_line(s.get("entrypoint"), 32),
        "kind": one_line(s.get("kind"), 32),
        "state": s.get("state") if s.get("state") in ("new", "active", "idle") else "idle",
        "age_s": number(s.get("age_s")),
        "title": one_line(s.get("title"), 200),
        "last_prompt": one_line(s.get("last_prompt"), 200),
    }


def clean_inventory(inventory) -> dict:
    out = {"memory": [], "skills": []}
    if not isinstance(inventory, dict):
        return out
    for kind in out:
        entries = inventory.get(kind)
        for entry in entries[:500] if isinstance(entries, list) else []:
            if isinstance(entry, dict):
                out[kind].append({k: one_line(entry.get(k), 300)
                                  for k in ("project", "file", "name", "description", "type", "dir")
                                  if k in entry})
    return out


def fail(status: int, message: str, **extra):
    raise HTTPException(status, {"message": message, **extra})


# --------------------------------------------------------------------------
# Machines
# --------------------------------------------------------------------------


def machine_view(m: dict) -> dict:
    seen_s = None if not m["last_seen"] else max(0, (now_ms() - m["last_seen"]) // 1000)
    online = seen_s is not None and seen_s <= ONLINE_S
    inventory = clean_inventory(_loads(m["inventory"], {}))
    return {
        "name": m["name"],
        "platform": m["platform"] or "",
        "version": m["version"] or "",
        "online": online,
        "seen_s": seen_s,
        "transports": _loads(m["transports"], []),
        "policy": _loads(m["policy"], {}),
        # A snapshot from a machine that has gone quiet describes the past.
        "sessions": [s for s in map(clean_session, _loads(m["sessions"], [])) if s] if online else [],
        "memory_count": len(inventory["memory"]),
        "skill_count": len(inventory["skills"]),
    }


def all_machines() -> list:
    return [machine_view(m) for m in rows("SELECT * FROM machines ORDER BY name")]


@app.post("/api/enroll", dependencies=[Depends(on_api)])
async def enroll(request: Request, body: dict = Body(...)):
    if not ENROLL_TOKEN:
        fail(403, "enrolment is disabled on this hub (FLEETMESH_ENROLL_TOKEN is not set)")
    client = request.client.host if request.client else "?"
    recent = enroll_failures[client]
    recent[:] = [t for t in recent if time.time() - t < ENROLL_WINDOW_S]
    if len(recent) >= ENROLL_FAILS:
        fail(429, "too many failed enrolment attempts; try again later")
    offered = str(body.get("enroll_token", "")).encode("utf-8", "replace")
    if not hmac.compare_digest(offered, ENROLL_TOKEN.encode("utf-8")):
        recent.append(time.time())
        audit("-", "enroll_refused", name=one_line(body.get("name"), 64), client=client)
        fail(403, "wrong enrol token")
    name = str(body.get("name", "")).strip().lower()
    if not NAME_RE.match(name):
        fail(400, "machine name must be lowercase letters, digits and hyphens")
    token = secrets.token_urlsafe(32)
    digest = hashlib.sha256(token.encode()).hexdigest()
    if one("SELECT name FROM machines WHERE name=?", name):
        # Re-enrolling rotates the token; the old one stops working.
        run("UPDATE machines SET token_hash=? WHERE name=?", digest, name)
        audit(name, "re-enrolled")
    else:
        run("INSERT INTO machines (name, token_hash, enrolled_at) VALUES (?,?,?)", name, digest, now_ms())
        audit(name, "enrolled")
    return {"machine": name, "token": token}


@app.post("/api/agent/report")
async def agent_report(body: dict = Body(...), machine: str = Depends(machine_auth)):
    # Everything an agent reports is rebuilt field by field: one machine's
    # malformed report must not be able to break listings for the others.
    reported = body.get("sessions")
    sessions = [s for s in map(clean_session, reported[:200] if isinstance(reported, list) else []) if s]
    transports = body.get("transports")
    transports = [one_line(t, 32) for t in transports[:8]] if isinstance(transports, list) else []
    policy = body.get("policy")
    policy = ({one_line(k, 32): bool(v) for k, v in list(policy.items())[:16]}
              if isinstance(policy, dict) else {})
    run("UPDATE machines SET platform=?, version=?, transports=?, policy=?, sessions=?, last_seen=? "
        "WHERE name=?",
        one_line(body.get("platform"), 32), one_line(body.get("version"), 32),
        json.dumps(transports), json.dumps(policy), json.dumps(sessions), now_ms(), machine)
    if "inventory" in body:
        run("UPDATE machines SET inventory=? WHERE name=?",
            json.dumps(clean_inventory(body["inventory"])), machine)
    return {"ok": True}


def prune(now: int) -> None:
    """Every ten minutes, drop what nobody will ask for again."""
    if time.monotonic() - last_prune[0] < 600:
        return
    last_prune[0] = time.monotonic()
    run("DELETE FROM messages WHERE ts < ?", now - KEEP_MESSAGES_MS)
    run("DELETE FROM audit WHERE ts < ?", now - KEEP_AUDIT_MS)
    for store in (rate_log, enroll_failures):
        for key in [k for k, times in store.items() if not times or time.time() - times[-1] > 3600]:
            del store[key]


def collect(machine: str) -> list:
    """Everything the hub wants this machine to do right now."""
    now = now_ms()
    prune(now)
    run("UPDATE messages SET status='expired', error='not delivered before it expired' "
        "WHERE status='queued' AND expires_at < ?", now)
    due = rows(
        "SELECT * FROM messages WHERE to_machine=? AND status='queued' AND to_session != '' "
        "AND (sent_at IS NULL OR sent_at < ?) ORDER BY ts LIMIT 20", machine, now - RESEND_MS)
    for msg in due:
        run("UPDATE messages SET sent_at=? WHERE id=?", now, msg["id"])
    commands = [{"id": "m:" + msg["id"], "kind": "deliver", "message": msg} for msg in due]
    commands.extend(rpc_queue.pop(machine, []))
    return commands


@app.post("/api/agent/poll")
async def agent_poll(body: dict = Body(default={}), machine: str = Depends(machine_auth)):
    deadline = time.monotonic() + max(0, min(float(body.get("wait", 25)), 25))
    event = wake[machine]
    while True:
        run("UPDATE machines SET last_seen=? WHERE name=?", now_ms(), machine)
        event.clear()  # before collecting, so a wake during collect is not lost
        commands = collect(machine)
        remaining = deadline - time.monotonic()
        if commands or remaining <= 0:
            return {"commands": commands}
        try:
            await asyncio.wait_for(event.wait(), timeout=remaining)
        except asyncio.TimeoutError:
            pass


@app.post("/api/agent/result")
async def agent_result(body: dict = Body(...), machine: str = Depends(machine_auth)):
    cmd_id = str(body.get("id", ""))
    ok = bool(body.get("ok"))
    if cmd_id.startswith("m:"):
        msg = one("SELECT * FROM messages WHERE id=? AND to_machine=?", cmd_id[2:], machine)
        if msg and msg["status"] == "queued":
            if ok:
                run("UPDATE messages SET status='delivered', delivered_at=?, transport=? WHERE id=?",
                    now_ms(), str((body.get("result") or {}).get("transport", ""))[:32], msg["id"])
            else:
                run("UPDATE messages SET status='failed', error=? WHERE id=?",
                    str(body.get("error", "delivery failed"))[:500], msg["id"])
        return {"ok": True}
    # Only the machine that was asked may answer.
    asked, future = rpc_waiters.get(cmd_id, (None, None))
    if asked == machine:
        rpc_waiters.pop(cmd_id, None)
        if not future.done():
            future.set_result(body)
    return {"ok": True}


async def rpc(machine: str, method: str, params: dict, timeout: float = 15) -> dict:
    """Run a method on a machine's agent and wait for its answer."""
    cmd_id = "r:" + uuid.uuid4().hex[:12]
    future = asyncio.get_running_loop().create_future()
    rpc_waiters[cmd_id] = (machine, future)
    rpc_queue[machine].append({"id": cmd_id, "kind": "rpc", "method": method, "params": params})
    wake[machine].set()
    try:
        answer = await asyncio.wait_for(future, timeout=timeout)
    except asyncio.TimeoutError:
        rpc_waiters.pop(cmd_id, None)
        rpc_queue[machine][:] = [c for c in rpc_queue[machine] if c["id"] != cmd_id]
        return {"ok": False, "error": "%s did not answer within %ds" % (machine, timeout)}
    return answer


@app.get("/api/sessions")
async def api_sessions(machine: str = Depends(machine_auth)):
    return {"machines": all_machines(), "you": machine}


# --------------------------------------------------------------------------
# Messages
# --------------------------------------------------------------------------


def doing(session: dict) -> str:
    return session.get("title") or session.get("last_prompt") or ""


def resolve(spec: str) -> tuple:
    """`machine/session` or a bare session spec -> (machine view, session).

    Never guesses: more than one match is an error that lists the candidates.
    """
    spec = (spec or "").strip()
    wanted_machine = None
    if "/" in spec:
        wanted_machine, spec = spec.split("/", 1)
        wanted_machine = wanted_machine.strip().lower()
    spec = spec.strip()
    if not spec:
        fail(400, "no target session (use --to <machine>/<name or id>)")

    machines = all_machines()
    if wanted_machine is not None:
        machines = [m for m in machines if m["name"] == wanted_machine]
        if not machines:
            fail(404, "no machine named %r is enrolled" % wanted_machine)
        if not machines[0]["online"]:
            fail(409, "%s is offline, so its sessions are unknown" % wanted_machine)

    exact_id, exact_name, prefix = [], [], []
    for m in machines:
        for s in m["sessions"]:
            if s["session_id"] == spec:
                exact_id.append((m, s))
            elif (s.get("name") or "").lower() == spec.lower():
                exact_name.append((m, s))
            elif len(spec) >= 6 and s["session_id"].startswith(spec.lower()):
                prefix.append((m, s))
    # An id match and a name match are weighed together: a machine cannot take
    # over another session's name by reporting it as one of its own ids.
    matches = (exact_id + exact_name) or prefix
    if len(matches) == 1:
        return matches[0]
    if not matches:
        where = wanted_machine or "any online machine"
        fail(404, "no running session matches %r on %s. Run `fleet sessions`." % (spec, where))
    fail(409, "%r is ambiguous: %d sessions match. Use <machine>/<id prefix>." % (spec, len(matches)),
         candidates=[{"machine": m["name"], "name": s.get("name", ""), "session_id": s["session_id"],
                      "doing": doing(s)} for m, s in matches])


def check_rate(sender: str, target: tuple) -> None:
    """Keyed on the authenticated machine, not on anything the caller claims."""
    now = time.time()
    log = rate_log[(sender, target)]
    log[:] = [t for t in log if now - t < 3600]
    if sum(1 for t in log if now - t < 60) >= RATE_BURST:
        fail(429, "rate limit: %d messages per minute to one session" % RATE_BURST)
    if len(log) >= RATE_HOURLY:
        fail(429, "rate limit: %d messages per hour to one session" % RATE_HOURLY)
    log.append(now)


def clean_text(body: dict) -> tuple:
    text = str(body.get("body") or "")
    if not text.strip():
        fail(400, "message body is empty")
    raw = text.encode("utf-8")
    if len(raw) > MAX_BODY:
        text = raw[:MAX_BODY].decode("utf-8", "ignore") + "\n...[truncated %d bytes]" % (len(raw) - MAX_BODY)
    subject = " ".join(str(body.get("subject") or "").split())[:MAX_SUBJECT]
    return subject, text


def sender_of(body: dict) -> tuple:
    frm = body.get("from") if isinstance(body.get("from"), dict) else {}
    session_id = str(frm.get("session_id") or "")
    if not SID_RE.match(session_id):
        return "", ""
    return session_id, label(frm.get("name"), 80)


def insert_message(**m) -> dict:
    m.setdefault("id", uuid.uuid4().hex[:12])
    m.setdefault("thread_id", m["id"])
    m.setdefault("in_reply_to", None)
    m.setdefault("hop", 1)
    m["ts"] = now_ms()
    m["expires_at"] = m["ts"] + TTL_MS
    cols = ("id", "thread_id", "in_reply_to", "hop", "ts", "expires_at", "type", "subject", "body",
            "from_machine", "from_session", "from_name", "to_machine", "to_session", "to_name", "status")
    run("INSERT INTO messages (%s) VALUES (%s)" % (",".join(cols), ",".join("?" * len(cols))),
        *[m[c] for c in cols])
    return m


def sent_view(m: dict, online: bool) -> dict:
    return {"id": m["id"], "type": m["type"], "status": m["status"],
            "to": {"machine": m["to_machine"], "session_id": m["to_session"], "name": m["to_name"],
                   "online": online}}


@app.post("/api/messages")
async def send_message(body: dict = Body(...), machine: str = Depends(machine_auth)):
    msg_type = body.get("type", "update")
    if msg_type not in ("update", "query"):
        fail(400, "type must be update or query")
    subject, text = clean_text(body)
    from_session, from_name = sender_of(body)
    target_machine, session = resolve(str(body.get("to", "")))
    if target_machine["name"] == machine and session["session_id"] == from_session:
        fail(400, "that target is the sending session itself")
    check_rate(machine, (target_machine["name"], session["session_id"]))
    msg = insert_message(
        type=msg_type, subject=subject, body=text,
        from_machine=machine, from_session=from_session, from_name=from_name,
        to_machine=target_machine["name"], to_session=session["session_id"],
        to_name=session.get("name", ""), status="queued")
    audit(machine, "send", id=msg["id"], to="%s/%s" % (msg["to_machine"], msg["to_session"][:8]),
          type=msg_type)
    wake[msg["to_machine"]].set()
    return sent_view(msg, target_machine["online"])


def find_message(msgid: str, column: str, machine: str):
    """A message by id or unique prefix, among those this machine sent or received."""
    msgid = (msgid or "").strip().lower()
    if not re.match(r"^[0-9a-f]{4,12}$", msgid):
        fail(400, "not a message id")
    found = rows("SELECT * FROM messages WHERE id LIKE ? AND %s=? LIMIT 2" % column, msgid + "%", machine)
    if len(found) != 1:
        fail(404, "no message %s for this machine" % msgid if not found else "message id prefix is ambiguous")
    return found[0]


@app.post("/api/messages/{msgid}/reply")
async def reply_message(msgid: str, body: dict = Body(...), machine: str = Depends(machine_auth)):
    original = find_message(msgid, "to_machine", machine)
    if original["hop"] + 1 > MAX_HOP:
        fail(409, "reply chain is %d deep: this looks like a message loop" % original["hop"])
    subject, text = clean_text(body)
    from_session, from_name = sender_of(body)
    check_rate(machine, (original["from_machine"], original["from_session"]))
    # Nobody to inject into (sent from a plain shell), or the sender is blocked
    # in `fleet wait` and will read it there: keep it in the log, do not deliver.
    hold = not original["from_session"] or reply_waiters[original["id"]] > 0
    reply = insert_message(
        type="response", subject=subject or "re: %s" % (original["subject"] or original["id"]),
        body=text, thread_id=original["thread_id"], in_reply_to=original["id"], hop=original["hop"] + 1,
        from_machine=machine, from_session=from_session or original["to_session"],
        from_name=from_name or original["to_name"],
        to_machine=original["from_machine"], to_session=original["from_session"],
        to_name=original["from_name"], status="collected" if hold else "queued")
    run("UPDATE messages SET status='answered', reply_id=? WHERE id=?", reply["id"], original["id"])
    audit(machine, "reply", id=reply["id"], re=original["id"])
    if not hold:
        wake[reply["to_machine"]].set()
    return sent_view(reply, True)


@app.get("/api/messages/{msgid}")
async def message_status(msgid: str, machine: str = Depends(machine_auth)):
    msgid = msgid.strip().lower()
    if not re.match(r"^[0-9a-f]{4,12}$", msgid):
        fail(400, "not a message id")
    found = rows("SELECT * FROM messages WHERE id LIKE ? AND (from_machine=? OR to_machine=?) LIMIT 2",
                 msgid + "%", machine, machine)
    if len(found) != 1:
        fail(404, "no such message for this machine")
    return found[0]


@app.get("/api/messages/{msgid}/wait")
async def wait_reply(msgid: str, timeout: float = 25, machine: str = Depends(machine_auth)):
    original = find_message(msgid, "from_machine", machine)
    deadline = time.monotonic() + max(0, min(timeout, 25))
    reply_waiters[original["id"]] += 1
    try:
        while True:
            reply = one("SELECT * FROM messages WHERE in_reply_to=? ORDER BY ts LIMIT 1", original["id"])
            if reply:
                if reply["status"] == "queued" and reply["sent_at"] is None:
                    # Read here, so it is not also injected into the session.
                    run("UPDATE messages SET status='collected' WHERE id=?", reply["id"])
                return {"reply": reply, "status": "answered"}
            current = one("SELECT status, error FROM messages WHERE id=?", original["id"])
            if current["status"] in ("failed", "expired") or time.monotonic() >= deadline:
                return {"reply": None, "status": current["status"], "error": current["error"]}
            await asyncio.sleep(0.4)
    finally:
        reply_waiters[original["id"]] -= 1
        if reply_waiters[original["id"]] <= 0:
            del reply_waiters[original["id"]]


# --------------------------------------------------------------------------
# Dashboard (view-only; dash port only)
# --------------------------------------------------------------------------


@app.get("/healthz")
async def healthz():
    return {"ok": True}


@app.get("/", dependencies=[Depends(on_dash)])
async def dashboard():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})


@app.get("/dash/data", dependencies=[Depends(on_dash)])
async def dashboard_data():
    recent = rows("SELECT id, ts, type, subject, body, status, error, transport, from_machine, from_name, "
                  "from_session, to_machine, to_name, to_session FROM messages ORDER BY ts DESC LIMIT 40")
    for m in recent:
        text = " ".join((m.pop("body") or "").split())
        m["preview"] = text[:160] + ("\u2026" if len(text) > 160 else "")
    return {"now": now_ms(), "machines": all_machines(), "messages": recent}


# --------------------------------------------------------------------------


async def serve() -> None:
    db()
    api = {"host": API_HOST, "port": API_PORT, "log_level": "warning", "access_log": False}
    if USE_TLS:
        import tls
        certfile, keyfile, fingerprint = tls.ensure_cert(DATA)
        api.update(ssl_certfile=str(certfile), ssl_keyfile=str(keyfile))
        print("fleet-mesh hub: TLS fingerprint (sha256) %s" % fingerprint, flush=True)
    servers = [
        uvicorn.Server(uvicorn.Config(app, **api)),
        uvicorn.Server(uvicorn.Config(app, host=DASH_HOST, port=DASH_PORT, log_level="warning",
                                      access_log=False)),
    ]
    print("fleet-mesh hub: api %s://%s:%d  dashboard http://%s:%d  enrolment %s" % (
        "https" if USE_TLS else "http", API_HOST, API_PORT, DASH_HOST, DASH_PORT,
        "on" if ENROLL_TOKEN else "OFF (no FLEETMESH_ENROLL_TOKEN)"), flush=True)
    tasks = [asyncio.ensure_future(s.serve()) for s in servers]
    await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for s in servers:
        s.should_exit = True
    await asyncio.gather(*tasks, return_exceptions=True)


# Feature routes live in their own modules. Imported last: each does `import app`
# for the helpers above (machine_auth, rpc, fail, audit, all_machines, rows, run).
import routes_inventory  # noqa: E402
import routes_spawn  # noqa: E402
import routes_sync  # noqa: E402

for _module in (routes_inventory, routes_sync, routes_spawn):
    app.include_router(_module.router)

app.add_middleware(Guard)
