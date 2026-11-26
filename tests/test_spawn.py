"""Spawn: policy gates on the target machine, the argv `claude` receives, and
the bg / logs / stop round trip. `claude` is a fake that records how it was run.
"""

import io
import json
import os
import sqlite3
import stat
import sys
import zipfile
from pathlib import Path

import pytest

from conftest import Machine
from fleetmesh import agent as agent_mod
from fleetmesh import config, spawn

WINDOWS = os.name == "nt"

FAKE = r'''
import json, os, sys
args = sys.argv[1:]
with open(%(record)r, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"argv": args, "cwd": os.getcwd()}) + "\n")
if "--bg" in args:
    if args[args.index("--name") + 1] == "boom":
        sys.stderr.write("simulated start-up failure\n")
        sys.exit(3)
    print("Started background session a1b2c3d4")
elif args == ["agents", "--json"]:
    print(json.dumps([{"id": "a1b2c3d4", "name": "nightly", "status": "running", "cwd": "/work/proj"}]))
elif args[:1] == ["logs"]:
    print("log line one\nlog line two of " + args[1])
elif args[:1] == ["stop"]:
    print("Stopped " + args[1])
else:
    sys.exit(64)
'''

NASTY = 'say "hi" & echo pwned | sort > out.txt; %PATH% $(whoami) `id` ^ \'single\' \\"\nsecond line\n\ttabbed \u00e9\u4e2d'


class Fake:
    def __init__(self, path: Path, record: Path):
        self.path, self.record = str(path), record

    def calls(self) -> list:
        if not self.record.exists():
            return []
        return [json.loads(line) for line in self.record.read_text(encoding="utf-8").splitlines()]


def _launcher_stub():
    """pip's console-script launcher: an .exe that runs the zip appended to it."""
    try:
        import pip
    except ImportError:
        return None
    stub = Path(pip.__file__).parent / "_vendor" / "distlib" / "t64.exe"
    return stub.read_bytes() if stub.exists() else None


@pytest.fixture()
def fake(tmp_path):
    bindir = tmp_path / "fake-bin"
    bindir.mkdir()
    record = bindir / "calls.jsonl"
    source = FAKE % {"record": str(record)}
    if WINDOWS:
        # A real .exe, not a .cmd: cmd.exe would re-parse the arguments, which
        # is exactly why spawn refuses to hand a prompt to a batch file.
        stub = _launcher_stub()
        if stub is None:
            pytest.skip("needs pip's launcher stub to build a fake claude.exe")
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as z:
            z.writestr("__main__.py", source)
        python = '"%s"' % sys.executable if " " in sys.executable else sys.executable
        path = bindir / "claude.exe"
        path.write_bytes(stub + ("#!%s\r\n" % python).encode("utf-8") + archive.getvalue())
    else:
        script = bindir / "fake_claude.py"
        script.write_text(source, encoding="utf-8")
        path = bindir / "claude"
        path.write_text('#!/bin/sh\nexec "%s" "%s" "$@"\n' % (sys.executable, script))
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return Fake(path, record)


@pytest.fixture()
def work(tmp_path):
    """/work/proj (with a sub directory) and its look-alike sibling /work/proj2."""
    proj = tmp_path / "work" / "proj"
    (proj / "sub").mkdir(parents=True)
    (tmp_path / "work" / "proj2").mkdir()
    return proj


class Local:
    """One machine's spawn handlers, called in-process: no hub involved."""

    def __init__(self, home: Path):
        self.state = home / "fleet-mesh"
        self.state.mkdir(parents=True)
        (self.state / "config.json").write_text(json.dumps(
            {"hub": "http://127.0.0.1:9", "token": "t", "machine": "pi51"}))

    def set_policy(self, **values):
        (self.state / "policy.json").write_text(json.dumps(values))

    def call(self, method: str, **params) -> dict:
        return agent_mod.handle({"kind": "rpc", "method": method, "params": params})

    def spawn(self, cwd, name="nightly", prompt="run the tests", reply_to="giga/planner") -> dict:
        return self.call("spawn", cwd=str(cwd), name=name, prompt=prompt, reply_to=reply_to)


@pytest.fixture()
def local(tmp_path, monkeypatch, fake):
    monkeypatch.setenv("FLEETMESH_CLAUDE_HOME", str(tmp_path / "solo" / ".claude"))
    monkeypatch.delenv("FLEETMESH_HOME", raising=False)
    monkeypatch.setenv("FLEETMESH_CLAUDE_BIN", fake.path)
    return Local(tmp_path / "solo" / ".claude")


