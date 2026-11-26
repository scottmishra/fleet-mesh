"""Memory and skills: the reported inventory, fleet-wide search, guarded read."""

import json
import os
import time

import pytest

from conftest import Machine
from fleetmesh import config, inventory
from fleetmesh.rpcs import CommandError

SECRET = "hunter2-do-not-leak"


def memory(machine, project, name, text):
    path = machine.home / "projects" / project / "memory" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))   # bytes: no CRLF translation on Windows
    return path


def skill(machine, name, text, **extra):
    root = machine.home / "skills" / name
    root.mkdir(parents=True, exist_ok=True)
    (root / "SKILL.md").write_bytes(text.encode("utf-8"))
    for rel, content in extra.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content.encode("utf-8"))


def api(machine, path):
    return config.request(machine.cfg, "GET", path, timeout=30)


@pytest.fixture()
def stocked(fleet):
    """Both machines hold memory and skills, and both real agents are answering."""
    giga, pi = fleet
    memory(giga, "C--work-rover", "MEMORY.md", "- [Rover](rover-wheels.md) - teleport index line\n")
    memory(giga, "C--work-rover", "rover-wheels.md",
           "---\nname: Rover wheel calibration\n"
           "description: \"Encoder ticks per metre for the trike\"\n"
           "metadata:\n  node_type: memory\n  type: project\n---\n\n"
           "The left encoder reads 3 percent high.\nTeleport tunnels drop when the firewall reloads.\n")
    memory(giga, "C--work-rover", "plain.md", "No frontmatter here, only a note about soldering.\n")
    memory(giga, "C--work-other", "prefs.md",
           "---\nname: Commit style\ndescription: the user wants short commit subjects\ntype: feedback\n---\n"
           "Keep subjects under 60 characters.\n")
    skill(giga, "deploy-pi",
          "---\nname: deploy-pi\ndescription: >\n  Deploy a service to a Raspberry Pi\n  over Teleport.\n---\n"
          "# Deploy\nUse tsh scp, then restart the unit.\n",
          **{"scripts/run.sh": "#!/bin/sh\necho deploying\n"})
    memory(pi, "-home-pi-rover", "teleport-node.md",
           "---\nname: Teleport node notes\ndescription: How this Pi joins the cluster\n"
           "metadata:\n  type: reference\n---\n"
           "The teleport agent runs as a systemd unit.\n")
    skill(pi, "gpio", "---\nname: gpio-pins\ndescription: Pin map for the motor hat\n---\nBCM numbering.\n")
    (pi.home / "secret.txt").write_text(SECRET)
    giga.start_agent()
    pi.start_agent()
    # The fixture's own report came before these files; wait for each agent's.
    deadline = time.time() + 20
    while time.time() < deadline:
        counts = {m["name"]: len(m["memory"]) for m in api(giga, "/api/inventory")["machines"]}
        if counts.get("giga") and counts.get("pi51"):
            return giga, pi
        time.sleep(0.2)
    raise RuntimeError("inventory did not reach the hub: %r" % counts)


# --------------------------------------------------------------------------
# Parsing and path checks, no hub
# --------------------------------------------------------------------------


def test_frontmatter_by_hand():
    fields, body = inventory.parse_frontmatter(
        "---\nname: 'Quoted name'\ndescription: Use when: a colon appears\n"
        "metadata:\n  note: |\n    folded\n    text\n  type: user\n---\nbody line\n")
    assert fields["name"] == "Quoted name"
    assert fields["description"] == "Use when: a colon appears"
    assert fields["metadata.type"] == "user" and fields["metadata.note"] == "folded text"
    assert body == "body line"
    crlf = inventory.parse_frontmatter("---\r\nname: Windows file\r\nmetadata:\r\n  type: user\r\n---\r\nbody\r\n")
    assert crlf[0] == {"name": "Windows file", "metadata.type": "user"}
    assert inventory.parse_frontmatter("just text\n") == ({}, "just text\n")
    assert inventory.parse_frontmatter("---\nname: never closed\n")[0] == {}


