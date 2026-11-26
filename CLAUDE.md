# CLAUDE.md

Guidance for Claude Code sessions working in this repository. `README.md`
covers what fleet-mesh is, the security model, and the command reference; this
file covers how to change it without breaking the fleet.

## Layout

```
hub/                 FastAPI + SQLite hub. Runs in a container on the hub host.
  app.py             storage, auth, machines, messages, dashboard routes, rpc(), serve()
  main.py            entry point (`python main.py`); kept apart so routes can `import app`
  dev.py             local development entry point: no TLS, localhost, enrol token "dev"
  routes_*.py        feature routes (inventory, sync, spawn), each an APIRouter
  tls.py             self-signed certificate; writes <data>/tls.fingerprint
  static/index.html  the view-only dashboard
  Dockerfile, requirements.txt, .dockerignore
agent/               machine agent and `fleet` CLI. Standard library only.
  fleet.py           launcher, run by file path (wrappers, hooks, services)
  fleetmesh/
    cli.py           argument parser and core commands
    config.py        state dir, config.json, policy.json, the hub HTTP client
    agent.py         report loop + long-poll loop; dispatches deliver and rpc commands
    rpcs.py          the RPC registry (extension point)
    sessions.py      live sessions from ~/.claude/sessions + transcript tails
    proc.py          process liveness and parent chain, Windows and Linux
    transports.py    last hop into a session: ccmsg store, or the mailbox spool
    hooks.py         SessionStart / UserPromptSubmit handlers for the mailbox
    inventory.py     search / read / inventory
    sync.py          skill and memory sync
    spawn.py         spawn / bg / logs / stop
    notice.py        install-notice: the marked fleet-mesh section in ~/.claude/CLAUDE.md
deploy/              compose file, Teleport example, deploy and install scripts, systemd unit
tests/               pytest; conftest.py starts a real hub and fake machines
```

## Two hard constraints

1. **Everything under `agent/` is standard library only and runs on Python 3.8.**
   Some machines pin Python 3.8 and the agent is installed by copying files, with no pip
   step. No third-party imports. No syntax or library features newer than 3.8:
   no `match`, no `X | Y` unions or `list[str]` evaluated at runtime (the
   modules use `from __future__ import annotations`, which covers annotations
   only), no `str.removeprefix`, no parenthesised multi-item `with`, no
   `zoneinfo`. Local Python is 3.11, so the tests will not catch a 3.9+ feature;
   check by reading. The hub is not bound by this: it runs on 3.12 in its image.

2. **Hooks must never fail a session.** `fleet hook <event>` runs inside every
   Claude Code session on a machine with the mailbox installed. Whatever
   happens, it prints at most one JSON object and exits 0. Keep the whole body
   of `hooks.run` inside its `try`, do nothing slow or networked in it (it only
   reads local files), and never let an import at the top of `hooks.py` or
   anything it imports raise.

## Extension points

Add features through these rather than by editing the core flow.

- **Agent RPCs: `agent/fleetmesh/rpcs.py`.** Decorate a function with
  `@rpc("name")` and the hub can call it on that machine. It takes a `params`
  dict and returns a JSON-serialisable dict. Raise `CommandError` for a refusal
  or failure; the message goes back to the caller as-is. Check
  `config.policy()` inside the handler: policy is enforced on the target
  machine, never only on the hub. Append a callable to `REPORT_EXTRAS` to merge
  extra keys into each report. The agent runs one command at a time, so a
  handler has to finish well inside the hub's RPC timeout.
- **CLI subcommands: `register_cli(sub)`.** Each feature module defines it and
  adds its own subparsers. `cli.build_parser` imports the feature modules and
  calls it; `agent.py` imports the same modules at the bottom so their RPCs
  register. A new feature module has to be added in both places.
- **Hub routes: `hub/routes_*.py`.** Define `router = APIRouter()`, do
  `import app as hub`, and use its helpers: `machine_auth` (dependency;
  authenticates the caller and pins the route to the API port), `rpc(machine,
  method, params, timeout)`, `fail`, `audit`, `all_machines`, `rows`, `run`.
  `app.py` imports the route modules at its bottom and includes each router; a
  new module is added there. Import `app`, never `main`.

Things that are easy to break:

