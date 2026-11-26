"""Sync routes: copy one skill or one memory file from a machine to others.

The hub is only the relay. It asks the source agent to export, hands the same
payload to each target agent, and reports what each one said. Whether a
machine gives anything up (`allow_search`) or takes anything in
(`allow_sync_in`) is decided by that machine's own agent, as is every check on
the payload, so one target refusing or being offline is that target's result
and does not fail the call. File contents pass through and are never stored or
audited.
"""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Body, Depends

import app as hub

router = APIRouter()

EXPORT_TIMEOUT_S = 30
IMPORT_TIMEOUT_S = 60


def _text(body: dict, key: str) -> str:
    value = body.get(key)
    return value.strip() if isinstance(value, str) else ""


def _targets(body: dict, source: str, machines: dict, same_machine_ok: bool) -> list:
    to = body.get("to")
    if to == "all":
        names = [name for name, m in machines.items() if m["online"] and name != source]
        if not names:
            hub.fail(409, "no other machine is online to sync to")
        return names
    if isinstance(to, str):
        to = [to]
    if not isinstance(to, list) or not to or not all(isinstance(t, str) and t.strip() for t in to):
        hub.fail(400, "to must be a list of machine names, or \"all\"")
    names = list(dict.fromkeys(t.strip().lower() for t in to))
    for name in names:
        if name not in machines:
            hub.fail(404, "no machine named %r is enrolled" % name)
        if name == source and not same_machine_ok:
            hub.fail(400, "%s is the source; there is nothing to sync to itself" % name)
    return names


@router.post("/api/sync")
async def sync(body: dict = Body(...), machine: str = Depends(hub.machine_auth)):
    kind, name = body.get("kind"), _text(body, "name")
    if kind not in ("skill", "memory"):
        hub.fail(400, "kind must be skill or memory")
    if not name:
        hub.fail(400, "no %s name" % kind)
    source = _text(body, "from_machine").lower()
    from_project, to_project = _text(body, "from_project"), _text(body, "to_project")
    if kind == "memory" and not (from_project and to_project):
        hub.fail(400, "a memory sync needs from_project and to_project")
    force, dry_run = bool(body.get("force")), bool(body.get("dry_run"))

    machines = {m["name"]: m for m in hub.all_machines()}
    if source not in machines:
        hub.fail(404, "no machine named %r is enrolled" % source)
    # A memory file may be copied between two projects on one machine.
    targets = _targets(body, source, machines, kind == "memory" and from_project != to_project)
    if not machines[source]["online"]:
        hub.fail(409, "%s is offline, so there is nothing to export from" % source)

    export = {"kind": kind, "name": name}
    if kind == "memory":
        export["project"] = from_project
    answer = await hub.rpc(source, "sync_export", export, timeout=EXPORT_TIMEOUT_S)
    exported = answer.get("result") if answer.get("ok") else None
    if not isinstance(exported, dict) or not isinstance(exported.get("files"), list):
        hub.fail(409, "%s could not export %s %s: %s" % (
            source, kind, name, answer.get("error") or "malformed answer"))

    payload = {
        "kind": kind, "name": name, "project": to_project if kind == "memory" else "",
        "files": exported["files"], "title": exported.get("title") or "",
        "description": exported.get("description") or "",
        "force": force, "dry_run": dry_run, "source": source,
    }

    async def push(target: str) -> dict:
        entry = {"machine": target, "ok": False, "applied": False, "conflict": False,
                 "changes": [], "backup": None, "error": None}
        if not machines[target]["online"]:
            entry["error"] = "%s is offline" % target
            outcome = "offline"
        else:
            reply = await hub.rpc(target, "sync_import", payload, timeout=IMPORT_TIMEOUT_S)
            result = reply.get("result") if reply.get("ok") else None
            if not isinstance(result, dict):
                entry["error"] = str(reply.get("error") or "malformed answer")
                outcome = "refused"
            else:
                entry.update(ok=True, applied=bool(result.get("applied")),
                             conflict=bool(result.get("conflict")),
                             changes=result.get("changes") or [], backup=result.get("backup"))
                if "index" in result:
                    entry["index"] = result["index"]
                outcome = ("dry_run" if dry_run else "applied" if entry["applied"]
                           else "conflict" if entry["conflict"] else "not_applied")
        detail = {"kind": kind, "name": name, "source": source, "target": target, "outcome": outcome,
                  "force": force}
        if kind == "memory":
            detail.update(from_project=from_project, to_project=to_project)
        if entry["error"]:
            detail["error"] = entry["error"][:300]
        hub.audit(machine, "sync", **detail)
        return entry

    results = await asyncio.gather(*(push(target) for target in targets))
    return {"source": source, "results": list(results)}
