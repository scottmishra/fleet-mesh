"""Memory and skills on this machine: what exists, search it, read one file.

Read-only. Two trees under the Claude home are visible to the fleet:

    projects/<project>/memory/*.md    id  memory/<project>/<file>
    skills/<skill>/...                id  skills/<skill>/<relative path>

Every file is addressed by that relative id and never by a filesystem path.
`resolve()` is the one place an id becomes a path: it refuses anything that is
not a plain relative id, then checks where the path really lands after links
are followed. The scan and the search go through it too, so whatever a machine
lists is something it will also let a peer read, and nothing else is.

The agent reports a cached summary (names and descriptions) with each report;
`search` and `read` are RPCs the hub runs on demand, both gated by this
machine's `allow_search` policy.
"""

from __future__ import annotations

import itertools
import json
import os
import sys
import time
from urllib.parse import urlencode

from . import config, rpcs
from .rpcs import CommandError, rpc

KINDS = ("memory", "skills", "all")
CACHE_S = 300
MAX_LISTED = 500
MAX_DESCRIPTION = 300
MAX_NAME = 120
HEAD_BYTES = 16 * 1024         # enough of a file to hold its frontmatter
SEARCH_BYTES = 512 * 1024      # how much of one file a search looks at
READ_BYTES = 64 * 1024
SEARCH_BUDGET_S = 8            # the hub gives up at 10 s, and the agent runs one command at a time
SNIPPET_BEFORE, SNIPPET_LEN = 60, 200


# --------------------------------------------------------------------------
# Ids and paths
# --------------------------------------------------------------------------


def _inside(real: str, base: str) -> bool:
    base = os.path.normcase(base).rstrip("\\/") + os.sep
    return os.path.normcase(real).startswith(base)


def resolve(path) -> str:
    """The real file an inventory id names, or CommandError.

    The roots (`projects/` and `skills/` under the Claude home) are trusted as
    configured, links and all. So is an entry directly under `skills/` that is
    a link: installers put skills there that way, and the owner chose it, so
    its target becomes that skill's root. Nothing deeper is trusted: a linked
    project or memory directory, or a link inside a skill that leaves the
    skill's root, is an escape and refused.
    """
    if not isinstance(path, str) or not path.strip():
        raise CommandError("no path (use memory/<project>/<file>.md or skills/<skill>/SKILL.md)")
    # A colon is a Windows drive letter or an NTFS stream; a backslash is a
    # separator on Windows only, so it would let one id mean two things.
    if (len(path) > 1024 or path.startswith("/") or "\\" in path or ":" in path
            or any(ord(ch) < 32 for ch in path)):
        raise CommandError("refused: %r is not a relative memory/ or skills/ path" % path[:200])
    parts = path.split("/")
    # Windows drops trailing dots and spaces, so ".. " would become "..".
    if any(not part.strip(". ") for part in parts):
        raise CommandError("refused: %r must not contain empty, '.' or '..' segments" % path[:200])

    # Dotfiles in a skill directory (.env and friends) are never served.
    if any(part.startswith(".") for part in parts):
        raise CommandError("refused: %r names a hidden file or directory" % path[:200])

    home = config.claude_home()
    if parts[0] == "memory" and len(parts) == 3 and parts[2].lower().endswith(".md"):
        base = os.path.join(os.path.realpath(str(home / "projects")), parts[1], "memory")
        target = os.path.join(base, parts[2])
    elif parts[0] == "skills" and len(parts) >= 3:
        base = os.path.realpath(str(home / "skills"))
        skill = os.path.realpath(os.path.join(base, parts[1]))
        if not _inside(skill, base):
            base = skill  # a linked skill: its files must stay inside the link's target
        target = os.path.join(skill, *parts[2:])
    else:
        raise CommandError("refused: %r is not memory/<project>/<file>.md or skills/<skill>/<file>"
                           % path[:200])
    real = os.path.realpath(target)
    if not _inside(real, base):
        raise CommandError("refused: %s resolves outside this machine's %s directory"
                           % (path, "memory" if parts[0] == "memory" else "skill"))
    if not os.path.isfile(real):
        raise CommandError("no such file on this machine: %s" % path)
    return real


