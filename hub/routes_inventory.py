"""Inventory routes: what each machine's memory and skills hold, and reading them.

The hub keeps only the summary each agent reports (names and descriptions).
Search and read are answered live by the machine that owns the files: the hub
fans a `search` RPC out to every online agent, or sends one `read`, and relays
what comes back. Each agent enforces its own `allow_search` policy and its own
path checks, so the hub passes queries and paths through untouched.
"""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends

import app as hub

router = APIRouter()

KINDS = ("memory", "skills", "all")
RPC_TIMEOUT_S = 10


def targets(machine: str) -> list:
    """Every machine, or the one named; 404 if that one is not enrolled."""
    machines = hub.all_machines()
    name = (machine or "").strip().lower()
    if name:
        machines = [m for m in machines if m["name"] == name]
        if not machines:
            hub.fail(404, "no machine named %r is enrolled" % name)
    return machines


@router.get("/api/search")
async def search(q: str = "", kind: str = "all", machine: str = "", limit: int = 20,
                 caller: str = Depends(hub.machine_auth)):
    if not q.strip():
        hub.fail(400, "nothing to search for")
    if kind not in KINDS:
        hub.fail(400, "kind must be one of: %s" % ", ".join(KINDS))
    machines = targets(machine)
    online = [m["name"] for m in machines if m["online"]]
    # A machine that cannot be asked is an error to show, not an empty result.
    errors = [{"machine": m["name"], "error": "offline"} for m in machines if not m["online"]]
    params = {"query": q, "kind": kind, "limit": max(1, min(limit, 50))}
    answers = await asyncio.gather(*(hub.rpc(name, "search", params, timeout=RPC_TIMEOUT_S)
                                     for name in online))
    results, answered = [], []
    for name, answer in zip(online, answers):
        found = (answer.get("result") or {}).get("results") if answer.get("ok") else None
        if not isinstance(found, list):
            errors.append({"machine": name, "error": str(answer.get("error") or "search failed")})
            continue
        answered.append(name)
        results.extend(dict(r, machine=name) for r in found if isinstance(r, dict))
    hub.audit(caller, "search", q=q[:200], kind=kind, machines=answered, results=len(results))
    errors.sort(key=lambda e: e["machine"])
    return {"results": results, "errors": errors, "machines": answered}


@router.get("/api/read")
async def read(machine: str = "", path: str = "", caller: str = Depends(hub.machine_auth)):
    if not machine.strip() or not path:
        hub.fail(400, "read needs a machine and a path")
    target = targets(machine)[0]
    if not target["online"]:
        hub.fail(409, "%s is offline" % target["name"])
    answer = await hub.rpc(target["name"], "read", {"path": path}, timeout=RPC_TIMEOUT_S)
    ok = bool(answer.get("ok")) and isinstance(answer.get("result"), dict)
    # Refusals are logged too: a traversal attempt is worth being able to find.
    hub.audit(caller, "read", target=target["name"], path=path[:300], ok=ok)
    if not ok:
        hub.fail(502, "%s: %s" % (target["name"], answer.get("error") or "read failed"))
    return dict(answer["result"], machine=target["name"])


@router.get("/api/inventory")
async def inventory(machine: str = "", caller: str = Depends(hub.machine_auth)):
    views = {m["name"]: m for m in targets(machine)}
    machines = []
    for row in hub.rows("SELECT name, inventory FROM machines ORDER BY name"):
        view = views.get(row["name"])
        if view is None:
            continue
        stored = hub._loads(row["inventory"], {})
        stored = stored if isinstance(stored, dict) else {}
        machines.append({
            "name": row["name"], "online": view["online"], "seen_s": view["seen_s"],
            "memory": [e for e in stored.get("memory") or [] if isinstance(e, dict)],
            "skills": [e for e in stored.get("skills") or [] if isinstance(e, dict)],
        })
    return {"machines": machines}
