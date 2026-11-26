"""Spawn routes: ask a machine's agent to start or manage unattended Claude Code work.

The hub only relays. Whether a machine accepts, in which directories and with
which permission mode is decided by that machine's own agent from its
policy.json, so nothing here can widen it. An agent error that starts with
"refused: " is that machine saying no (403); any other failure is 502.

The audit log records who asked which machine for what, never the prompt.
"""

import re

from fastapi import APIRouter, Body, Depends

import app as hub

router = APIRouter()

SPAWN_TIMEOUT_S = 100   # the agent gives `claude --bg` 90 s
MANAGE_TIMEOUT_S = 30
MAX_PROMPT = 16 * 1024
TOKEN_RE = re.compile(r"[A-Za-z0-9._][A-Za-z0-9._-]{0,63}")
REFUSED = "refused: "


def target(on) -> str:
    name = str(on or "").strip().lower()
    if not name:
        hub.fail(400, "no machine given (use --on <machine>)")
    found = [m for m in hub.all_machines() if m["name"] == name]
    if not found:
        hub.fail(404, "no machine named %r is enrolled" % name)
    if not found[0]["online"]:
        hub.fail(409, "%s is offline, so nothing can be started or managed there" % name)
    return name


def token(value, what: str) -> str:
    if not isinstance(value, str) or not TOKEN_RE.fullmatch(value):
        hub.fail(400, "%s must be 1-64 characters of A-Z a-z 0-9 . _ - and not start with a dash" % what)
    return value


async def ask(caller: str, machine: str, method: str, params: dict, timeout: int, **detail) -> dict:
    answer = await hub.rpc(machine, method, params, timeout=timeout)
    if answer.get("ok"):
        return answer.get("result") or {}
    error = str(answer.get("error") or "the agent failed without saying why")[:1000]
    if error.startswith(REFUSED):
        # A refusal is worded by the agent and never quotes the prompt.
        hub.audit(caller, "spawn_refused", on=machine, method=method, reason=error[:300], **detail)
        hub.fail(403, "%s %s" % (machine, error))
    if method == "spawn":
        # No reason here: it is claude's own output, which may echo the prompt.
        hub.audit(caller, "spawn_failed", on=machine, **detail)
    hub.fail(502, "%s: %s" % (machine, error))


@router.post("/api/spawn")
async def spawn(body: dict = Body(...), caller: str = Depends(hub.machine_auth)):
    machine = target(body.get("on"))
    name = token(body.get("name"), "name")
    cwd, prompt, reply_to = body.get("cwd"), body.get("prompt"), body.get("reply_to") or ""
    if not isinstance(cwd, str) or not cwd.strip() or len(cwd) > 1024:
        hub.fail(400, "no working directory given (use --cwd <dir>)")
    if not isinstance(prompt, str) or not prompt.strip():
        hub.fail(400, "the prompt is empty")
    if len(prompt.encode("utf-8", "replace")) > MAX_PROMPT:
        hub.fail(400, "the prompt is larger than %d KB" % (MAX_PROMPT // 1024))
    # The new session is told who started it, so that cannot be someone else.
    if not isinstance(reply_to, str) or (reply_to and not reply_to.startswith(caller + "/")):
        hub.fail(400, "reply_to must be a session on the calling machine (%s/...)" % caller)
    result = await ask(caller, machine, "spawn",
                       {"cwd": cwd, "name": name, "prompt": prompt, "reply_to": reply_to, "requester": caller},
                       SPAWN_TIMEOUT_S, name=name, cwd=cwd)
    hub.audit(caller, "spawn", on=machine, name=name, cwd=result.get("cwd") or cwd,
              id=result.get("id") or "", permission_mode=result.get("permission_mode") or "",
              reply_to=reply_to)
    return result


@router.get("/api/spawn/list")
async def spawn_list(on: str = "", caller: str = Depends(hub.machine_auth)):
    return await ask(caller, target(on), "bg_list", {}, MANAGE_TIMEOUT_S)


@router.get("/api/spawn/logs")
async def spawn_logs(on: str = "", id: str = "", caller: str = Depends(hub.machine_auth)):
    machine = target(on)
    return await ask(caller, machine, "bg_logs", {"id": token(id, "id")}, MANAGE_TIMEOUT_S, id=id)


@router.post("/api/spawn/stop")
async def spawn_stop(body: dict = Body(...), caller: str = Depends(hub.machine_auth)):
    machine = target(body.get("on"))
    session_id = token(body.get("id"), "id")
    result = await ask(caller, machine, "bg_stop", {"id": session_id}, MANAGE_TIMEOUT_S, id=session_id)
    hub.audit(caller, "bg_stop", on=machine, id=session_id)
    return result
