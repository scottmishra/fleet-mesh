"""Claude Code hook handlers for the mailbox transport.

Hard rule: a hook must never break a session. Whatever happens, print at most
one JSON object and exit 0.
"""

from __future__ import annotations

import json
import sys

from . import config, transports

EVENTS = ("SessionStart", "UserPromptSubmit")


def _context(event: str, text: str) -> None:
    if text:
        sys.stdout.write(json.dumps({
            "hookSpecificOutput": {"hookEventName": event, "additionalContext": text}
        }, ensure_ascii=False))
        sys.stdout.flush()


def _identity() -> str:
    cfg = config.load_config(required=False)
    if not cfg.get("machine"):
        return ""
    cli = config.cli_cmd()
    return (
        "This machine is `%s` on the fleet-mesh. Sessions on other machines can message "
        "this one, and their mail is injected automatically. `%s sessions` lists every "
        "machine's sessions; `%s send --to <machine>/<name> --body \"...\"` messages one."
        % (cfg["machine"], cli, cli)
    )


def run(event: str) -> int:
    try:
        raw = sys.stdin.read()
        ev = json.loads(raw) if raw.strip() else {}
        sid = ev.get("session_id") if isinstance(ev, dict) else None
        parts = []
        if event == "SessionStart":
            parts.append(_identity())
        if sid:
            messages, left = transports.DRIVERS["mailbox"].take(sid)
            parts.extend(transports.render(m) for m in messages)
            if left:
                parts.append("(%d more fleet message(s) will arrive at your next turn.)" % left)
        parts = [p for p in parts if p]
        if parts:
            _context(event, "=== fleet-mesh ===\n%s\n=== end fleet-mesh ===" % "\n\n".join(parts))
    except Exception:
        pass
    return 0
