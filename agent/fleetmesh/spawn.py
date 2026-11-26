"""Start and manage unattended Claude Code work on this machine, for the fleet.

A session elsewhere asks the hub, the hub asks this machine's agent, and the
agent runs `claude --bg` here. That starts a process that can edit files, so
this machine's own policy.json decides everything the request cannot:

    allow_spawn            off until the machine's owner turns it on
    spawn_dirs             the working directory must be one of these, or inside one
    spawn_permission_mode  the new session's permission mode; `bypassPermissions`
                           is refused whatever the file says

The request supplies a directory, a name and a prompt. Each reaches `claude` as
its own argv element and no shell is involved at any point.

Errors that start with "refused: " mean this machine said no before running
anything; the hub reports those as 403 and every other failure as 502.

    fleet spawn --on <machine> --cwd <dir> --name <name> --prompt "..."
    fleet bg    --on <machine>             background sessions there
    fleet logs  --on <machine> <id>        recent terminal output of one
    fleet stop  --on <machine> <id>
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlencode

from . import config, sessions
from .rpcs import CommandError, rpc

IS_WINDOWS = sys.platform == "win32"
SPAWN_TIMEOUT_S = 90
MANAGE_TIMEOUT_S = 20
MAX_PROMPT = 16 * 1024
MAX_OUTPUT = 2000
MAX_LOG = 16 * 1024
MODES = ("acceptEdits", "auto", "dontAsk", "manual", "plan")
REFUSED = "refused: "

# Session names and ids are argv elements for `claude`. No leading "-", which
# it would read as an option.
TOKEN_RE = re.compile(r"[A-Za-z0-9._][A-Za-z0-9._-]{0,63}")
ADDRESS_RE = re.compile(r"[A-Za-z0-9._-]{1,64}/[A-Za-z0-9._-]{1,64}")
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
ID_HINTS = (
    r"claude\s+(?:attach|logs|stop|rm)\s+(\S+)",
    r"\b([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b",
    r"\b(?:id|session)\b\s*[:=]?\s*([A-Za-z0-9._-]*\d[A-Za-z0-9._-]*)",
)


class Refused(CommandError):
    """This machine said no before running anything."""

    def __init__(self, message: str):
        super().__init__(REFUSED + message)


# --------------------------------------------------------------------------
# Checks (shared by the agent, which enforces, and the CLI, which fails early)
# --------------------------------------------------------------------------


def name_problem(name) -> str:
    if not isinstance(name, str) or not TOKEN_RE.fullmatch(name):
        return "name must be 1-64 characters of A-Z a-z 0-9 . _ - and not start with a dash"
    return ""


def id_problem(session_id) -> str:
    if not isinstance(session_id, str) or not TOKEN_RE.fullmatch(session_id):
        return "not a background session id (1-64 characters of A-Z a-z 0-9 . _ -)"
    return ""


def prompt_problem(prompt) -> str:
    if not isinstance(prompt, str) or not prompt.strip():
        return "the prompt is empty"
    if len(prompt.encode("utf-8", "replace")) > MAX_PROMPT:
        return "the prompt is larger than %d KB" % (MAX_PROMPT // 1024)
    if "\0" in prompt:
        return "the prompt contains a NUL character"
    if prompt.lstrip().startswith("-"):
        # It is a positional argument: `claude` would parse it as an option.
        return "the prompt must not start with a dash"
    return ""


def policy_path() -> Path:
    return config.state_dir() / "policy.json"


def _policy() -> dict:
    policy = config.policy()
    if policy.get("allow_spawn") is not True:
        raise Refused(
            'this machine does not let the fleet start or manage Claude Code sessions. '
            'Its owner can set "allow_spawn": true (and "spawn_dirs") in %s' % policy_path())
    return policy


def _mode(policy: dict) -> str:
    mode = policy.get("spawn_permission_mode") or "default"
    if mode == "default":
        return ""
    if mode == "bypassPermissions":
        raise Refused('"spawn_permission_mode": "bypassPermissions" in %s is never honoured '
                      'for sessions started by the fleet' % policy_path())
    if mode not in MODES:
        raise Refused('"spawn_permission_mode" in %s is %r; use default, %s'
                      % (policy_path(), mode, ", ".join(MODES)))
    return mode


def _inside(path: str, root: str) -> bool:
    path, root = os.path.normcase(path), os.path.normcase(root)
    try:
        return os.path.commonpath([path, root]) == root
    except ValueError:  # different drives
        return False


def _allowed_cwd(raw, policy: dict) -> str:
    """The real path to run in, if policy allows it."""
    if not isinstance(raw, str) or not raw.strip() or "\0" in raw:
        raise Refused("no working directory given")
    path = os.path.expanduser(raw.strip())
    if not os.path.isabs(path):
        raise Refused("the working directory must be an absolute path, not %r" % raw)
    real = os.path.realpath(path)
    dirs = policy.get("spawn_dirs")
    roots = [os.path.realpath(os.path.expanduser(d)) for d in (dirs if isinstance(dirs, list) else [])
             if isinstance(d, str) and os.path.isabs(os.path.expanduser(d))]
    # Before the existence checks, so a refusal says nothing about what
    # exists outside the allowed directories.
    if not any(_inside(real, root) for root in roots):
        raise Refused('%s is not inside any of this machine\'s "spawn_dirs" (%s)' % (path, policy_path()))
    if not os.path.exists(real):
        raise Refused("%s does not exist on this machine" % path)
    if not os.path.isdir(real):
        raise Refused("%s is not a directory" % path)
    # The resolved path is what was checked, so it is what the session runs in.
    return real


# --------------------------------------------------------------------------
# Running claude
# --------------------------------------------------------------------------


def claude_bin() -> str:
    override = os.environ.get("FLEETMESH_CLAUDE_BIN")
    if override:
        if os.path.isfile(override):
            return override
        raise CommandError("FLEETMESH_CLAUDE_BIN is %s, which is not a file" % override)
    found = shutil.which("claude")
    if found:
        return found
    for name in (("claude.exe", "claude") if IS_WINDOWS else ("claude",)):
        candidate = Path.home() / ".local" / "bin" / name
        if candidate.is_file():
            return str(candidate)
    raise CommandError("no claude binary on this machine "
                       "(looked at FLEETMESH_CLAUDE_BIN, PATH and ~/.local/bin)")


def _tail(fh, keep: int) -> str:
    size = fh.seek(0, os.SEEK_END)
    fh.seek(max(0, size - keep))
    return fh.read().decode("utf-8", "replace")


def _run(argv: list, cwd=None, timeout: int = MANAGE_TIMEOUT_S) -> tuple:
    """Run claude; returns (exit code, stdout, stderr), the last 16 KB of each."""
    flags = 0x08000000 if IS_WINDOWS else 0  # CREATE_NO_WINDOW: the agent may have no console
    # Files, not pipes: `claude --bg` leaves a process behind, and if that held
    # an inherited pipe open the read would not end when the command does.
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        try:
            done = subprocess.run(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                  timeout=timeout, creationflags=flags)
        except subprocess.TimeoutExpired:
            raise CommandError("`claude %s` did not finish within %d s" % (argv[1], timeout))
        except (OSError, ValueError) as exc:
            raise CommandError("could not run %s: %s" % (argv[0], exc))
        return done.returncode, _tail(out, MAX_LOG), _tail(err, MAX_LOG)


def _claude(args: list, cwd=None, timeout: int = MANAGE_TIMEOUT_S) -> str:
    code, out, err = _run([claude_bin()] + args, cwd=cwd, timeout=timeout)
    if code != 0:
        detail = (err.strip() or out.strip())[-500:]
        raise CommandError("`claude %s` exited %d: %s" % (args[0], code, detail or "(no output)"))
    return out


def parse_id(output: str) -> str:
    """Best effort: what `claude --bg` prints is not documented."""
    text = ANSI_RE.sub("", output).strip()
    candidates = []
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            candidates.append(str(data.get("id") or data.get("sessionId") or ""))
    except ValueError:
        pass
    candidates.append(text)  # nothing but the id
    for pattern in ID_HINTS:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            candidates.append(match.group(1))
    for candidate in candidates:
        candidate = candidate.strip("`'\".,:;()[]")
        if TOKEN_RE.fullmatch(candidate):
            return candidate
    return ""


def _footer(reply_to: str, requester: str) -> str:
    me = config.load_config(required=False).get("machine") or config.default_machine_name()
    who = reply_to or ("machine %s" % requester if requester else "another machine")
    lines = ["---",
             "This session was started through fleet-mesh by %s. It runs unattended on machine %s: "
             "nobody is watching this terminal." % (who, me)]
    if reply_to:
        lines.append("When the work is done, or you are blocked, report back with:")
        lines.append('  %s send --to %s --body "..."' % (config.cli_cmd(), reply_to))
    return "\n".join(lines)


# --------------------------------------------------------------------------
# RPC methods (run by this machine's agent)
# --------------------------------------------------------------------------


@rpc("spawn")
def _spawn(params: dict) -> dict:
    policy = _policy()
    mode = _mode(policy)
    name, prompt = params.get("name"), params.get("prompt")
    for problem in (name_problem(name), prompt_problem(prompt)):
        if problem:
            raise Refused(problem)
    reply_to = params.get("reply_to") or ""
    if reply_to and not (isinstance(reply_to, str) and ADDRESS_RE.fullmatch(reply_to)):
        raise Refused("reply_to must look like <machine>/<session>")
    requester = params.get("requester")
    if not (isinstance(requester, str) and TOKEN_RE.fullmatch(requester)):
        requester = ""
    cwd = _allowed_cwd(params.get("cwd"), policy)

    binary = claude_bin()
    if IS_WINDOWS and os.path.splitext(binary)[1].lower() in (".cmd", ".bat"):
        # Windows runs a batch file through cmd.exe, which re-parses the command
        # line: a quote in the prompt would end the argument and run the rest.
        raise CommandError("claude on this machine is a batch file (%s), which cannot be given a "
                           "prompt safely. Set FLEETMESH_CLAUDE_BIN to claude.exe" % binary)
    args = ["--bg", "--name", name]
    if mode:
        args += ["--permission-mode", mode]
    args.append(prompt + "\n\n" + _footer(reply_to, requester))
    out = _claude(args, cwd=cwd, timeout=SPAWN_TIMEOUT_S)
    return {"id": parse_id(out), "output": out[:MAX_OUTPUT], "name": name, "cwd": cwd,
            "permission_mode": mode or "default"}


def _id(params: dict) -> str:
    problem = id_problem(params.get("id"))
    if problem:
        raise Refused(problem)
    return params["id"]


@rpc("bg_list")
def _bg_list(params: dict) -> dict:
    _policy()
    out = _claude(["agents", "--json"])
    try:
        return {"sessions": json.loads(out)}
    except ValueError:
        raise CommandError("`claude agents --json` did not print JSON: %s" % out.strip()[:200])


ESC = chr(27)
NL = chr(10)
_CURSOR_DOWN = re.compile(ESC + r"\[[0-9]*[BE]")
# CSI sequences, OSC strings (ended by BEL or ESC \), and two-character escapes.
_ESCAPES = re.compile(
    ESC + r"(?:\[[0-?]*[ -/]*[@-~]|\][^" + chr(7) + ESC + r"]*(?:" + chr(7) + "|" + ESC + r"\\)?|[@-Z\\^_])")


def plain_text(raw: str) -> str:
    """A terminal capture as readable text.

    `claude logs` replays the session's screen, cursor movement and colours
    included. Moving down a row becomes a newline and every other escape
    sequence is dropped, which keeps the lines apart without the noise.
    """
    text = _ESCAPES.sub("", _CURSOR_DOWN.sub(NL, raw)).replace(chr(13), "")
    out = []
    for line in (line.rstrip() for line in text.split(NL)):
        if line or (out and out[-1]):
            out.append(line)
    return NL.join(out).strip(NL)


@rpc("bg_logs")
def _bg_logs(params: dict) -> dict:
    _policy()
    return {"output": plain_text(_claude(["logs", _id(params)]))}


@rpc("bg_stop")
def _bg_stop(params: dict) -> dict:
    _policy()
    session_id = _id(params)
    return {"id": session_id, "output": _claude(["stop", session_id])[:MAX_OUTPUT]}


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def _reply_to(args, cfg: dict) -> str:
    """The calling session's fleet address, or "" from a plain shell."""
    me = sessions.whoami(explicit=getattr(args, "as_session", None))
    if me is None or not cfg.get("machine"):
        return ""
    # A name the footer cannot carry safely falls back to the id prefix.
    name = me["name"] if TOKEN_RE.fullmatch(me["name"] or "") else me["session_id"][:8]
    return "%s/%s" % (cfg["machine"], name)