def same_dir(a, b) -> bool:
    return os.path.normcase(os.path.realpath(str(a))) == os.path.normcase(os.path.realpath(str(b)))


def refused(result: dict, *needles) -> bool:
    assert result["ok"] is False, result
    assert result["error"].startswith("refused: "), result["error"]
    for needle in needles:
        assert needle in result["error"], result["error"]
    return True


# --------------------------------------------------------------------------
# The agent's checks, in-process
# --------------------------------------------------------------------------


def test_off_by_default(local, fake, work):
    assert refused(local.spawn(work), "allow_spawn", str(local.state / "policy.json"))
    for method in ("bg_list", "bg_logs", "bg_stop"):
        assert refused(local.call(method, id="a1b2c3d4"), "allow_spawn")
    # Only a real `true` turns it on.
    local.set_policy(allow_spawn="yes", spawn_dirs=[str(work)])
    assert refused(local.spawn(work), "allow_spawn")
    assert fake.calls() == []


def test_cwd_must_be_inside_spawn_dirs(local, fake, work, tmp_path):
    local.set_policy(allow_spawn=True)
    assert refused(local.spawn(work), "spawn_dirs"), "an empty list allows nothing"

    local.set_policy(allow_spawn=True, spawn_dirs=[str(work)])
    sibling = work.parent / "proj2"
    for outside in (sibling, work.parent, tmp_path, work / ".." / "proj2", work / "sub" / ".." / ".."):
        assert refused(local.spawn(outside), "spawn_dirs")
    assert refused(local.spawn(work.parent / "nowhere"), "spawn_dirs"), "says nothing about what exists outside"
    assert refused(local.spawn("proj"), "absolute")
    assert refused(local.spawn(work / "missing"), "does not exist")
    (work / "notes.txt").write_text("x")
    assert refused(local.spawn(work / "notes.txt"), "not a directory")
    assert fake.calls() == []

    # A string is not a list of directories (on POSIX its first character is "/").
    local.set_policy(allow_spawn=True, spawn_dirs=str(work))
    assert refused(local.spawn(work), "spawn_dirs")
    assert fake.calls() == []

    local.set_policy(allow_spawn=True, spawn_dirs=[str(sibling), str(work)])
    for inside in (work, work / "sub", work / "sub" / ".." / "sub"):
        result = local.spawn(inside)
        assert result["ok"], result
        assert same_dir(result["result"]["cwd"], inside)
    assert [same_dir(c["cwd"], d) for c, d in zip(fake.calls(), (work, work / "sub", work / "sub"))] == [True] * 3


