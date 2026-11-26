"""Explicit sync of one skill or one memory file between machines.

Nothing syncs on its own. `fleet sync` asks the hub to export from one
machine's agent (`sync_export`, a read, gated like search) and to import on
each target (`sync_import`, gated by `allow_sync_in`, which is off by default).

The importing agent trusts neither the hub nor the source. A payload can only
name files under one skill directory or one existing project's memory
directory, every file is checked against its hash, and nothing is written
unless the whole payload passed. A file that differs on the target is a
conflict until the caller says --force, and is copied to
`<state dir>/backups/<UTC timestamp>/` before it is replaced. Files that exist
only on the target are never touched.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import shutil
import stat
import time
from pathlib import Path

from . import config
from .rpcs import CommandError, rpc

MAX_FILES = 200
MAX_BYTES = 2 * 1024 * 1024
SKIP_DIRS = ("__pycache__", ".git")
INDEX = "MEMORY.md"
# Not valid in a file name on Windows; refused everywhere so a payload means the
# same thing on every machine. The colon also covers drive letters and NTFS
# alternate data streams.
BAD_CHARS = '/\\:*?"<>|'
# Device names on Windows, with or without an extension: opening one does not
# open a file.
DEVICES = frozenset(["CON", "PRN", "AUX", "NUL"] + ["%s%d" % (p, n) for p in ("COM", "LPT") for n in range(10)])


# --------------------------------------------------------------------------
# Names and paths
# --------------------------------------------------------------------------


def _plain(part) -> bool:
    """True for a string that is exactly one ordinary directory entry."""
    if not isinstance(part, str) or not part or part in (".", ".."):
        return False
    if any(c in BAD_CHARS or ord(c) < 32 for c in part):
        return False
    if part.split(".")[0].strip().upper() in DEVICES:
        return False
    # Windows drops trailing dots and spaces, which would turn ".. " into "..".
    return part == part.strip() and not part.endswith(".")


def _component(value, what: str) -> str:
    if not _plain(value) or value.startswith("."):
        raise CommandError("%s %r is not a plain name (one path component, no leading dot)" % (what, value))
    return value


def _memory_name(value) -> str:
    name = _component(value, "memory file")
    if not name.lower().endswith(".md"):
        raise CommandError("memory file %r must be a .md file" % name)
    if name.lower() == INDEX.lower():
        raise CommandError("%s is each project's index, not a memory file; sync the memory it lists" % INDEX)
    return name


def _parts(path) -> list:
    """Split a payload path into components, refusing anything but a plain
    relative path with forward slashes."""
    if not isinstance(path, str) or not path or path.startswith("/"):
        raise CommandError("unsafe file path %r" % (path,))
    parts = path.split("/")
    for part in parts:
        if not _plain(part) or part.lower() in SKIP_DIRS:
            raise CommandError("unsafe file path %r" % (path,))
    return parts


def _real(path) -> str:
    return os.path.normcase(os.path.realpath(str(path)))


def _is_under(path, root) -> bool:
    """Where the path really leads, after symlinks and junctions, is inside root."""
    return _real(path).startswith(_real(root).rstrip("\\/") + os.sep)


def _is_link(path) -> bool:
    """A symlink or a Windows junction (which os.path.islink does not report,
    and os.walk would follow): anything that does not resolve to its parent's
    real path plus its own name."""
    parent, name = os.path.split(os.path.abspath(str(path)))
    return os.path.islink(str(path)) or _real(path) != os.path.join(_real(parent), os.path.normcase(name))


def _is_file(path) -> bool:
    try:
        return stat.S_ISREG(os.stat(str(path)).st_mode)
    except OSError:
        return False


def _walk(root: Path) -> list:
    """Relative posix paths of the regular files under root, sorted.

    Linked directories are not entered and a linked file counts only if it
    leads back inside root, so an export never reads outside the skill and an
    import never reports on files outside it.
    """
    found = []
    for base, dirs, files in os.walk(str(root)):
        # Hidden files and directories (.env and friends) never leave the machine.
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")
                         and not _is_link(os.path.join(base, d)))
        for name in sorted(files):
            if name.startswith("."):
                continue
            full = os.path.join(base, name)
            if not _is_file(full) or not _is_under(full, root):
                continue
            found.append(Path(full).relative_to(root).as_posix())
    return sorted(found)


def _entry(rel: str, data: bytes) -> dict:
    return {"path": rel, "b64": base64.b64encode(data).decode("ascii"),
            "sha256": hashlib.sha256(data).hexdigest()}


def _kind(params: dict) -> str:
    kind = params.get("kind")
    if kind not in ("skill", "memory"):
        raise CommandError("kind must be skill or memory")
    return kind


# --------------------------------------------------------------------------
# Export
# --------------------------------------------------------------------------


def _one_line(text, limit: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _frontmatter(raw: bytes) -> dict:
    """`name:` and `description:` from a leading `---` block, if there is one."""
    lines = raw.decode("utf-8", "replace").lstrip("﻿").splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    found = {}
    for line in lines[1:]:
        if line.strip() == "---":
            return found
        key, sep, value = line.partition(":")
        if sep and key in ("name", "description"):
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            if value not in (">", "|", ">-", "|-"):
                found[key] = value
    return {}


@rpc("sync_export")
def _export(params: dict) -> dict:
    if not config.policy()["allow_search"]:
        raise CommandError("this machine's policy does not allow reading its skills or memory")
    kind = _kind(params)

    if kind == "memory":
        name = _memory_name(params.get("name"))
        project = _component(params.get("project"), "project")
        memory = config.claude_home() / "projects" / project / "memory"
        path = memory / name
        if not _is_file(path) or not _is_under(path, memory):
            raise CommandError("no memory file %s in project %s on this machine" % (name, project))
        data = path.read_bytes()
        if len(data) > MAX_BYTES:
            raise CommandError("%s is larger than %d MB" % (name, MAX_BYTES // (1024 * 1024)))
        meta = _frontmatter(data)
        return {"kind": kind, "name": name, "project": project, "files": [_entry(name, data)],
                "title": _one_line(meta.get("name") or Path(name).stem, 120),
                "description": _one_line(meta.get("description"), 200)}

    name = _component(params.get("name"), "skill")
    root = config.claude_home() / "skills" / name
    if not root.is_dir():
        raise CommandError("no skill named %s on this machine" % name)
    # An entry directly under skills/ that is a link is trusted as that skill's
    # root: the machine's owner put it there (a skill kept in a checkout, or
    # shared from ~/.agents/skills). It is resolved once; links deeper inside
    # that lead out of the resolved root are still not followed.
    root = Path(os.path.realpath(str(root)))
    rels = _walk(root)
    if len(rels) > MAX_FILES:
        raise CommandError("skill %s has %d files; sync carries at most %d" % (name, len(rels), MAX_FILES))
    files, total = [], 0
    for rel in rels:
        data = root.joinpath(*rel.split("/")).read_bytes()
        total += len(data)
        if total > MAX_BYTES:
            raise CommandError("skill %s is larger than %d MB; sync will not carry it"
                               % (name, MAX_BYTES // (1024 * 1024)))
        files.append(_entry(rel, data))
    if not files:
        raise CommandError("skill %s has no files" % name)
    return {"kind": kind, "name": name, "files": files, "bytes": total}


# --------------------------------------------------------------------------
# Import
# --------------------------------------------------------------------------


def _decode(files, dest: Path) -> list:
    """Check the whole payload and return [(relative path, target, bytes)].

    Raises before anything is written: one bad entry refuses the lot.
    """
    if not isinstance(files, list) or not files:
        raise CommandError("nothing to import")
    if len(files) > MAX_FILES:
        raise CommandError("too many files (%d); sync carries at most %d" % (len(files), MAX_FILES))
    incoming, seen, parents, total = [], set(), set(), 0
    for item in files:
        if not isinstance(item, dict):
            raise CommandError("malformed file entry")
        parts = _parts(item.get("path"))
        rel = "/".join(parts)
        try:
            data = base64.b64decode(str(item.get("b64") or "").encode("ascii"), validate=True)
        except (ValueError, binascii.Error):
            raise CommandError("%s: content is not valid base64" % rel)
        if hashlib.sha256(data).hexdigest() != str(item.get("sha256") or "").lower():
            raise CommandError("%s: sha256 does not match its content" % rel)
        total += len(data)
        if total > MAX_BYTES:
            raise CommandError("payload is larger than %d MB" % (MAX_BYTES // (1024 * 1024)))
        key = os.path.normcase(rel)
        if key in seen:
            raise CommandError("%s appears twice" % rel)
        seen.add(key)
        for depth in range(1, len(parts)):
            parents.add(os.path.normcase("/".join(parts[:depth])))
            between = dest.joinpath(*parts[:depth])
            if between.exists() and not between.is_dir():
                raise CommandError("%s: %s is a file on this machine, not a directory"
                                   % (rel, "/".join(parts[:depth])))
        target = dest.joinpath(*parts)
        if not _is_under(target, dest):
            raise CommandError("%s would be written outside %s" % (rel, dest))
        if target.exists() and not _is_file(target):
            raise CommandError("%s exists on this machine and is not a regular file" % rel)
        incoming.append((rel, target, data))
    if seen & parents:
        raise CommandError("payload uses %s as both a file and a directory" % sorted(seen & parents)[0])
    return incoming


def _status(target: Path, data: bytes) -> str:
    if not target.exists():
        return "new"
    return "same" if target.read_bytes() == data else "differs"


def _backup_root(kind: str, label: str) -> Path:
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    base, attempt = config.state_dir() / "backups", 1
    while True:
        # Two syncs of the same thing within one second must not share a
        # directory: the second would overwrite the first one's originals.
        root = base / (stamp if attempt == 1 else "%s-%d" % (stamp, attempt)) / kind / label
        if not root.exists():
            return root
        attempt += 1


def _index_line(name: str, title, description) -> str:
    # Squeezed onto one line and stripped of brackets: the text comes from
    # another machine and must not be able to add lines or links of its own.
    title = _one_line(title, 120).replace("[", "(").replace("]", ")") or Path(name).stem
    description = _one_line(description, 200)
    line = "- [%s](%s)" % (title, name)
    return "%s — %s" % (line, description) if description else line


def _indexed(index: Path, name: str) -> bool:
    try:
        text = index.read_bytes()
    except OSError:
        return False
    return any(("](%s%s)" % (prefix, name)).encode("utf-8") in text for prefix in ("", "./"))


def _add_index_line(index: Path, line: str) -> None:
    try:
        existing = index.read_bytes()
    except OSError:
        existing = b""
    newline = b"\r\n" if b"\r\n" in existing else b"\n"
    if existing and not existing.endswith(b"\n"):
        existing += newline
    config.atomic_write(index, existing + line.encode("utf-8") + newline)


@rpc("sync_import")
def _import(params: dict) -> dict:
    if not config.policy()["allow_sync_in"]:
        raise CommandError(
            'this machine does not accept syncs: its owner must set "allow_sync_in": true in %s'
            % (config.state_dir() / "policy.json"))
    kind = _kind(params)
    home = config.claude_home()
    if kind == "memory":
        name = _memory_name(params.get("name"))
        label = _component(params.get("project"), "project")
        project_dir = home / "projects" / label
        if not project_dir.is_dir():
            raise CommandError("no project %s on this machine (sync does not create projects)" % label)
        dest = project_dir / "memory"
    else:
        name = label = _component(params.get("name"), "skill")
        dest = home / "skills" / name
        # Export reads through a linked skill; import never writes through
        # one. The files live in some other tree this machine's owner manages,
        # and replacing the link would silently fork the skill. Not even with
        # force.
        if _is_link(dest):
            raise CommandError(
                "skill %s on this machine is a link to %s; sync will not write through a link or replace it. "
                "Update the skill where it lives, or remove the link first."
                % (name, os.path.realpath(str(dest))))
    if dest.exists() and not dest.is_dir():
        raise CommandError("%s exists on this machine and is not a directory" % dest)

    incoming = _decode(params.get("files"), dest)
    if kind == "memory" and [rel for rel, _, _ in incoming] != [name]:
        raise CommandError("a memory sync carries exactly the one file it names")

    changes = [{"path": rel, "status": _status(target, data)} for rel, target, data in incoming]
    if kind == "skill" and dest.is_dir():
        carried = set(os.path.normcase(rel) for rel, _, _ in incoming)
        changes.extend({"path": rel, "status": "extra"} for rel in _walk(dest)
                       if os.path.normcase(rel) not in carried)
    result = {"applied": False, "conflict": False, "changes": changes, "backup": None}
    index = dest / INDEX
    if kind == "memory":
        result["index"] = "present" if _indexed(index, name) else "add"

    differs = any(c["status"] == "differs" for c in changes)
    force = bool(params.get("force"))
    if params.get("dry_run"):
        result["dry_run"] = True
        result["conflict"] = differs and not force
        return result
    if differs and not force:
        result["conflict"] = True
        return result

    backup = None

    def keep(path: Path, rel: str) -> None:
        nonlocal backup
        if backup is None:
            backup = _backup_root(kind, label)
        copy = backup.joinpath(*rel.split("/"))
        copy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(str(path), str(copy))

    for (rel, target, data), change in zip(incoming, changes):
        if change["status"] == "same":
            continue
        if change["status"] == "differs":
            keep(target, rel)
        config.atomic_write(target, data)
    if result.get("index") == "add":
        if index.exists():
            keep(index, INDEX)
        _add_index_line(index, _index_line(name, params.get("title"), params.get("description")))
    result["applied"] = True
    result["backup"] = str(backup) if backup is not None else None
    return result


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def _machine_project(spec: str, flag: str) -> tuple:
    from .cli import UserError
    # The first colon: project names are mangled paths, which never contain one.
    machine, sep, project = (spec or "").partition(":")
    machine, project = machine.strip().lower(), project.strip()
    if not sep or not machine or not project:
        raise UserError("%s must be <machine>:<project>, where <project> is the directory name under "
                        "~/.claude/projects (e.g. giga:C--Users-me-work)" % flag)
    return machine, project


def _print_result(r: dict, dry_run: bool) -> bool:
    """Print one target's outcome. True if it counts as a success."""
    from .cli import _table
    changes = r.get("changes") or []
    count = {}
    for c in changes:
        count[c["status"]] = count.get(c["status"], 0) + 1
    summary = ", ".join("%d %s" % (count[s], s) for s in ("new", "differs", "same", "extra") if s in count)
    if not r.get("ok"):
        outcome, good = "refused - %s" % (r.get("error") or "no reason given"), False
    elif dry_run:
        outcome = "dry run, nothing written (%s)" % summary
        if r.get("conflict"):
            outcome += "; would conflict without --force"
        good = True
    elif r.get("applied"):
        outcome, good = "applied (%s)" % summary, True
    else:
        outcome = ("CONFLICT, nothing written (%s). Re-run with --force to overwrite; "
                   "the files it replaces are backed up first." % summary)
        good = False
    print("%s: %s" % (r.get("machine"), outcome))
    shown = [[c["path"], c["status"]] for c in changes if c["status"] != "same"]
    if shown and r.get("ok"):
        print("\n".join("  " + line for line in _table(["FILE", "STATUS"], shown).splitlines()))
    if r.get("index") == "add" and r.get("ok") and (dry_run or r.get("applied")):
        print("  %s: index line %s" % (INDEX, "added" if r.get("applied") else "would be added"))
    if r.get("backup"):
        print("  replaced files kept in %s" % r["backup"])
    return good