def _prompt(args) -> str:
    if args.prompt_file:
        try:
            return Path(args.prompt_file).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise _user_error("cannot read --prompt-file: %s" % exc)
    return args.prompt or ""


def _user_error(message: str):
    from . import cli
    return cli.UserError(message)


def cmd_spawn(args) -> int:
    cfg = config.load_config()
    prompt = _prompt(args)
    for problem in (name_problem(args.name), prompt_problem(prompt)):
        if problem:
            raise _user_error(problem)
    on = args.on.strip().lower()
    started = config.request(cfg, "POST", "/api/spawn", {
        "on": on, "cwd": args.cwd, "name": args.name, "prompt": prompt,
        "reply_to": _reply_to(args, cfg),
    }, timeout=SPAWN_TIMEOUT_S + 25)
    fleet = config.cli_cmd()
    print("started %s on %s in %s [permission mode: %s]" % (
        started.get("id") or "a session", on, started.get("cwd"), started.get("permission_mode")))
    if started.get("id"):
        print("\nFollow it with:\n  %s logs --on %s %s\n  %s stop --on %s %s" % (
            fleet, on, started["id"], fleet, on, started["id"]))
    else:
        print("claude did not print an id fleet-mesh could read:\n%s" % (started.get("output") or "").strip())
        print("\nFind the id with:\n  %s bg --on %s" % (fleet, on))
    return 0


