"""`fleet` - see and message Claude Code sessions on every machine in the fleet.

    fleet sessions                                   who is running, where, doing what
    fleet send --to <machine>/<name> --body "..."    send context or direction
    fleet send --to ... --type query --body "..."    ask a question
    fleet wait --reply-to <msgid>                    block until the answer arrives
    fleet reply --to-msg <msgid> --body "..."        answer a fleet message
    fleet status <msgid>                             was it delivered / answered?

    fleet enroll --hub URL --enroll-token T [--fingerprint SHA256] [--name N]
    fleet agent                                      run this machine's agent
    fleet install-hooks [--remove]                   enable the mailbox transport
    fleet whoami | doctor
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from . import VERSION, config, hooks, sessions, transports

EXIT_OK, EXIT_ERROR, EXIT_USER, EXIT_TIMEOUT = 0, 1, 2, 3


class UserError(Exception):
    """Something the caller can fix. Printed to stderr, exit 2."""


def _body(args) -> str:
    if getattr(args, "body_file", None):
        try:
            return Path(args.body_file).read_text(encoding="utf-8")
        except OSError as exc:
            raise UserError("cannot read --body-file: %s" % exc)
    body = getattr(args, "body", None)
    if body == "-" or (body is None and not sys.stdin.isatty()):
        return sys.stdin.read()
    if not body:
        raise UserError("no message body (use --body TEXT, --body-file PATH, or --body -)")
    return body


def _sender(args) -> dict:
    me = sessions.whoami(explicit=getattr(args, "as_session", None))
    if me is None:
        return {"session_id": "", "name": "", "cwd": ""}
    return {"session_id": me["session_id"], "name": me["name"], "cwd": me["cwd"]}


def _age(seconds) -> str:
    if seconds is None:
        return "-"
    for limit, div, unit in ((60, 1, "s"), (3600, 60, "m"), (86400, 3600, "h")):
        if seconds < limit:
            return "%d%s" % (seconds // div, unit)
    return "%dd" % (seconds // 86400)


def _clip(text: str, width: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= width else text[: width - 1] + "…"


def _table(header: list, rows: list) -> str:
    widths = [max(len(str(r[i])) for r in [header] + rows) for i in range(len(header))]
    return "\n".join(
        "  ".join(str(r[i]).ljust(widths[i]) for i in range(len(header))).rstrip()
        for r in [header] + rows
    )


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------


def cmd_sessions(args) -> int:
    cfg = config.load_config()
    data = config.request(cfg, "GET", "/api/sessions")
    machines = data["machines"]
    if args.machine:
        machines = [m for m in machines if m["name"] == args.machine.lower()]
    if args.json:
        print(json.dumps(machines, indent=2))
        return EXIT_OK

    me = sessions.whoami(explicit=args.as_session)
    rows, hidden, notes = [], 0, []
    for m in machines:
        if not m["online"]:
            notes.append("%s is offline (last seen %s ago)" % (m["name"], _age(m["seen_s"])))
            continue
        if not m["sessions"]:
            notes.append("%s is online with no sessions" % m["name"])
        elif not args.all and all(s.get("state") == "new" for s in m["sessions"]):
            notes.append("%s is online with no used sessions" % m["name"])
        for s in m["sessions"]:
            if s.get("state") == "new" and not args.all:
                hidden += 1
                continue
            mine = me is not None and m["name"] == cfg.get("machine") and s["session_id"] == me["session_id"]
            rows.append([
                m["name"], s.get("name") or "-", s["session_id"][:8],
                "me" if mine else s.get("state", "?"), _age(s.get("age_s")),
                _clip(s.get("title") or s.get("last_prompt") or "", 50) or "-",
            ])
    if rows:
        print(_table(["MACHINE", "NAME", "ID", "STATE", "SEEN", "DOING"], rows))
    else:
        print("(no sessions)")
    for note in notes:
        print(note)
    if hidden:
        print("(%d session(s) hidden: registered but never took a turn. Use --all.)" % hidden)
    return EXIT_OK


def _print_sent(msg: dict) -> None:
    to = msg["to"]
    note = ""
    if not to.get("online", True):
        note = "  (%s is offline: queued until it reconnects)" % to["machine"]
    print("sent %s -> %s/%s [%s]%s" % (msg["id"], to["machine"], to.get("name") or to["session_id"][:8],
                                      msg["type"], note))


def cmd_send(args) -> int:
    cfg = config.load_config()
    msg = config.request(cfg, "POST", "/api/messages", {
        "to": args.to, "type": args.type, "subject": args.subject or "",
        "body": _body(args), "from": _sender(args),
    })
    _print_sent(msg)
    print("It is injected at that session's next turn.")
    if args.type == "query":
        print("\nWait for the answer with:\n  %s wait --reply-to %s" % (config.cli_cmd(), msg["id"]))
    return EXIT_OK


def cmd_reply(args) -> int:
    cfg = config.load_config()
    msg = config.request(cfg, "POST", "/api/messages/%s/reply" % args.to_msg, {
        "body": _body(args), "subject": args.subject or "", "from": _sender(args),
    })
    to = msg["to"]
    print("replied %s -> %s/%s (re %s)" % (
        msg["id"], to["machine"], to.get("name") or to.get("session_id", "")[:8] or "cli", args.to_msg))
    return EXIT_OK


def _print_message(msg: dict) -> None:
    print(transports.render(msg))


def cmd_wait(args) -> int:
    cfg = config.load_config()
    remaining = max(1, min(args.timeout, 240))
    while remaining > 0:
        step = min(remaining, 25)
        data = config.request(cfg, "GET", "/api/messages/%s/wait?timeout=%d" % (args.reply_to, step),
                              timeout=step + 15)
        if data.get("reply"):
            _print_message(data["reply"])
            return EXIT_OK
        if data.get("status") in ("failed", "expired"):
            print("message %s was not delivered: %s" % (args.reply_to, data.get("error") or data["status"]),
                  file=sys.stderr)
            return EXIT_ERROR
        remaining -= step
    print("no reply to %s yet (status: %s). The target sees mail at its next turn; "
          "run the same command again to keep waiting." % (args.reply_to, data.get("status")),
          file=sys.stderr)
    return EXIT_TIMEOUT


def cmd_status(args) -> int:
    cfg = config.load_config()
    m = config.request(cfg, "GET", "/api/messages/%s" % args.msgid)
    print("%s  %s  %s/%s -> %s/%s  status: %s%s" % (
        m["id"], m["type"], m["from_machine"], m.get("from_name") or "cli",
        m["to_machine"], m.get("to_name") or (m.get("to_session") or "")[:8] or "cli",
        m["status"], ("  via %s" % m["transport"]) if m.get("transport") else ""))
    if m.get("error"):
        print("error: %s" % m["error"])
    if m.get("reply_id"):
        print("answered by %s" % m["reply_id"])
    return EXIT_OK


def cmd_whoami(args) -> int:
    cfg = config.load_config(required=False)
    me = sessions.whoami(explicit=args.as_session)
    print("machine: %s" % (cfg.get("machine") or "(not enrolled)"))
    if me:
        print("session: %s (%s) pid %d" % (me["name"] or "-", me["session_id"], me["pid"]))
        print("address: %s/%s" % (cfg.get("machine") or "?", me["name"] or me["session_id"][:8]))
    else:
        print("session: none (not run from inside a Claude Code session)")
    return EXIT_OK


def cmd_enroll(args) -> int:
    name = (args.name or config.default_machine_name()).lower()
    token = args.enroll_token or os.environ.get("FLEETMESH_ENROLL_TOKEN")
    if not token:
        raise UserError("no enrol token (use --enroll-token or FLEETMESH_ENROLL_TOKEN)")
    if args.hub.startswith("https://") and not args.fingerprint:
        raise UserError("--fingerprint is required for an https hub (the hub prints it at start-up)")
    cfg = {"hub": args.hub.rstrip("/"), "fingerprint": config.norm_fp(args.fingerprint or ""),
           "machine": name}
    reply = config.request(cfg, "POST", "/api/enroll", {"name": name, "enroll_token": token}, auth=False)
    cfg["token"] = reply["token"]
    old = config.load_config(required=False)
    for keep in ("cli", "transports"):
        if old.get(keep):
            cfg[keep] = old[keep]
    if args.cli:
        cfg["cli"] = args.cli
    config.save_config(cfg)
    print("enrolled %s with %s" % (name, cfg["hub"]))
    return EXIT_OK


def cmd_agent(args) -> int:
    from .agent import Agent
    agent = Agent(config.load_config())
    try:
        agent.run()
    except KeyboardInterrupt:
        pass
    return EXIT_OK


def _hook_command(event: str) -> str:
    launcher = Path(__file__).resolve().parent.parent / "fleet.py"
    return '"%s" "%s" hook %s' % (sys.executable, launcher, event)


def cmd_install_hooks(args) -> int:
    """Add (or remove) the mailbox hooks in ~/.claude/settings.json."""
    path = config.claude_home() / "settings.json"
    settings = config.read_json(path, default=None)
    if settings is None:
        if path.exists():
            raise UserError("%s is not valid JSON; fix it first" % path)
        settings = {}
    hooks_cfg = settings.setdefault("hooks", {})
    for event in hooks.EVENTS:
        groups = [g for g in hooks_cfg.get(event, []) if not transports.is_our_hook(g)]
        if not args.remove:
            groups.append({"hooks": [{"type": "command", "command": _hook_command(event), "timeout": 10}]})
        if groups:
            hooks_cfg[event] = groups
        else:
            hooks_cfg.pop(event, None)
    if args.dry_run:
        print(json.dumps(settings.get("hooks", {}), indent=2))
        return EXIT_OK
    config.atomic_write(path, json.dumps(settings, indent=2) + "\n")
    print("%s fleet-mesh hooks in %s" % ("removed" if args.remove else "installed", path))
    return EXIT_OK


def cmd_hook(args) -> int:
    return hooks.run(args.event)


def cmd_doctor(args) -> int:
    cfg = config.load_config(required=False)
    print("fleet-mesh %s, python %s, %s" % (VERSION, sys.version.split()[0], sys.platform))
    print("state dir : %s" % config.state_dir())
    print("machine   : %s" % (cfg.get("machine") or "(not enrolled)"))
    print("hub       : %s" % (cfg.get("hub") or "-"))
    live = sessions.live_sessions()
    print("sessions  : %d live" % len(live))
    print("transports: %s" % (", ".join(d.name for d in transports.enabled()) or "none enabled"))
    print("policy    : %s" % json.dumps(config.policy()))
    if cfg.get("token"):
        try:
            data = config.request(cfg, "GET", "/api/sessions", timeout=10)
            print("hub check : ok, %d machine(s) enrolled" % len(data["machines"]))
        except config.HubError as exc:
            print("hub check : FAILED - %s" % exc)
            return EXIT_ERROR
    return EXIT_OK


# --------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="fleet", description="fleet-wide Claude Code sessions and messaging")
    p.add_argument("--as", dest="as_session", metavar="ID|NAME",
                   help="act as this local session (default: detected from the calling process)")
    sub = p.add_subparsers(dest="cmd")

    s = sub.add_parser("sessions", help="list sessions on every machine")
    s.add_argument("--machine", help="only this machine")
    s.add_argument("--all", action="store_true", help="include sessions that never took a turn")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_sessions)

    s = sub.add_parser("send", help="message a session on any machine")
    s.add_argument("--to", required=True, metavar="MACHINE/NAME|ID")
    s.add_argument("--type", choices=("update", "query"), default="update")
    s.add_argument("--subject", default="")
    s.add_argument("--body", help="message text, or - for stdin")
    s.add_argument("--body-file")
    s.set_defaults(func=cmd_send)

    s = sub.add_parser("reply", help="answer a fleet message")
    s.add_argument("--to-msg", required=True, dest="to_msg")
    s.add_argument("--body")
    s.add_argument("--body-file")
    s.add_argument("--subject", default="")
    s.set_defaults(func=cmd_reply)

    s = sub.add_parser("wait", help="block until a reply to your query arrives")
    s.add_argument("--reply-to", required=True, dest="reply_to")
    s.add_argument("--timeout", type=int, default=180, help="seconds, capped at 240")
    s.set_defaults(func=cmd_wait)

    s = sub.add_parser("status", help="delivery state of a message")
    s.add_argument("msgid")
    s.set_defaults(func=cmd_status)

    sub.add_parser("whoami", help="this machine and session").set_defaults(func=cmd_whoami)
    sub.add_parser("doctor", help="diagnose the install").set_defaults(func=cmd_doctor)
    sub.add_parser("agent", help="run this machine's agent").set_defaults(func=cmd_agent)

    s = sub.add_parser("enroll", help="register this machine with the hub")
    s.add_argument("--hub", required=True, metavar="URL")
    s.add_argument("--enroll-token")
    s.add_argument("--fingerprint", help="SHA-256 of the hub's TLS certificate")
    s.add_argument("--name", help="machine name (default: hostname)")
    s.add_argument("--cli", help="how sessions should invoke this CLI (default: fleet)")
    s.set_defaults(func=cmd_enroll)

    s = sub.add_parser("install-hooks", help="enable the mailbox transport in settings.json")
    s.add_argument("--remove", action="store_true")
    s.add_argument("--dry-run", action="store_true")
    s.set_defaults(func=cmd_install_hooks)

    s = sub.add_parser("hook", help="internal: hook entrypoint")
    s.add_argument("event", choices=hooks.EVENTS)
    s.set_defaults(func=cmd_hook)

    # Feature modules add their own subcommands. Imported here, not at the top,
    # so they are free to import helpers from this module.
    from . import inventory, notice, spawn, sync
    for feature in (inventory, sync, spawn, notice):
        feature.register_cli(sub)
    return p


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return EXIT_USER
    try:
        return args.func(args)
    except UserError as exc:
        print("fleet: %s" % exc, file=sys.stderr)
        return EXIT_USER
    except config.NotEnrolled as exc:
        print("fleet: %s" % exc, file=sys.stderr)
        return EXIT_USER
    except config.HubError as exc:
        print("fleet: %s" % exc, file=sys.stderr)
        for c in (exc.payload or {}).get("candidates", []) if isinstance(exc.payload, dict) else []:
            print("  %s/%s  %s  %s" % (c["machine"], c.get("name") or "-", c["session_id"][:8],
                                       _clip(c.get("doing", ""), 50)), file=sys.stderr)
        return EXIT_USER if 400 <= exc.status < 500 else EXIT_ERROR
