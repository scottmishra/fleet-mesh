"""Sync of a skill or a memory file: real hub, real agents, and the import
handler attacked directly."""

import base64
import hashlib
import json
import os
import sqlite3

import pytest

from conftest import Machine
from fleetmesh import agent as agent_mod

SKILL = {
    "SKILL.md": b"---\nname: deploy\ndescription: ship it\n---\n\nRun the script.\n",
    "scripts/nested/run.py": b"print('deploy')\r\n",
    "assets/blob.bin": bytes(range(256)) * 4,
}
PROJECT_A, PROJECT_B = "C--Users-alex-work", "-home-alex"
MEMORY = ("---\nname: Rover wiring\ndescription: \"which pins drive the left motor\"\n"
          "metadata:\n  type: project\n---\n\nLeft motor is on GPIO 12 and 13.\n").encode()


def make_skill(machine, name="deploy", files=SKILL):
    root = machine.home / "skills" / name
    for rel, data in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return root


def tree(root):
    """Every file under root with its bytes, to prove nothing was written."""
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def entry(path, data=b"x", sha=None):
    return {"path": path, "b64": base64.b64encode(data).decode(),
            "sha256": sha or hashlib.sha256(data).hexdigest()}


def link_dir(target, link) -> bool:
    """A directory symlink, or a junction where Windows will not grant one."""
    try:
        os.symlink(str(target), str(link), target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        pass
    try:
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
        return True
    except (ImportError, AttributeError, OSError):
        return False


def unlink_dir(link):
    # Explicitly, so nothing that cleans the temp tree can walk through it.
    try:
        os.rmdir(str(link))
    except OSError:
        os.unlink(str(link))


def sync_json(machine, *argv):
    code, out, err = machine.cli("sync", *argv, "--json")
    assert out, err
    return code, json.loads(out)


def statuses(result):
    return {c["path"]: c["status"] for c in result["changes"]}


@pytest.fixture()
def online(fleet):
    giga, pi = fleet
    giga.start_agent()
    pi.start_agent()
    return giga, pi


def test_refused_unless_the_target_opts_in(online):
    giga, pi = online
    make_skill(giga)
    for extra in ([], ["--dry-run"], ["--force"]):
        code, out, _ = giga.cli("sync", "skill", "deploy", "--from", "giga", "--to", "pi51", *extra)
        assert code == 1
        assert "pi51: refused" in out and "allow_sync_in" in out
        assert str(pi.home / "fleet-mesh" / "policy.json") in out
    assert not (pi.home / "skills").exists()
    assert not (pi.home / "fleet-mesh" / "backups").exists()


def test_skill_dry_run_first_sync_and_resync(online, tmp_path):
    giga, pi = online
    source = make_skill(giga)
    (source / "__pycache__").mkdir()
    (source / "__pycache__" / "run.cpython-311.pyc").write_bytes(b"compiled")
    (source / ".git").mkdir()
    (source / ".git" / "config").write_bytes(b"[core]")
    pi.set_policy(allow_sync_in=True)
    target = pi.home / "skills" / "deploy"

    code, out, err = giga.cli("sync", "skill", "deploy", "--from", "giga", "--to", "pi51", "--dry-run")
    assert code == 0, err
    assert "pi51: dry run, nothing written (3 new)" in out
    for rel in SKILL:
        assert rel in out
    assert not target.exists()

    code, out, err = giga.cli("sync", "skill", "deploy", "--from", "giga", "--to", "pi51")
    assert code == 0, err
    assert "pi51: applied (3 new)" in out and "scripts/nested/run.py" in out
    assert tree(target) == SKILL, "byte-identical, and neither __pycache__ nor .git travelled"

    code, data = sync_json(giga, "skill", "deploy", "--from", "giga", "--to", "pi51")
    assert code == 0 and data["source"] == "giga"
    (result,) = data["results"]
    assert result["machine"] == "pi51" and result["ok"] and result["applied"]
    assert not result["conflict"] and result["backup"] is None and result["error"] is None
    assert statuses(result) == {rel: "same" for rel in SKILL}
    assert not (pi.home / "fleet-mesh" / "backups").exists()

    # One audit row per target and attempt, naming what moved but not its contents.
    db = sqlite3.connect(str(tmp_path / "hub-data" / "hub.db"))
    rows = [json.loads(r[0]) for r in db.execute("SELECT detail FROM audit WHERE action='sync' ORDER BY id")]
    db.close()
    assert [r["outcome"] for r in rows] == ["dry_run", "applied", "applied"]
    assert all(r["kind"] == "skill" and r["name"] == "deploy" and r["source"] == "giga"
               and r["target"] == "pi51" for r in rows)
    assert "b64" not in json.dumps(rows) and "files" not in rows[0]


def test_conflict_force_backup_and_extra_files(online):
    giga, pi = online
    make_skill(giga)
    pi.set_policy(allow_sync_in=True)
    target = pi.home / "skills" / "deploy"
    assert giga.cli("sync", "skill", "deploy", "--from", "giga", "--to", "pi51")[0] == 0

    local = b"edited on pi51\n"
    (target / "SKILL.md").write_bytes(local)
    (target / "notes" / "local.md").parent.mkdir()
    (target / "notes" / "local.md").write_bytes(b"only here\n")
    before = tree(target)

    code, out, _ = giga.cli("sync", "skill", "deploy", "--from", "giga", "--to", "pi51")
    assert code == 1
    assert "pi51: CONFLICT" in out and "--force" in out
    assert tree(target) == before, "a conflict writes nothing"
    assert not (pi.home / "fleet-mesh" / "backups").exists()

    code, data = sync_json(giga, "skill", "deploy", "--from", "giga", "--to", "pi51", "--dry-run")
    (result,) = data["results"]
    assert code == 0 and result["conflict"] and not result["applied"]
    assert statuses(result) == {"SKILL.md": "differs", "scripts/nested/run.py": "same",
                                "assets/blob.bin": "same", "notes/local.md": "extra"}
    assert tree(target) == before

    code, data = sync_json(giga, "skill", "deploy", "--from", "giga", "--to", "pi51", "--force")
    (result,) = data["results"]
    assert code == 0 and result["applied"] and not result["conflict"]
    assert tree(target) == dict(SKILL, **{"notes/local.md": b"only here\n"}), "extra files are left alone"
    backups = pi.home / "fleet-mesh" / "backups"
    assert result["backup"] and os.path.samefile(result["backup"], str(next(backups.glob("*/skill/deploy"))))
    assert tree(backups) == {next(backups.iterdir()).name + "/skill/deploy/SKILL.md": local}
    stamp = next(backups.iterdir()).name
    assert len(stamp) == 16 and stamp[8] == "T" and stamp.endswith("Z")


def test_memory_sync_and_its_index_line(online):
    giga, pi = online
    memory = giga.home / "projects" / PROJECT_A / "memory"
    memory.mkdir(parents=True)
    (memory / "rover-wiring.md").write_bytes(MEMORY)
    pi_memory = pi.home / "projects" / PROJECT_B / "memory"
    pi_memory.mkdir(parents=True)
    index = b"- [Old note](old-note.md) \xe2\x80\x94 kept"   # no trailing newline
    (pi_memory / "MEMORY.md").write_bytes(index)
    (pi.home / "projects" / "empty-project").mkdir()
    pi.set_policy(allow_sync_in=True)
    argv = ["memory", "rover-wiring.md", "--from", "giga:" + PROJECT_A]

    code, out, _ = giga.cli("sync", *argv, "--to", "pi51:no-such-project")
    assert code == 1 and "refused" in out and "no project no-such-project" in out
    assert not (pi.home / "projects" / "no-such-project").exists()

    code, out, err = giga.cli("sync", *argv, "--to", "pi51:" + PROJECT_B, "--dry-run")
    assert code == 0 and "would be added" in out, err
    assert tree(pi_memory) == {"MEMORY.md": index}

    code, out, err = giga.cli("sync", *argv, "--to", "pi51:" + PROJECT_B)
    assert code == 0 and "applied (1 new)" in out and "index line added" in out, err
    assert (pi_memory / "rover-wiring.md").read_bytes() == MEMORY
    line = "- [Rover wiring](rover-wiring.md) \u2014 which pins drive the left motor"
    assert (pi_memory / "MEMORY.md").read_bytes() == index + b"\n" + line.encode() + b"\n"

    code, data = sync_json(giga, *argv, "--to", "pi51:" + PROJECT_B)
    (result,) = data["results"]
    assert code == 0 and result["applied"] and statuses(result) == {"rover-wiring.md": "same"}
    assert (pi_memory / "MEMORY.md").read_text(encoding="utf-8").count("(rover-wiring.md)") == 1

    # A project with no memory directory yet gets one, and a new index. The
    # file may be named without its extension.
    code, _, err = giga.cli("sync", "memory", "rover-wiring", "--from", "giga:" + PROJECT_A,
                            "--to", "pi51:empty-project")
    assert code == 0, err
    assert tree(pi.home / "projects" / "empty-project" / "memory") == {
        "rover-wiring.md": MEMORY, "MEMORY.md": (line + "\n").encode()}

    # A changed memory conflicts like a skill file does.
    (pi_memory / "rover-wiring.md").write_bytes(b"local edit\n")
    assert giga.cli("sync", *argv, "--to", "pi51:" + PROJECT_B)[0] == 1
    assert (pi_memory / "rover-wiring.md").read_bytes() == b"local edit\n"
    code, data = sync_json(giga, *argv, "--to", "pi51:" + PROJECT_B, "--force")
    assert code == 0 and (pi_memory / "rover-wiring.md").read_bytes() == MEMORY
    kept = os.path.join(data["results"][0]["backup"], "rover-wiring.md")
    assert open(kept, "rb").read() == b"local edit\n"
    assert PROJECT_B in data["results"][0]["backup"]

    code, _, err = giga.cli("sync", "memory", "rover-wiring.md", "--from", "giga", "--to", "pi51:x")
    assert code == 2 and "<machine>:<project>" in err


def test_to_all_and_per_target_results(online, tmp_path):
    giga, pi = online
    make_skill(giga)
    pi.set_policy(allow_sync_in=True)
    ghost = Machine(tmp_path, giga.hub, "ghost", mailbox=False)   # enrolled, never online

    code, data = sync_json(giga, "skill", "deploy", "--from", "giga", "--to", "all")
    assert code == 0 and [r["machine"] for r in data["results"]] == ["pi51"], "all skips the source"
    assert data["results"][0]["applied"] and not (giga.home / "fleet-mesh" / "backups").exists()

    # An offline target is its own failed entry; the other target still applies.
    code, data = sync_json(giga, "skill", "deploy", "--from", "giga", "--to", "ghost,pi51")
    by_name = {r["machine"]: r for r in data["results"]}
    assert code == 1 and by_name["pi51"]["applied"]
    assert not by_name["ghost"]["ok"] and "offline" in by_name["ghost"]["error"]

    code, _, err = giga.cli("sync", "skill", "deploy", "--from", "giga", "--to", "nowhere")
    assert code == 2 and "no machine named 'nowhere'" in err          # 404
    code, _, err = giga.cli("sync", "skill", "deploy", "--from", "ghost", "--to", "pi51")
    assert code == 2 and "ghost is offline" in err                     # 409
    code, _, err = giga.cli("sync", "skill", "deploy", "--from", "giga", "--to", "giga")
    assert code == 2 and "itself" in err
    code, _, err = giga.cli("sync", "skill", "absent", "--from", "giga", "--to", "pi51")
    assert code == 2 and "no skill named absent" in err
    assert ghost.name == "ghost"


def rpc(machine, method, **params):
    machine.use()
    return agent_mod.handle({"kind": "rpc", "method": method, "params": params})


def test_malicious_import_payloads_write_nothing(fleet, tmp_path):
    giga, pi = fleet
    pi.set_policy(allow_sync_in=True)
    (pi.home / "skills" / "real").mkdir(parents=True)
    (pi.home / "skills" / "real" / "SKILL.md").write_bytes(b"mine\n")
    (pi.home / "skills" / "real" / "afile").write_bytes(b"a file, not a directory\n")
    (pi.home / "projects" / PROJECT_B / "memory").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    before = tree(tmp_path)

    def skill(name="real", files=None, **more):
        files = [entry("SKILL.md")] if files is None else files
        return rpc(pi, "sync_import", kind="skill", name=name, files=files, **more)

    def memory(name="note.md", project=PROJECT_B, files=None):
        return rpc(pi, "sync_import", kind="memory", name=name, project=project,
                   files=files if files is not None else [entry(name)], title="t", description="d")

    absolute = str(outside / "x.txt")
    bad_paths = ["../x", "../../evil/x", "a/../../x", "a/../b", "./x", "/etc/x", absolute,
                 absolute.replace("\\", "/"), "C:/x", "C:x", "..\\x", "a\\..\\..\\x", "\\\\host\\share\\x",
                 "", "a//b", "a/", "x.txt:stream", ".. /x", "a/.../x", ".git/hooks/pre-commit",
                 "afile/x", "nul\x00.md", "CON", "sub/nul.txt"]
    attempts = [skill(files=[entry("ok.md"), entry(path)]) for path in bad_paths]
    attempts += [skill(name=name) for name in
                 ["../../evil", "..", ".", "", ".hidden", "a/b", "a\\b", "C:evil", "real ", None, 7]]
    attempts += [
        skill(files=[entry("ok.md", sha="0" * 64)]),
        skill(files=[{"path": "ok.md", "b64": "not base64!", "sha256": "0" * 64}]),
        skill(files=[entry("dup.md"), entry("dup.md")]),
        skill(files=[entry("d"), entry("d/inner.md")]),
        skill(files=[]),
        skill(files="SKILL.md"),
        skill(files=[entry("f%d.md" % i) for i in range(201)]),
        rpc(pi, "sync_import", kind="settings", name="real", files=[entry("x")]),
        memory(project="../../.."),
        memory(project=".."),
        memory(project="no-such-project"),
        memory(project=""),
        memory(name="../note.md"),
        memory(name="note.txt"),
        memory(name="MEMORY.md"),
        memory(files=[entry("other.md")]),
        memory(files=[entry("note.md"), entry("second.md")]),
        memory(files=[entry("sub/note.md")]),
    ]
    for answer in attempts:
        assert answer["ok"] is False, answer
        assert "Error:" not in answer["error"], "refused on purpose, not by crashing: %r" % answer
    assert tree(tmp_path) == before

    # A link inside the destination that leads out of it is not followed.
    link = pi.home / "skills" / "real" / "link"
    if link_dir(outside, link):
        answer = skill(files=[entry("link/x.txt")])
        assert answer["ok"] is False and "outside" in answer["error"]
        assert list(outside.iterdir()) == []
        unlink_dir(link)

    # The same handler does accept an honest payload.
    answer = skill(files=[entry("SKILL.md", b"mine\n"), entry("sub/new.md", b"new\n")], dry_run=True)
    assert answer["ok"] and statuses(answer["result"]) == {
        "SKILL.md": "same", "sub/new.md": "new", "afile": "extra"}
    assert not (pi.home / "skills" / "real" / "sub").exists()
    pi.set_policy(allow_sync_in=False)
    assert "allow_sync_in" in skill()["error"]
    assert giga.name == "giga"


def test_export_limits_and_policy(fleet, tmp_path):
    giga, _ = fleet
    make_skill(giga)
    answer = rpc(giga, "sync_export", kind="skill", name="deploy")
    assert answer["ok"]
    got = {f["path"]: base64.b64decode(f["b64"]) for f in answer["result"]["files"]}
    assert got == SKILL
    assert all(hashlib.sha256(got[f["path"]]).hexdigest() == f["sha256"] for f in answer["result"]["files"])

    make_skill(giga, "many", {"f%03d.txt" % i: b"x" for i in range(201)})
    assert "at most 200" in rpc(giga, "sync_export", kind="skill", name="many")["error"]
    make_skill(giga, "big", {"a.bin": b"\0" * (1024 * 1024), "b.bin": b"\0" * (1024 * 1024 + 1)})
    assert "larger than 2 MB" in rpc(giga, "sync_export", kind="skill", name="big")["error"]

    for name in ("../../projects", "..", "deploy/scripts", "absent"):
        assert rpc(giga, "sync_export", kind="skill", name=name)["ok"] is False
    assert rpc(giga, "sync_export", kind="memory", name="../x.md", project=PROJECT_A)["ok"] is False
    assert rpc(giga, "sync_export", kind="memory", name="x.md", project="..")["ok"] is False

    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "key.txt").write_bytes(b"do not export")
    root = giga.home / "skills" / "deploy"
    linked = link_dir(secret, root / "linked")
    try:
        os.symlink(str(secret / "key.txt"), str(root / "key.txt"))
    except (OSError, NotImplementedError):
        pass
    answer = rpc(giga, "sync_export", kind="skill", name="deploy")
    assert sorted(f["path"] for f in answer["result"]["files"]) == sorted(SKILL)
    if linked:
        unlink_dir(root / "linked")

    memory = giga.home / "projects" / PROJECT_A / "memory"
    memory.mkdir(parents=True)
    (memory / "plain.md").write_bytes(b"no frontmatter here\n")
    result = rpc(giga, "sync_export", kind="memory", name="plain.md", project=PROJECT_A)["result"]
    assert result["title"] == "plain" and result["description"] == ""

    giga.set_policy(allow_search=False)
    assert "policy" in rpc(giga, "sync_export", kind="skill", name="deploy")["error"]


