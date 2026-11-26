"""A real hub in a subprocess, and fake machines with their own ~/.claude.

Each `Machine` is an isolated agent: its own Claude home (with a fake live
session whose pid is this test process), its own state dir, and the mailbox
transport enabled the way `fleet install-hooks` would enable it.
"""

import io
import json
import os
import socket
import subprocess
import sys
import threading
import time
import uuid
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent"))

from fleetmesh import agent as agent_mod  # noqa: E402
from fleetmesh import cli, config, proc, sessions  # noqa: E402

ENROLL = "test-enrol-token"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Hub:
    def __init__(self, tmp: Path):
        self.api, self.dash = free_port(), free_port()
        self.url = "http://127.0.0.1:%d" % self.api
        self.dash_url = "http://127.0.0.1:%d" % self.dash
        env = dict(os.environ, FLEETMESH_DATA=str(tmp / "hub-data"), FLEETMESH_TLS="0",
                   FLEETMESH_API_HOST="127.0.0.1", FLEETMESH_API_PORT=str(self.api),
                   FLEETMESH_DASH_PORT=str(self.dash), FLEETMESH_ENROLL_TOKEN=ENROLL)
        self.proc = subprocess.Popen([sys.executable, "main.py"], cwd=str(ROOT / "hub"), env=env)
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                socket.create_connection(("127.0.0.1", self.api), timeout=0.3).close()
                socket.create_connection(("127.0.0.1", self.dash), timeout=0.3).close()
                return
            except OSError:
                time.sleep(0.1)
        raise RuntimeError("hub did not start")

    def stop(self):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()