def _field(item: dict, *keys) -> str:
    for key in keys:
        if item.get(key) not in (None, ""):
            return str(item[key])
    return "-"


def cmd_bg(args) -> int:
    from . import cli
    cfg = config.load_config()
    on = args.on.strip().lower()
    data = config.request(cfg, "GET", "/api/spawn/list?" + urlencode({"on": on}), timeout=45)
    found = data.get("sessions")
    if args.json:
        print(json.dumps(found, indent=2))
        return 0
    if not isinstance(found, list) or not all(isinstance(s, dict) for s in found):
        print(json.dumps(found, indent=2))  # not the shape we know how to tabulate
        return 0
    if not found:
        print("(no sessions on %s)" % on)
        return 0
    print(cli._table(["ID", "NAME", "STATE", "CWD"], [
        [_field(s, "id", "sessionId", "session_id"), _field(s, "name", "title"),
         _field(s, "status", "state", "kind"), cli._clip(_field(s, "cwd", "directory"), 60)]
        for s in found]))
    return 0


def _checked_id(args) -> str:
    problem = id_problem(args.id)
    if problem:
        raise _user_error("%r is %s" % (args.id, problem))
    return args.id


def cmd_logs(args) -> int:
    cfg = config.load_config()
    query = urlencode({"on": args.on.strip().lower(), "id": _checked_id(args)})
    data = config.request(cfg, "GET", "/api/spawn/logs?" + query, timeout=45)
    output = data.get("output") or ""
    sys.stdout.write(output if output.endswith("\n") else output + "\n")
    return 0