def test_scan_caps_and_cache(fleet):
    giga, pi = fleet
    giga.use()
    for n in range(inventory.MAX_LISTED + 5):
        memory(giga, "bulk", "note-%04d.md" % n, "---\ndescription: %s\n---\n" % ("x" * 400))
    found = inventory.scan()
    assert len(found["memory"]) == inventory.MAX_LISTED
    assert len(found["memory"][0]["description"]) == inventory.MAX_DESCRIPTION
    assert found["memory"][0]["name"] == "note-0000", "the file name stands in for a missing name"

    inventory._cache.clear()
    first = inventory.report_extra()["inventory"]
    memory(giga, "late", "later.md", "added after the scan\n")
    assert inventory.report_extra()["inventory"] is first, "cached for five minutes"
    pi.use()
    assert inventory.report_extra()["inventory"]["memory"] == [], "the cache is per Claude home"


def test_resolve_refuses_everything_outside(fleet):
    giga, pi = fleet
    memory(pi, "proj", "note.md", "hello\n")
    skill(pi, "gpio", "body\n", **{"ref/pins.md": "pins\n"})
    (pi.home / "secret.txt").write_text(SECRET)
    pi.use()
    assert inventory.resolve("memory/proj/note.md").endswith("note.md")
    assert inventory.resolve("skills/gpio/ref/pins.md").endswith("pins.md")
    for bad in ("memory/../../secret.txt", "memory/proj/../../../secret.txt", "skills/../secret.txt",
                "skills/gpio/../../secret.txt", "skills\\..\\secret.txt", "skills/gpio/..\\..\\secret.txt",
                str(pi.home / "secret.txt"), (pi.home / "secret.txt").as_posix(), "/etc/passwd",
                "C:/Windows/win.ini", "secret.txt", "sessions/x.json", "projects/proj/memory/note.md",
                "memory/proj/sub/note.md", "memory/proj/note.txt", "skills/gpio", "skills/gpio/.. /x",
                "skills//SKILL.md", "skills/gpio/SKILL.md:stream", "", None, 7):
        with pytest.raises(CommandError):
            inventory.resolve(bad)