class Machine:
    """One fake fleet machine. `use()` points the fleetmesh modules at it."""

    def __init__(self, tmp: Path, hub: Hub, name: str, mailbox: bool = True):
        self.name, self.hub = name, hub
        self.home = tmp / name / ".claude"
        (self.home / "sessions").mkdir(parents=True)
        self.session_ids = {}
        self.agent = None
        if mailbox:
            self.use()
            assert self.cli("install-hooks")[0] == 0
        self.use()
        code, out, err = self.cli("enroll", "--hub", hub.url, "--enroll-token", ENROLL, "--name", name)
        assert code == 0, err
        self.cfg = config.load_config()

    def use(self):
        os.environ["FLEETMESH_CLAUDE_HOME"] = str(self.home)
        os.environ.pop("FLEETMESH_HOME", None)
        os.environ.pop("CLAUDE_SESSION_ID", None)
        os.environ["CCMSG_DISABLE"] = "1"
        return self

    def add_session(self, name: str, cwd: str = "/work/proj", used: bool = True) -> str:
        """A session file that looks live: its pid is this test process."""
        sid = str(uuid.uuid4())
        pid = os.getpid()
        if proc.IS_WINDOWS:
            procstart = str(proc._win_probe(pid)[1])
        elif proc.IS_LINUX:
            procstart = proc._linux_stat(pid)[19]
        else:
            procstart = ""
        # One live pid, several sessions: file names only need to be unique.
        path = self.home / "sessions" / ("%d%d.json" % (pid, len(self.session_ids)))
        path.write_text(json.dumps({"pid": pid, "sessionId": sid, "cwd": cwd, "name": name,
                                    "procStart": procstart, "startedAt": int(time.time() * 1000)}))
        if used:
            tdir = self.home / "projects" / sessions.mangle_cwd(cwd)
            tdir.mkdir(parents=True, exist_ok=True)
            (tdir / ("%s.jsonl" % sid)).write_text("\n".join(json.dumps(r) for r in [
                {"type": "user", "origin": {"kind": "human"}, "message": {"content": "hi"}},
                {"type": "ai-title", "aiTitle": "Working on %s" % name},
                {"type": "last-prompt", "lastPrompt": "do the thing"},
            ]) + "\n")
        self.session_ids[name] = sid
        return sid

    def cli(self, *argv, as_session=None):
        """Run the CLI in-process as this machine. Returns (exit, stdout, stderr)."""
        self.use()
        args = (["--as", as_session] if as_session else []) + list(argv)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(args)
        return code, out.getvalue(), err.getvalue()

    def hook(self, event: str, session_id: str) -> str:
        """Run our hook as Claude Code would; returns the injected context."""
        self.use()
        env = dict(os.environ)
        res = subprocess.run([sys.executable, str(ROOT / "agent" / "fleet.py"), "hook", event],
                             input=json.dumps({"session_id": session_id}), env=env,
                             capture_output=True, text=True, timeout=30)
        assert res.returncode == 0, res.stderr
        if not res.stdout.strip():
            return ""
        return json.loads(res.stdout)["hookSpecificOutput"]["additionalContext"]

    def set_policy(self, **values):
        """Write this machine's policy.json (read fresh by the agent each time)."""
        path = self.home / "fleet-mesh" / "policy.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        current = json.loads(path.read_text()) if path.exists() else {}
        current.update(values)
        path.write_text(json.dumps(current))

    def start_agent(self, extra_env=None):
        """Run this machine's real agent as a subprocess (needed for hub RPCs:
        search, read, sync and spawn are answered by a polling agent)."""
        env = dict(os.environ, FLEETMESH_CLAUDE_HOME=str(self.home), CCMSG_DISABLE="1")
        env.pop("FLEETMESH_HOME", None)
        env.update(extra_env or {})
        self.agent = subprocess.Popen([sys.executable, str(ROOT / "agent" / "fleet.py"), "agent"],
                                      env=env, stderr=subprocess.DEVNULL)
        deadline = time.time() + 15
        while time.time() < deadline:
            data = config.request(self.cfg, "GET", "/api/sessions")
            me = [m for m in data["machines"] if m["name"] == self.name][0]
            if me["online"] and me["version"]:
                return self
            time.sleep(0.2)
        raise RuntimeError("agent for %s did not come online" % self.name)

    def stop_agent(self):
        if self.agent is not None:
            self.agent.terminate()
            try:
                self.agent.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.agent.kill()
            self.agent = None

    # In the core tests the agent is driven step by step instead, so each
    # machine's environment is selected explicitly.
    def report(self):
        self.use()
        agent_mod.Agent(self.cfg).report_once()

    def pump(self) -> int:
        """Run one short poll and execute whatever the hub hands back."""
        self.use()
        reply = config.request(self.cfg, "POST", "/api/agent/poll", {"wait": 0})
        commands = reply["commands"]
        for cmd in commands:
            result = agent_mod.handle(cmd)
            result["id"] = cmd["id"]
            config.request(self.cfg, "POST", "/api/agent/result", result)
        return len(commands)

    def pump_in_background(self, seconds: float = 6):
        """Keep answering the hub while a blocking CLI call runs elsewhere.

        Only safe while no other machine is selected with use(): it reads the
        same process-wide environment.
        """
        stop = threading.Event()

        def loop():
            deadline = time.time() + seconds
            while not stop.is_set() and time.time() < deadline:
                reply = config.request(self.cfg, "POST", "/api/agent/poll", {"wait": 1})
                for cmd in reply["commands"]:
                    result = agent_mod.handle(cmd)
                    result["id"] = cmd["id"]
                    config.request(self.cfg, "POST", "/api/agent/result", result)

        thread = threading.Thread(target=loop, daemon=True)
        thread.start()
        return stop, thread


@pytest.fixture()
def hub(tmp_path):
    h = Hub(tmp_path)
    yield h
    h.stop()


@pytest.fixture()
def fleet(tmp_path, hub):
    """Two machines, each with sessions, both reported to the hub."""
    saved = dict(os.environ)
    giga = Machine(tmp_path, hub, "giga")
    pi = Machine(tmp_path, hub, "pi51")
    giga.add_session("planner")
    giga.add_session("builder")
    pi.add_session("rover")
    pi.add_session("builder")           # same name as on giga: ambiguous unless qualified
    pi.add_session("phantom", used=False)
    giga.report()
    pi.report()
    yield giga, pi
    giga.stop_agent()
    pi.stop_agent()
    os.environ.clear()
    os.environ.update(saved)