def _listdir(path) -> list:
    try:
        return sorted(os.listdir(str(path)))
    except OSError:
        return []


def _memory_docs():
    root = config.claude_home() / "projects"
    for project in _listdir(root):
        for name in _listdir(root / project / "memory"):
            if not name.lower().endswith(".md") or name == "MEMORY.md":
                continue
            doc = {"kind": "memory", "project": project, "file": name, "fallback": name[:-3],
                   "path": "memory/%s/%s" % (project, name)}
            try:
                doc["real"] = resolve(doc["path"])
            except CommandError:
                continue
            yield doc


def _skill_docs():
    for skill in _listdir(config.claude_home() / "skills"):
        doc = {"kind": "skills", "dir": skill, "fallback": skill, "path": "skills/%s/SKILL.md" % skill}
        try:
            doc["real"] = resolve(doc["path"])
        except CommandError:
            continue
        yield doc


# --------------------------------------------------------------------------
# Reading and frontmatter
# --------------------------------------------------------------------------


def _read(real: str, limit: int) -> tuple:
    """(text, truncated) for the first `limit` bytes of a file."""
    with open(real, "rb") as fh:
        raw = fh.read(limit + 1)
    truncated = len(raw) > limit
    if truncated:
        raw = raw[:limit]
        # Do not leave half a UTF-8 character at the cut: find the last lead
        # byte and drop it if the bytes it announces did not all make it.
        lead = len(raw) - 1
        while lead > 0 and len(raw) - lead < 4 and (raw[lead] & 0xC0) == 0x80:
            lead -= 1
        if lead >= 0 and raw[lead] >= 0xC0:
            need = 2 if raw[lead] < 0xE0 else 3 if raw[lead] < 0xF0 else 4
            if len(raw) - lead < need:
                raw = raw[:lead]
    return raw.decode("utf-8", errors="replace"), truncated


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def parse_frontmatter(text: str) -> tuple:
    """(fields, body) from a `---` delimited header.

    Not YAML: only what memory and skill files use. `key: value` lines, one
    level of nesting (returned as `parent.key`), and `>` / `|` block scalars
    folded onto one line. Anything else is skipped rather than guessed at.
    """
    lines = text.lstrip("﻿").splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text
    fields, parent, block, block_indent = {}, None, None, 0
    for number, line in enumerate(lines[1:], 1):
        stripped = line.strip()
        if stripped in ("---", "..."):
            return fields, "\n".join(lines[number + 1:])
        if not stripped:
            continue
        indent = len(line) - len(line.lstrip(" \t"))
        nested = indent > 0
        if block is not None and indent > block_indent:
            fields[block] = (fields[block] + " " + stripped).strip()
            continue
        block = None
        key, colon, value = stripped.partition(":")
        key, value = key.strip(), _unquote(value.strip())
        if not colon or not key or key.startswith("#"):
            continue
        if nested:
            if parent is None:
                continue
            key = "%s.%s" % (parent, key)
        else:
            parent = None if value else key
        if value in (">", "|", ">-", "|-", ">+", "|+"):
            block, block_indent, fields[key] = key, indent, ""
        elif value:
            fields[key] = value
    return {}, text  # never closed: treat the whole file as body