def _link_dir(link, target) -> bool:
    try:
        os.symlink(str(target), str(link), target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        pass
    try:  # Windows without the symlink privilege: a junction needs none
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
        return True
    except (ImportError, OSError, AttributeError):
        return False


def test_links_out_of_the_tree_are_refused(fleet, tmp_path):
    giga, pi = fleet
    outside = tmp_path / "outside"
    (outside / "memory").mkdir(parents=True)
    (outside / "leak.md").write_text(SECRET)
    (outside / "memory" / "leak.md").write_text(SECRET)
    skill(pi, "gpio", "body\n")
    memory(pi, "proj", "note.md", "hello\n")
    made = [_link_dir(pi.home / "skills" / "gpio" / "inner", outside),
            _link_dir(pi.home / "projects" / "linkedproj", outside)]
    if not all(made):
        pytest.skip("cannot create directory links here")
    pi.use()
    for bad in ("skills/gpio/inner/leak.md", "memory/linkedproj/leak.md"):
        with pytest.raises(CommandError, match="resolves outside"):
            inventory.resolve(bad)
    found = inventory.scan()
    assert [s["name"] for s in found["skills"]] == ["gpio"]
    assert [m["project"] for m in found["memory"]] == ["proj"]
    assert SECRET not in json.dumps(inventory._search({"query": "hunter2", "kind": "all"}))


def test_linked_skill_directory_is_a_skill(fleet, tmp_path):
    """A skill installed as a link (the ~/.agents/skills layout) is listed,
    searched and read, and its link target is as far as a path may reach."""
    giga, pi = fleet
    store = tmp_path / "agents" / "skills"
    elsewhere = tmp_path / "elsewhere"
    for folder in (store / "shadcn" / "ref", store / "private", elsewhere):
        folder.mkdir(parents=True)
    (store / "shadcn" / "SKILL.md").write_bytes(
        b"---\nname: shadcn\ndescription: Manage shadcn components\n---\nRun the registry lookup first.\n")
    (store / "shadcn" / "ref" / "notes.md").write_bytes(b"component notes\n")
    (store / "private" / "secret.txt").write_text(SECRET)
    (elsewhere / "secret.txt").write_text(SECRET)
    (pi.home / "skills").mkdir()
    if not (_link_dir(pi.home / "skills" / "shadcn", store / "shadcn")
            and _link_dir(store / "shadcn" / "escape", elsewhere)):
        pytest.skip("cannot create directory links here")
    giga.start_agent()
    pi.start_agent()
    deadline = time.time() + 20
    listed = []
    while time.time() < deadline and not listed:
        listed = [m for m in api(giga, "/api/inventory?machine=pi51")["machines"]][0]["skills"]
        time.sleep(0.2)
    assert listed == [{"name": "shadcn", "description": "Manage shadcn components", "dir": "shadcn"}]

    code, out, err = giga.cli("search", "registry", "lookup", "--machine", "pi51")
    assert code == 0, err
    assert "pi51  skills/shadcn/SKILL.md  shadcn" in out
    code, out, err = giga.cli("read", "pi51", "skills/shadcn/SKILL.md")
    assert code == 0 and out.endswith("Run the registry lookup first.\n")
    code, out, err = giga.cli("read", "pi51", "skills/shadcn/ref/notes.md")
    assert code == 0 and out == "component notes\n"

    for bad in ("skills/shadcn/escape/secret.txt",          # a link inside the skill that leaves it
                "skills/shadcn/../private/secret.txt",      # the link target's neighbour
                (store / "private" / "secret.txt").as_posix(),
                str(elsewhere / "secret.txt")):
        code, out, err = giga.cli("read", "pi51", bad)
        assert code != 0 and "pi51: refused" in err, (bad, err)
        assert out == "" and SECRET not in err
    pi.use()
    with pytest.raises(CommandError, match="resolves outside this machine's skill directory"):
        inventory.resolve("skills/shadcn/escape/secret.txt")


# --------------------------------------------------------------------------
# Through the hub, answered by real agents
# --------------------------------------------------------------------------


def test_inventory_reaches_the_hub(stocked):
    giga, pi = stocked
    machines = {m["name"]: m for m in api(pi, "/api/inventory")["machines"]}
    mem = {m["file"]: m for m in machines["giga"]["memory"]}
    assert set(mem) == {"rover-wheels.md", "plain.md", "prefs.md"}, "MEMORY.md is the index, not a memory"
    assert mem["rover-wheels.md"] == {
        "project": "C--work-rover", "file": "rover-wheels.md", "name": "Rover wheel calibration",
        "description": "Encoder ticks per metre for the trike", "type": "project"}
    assert mem["prefs.md"]["type"] == "feedback" and mem["plain.md"]["name"] == "plain"
    assert machines["giga"]["skills"] == [{
        "name": "deploy-pi", "description": "Deploy a service to a Raspberry Pi over Teleport.",
        "dir": "deploy-pi"}]
    assert machines["pi51"]["skills"][0]["name"] == "gpio-pins"

    views = {m["name"]: m for m in api(giga, "/api/sessions")["machines"]}
    assert (views["giga"]["memory_count"], views["giga"]["skill_count"]) == (3, 1)

    code, out, err = giga.cli("inventory")
    assert code == 0, err
    assert "memory/C--work-rover/rover-wheels.md" in out and "skills/gpio/SKILL.md" in out
    assert "Teleport node notes" in out and "reference" in out
    code, out, _ = giga.cli("inventory", "--machine", "pi51", "--kind", "skills")
    assert "gpio-pins" in out and "Teleport node notes" not in out and "deploy-pi" not in out
    code, out, _ = giga.cli("inventory", "--json", "--machine", "giga", "--kind", "memory")
    listed = json.loads(out)
    assert [m["name"] for m in listed] == ["giga"] and len(listed[0]["memory"]) == 3
    assert listed[0]["skills"] == []
    assert giga.cli("inventory", "--machine", "nosuch")[0] == 2


def test_search_across_machines(stocked):
    giga, pi = stocked
    code, out, err = giga.cli("search", "TELEPORT", "--json")
    assert code == 0, err
    data = json.loads(out)
    assert data["errors"] == []
    found = {(r["machine"], r["path"]) for r in data["results"]}
    assert found == {("giga", "memory/C--work-rover/rover-wheels.md"),
                     ("giga", "skills/deploy-pi/SKILL.md"),
                     ("pi51", "memory/-home-pi-rover/teleport-node.md")}
    by_path = {r["path"]: r for r in data["results"]}
    wheels = by_path["memory/C--work-rover/rover-wheels.md"]
    assert wheels["kind"] == "memory" and wheels["project"] == "C--work-rover"
    assert wheels["name"] == "Rover wheel calibration"
    assert "Teleport tunnels drop" in wheels["snippet"] and "\n" not in wheels["snippet"]
    deploy = by_path["skills/deploy-pi/SKILL.md"]
    assert deploy["kind"] == "skills" and "project" not in deploy

    code, out, _ = giga.cli("search", "teleport", "--kind", "skills")
    assert "skills/deploy-pi/SKILL.md" in out and "memory/" not in out
    code, out, _ = giga.cli("search", "teleport", "--kind", "memory")
    assert "rover-wheels.md" in out and "teleport-node.md" in out and "skills/" not in out
    code, out, _ = giga.cli("search", "teleport", "--machine", "pi51")
    assert "pi51  memory/-home-pi-rover/teleport-node.md  Teleport node notes" in out
    assert "giga" not in out
    assert "systemd unit" in out, "the snippet is printed under the hit"

    code, out, _ = pi.cli("search", "zzz-nothing-has-this")
    assert code == 0 and "(no matches)" in out


def test_search_needs_every_term(stocked):
    giga, pi = stocked
    code, out, _ = giga.cli("search", "teleport", "firewall", "--json")
    assert [r["path"] for r in json.loads(out)["results"]] == ["memory/C--work-rover/rover-wheels.md"]
    code, out, _ = giga.cli("search", "teleport soldering", "--json")
    assert json.loads(out)["results"] == []
    # One term only in the description, the other only in the body.
    code, out, _ = giga.cli("search", "trike", "Encoder", "--json")
    assert [r["name"] for r in json.loads(out)["results"]] == ["Rover wheel calibration"]
    # A skill's other files are not searched, only SKILL.md.
    code, out, _ = giga.cli("search", "deploying", "--json")
    assert json.loads(out)["results"] == []
    # The index file is not a memory.
    assert json.loads(giga.cli("search", "index line", "--json")[1])["results"] == []


def test_read_returns_content(stocked):
    giga, pi = stocked
    code, out, err = giga.cli("read", "pi51", "memory/-home-pi-rover/teleport-node.md")
    assert code == 0, err
    assert out.startswith("---\nname: Teleport node notes") and "systemd unit" in out
    code, out, err = pi.cli("read", "giga", "skills/deploy-pi/scripts/run.sh")
    assert code == 0 and out == "#!/bin/sh\necho deploying\n"

    big = memory(giga, "C--work-rover", "big.md", "é" * 40000)   # 80 KB of two-byte characters
    with open(str(big), "ab") as fh:
        fh.write(b"tail")
    data = api(pi, "/api/read?machine=giga&path=memory/C--work-rover/big.md")
    assert data["truncated"] is True and data["machine"] == "giga"
    assert data["content"] == "é" * 32768, "cut at 64 KB on a character boundary"
    code, out, err = pi.cli("read", "giga", "memory/C--work-rover/big.md")
    assert code == 0 and "truncated" in err

    (giga.home / "skills" / "deploy-pi" / "latin1.txt").write_bytes(b"caf\xe9 ok")
    data = api(pi, "/api/read?machine=giga&path=skills/deploy-pi/latin1.txt")
    assert data == {"path": "skills/deploy-pi/latin1.txt", "content": "caf\ufffd ok",
                    "truncated": False, "machine": "giga"}


def test_read_refuses_traversal(stocked):
    giga, pi = stocked
    session_log = "%s.jsonl" % pi.session_ids["rover"]
    for bad in ("memory/../../settings.json",
                "memory/../../secret.txt",
                "skills/gpio/../../secret.txt",
                "skills\\..\\secret.txt",
                str(pi.home / "secret.txt"),
                (pi.home / "secret.txt").as_posix(),
                "secret.txt",
                "sessions/x.json",
                "memory/-home-pi-rover/../%s" % session_log,
                "projects/-home-pi-rover/memory/teleport-node.md"):
        code, out, err = giga.cli("read", "pi51", bad)
        assert code != 0, bad
        assert "pi51: refused" in err, (bad, err)
        assert out == "" and SECRET not in out + err
    with pytest.raises(config.HubError) as exc:
        api(giga, "/api/read?machine=pi51&path=memory/../../secret.txt")
    assert exc.value.status == 502 and "refused" in str(exc.value)

    code, out, err = giga.cli("read", "pi51", "memory/-home-pi-rover/missing.md")
    assert code != 0 and "no such file" in err
    code, out, err = giga.cli("read", "nosuch", "skills/gpio/SKILL.md")
    assert code == 2 and "no machine named" in err


def test_policy_can_turn_it_off(stocked):
    giga, pi = stocked
    pi.set_policy(allow_search=False)
    code, out, err = giga.cli("search", "teleport", "--json")
    assert code == 0
    data = json.loads(out)
    assert {r["machine"] for r in data["results"]} == {"giga"}
    assert [e["machine"] for e in data["errors"]] == ["pi51"]
    assert "policy does not allow" in data["errors"][0]["error"]
    code, out, err = giga.cli("search", "teleport")
    assert "rover-wheels.md" in out and "pi51: this machine's policy does not allow" in err

    code, out, err = giga.cli("read", "pi51", "memory/-home-pi-rover/teleport-node.md")
    assert code != 0 and out == "" and "policy does not allow" in err

    pi.set_policy(allow_search=True)
    assert giga.cli("read", "pi51", "memory/-home-pi-rover/teleport-node.md")[0] == 0


def test_offline_machine_is_reported(stocked, tmp_path, hub):
    giga, pi = stocked
    Machine(tmp_path, hub, "ghost")   # enrolled, but its agent has never run
    code, out, err = giga.cli("search", "teleport", "--json")
    assert code == 0
    data = json.loads(out)
    assert data["errors"] == [{"machine": "ghost", "error": "offline"}]
    assert {r["machine"] for r in data["results"]} == {"giga", "pi51"}
    assert sorted(data["machines"]) == ["giga", "pi51"]
    code, out, err = giga.cli("search", "teleport")
    assert code == 0 and "ghost: offline" in err and "teleport-node.md" in out

    code, out, err = giga.cli("search", "teleport", "--machine", "ghost")
    assert code == 1 and "(no matches)" in out and "ghost: offline" in err
    code, out, err = giga.cli("read", "ghost", "skills/gpio/SKILL.md")
    assert code == 2 and "ghost is offline" in err
    with pytest.raises(config.HubError) as exc:
        api(giga, "/api/read?machine=ghost&path=skills/gpio/SKILL.md")
    assert exc.value.status == 409
    with pytest.raises(config.HubError) as exc:
        api(giga, "/api/search?q=teleport&machine=nosuch")
    assert exc.value.status == 404
