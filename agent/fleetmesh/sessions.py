"""Which Claude Code sessions are running on this machine, and what are they doing.

Claude Code keeps its own registry, one file per running CLI process at
`~/.claude/sessions/<pid>.json`, on every platform. Stale files are not always
removed, so each entry is checked against the live process. What a session is
*doing* comes from the tail of its transcript (`ai-title`, `last-prompt`).

This is a cross-platform port of ccmsg's registry.py and activity.py.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from . import config, proc

TAIL_BYTES = 512 * 1024
ACTIVE_WINDOW_S = 45


def sessions_dir() -> Path:
    return config.claude_home() / "sessions"


def projects_dir() -> Path:
    return config.claude_home() / "projects"


def _parse(path: Path):
    data = config.read_json(path, default=None)
    if not isinstance(data, dict):
        return None
    sid, pid = data.get("sessionId"), data.get("pid")
    if not sid or not isinstance(pid, int):
        return None
    return {
        "session_id": str(sid),
        "pid": pid,
        "cwd": str(data.get("cwd") or ""),
        "name": str(data.get("name") or ""),
        "procstart": str(data.get("procStart") or ""),
        "started_at": int(data.get("startedAt") or 0),
        "version": str(data.get("version") or ""),
        "entrypoint": str(data.get("entrypoint") or ""),
        "kind": str(data.get("kind") or ""),
        "status": str(data.get("status") or ""),
        "socket": str(data.get("messagingSocketPath") or ""),
    }


def live_sessions() -> list:
    """Live registry entries, newest first, one per session id."""
    try:
        paths = list(sessions_dir().glob("*.json"))
    except OSError:
        return []
    best = {}
    for path in paths:
        s = _parse(path)
        if s is None or not proc.pid_alive(s["pid"], s["procstart"]):
            continue
        prior = best.get(s["session_id"])
        if prior is None or s["started_at"] > prior["started_at"]:
            best[s["session_id"]] = s
    return sorted(best.values(), key=lambda s: s["started_at"], reverse=True)


def find_live(session_id: str):
    for s in live_sessions():
        if s["session_id"] == session_id:
            return s
    return None


# --------------------------------------------------------------------------
# Activity, from the transcript tail
# --------------------------------------------------------------------------


def mangle_cwd(cwd: str) -> str:
    """Claude Code's project directory name for a working directory."""
    return "".join("-" if ch in ":\\/_." else ch for ch in str(cwd))


def transcript_path(session_id: str, cwd: str):
    root = projects_dir()
    wanted = mangle_cwd(cwd)
    candidate = root / wanted / ("%s.jsonl" % session_id)
    if candidate.exists():
        return candidate
    # Drive-letter case differs between entries for the same directory.
    try:
        for entry in os.scandir(root):
            if entry.is_dir() and entry.name.lower() == wanted.lower():
                alt = Path(entry.path) / ("%s.jsonl" % session_id)
                if alt.exists():
                    return alt
    except OSError:
        pass
    return None


def _read_tail(path: Path) -> list:
    try:
        size = path.stat().st_size
        with open(path, "rb") as fh:
            if size > TAIL_BYTES:
                fh.seek(size - TAIL_BYTES)
                fh.readline()  # drop the partial record we landed in
            raw = fh.read()
    except OSError:
        return []
    return raw.decode("utf-8", errors="replace").splitlines()


def probe(session_id: str, cwd: str) -> dict:
    info = {"title": "", "last_prompt": "", "state": "new", "age_s": None}
    path = transcript_path(session_id, cwd)
    if path is None:
        return info
    try:
        info["age_s"] = max(0, int(time.time() - path.stat().st_mtime))
    except OSError:
        return info

    found, turns = {}, 0
    for line in reversed(_read_tail(path)):
        if not line.startswith("{"):
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        kind = rec.get("type")
        if kind == "user" and (rec.get("origin") or {}).get("kind") == "human":
            turns += 1
        elif kind in ("ai-title", "last-prompt") and kind not in found:
            found[kind] = rec
    info["title"] = str(found.get("ai-title", {}).get("aiTitle", "") or "")
    info["last_prompt"] = " ".join(
        str(found.get("last-prompt", {}).get("lastPrompt", "") or "").split()
    )
    if turns == 0 and not info["last_prompt"]:
        info["state"] = "new"  # registered, never used: nothing would read mail
    elif info["age_s"] <= ACTIVE_WINDOW_S:
        info["state"] = "active"
    else:
        info["state"] = "idle"
    return info


def snapshot() -> list:
    """What the agent reports to the hub."""
    out = []
    for s in live_sessions():
        info = probe(s["session_id"], s["cwd"])
        out.append({
            "session_id": s["session_id"],
            "pid": s["pid"],
            "name": s["name"],
            "cwd": s["cwd"],
            "started_at": s["started_at"],
            "version": s["version"],
            "entrypoint": s["entrypoint"],
            "kind": s["kind"],
            "state": info["state"],
            "age_s": info["age_s"],
            "title": info["title"][:200],
            "last_prompt": info["last_prompt"][:200],
        })
    return out


# --------------------------------------------------------------------------
# Who am I? (for the CLI, run from inside a session's Bash tool)
# --------------------------------------------------------------------------


def whoami(explicit=None):
    """The session that ran this process, or None when run from a plain shell."""
    live = live_sessions()
    spec = (explicit or os.environ.get("CLAUDE_SESSION_ID") or "").strip()
    if spec and "${" not in spec:
        for s in live:
            if s["session_id"] == spec or s["name"].lower() == spec.lower() or (
                len(spec) >= 6 and s["session_id"].startswith(spec.lower())
            ):
                return s
    # Claude Code exports its messaging socket into every tool and hook it runs,
    # and records the same path in the session file. This survives wrappers
    # that break the parent-process chain (Git Bash scripts on Windows do).
    socket = os.environ.get("CLAUDE_CODE_MESSAGING_SOCKET", "")
    if socket:
        for s in live:
            if s["socket"] and s["socket"] == socket:
                return s
    by_pid = {s["pid"]: s for s in live}
    for pid in proc.ancestors():
        if pid in by_pid:
            return by_pid[pid]
    return None