def _run(args, body: dict) -> int:
    cfg = config.load_config()
    body.update(force=bool(args.force), dry_run=bool(args.dry_run))
    # The hub allows the source 30 s and each target 60 s.
    data = config.request(cfg, "POST", "/api/sync", body, timeout=120)
    results = data.get("results") or []
    if args.json:
        print(json.dumps(data, indent=2))
        good = [r.get("ok") and (args.dry_run or r.get("applied")) for r in results]
    else:
        good = [_print_result(r, args.dry_run) for r in results]
    return 0 if good and all(good) else 1


def cmd_sync_skill(args) -> int:
    from .cli import UserError
    source = args.source.strip().lower()
    if args.to.strip().lower() == "all":
        to = "all"
    else:
        to = [m.strip().lower() for m in args.to.split(",") if m.strip()]
        if not to:
            raise UserError("--to needs a machine, a comma-separated list of machines, or all")
    if not source:
        raise UserError("--from needs a machine name")
    return _run(args, {"kind": "skill", "name": args.name, "from_machine": source, "to": to})


def cmd_sync_memory(args) -> int:
    source, from_project = _machine_project(args.source, "--from")
    target, to_project = _machine_project(args.to, "--to")
    name = args.file if args.file.lower().endswith(".md") else args.file + ".md"
    return _run(args, {"kind": "memory", "name": name, "from_machine": source, "from_project": from_project,
                       "to": [target], "to_project": to_project})


