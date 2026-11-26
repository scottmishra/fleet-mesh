"""The last hop: getting a fleet message in front of a local session.

The agent does not talk to Claude itself. It drops the message where a hook
already running inside the target session will pick it up. Drivers are tried in
order and the first one enabled on this machine wins:

  ccmsg    writes into ccmsg's own store; ccmsg's hooks inject it. Used where
           ccmsg is installed (the local cross-session messaging tool).
  mailbox  fleet-mesh's own spool + hook (hooks.py). Cross-platform; used where
           `fleet install-hooks` has been run.

Both deliver at the session's next turn, not while it sits idle.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from . import config

DEFAULT_ORDER = ("ccmsg", "mailbox")
HOOK_MARK = 'fleet.py" hook '  # how our entries in settings.json are recognised
MAX_BODY = 8192
SIX_HOURS_MS = 6 * 3600 * 1000


ID_RE = re.compile(r"^[0-9a-f]{4,32}$")
TYPES = ("update", "query", "response")


def label(value, limit: int = 80) -> str:
    """One line that cannot imitate the header: no brackets, commas or '='."""
    text = " ".join(str(value if value is not None else "").split())
    text = text.replace("[", "(").replace("]", ")").replace(",", " ").replace("=", "")
    return " ".join(text.split())[:limit]


def clean_message(msg) -> dict:
    """Rebuild a message from the hub out of known, checked fields.

    The agent does not trust the hub: the id ends up in a file name and the
    rest is shown to a session, so nothing is passed through as received.
    Raises ValueError when the id is not a plain hex id.
    """
    if not isinstance(msg, dict) or not ID_RE.match(str(msg.get("id") or "")):
        raise ValueError("message id is not a hex id")

    def ref(key):
        value = str(msg.get(key) or "")
        return value if ID_RE.match(value) else None

    kind = msg.get("type")
    return {
        "id": msg["id"],
        "thread_id": ref("thread_id") or msg["id"],
        "in_reply_to": ref("in_reply_to"),
        "type": kind if kind in TYPES else "update",
        "subject": label(msg.get("subject"), 120),
        "body": str(msg.get("body") or "")[:MAX_BODY + 200],
        "from_machine": label(msg.get("from_machine"), 64),
        "from_session": label(msg.get("from_session"), 64),
        "from_name": label(msg.get("from_name"), 80),
        "to_session": label(msg.get("to_session"), 64),
        "to_name": label(msg.get("to_name"), 80),
    }


def sender_label(msg: dict) -> str:
    who = msg.get("from_name") or (msg.get("from_session") or "")[:8] or "cli"
    return "%s/%s" % (msg.get("from_machine") or "?", who)


def render(msg: dict) -> str:
    """The text a session reads. Same wrapping whichever driver carries it.

    Every line the sender wrote is quoted with "> ", so nothing in a body can
    pass for the header, the reply instructions or the end of the block.
    """
    msg = clean_message(msg)
    head = "[fleet-mesh %s from %s, id %s" % (msg.get("type", "update"), sender_label(msg), msg["id"])
    if msg.get("in_reply_to"):
        head += ", in reply to %s" % msg["in_reply_to"]
    lines = [head + "]"]
    if msg.get("subject"):
        lines.append("Subject: %s" % msg["subject"])
    lines.extend("> " + line for line in msg["body"].splitlines() or [""])
    cli = config.cli_cmd()
    if msg.get("type") == "query":
        lines.append(
            "\nThe sender is on another machine and is waiting. Answer with:\n"
            '  %s reply --to-msg %s --body "..."\n'
            "(`ccmsg reply` and SendMessage cannot reach it.)" % (cli, msg["id"])
        )
    elif msg.get("type") == "update":
        lines.append('\n(No reply needed. To answer anyway: %s reply --to-msg %s --body "...")'
                     % (cli, msg["id"]))
    return "\n".join(lines)


def is_our_hook(group) -> bool:
    """Is this settings.json hook group one that `fleet install-hooks` wrote?"""
    try:
        return any(HOOK_MARK in (h.get("command") or "") for h in group.get("hooks") or [])
    except AttributeError:
        return False


class Ccmsg:
    name = "ccmsg"

    def _home(self) -> Path:
        override = os.environ.get("CCMSG_HOME")
        return Path(override) if override else config.claude_home() / "messages"

    def available(self) -> bool:
        if os.environ.get("CCMSG_DISABLE", "").strip() not in ("", "0", "false", "False"):
            return False
        return (config.claude_home() / "ccmsg" / "store.py").exists()

    def deliver(self, session: dict, msg: dict) -> None:
        # ccmsg's schema v1 (ccmsg/schema.py: build). The sender is not a local
        # session, so `ccmsg reply` cannot route an answer: send it as an
        # `update` that expects none, and let the body carry the fleet command.
        msg = clean_message(msg)
        ts = config.now_ms()
        envelope = {
            "v": 1,
            "id": msg["id"],
            "thread_id": msg.get("thread_id") or msg["id"],
            "in_reply_to": None,
            "hop": 1,
            "ts": ts,
            "expires_at": ts + SIX_HOURS_MS,
            "type": "update",
            "priority": "normal",
            "from": {
                "session_id": "fleet-%s-%s" % (msg.get("from_machine", ""), (msg.get("from_session") or "cli")[:8]),
                "name": sender_label(msg),
                "cwd": "",
                "pid": 0,
            },
            "to": {"session_id": session["session_id"], "name": session.get("name", "")},
            "subject": (msg.get("subject") or "fleet-mesh %s" % msg.get("type", "update"))[:120],
            "body": render(msg)[:MAX_BODY + 600],
            "body_truncated": False,
            "reply_expected": False,
        }
        inbox = self._home() / session["session_id"] / "inbox"
        config.atomic_write_json(inbox / ("%013d-%s.json" % (ts, msg["id"])), envelope)


class Mailbox:
    name = "mailbox"

    def root(self) -> Path:
        return config.state_dir() / "mail"

    def available(self) -> bool:
        """True once `fleet install-hooks` has put our hook in settings.json."""
        settings = config.read_json(config.claude_home() / "settings.json", default=None) or {}
        groups = (settings.get("hooks") or {}).get("UserPromptSubmit") or []
        return any(is_our_hook(g) for g in groups)

    def deliver(self, session: dict, msg: dict) -> None:
        msg = clean_message(msg)
        inbox = self.root() / session["session_id"] / "inbox"
        config.atomic_write_json(inbox / ("%013d-%s.json" % (config.now_ms(), msg["id"])), msg)

    def take(self, session_id: str, max_messages: int = 3, max_chars: int = 4096):
        """Hook side: claim pending mail for a session. Returns (messages, left)."""
        inbox = self.root() / session_id / "inbox"
        try:
            names = sorted(n for n in os.listdir(inbox) if n.endswith(".json"))
        except OSError:
            return [], 0
        seen = self.root() / session_id / "seen"
        taken, used = [], 0
        for i, name in enumerate(names):
            msg = config.read_json(inbox / name, default=None)
            if not isinstance(msg, dict) or not msg.get("id"):
                continue
            size = len(msg.get("body", ""))
            if taken and (len(taken) >= max_messages or used + size > max_chars):
                return taken, len(names) - i
            seen.mkdir(parents=True, exist_ok=True)
            try:
                # The rename is the claim: two hooks racing cannot both win it.
                os.replace(inbox / name, seen / name)
            except OSError:
                continue
            taken.append(msg)
            used += size
        return taken, 0


DRIVERS = {"ccmsg": Ccmsg(), "mailbox": Mailbox()}


def order() -> list:
    override = os.environ.get("FLEETMESH_TRANSPORTS")
    if override:
        return [n.strip() for n in override.split(",") if n.strip() in DRIVERS]
    cfg = config.load_config(required=False)
    names = [n for n in (cfg.get("transports") or DEFAULT_ORDER) if n in DRIVERS]
    return names or list(DEFAULT_ORDER)


def enabled() -> list:
    return [DRIVERS[n] for n in order() if DRIVERS[n].available()]