- The hub tells its two listeners apart by the port a request arrived on
  (`on_api`, `on_dash`). Every state-changing or data-bearing route must depend
  on `machine_auth` (or `on_api`); only view-only dashboard routes depend on
  `on_dash`. A route with neither is served on both ports, the dashboard port
  included, which is reachable through Teleport.
- `transports.HOOK_MARK` is how `install-hooks` recognises its own entries in
  `settings.json`. Changing the hook command's shape orphans installed hooks.
- `config.cli_cmd()` is embedded in every delivered message. On the Pis it must
  stay a full path, because `~/.local/bin` is not on `PATH` there.
- `hub/requirements.txt` pins must keep linux/aarch64 wheels: the image is
  built on a Pi with no compiler.
- ccmsg is a separate tool. fleet-mesh writes into its store in ccmsg's own
  format and does not modify ccmsg.

## Tests

```bash
python -m pytest tests -q
```

The harness (`tests/conftest.py`) starts a real hub as a subprocess
(`hub/main.py`, no TLS, free ports, a temp data dir), so the interpreter running
pytest needs `fastapi` and `uvicorn` as well as `pytest`. Each fake machine gets
its own Claude home through `FLEETMESH_CLAUDE_HOME`, a fake live session whose
pid is the test process, and the mailbox hooks installed into that fake home.
The real `~/.claude` is never read or written. Tests that need hub-initiated
RPCs call `machine.start_agent()` to run a real agent subprocess; the core
tests drive the agent step by step with `report()` and `pump()`.

Add a test with the change. Refusals matter as much as the happy path: policy
off, path traversal, ambiguous target, conflict without `--force`.

## Running the hub locally, without TLS

```bash
python hub/dev.py
```

API on `http://127.0.0.1:8640`, dashboard on `http://127.0.0.1:8641`, data in
`./data`, enrol token `dev`. The same thing by hand:

```bash
cd hub
FLEETMESH_TLS=0 FLEETMESH_API_HOST=127.0.0.1 FLEETMESH_DATA=../data FLEETMESH_ENROLL_TOKEN=dev python main.py
```

To try the CLI against it without touching the real `~/.claude`, give it a
throwaway Claude home:

```bash
export FLEETMESH_CLAUDE_HOME="$(mktemp -d)"
python agent/fleet.py enroll --hub http://127.0.0.1:8640 --enroll-token dev --name devbox
python agent/fleet.py doctor
```

The client accepts plain HTTP only for localhost, so this works on one machine
and nowhere else. Never bind the development hub to a LAN address.

## Deployment files

`deploy/deploy-hub.sh` and `deploy/install-agent.sh` run from a workstation's
bash and reach the fleet over ssh, reading site settings from
`deploy/fleet.env` (gitignored; never commit addresses, hostnames or
domains: put them there and a placeholder in `fleet.env.example`); `deploy/install-agent.ps1` runs on the Windows
machine being installed. Keep them idempotent, keep secrets off command lines
and out of output (tokens travel by stdin or environment), keep the shell
scripts and the unit file LF-only, and keep the `.ps1` ASCII and PowerShell
5.1-compatible. Check with `bash -n` and the PowerShell parser; do not run them
to test them.

`deploy/compose.hub.yaml` is run from the repo root on the Pi with
`docker compose -f deploy/compose.hub.yaml ...`; its relative paths resolve
against `deploy/`. The container-side ports must stay 8640 and 8641.

## Ask the owner first

Do these only when the owner has asked for that specific thing in this session.
Otherwise stop and ask.

- Installing, upgrading or removing the agent or the hub on any machine:
  running `deploy-hub.sh`, `install-agent.sh` or `install-agent.ps1`, or doing
  the same by hand over ssh.
- Editing any `~/.claude/settings.json`, on this machine or another. That
  includes `fleet install-hooks` and `install-agent.* --hooks`.
- Turning on `allow_sync_in` or `allow_spawn`, or adding to `spawn_dirs`, in
  any machine's `policy.json`.
- Minting or handling Teleport tokens, and starting the Teleport sidecar
  (`deploy-hub.sh --teleport`).
- Reading, printing or moving the enrol token or any machine token.
- Adding, changing or removing the fleet-mesh section in a machine's
  `~/.claude/CLAUDE.md` (`fleet install-notice`), or installing a skill on a
  machine. Changing `notice.TEMPLATE` changes what every session on the fleet
  is told once it is re-run, so word it carefully.

Working in the repo, running the tests, and running a local development hub
against a throwaway Claude home need no permission.