def test_link_out_of_spawn_dirs_is_refused(local, fake, work):
    try:
        os.symlink(str(work.parent / "proj2"), str(work / "escape"), target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("cannot create symlinks here")
    local.set_policy(allow_spawn=True, spawn_dirs=[str(work)])
    assert refused(local.spawn(work / "escape"), "spawn_dirs")
    assert fake.calls() == []


@pytest.mark.skipif(not WINDOWS, reason="paths are case-insensitive on Windows only")
def test_windows_paths_compare_without_case(local, fake, work):
    local.set_policy(allow_spawn=True, spawn_dirs=[str(work).upper()])
    assert local.spawn(str(work).lower())["ok"]
    assert refused(local.spawn(str(work.parent / "proj2").upper()), "spawn_dirs")


def test_argv_cwd_and_footer(local, fake, work):
    local.set_policy(allow_spawn=True, spawn_dirs=[str(work)])
    result = local.spawn(work, prompt="run the tests")
    assert result["ok"], result
    assert result["result"] == {"id": "a1b2c3d4", "output": result["result"]["output"], "name": "nightly",
                                "cwd": result["result"]["cwd"], "permission_mode": "default"}
    assert "Started background session a1b2c3d4" in result["result"]["output"]

    call = fake.calls()[0]
    assert call["argv"][:3] == ["--bg", "--name", "nightly"] and len(call["argv"]) == 4
    assert same_dir(call["cwd"], work)
    prompt = call["argv"][3]
    assert prompt.startswith("run the tests\n\n")
    footer = prompt[len("run the tests\n\n"):]
    assert "fleet-mesh" in footer and "giga/planner" in footer and "machine pi51" in footer
    assert 'fleet send --to giga/planner --body "..."' in footer

    # From a plain shell there is nobody to report to.
    assert local.call("spawn", cwd=str(work), name="n2", prompt="p", reply_to="", requester="giga")["ok"]
    footer = fake.calls()[1]["argv"][3]
    assert "machine giga" in footer and "send --to" not in footer
    assert refused(local.spawn(work, reply_to='giga/x" && rm -rf ~'), "reply_to")


def test_permission_mode_comes_from_policy(local, fake, work):
    for mode in ("acceptEdits", "auto", "dontAsk", "manual", "plan"):
        local.set_policy(allow_spawn=True, spawn_dirs=[str(work)], spawn_permission_mode=mode)
        result = local.spawn(work)
        assert result["ok"] and result["result"]["permission_mode"] == mode
        argv = fake.calls()[-1]["argv"]
        assert argv[:5] == ["--bg", "--name", "nightly", "--permission-mode", mode] and len(argv) == 6
    local.set_policy(allow_spawn=True, spawn_dirs=[str(work)], spawn_permission_mode="")
    assert local.spawn(work)["ok"] and "--permission-mode" not in fake.calls()[-1]["argv"]

    ran = len(fake.calls())
    local.set_policy(allow_spawn=True, spawn_dirs=[str(work)], spawn_permission_mode="bypassPermissions")
    assert refused(local.spawn(work), "bypassPermissions", "policy.json")
    local.set_policy(allow_spawn=True, spawn_dirs=[str(work)], spawn_permission_mode="yolo")
    assert refused(local.spawn(work), "spawn_permission_mode")
    assert len(fake.calls()) == ran
    # The request cannot choose a mode, or smuggle one in as the prompt.
    local.set_policy(allow_spawn=True, spawn_dirs=[str(work)])
    assert local.call("spawn", cwd=str(work), name="n", prompt="p", permission_mode="bypassPermissions")["ok"]
    assert "--permission-mode" not in fake.calls()[-1]["argv"]
    assert refused(local.spawn(work, prompt="--permission-mode=bypassPermissions"), "dash")
    assert refused(local.spawn(work, prompt="  --dangerously-skip-permissions"), "dash")
    assert len(fake.calls()) == ran + 1


def test_bad_name_and_prompt_are_refused(local, fake, work):
    local.set_policy(allow_spawn=True, spawn_dirs=[str(work)])
    for name in ("", "two words", "x" * 65, "-n", "a;b", "a/b", "caf\u00e9", "ok\n", None, 7):
        assert refused(local.spawn(work, name=name), "name")
    for prompt in ("", "  \n ", None, "x" * (16 * 1024 + 1), "nul\0inside"):
        assert refused(local.spawn(work, prompt=prompt), "prompt")
    assert fake.calls() == []
    assert local.spawn(work, name="A.b_c-" + "x" * 58, prompt="x" * (16 * 1024))["ok"]


def test_prompt_reaches_claude_byte_identical(local, fake, work):
    local.set_policy(allow_spawn=True, spawn_dirs=[str(work)])
    assert local.spawn(work, prompt=NASTY)["ok"]
    argv = fake.calls()[0]["argv"]
    assert len(argv) == 4, "the prompt is one argument"
    assert argv[3].startswith(NASTY + "\n\n---\n")
    assert not (work / "out.txt").exists()


@pytest.mark.skipif(not WINDOWS, reason="batch files are a Windows hazard")
def test_batch_file_claude_is_never_given_a_prompt(local, fake, work, tmp_path, monkeypatch):
    marker = tmp_path / "ran.txt"
    shim = tmp_path / "claude.cmd"
    shim.write_text('@echo ran> "%s"\r\n' % marker)
    monkeypatch.setenv("FLEETMESH_CLAUDE_BIN", str(shim))
    local.set_policy(allow_spawn=True, spawn_dirs=[str(work)])
    result = local.spawn(work, prompt='x" & echo pwned & rem "')
    assert not result["ok"] and "batch file" in result["error"]
    assert not marker.exists()


def test_failures_are_not_refusals(local, fake, work, monkeypatch):
    local.set_policy(allow_spawn=True, spawn_dirs=[str(work)])
    result = local.spawn(work, name="boom")
    assert not result["ok"] and not result["error"].startswith("refused: ")
    assert "exited 3" in result["error"] and "simulated start-up failure" in result["error"]

    monkeypatch.setenv("FLEETMESH_CLAUDE_BIN", str(work / "no-such-claude"))
    result = local.spawn(work)
    assert not result["ok"] and "FLEETMESH_CLAUDE_BIN" in result["error"]
    assert not result["error"].startswith("refused: ")


def test_manage_background_sessions(local, fake):
    local.set_policy(allow_spawn=True)
    listed = local.call("bg_list")
    assert listed["ok"] and listed["result"]["sessions"][0]["id"] == "a1b2c3d4"
    logs = local.call("bg_logs", id="a1b2c3d4")
    assert logs["ok"] and "log line two of a1b2c3d4" in logs["result"]["output"]
    stopped = local.call("bg_stop", id="a1b2c3d4")
    assert stopped["ok"] and stopped["result"]["id"] == "a1b2c3d4"
    assert [c["argv"] for c in fake.calls()] == [["agents", "--json"], ["logs", "a1b2c3d4"], ["stop", "a1b2c3d4"]]

    for bad in ("", "two words", "-rf", "a;b", "$(id)", "../x", "x" * 65, None):
        assert refused(local.call("bg_logs", id=bad), "id")
        assert refused(local.call("bg_stop", id=bad), "id")
    assert len(fake.calls()) == 3


def test_parse_id_is_best_effort():
    assert spawn.parse_id("Started background session a1b2c3d4\n") == "a1b2c3d4"
    assert spawn.parse_id("a1b2c3d4\n") == "a1b2c3d4"
    assert spawn.parse_id('{"id": "bg_42", "name": "x"}') == "bg_42"
    assert spawn.parse_id("Started.\nAttach with: claude attach `quiet-otter`\n") == "quiet-otter"
    assert spawn.parse_id("\x1b[32mSession id:\x1b[0m 0f8fad5b-d9cb-469f-a165-70867728950e ready") == \
        "0f8fad5b-d9cb-469f-a165-70867728950e"
    assert spawn.parse_id("Session started in the background.") == ""
    assert spawn.parse_id("") == ""


# --------------------------------------------------------------------------
# Through the hub, with a real agent process on the target machine
# --------------------------------------------------------------------------


def audit_rows(tmp_path) -> list:
    db = sqlite3.connect(str(tmp_path / "hub-data" / "hub.db"))
    try:
        return [(machine, action, json.loads(detail)) for machine, action, detail in
                db.execute("SELECT machine, action, detail FROM audit ORDER BY id")]
    finally:
        db.close()


def test_spawn_through_the_hub(fleet, fake, work, tmp_path):
    giga, pi = fleet
    pi.start_agent(extra_env={"FLEETMESH_CLAUDE_BIN": fake.path})
    planner = giga.session_ids["planner"]
    secret = "run the nightly tests, the passphrase is swordfish"

    def spawn_cli(cwd, name="nightly", prompt=secret):
        return giga.cli("spawn", "--on", "pi51", "--cwd", str(cwd), "--name", name, "--prompt", prompt,
                        as_session=planner)

    # Default policy: the target machine says no, and nothing ran.
    code, out, err = spawn_cli(work)
    assert code == 2 and "pi51 refused" in err and "allow_spawn" in err and "policy.json" in err
    code, _, err = giga.cli("bg", "--on", "pi51")
    assert code == 2 and "allow_spawn" in err

    pi.set_policy(allow_spawn=True, spawn_dirs=[str(work)])
    code, _, err = spawn_cli(work.parent / "proj2")
    assert code == 2 and "spawn_dirs" in err
    assert fake.calls() == []

    code, out, err = spawn_cli(work)
    assert code == 0, err
    assert "started a1b2c3d4 on pi51" in out and "permission mode: default" in out
    assert "fleet logs --on pi51 a1b2c3d4" in out and "fleet stop --on pi51 a1b2c3d4" in out
    call = fake.calls()[0]
    assert call["argv"][:3] == ["--bg", "--name", "nightly"] and len(call["argv"]) == 4
    assert call["argv"][3].startswith(secret + "\n\n")
    assert "started through fleet-mesh by giga/planner" in call["argv"][3]
    assert "send --to giga/planner" in call["argv"][3]
    assert same_dir(call["cwd"], work)

    pi.set_policy(spawn_permission_mode="acceptEdits")
    prompt_file = tmp_path / "prompt.md"
    prompt_file.write_text("fix the flaky test\nthen report\n", encoding="utf-8")
    code, out, err = giga.cli("spawn", "--on", "PI51", "--cwd", str(work / "sub"), "--name", "fixer",
                              "--prompt-file", str(prompt_file))
    assert code == 0, err
    assert "permission mode: acceptEdits" in out
    call = fake.calls()[1]
    assert call["argv"][:5] == ["--bg", "--name", "fixer", "--permission-mode", "acceptEdits"]
    assert call["argv"][5].startswith("fix the flaky test\nthen report\n")
    assert "by machine giga" in call["argv"][5] and "send --to" not in call["argv"][5]
    assert same_dir(call["cwd"], work / "sub")

    # `claude` itself failing is a 502, not a refusal.
    code, _, err = spawn_cli(work, name="boom")
    assert code == 1 and "simulated start-up failure" in err

    code, out, err = giga.cli("bg", "--on", "pi51")
    assert code == 0, err
    assert out.splitlines()[0].split() == ["ID", "NAME", "STATE", "CWD"]
    assert out.splitlines()[1].split() == ["a1b2c3d4", "nightly", "running", "/work/proj"]
    code, out, _ = giga.cli("bg", "--on", "pi51", "--json")
    assert code == 0 and json.loads(out)[0]["id"] == "a1b2c3d4"
    code, out, _ = giga.cli("logs", "--on", "pi51", "a1b2c3d4")
    assert code == 0 and out.splitlines() == ["log line one", "log line two of a1b2c3d4"]
    code, out, _ = giga.cli("stop", "--on", "pi51", "a1b2c3d4")
    assert code == 0 and "stopped a1b2c3d4 on pi51" in out
    assert [c["argv"] for c in fake.calls()[3:]] == [
        ["agents", "--json"], ["agents", "--json"], ["logs", "a1b2c3d4"], ["stop", "a1b2c3d4"]]

    rows = audit_rows(tmp_path)
    actions = [action for machine, action, _ in rows if machine == "giga" and action != "enrolled"]
    assert actions == ["spawn_refused", "spawn_refused", "spawn_refused", "spawn", "spawn", "spawn_failed",
                       "bg_stop"]
    started = [detail for _, action, detail in rows if action == "spawn"][0]
    assert started["on"] == "pi51" and started["name"] == "nightly" and started["id"] == "a1b2c3d4"
    assert same_dir(started["cwd"], work)
    assert "swordfish" not in json.dumps(rows), "the prompt is never written to the audit log"


def test_hub_rejects_bad_requests(fleet, hub, tmp_path):
    giga, pi = fleet
    Machine(tmp_path, hub, "ghost", mailbox=False)   # enrolled, never came online

    def status(method, path, body=None):
        with pytest.raises(config.HubError) as caught:
            config.request(giga.cfg, method, path, body)
        return caught.value.status, str(caught.value)

    ok = {"on": "pi51", "cwd": "/work/proj", "name": "nightly", "prompt": "go", "reply_to": ""}
    assert status("POST", "/api/spawn", dict(ok, on="nope"))[0] == 404
    assert status("POST", "/api/spawn", dict(ok, on="ghost")) == (
        409, "ghost is offline, so nothing can be started or managed there")
    assert status("POST", "/api/spawn", dict(ok, name="two words"))[0] == 400
    assert status("POST", "/api/spawn", dict(ok, prompt="  "))[0] == 400
    assert status("POST", "/api/spawn", dict(ok, prompt="x" * (16 * 1024 + 1)))[0] == 400
    assert status("POST", "/api/spawn", dict(ok, cwd=""))[0] == 400
    # A session cannot be told it was started by another machine's session.
    assert status("POST", "/api/spawn", dict(ok, reply_to="pi51/rover"))[0] == 400
    assert status("GET", "/api/spawn/list?on=nope")[0] == 404
    assert status("GET", "/api/spawn/list?on=ghost")[0] == 409
    assert status("GET", "/api/spawn/logs?on=pi51&id=a%3Bb")[0] == 400
    assert status("POST", "/api/spawn/stop", {"on": "pi51", "id": "-rf"})[0] == 400
    assert status("POST", "/api/spawn/stop", {"on": "ghost", "id": "a1b2c3d4"})[0] == 409

    # The CLI turns those into a clear message and exit 2, before or after the hub.
    code, _, err = giga.cli("spawn", "--on", "ghost", "--cwd", "/work/proj", "--name", "n", "--prompt", "go")
    assert code == 2 and "ghost is offline" in err
    code, _, err = giga.cli("logs", "--on", "ghost", "a1b2c3d4")
    assert code == 2 and "ghost is offline" in err
    code, _, err = giga.cli("stop", "--on", "pi51", "a;b")
    assert code == 2 and "not a background session id" in err
    code, _, err = giga.cli("spawn", "--on", "pi51", "--cwd", "/work/proj", "--name", "two words", "--prompt", "go")
    assert code == 2 and "name must be" in err
    code, _, err = giga.cli("spawn", "--on", "pi51", "--cwd", "/work/proj", "--name", "n",
                            "--prompt-file", str(tmp_path / "missing.md"))
    assert code == 2 and "cannot read --prompt-file" in err