def cmd_stop(args) -> int:
    cfg = config.load_config()
    on = args.on.strip().lower()
    data = config.request(cfg, "POST", "/api/spawn/stop", {"on": on, "id": _checked_id(args)}, timeout=45)
    print("stopped %s on %s" % (data.get("id") or args.id, on))
    if (data.get("output") or "").strip():
        print(data["output"].strip())
    return 0


def register_cli(sub) -> None:
    """Add this feature's subcommands to the `fleet` argument parser."""
    s = sub.add_parser("spawn", help="start unattended Claude Code work on another machine")
    s.add_argument("--on", required=True, metavar="MACHINE")
    s.add_argument("--cwd", required=True, metavar="DIR",
                   help="directory on that machine; must be inside its spawn_dirs")
    s.add_argument("--name", required=True, help="display name for the new session")
    text = s.add_mutually_exclusive_group(required=True)
    text.add_argument("--prompt", metavar="TEXT")
    text.add_argument("--prompt-file", metavar="PATH")
    s.set_defaults(func=cmd_spawn)

    s = sub.add_parser("bg", help="list a machine's Claude Code sessions, background ones included")
    s.add_argument("--on", required=True, metavar="MACHINE")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_bg)

    s = sub.add_parser("logs", help="recent terminal output of a background session")
    s.add_argument("--on", required=True, metavar="MACHINE")
    s.add_argument("id")
    s.set_defaults(func=cmd_logs)

    s = sub.add_parser("stop", help="stop a background session")
    s.add_argument("--on", required=True, metavar="MACHINE")
    s.add_argument("id")
    s.set_defaults(func=cmd_stop)