def test_a_linked_skill_is_exported_but_never_imported_into(online, tmp_path):
    """skills/<name> may be a link into another tree (~/.agents/skills)."""
    giga, pi = online
    pi.set_policy(allow_sync_in=True)

    # Source: the skill lives elsewhere and is linked in. A link inside it that
    # leads out of the resolved root is still not followed.
    store = tmp_path / "giga" / ".agents" / "skills" / "shared"
    for rel, data in SKILL.items():
        (store / rel).parent.mkdir(parents=True, exist_ok=True)
        (store / rel).write_bytes(data)
    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "key.txt").write_bytes(b"do not export")
    (giga.home / "skills").mkdir()
    source_link = giga.home / "skills" / "shared"
    if not link_dir(store, source_link):
        pytest.skip("this machine can create neither symlinks nor junctions")
    assert link_dir(secret, store / "leak")
    links = [store / "leak", source_link]
    try:
        answer = rpc(giga, "sync_export", kind="skill", name="shared")
        assert answer["ok"], answer
        assert {f["path"]: base64.b64decode(f["b64"]) for f in answer["result"]["files"]} == SKILL

        code, out, err = giga.cli("sync", "skill", "shared", "--from", "giga", "--to", "pi51")
        assert code == 0 and "pi51: applied (3 new)" in out, err
        assert tree(pi.home / "skills" / "shared") == SKILL, "arrives as a real directory"

        # Target: its copy of the skill is a link. Nothing is written through
        # it and the link is not replaced, with or without --force.
        make_skill(giga, "linked", {"SKILL.md": b"from giga\n", "new.md": b"new\n"})
        elsewhere = tmp_path / "pi51" / ".agents" / "skills" / "linked"
        elsewhere.mkdir(parents=True)
        (elsewhere / "SKILL.md").write_bytes(b"theirs\n")
        target_link = pi.home / "skills" / "linked"
        assert link_dir(elsewhere, target_link)
        links.append(target_link)
        for extra in ([], ["--force"], ["--dry-run"]):
            code, out, _ = giga.cli("sync", "skill", "linked", "--from", "giga", "--to", "pi51", *extra)
            assert code == 1 and "pi51: refused" in out and "is a link" in out
        answer = rpc(pi, "sync_import", kind="skill", name="linked", force=True,
                     files=[entry("SKILL.md", b"from giga\n"), entry("new.md", b"new\n")])
        assert answer["ok"] is False and "is a link" in answer["error"] and "Error:" not in answer["error"]
        assert tree(elsewhere) == {"SKILL.md": b"theirs\n"}
        assert os.path.samefile(str(target_link), str(elsewhere)), "still the link it was"
        assert not (pi.home / "fleet-mesh" / "backups").exists()

        # A real directory next to it still takes a sync.
        code, _, err = giga.cli("sync", "skill", "shared", "--from", "giga", "--to", "pi51")
        assert code == 0, err
    finally:
        for link in links:
            unlink_dir(link)