def _one_line(value, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


def _describe(doc: dict, fields: dict) -> dict:
    name = _one_line(fields.get("name"), MAX_NAME) or doc["fallback"]
    description = _one_line(fields.get("description"), MAX_DESCRIPTION)
    if doc["kind"] == "skills":
        # `dir` is not always the frontmatter name, and the id needs it.
        return {"name": name, "description": description, "dir": doc["dir"]}
    return {"project": doc["project"], "file": doc["file"], "name": name, "description": description,
            "type": _one_line(fields.get("metadata.type") or fields.get("type"), 40)}


# --------------------------------------------------------------------------
# The summary sent with each report
# --------------------------------------------------------------------------


def scan() -> dict:
    found = {"memory": [], "skills": []}
    for kind, docs in (("memory", _memory_docs()), ("skills", _skill_docs())):
        for doc in itertools.islice(docs, MAX_LISTED):
            try:
                text, _ = _read(doc["real"], HEAD_BYTES)
            except OSError:
                continue
            found[kind].append(_describe(doc, parse_frontmatter(text)[0]))
    return found


# Keyed by Claude home: the tests run several machines in one process.
_cache = {}


def report_extra() -> dict:
    # With search off this machine tells the fleet nothing about its files,
    # and says so explicitly so the hub drops what it held before.
    if not config.policy()["allow_search"]:
        return {"inventory": {"memory": [], "skills": []}}
    key = str(config.claude_home())
    hit = _cache.get(key)
    if hit is None or time.monotonic() - hit[0] > CACHE_S:
        hit = _cache[key] = (time.monotonic(), scan())
    return {"inventory": hit[1]}


rpcs.REPORT_EXTRAS.append(report_extra)


# --------------------------------------------------------------------------
# RPCs
# --------------------------------------------------------------------------


def _require_allowed() -> None:
    if not config.policy()["allow_search"]:
        raise CommandError("this machine's policy does not allow search or read (allow_search is off)")


def _snippet(text: str, terms: list) -> str:
    flat = " ".join(text.split())
    lowered = flat.lower()
    hits = [at for at in (lowered.find(term) for term in terms) if at >= 0]
    start = max(0, min(hits) - SNIPPET_BEFORE) if hits else 0
    piece = flat[start:start + SNIPPET_LEN]
    return ("…" if start else "") + piece + ("…" if start + SNIPPET_LEN < len(flat) else "")


@rpc("search")
def _search(params: dict) -> dict:
    _require_allowed()
    terms = str(params.get("query") or "").lower().split()
    if not terms:
        raise CommandError("search needs a query")
    kind = params.get("kind") or "all"
    if kind not in KINDS:
        raise CommandError("kind must be one of: %s" % ", ".join(KINDS))
    try:
        limit = max(1, min(int(params.get("limit") or 20), 50))
    except (TypeError, ValueError):
        limit = 20

    docs = itertools.chain(_memory_docs() if kind in ("memory", "all") else (),
                           _skill_docs() if kind in ("skills", "all") else ())
    deadline = time.monotonic() + SEARCH_BUDGET_S
    hits, partial = [], False
    for doc in docs:
        if time.monotonic() > deadline:
            partial = True
            break
        try:
            text, _ = _read(doc["real"], SEARCH_BYTES)
            modified = os.path.getmtime(doc["real"])
        except OSError:
            continue
        fields, body = parse_frontmatter(text)
        info = _describe(doc, fields)
        label = ("%s %s" % (info["name"], info["description"])).lower()
        lowered = text.lower()
        if not all(term in lowered or term in label for term in terms):
            continue
        result = {"kind": doc["kind"], "name": info["name"], "description": info["description"],
                  "path": doc["path"]}
        if doc["kind"] == "memory":
            result["project"] = doc["project"]
        # The name and description are already in the result, so quote the body
        # when the match is there and the header only when it is not.
        in_body = any(term in body.lower() for term in terms)
        result["snippet"] = _snippet(body if in_body else text, terms)
        # Best first: most terms in the name or description, then most recent.
        hits.append((-sum(1 for term in terms if term in label), -modified, result))
    hits.sort(key=lambda hit: hit[:2])
    out = {"results": [hit[2] for hit in hits[:limit]]}
    if partial:
        out["partial"] = True
    return out


@rpc("read")
def _read_rpc(params: dict) -> dict:
    _require_allowed()
    path = params.get("path")
    real = resolve(path)
    try:
        content, truncated = _read(real, READ_BYTES)
    except OSError as exc:
        raise CommandError("cannot read %s: %s" % (path, exc.strerror or exc))
    return {"path": path, "content": content, "truncated": truncated}


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def _query(**params) -> str:
    return urlencode({k: v for k, v in params.items() if v not in (None, "")})


def cmd_search(args) -> int:
    from . import cli
    query = " ".join(args.query).strip()
    if not query:
        raise cli.UserError("nothing to search for")
    cfg = config.load_config()
    data = config.request(cfg, "GET", "/api/search?" + _query(
        q=query, kind=args.kind, limit=args.limit, machine=(args.machine or "").lower()), timeout=30)
    if args.json:
        print(json.dumps(data, indent=2))
        return cli.EXIT_OK
    for r in data["results"]:
        print("%s  %s  %s" % (r["machine"], r["path"], r.get("name") or ""))
        if r.get("snippet"):
            print("    %s" % r["snippet"])
    if not data["results"]:
        print("(no matches)")
    else:
        print("\nRead one with: %s read <machine> <path>" % config.cli_cmd())
    for e in data.get("errors") or []:
        print("%s: %s" % (e["machine"], e["error"]), file=sys.stderr)
    # Nothing found and nobody answered is a failure, not an empty result.
    if not data["results"] and data.get("errors") and not data.get("machines"):
        return cli.EXIT_ERROR
    return cli.EXIT_OK


def cmd_read(args) -> int:
    from . import cli
    cfg = config.load_config()
    data = config.request(cfg, "GET", "/api/read?" + _query(machine=args.machine.lower(), path=args.path),
                          timeout=30)
    content = data.get("content") or ""
    sys.stdout.write(content if content.endswith("\n") or not content else content + "\n")
    if data.get("truncated"):
        print("(truncated: only the first %d KB is shown)" % (READ_BYTES // 1024), file=sys.stderr)
    return cli.EXIT_OK


def cmd_inventory(args) -> int:
    from . import cli
    cfg = config.load_config()
    data = config.request(cfg, "GET", "/api/inventory?" + _query(machine=(args.machine or "").lower()))
    machines = data["machines"]
    for m in machines:
        if args.kind == "memory":
            m["skills"] = []
        elif args.kind == "skills":
            m["memory"] = []
    if args.json:
        print(json.dumps(machines, indent=2))
        return cli.EXIT_OK
    rows, notes = [], []
    for m in machines:
        if not m["memory"] and not m["skills"]:
            notes.append("%s reports nothing%s" % (m["name"], "" if m["online"] else " (offline)"))
        elif not m["online"]:
            notes.append("%s is offline: this is what it last reported" % m["name"])
        for e in m["memory"]:
            rows.append([m["name"], "memory/%s/%s" % (e.get("project", ""), e.get("file", "")),
                         cli._clip(e.get("name", ""), 40) or "-", e.get("type") or "-",
                         cli._clip(e.get("description", ""), 60) or "-"])
        for e in m["skills"]:
            rows.append([m["name"], "skills/%s/SKILL.md" % (e.get("dir") or e.get("name", "")),
                         cli._clip(e.get("name", ""), 40) or "-", "-",
                         cli._clip(e.get("description", ""), 60) or "-"])
    if rows:
        print(cli._table(["MACHINE", "PATH", "NAME", "TYPE", "DESCRIPTION"], rows))
    else:
        print("(nothing reported)")
    for note in notes:
        print(note)
    return cli.EXIT_OK


def register_cli(sub) -> None:
    """Add this feature's subcommands to the `fleet` argument parser."""
    s = sub.add_parser("search", help="search memory and skills on every machine")
    s.add_argument("query", nargs="+", metavar="WORD", help="every word must appear")
    s.add_argument("--kind", choices=KINDS, default="all")
    s.add_argument("--machine", help="only this machine")
    s.add_argument("--limit", type=int, default=20, help="results per machine (max 50)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_search)

    s = sub.add_parser("read", help="print a memory or skill file from a machine")
    s.add_argument("machine")
    s.add_argument("path", help="as shown by `search`: memory/<project>/<file>.md or skills/<skill>/SKILL.md")
    s.set_defaults(func=cmd_read)

    s = sub.add_parser("inventory", help="list the memory and skills each machine reports")
    s.add_argument("--machine", help="only this machine")
    s.add_argument("--kind", choices=KINDS, default="all")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_inventory)