def register_cli(sub) -> None:
    """Add this feature's subcommands to the `fleet` argument parser."""
    p = sub.add_parser("sync", help="copy a skill or a memory file from one machine to others")
    p.set_defaults(func=lambda args: (p.print_help(), 2)[1])
    kinds = p.add_subparsers(dest="sync_kind")

    s = kinds.add_parser("skill", help="copy ~/.claude/skills/<name> to other machines")
    s.add_argument("name")
    s.add_argument("--from", dest="source", required=True, metavar="MACHINE")
    s.add_argument("--to", required=True, metavar="MACHINE[,MACHINE...]|all")
    s.set_defaults(func=cmd_sync_skill)

    m = kinds.add_parser("memory", help="copy one memory file into a project on another machine")
    m.add_argument("file", help="the memory file's name, e.g. deploy-notes.md")
    m.add_argument("--from", dest="source", required=True, metavar="MACHINE:PROJECT")
    m.add_argument("--to", required=True, metavar="MACHINE:PROJECT")
    m.set_defaults(func=cmd_sync_memory)

    for cmd in (s, m):
        cmd.add_argument("--dry-run", action="store_true", help="show what would change, write nothing")
        cmd.add_argument("--force", action="store_true",
                         help="overwrite files that differ on the target (they are backed up first)")
        cmd.add_argument("--json", action="store_true")
