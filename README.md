# fleet-mesh

Claude Code sessions on different machines can see each other, message each
other, search and copy each other's memory and skills, and start work on each
other, over the LAN only.

Each machine runs a small agent that long-polls a central hub, reports its live
Claude Code sessions, and delivers messages into them. Sessions use the `fleet`
CLI. The hub also serves a view-only dashboard.

## Why

- `ccmsg` connects sessions on one machine. It has no idea other machines exist.
- Claude Code's built-in cross-session messaging (`/peers`, `SendMessage`) is
  also same-machine. Its only cross-machine path is between Remote Control
  sessions, through Anthropic's servers, and it has no fleet-wide directory, no
  queueing, no dashboard, and nothing for memory, skills or starting work.

fleet-mesh is the layer between machines: a directory of every session on every
machine, a message relay with a queue and a log, a dashboard, and memory, skill
and work orchestration. Traffic stays on the LAN. It does not replace ccmsg;
where ccmsg is installed, fleet-mesh delivers through it.

## Architecture

```
 session ──fleet CLI──┐                         ┌── view-only dashboard :8641
                      ▼                         │   (127.0.0.1 + Teleport sidecar only)
 machine agent ──HTTPS long-poll──►  HUB (container, hub:8640, LAN)
 (native service,     ◄─commands──   FastAPI + SQLite: machines, session snapshots,
  one per machine)                   message log/queue, audit
      │
      ├─ reads ~/.claude/sessions + transcripts  → session list
      ├─ delivers mail: ccmsg store | fleet mailbox hook
      ├─ searches/reads ~/.claude memory + skills
      ├─ applies sync writes (policy-gated, backed up)
      └─ runs `claude --bg` (policy-gated)
```

- **Hub** (`hub/`): one container on one machine (the hub host). One process, two listeners.
  `:8640` is the machine API (LAN, HTTPS, per-machine bearer token). `:8641` is
  the dashboard (plain HTTP, published on the Pi's `127.0.0.1` only, and reached
  from outside through a Teleport sidecar). State is one SQLite file in a volume.
- **Agent** (`agent/`): standard-library Python, 3.8 or newer. Outbound only, so
  no machine opens a port. It reports sessions every 15 s and long-polls the hub
  for commands: deliver this message, answer this search, apply this sync,
  start this session.
- **`fleet` CLI**: the same package. It reads the agent's enrol config and talks
  to the hub directly.

Agents never talk to each other. Everything goes agent → hub → agent.

### How a message reaches a session

The agent does not talk to Claude. It drops the message where a hook already
running inside the target session will pick it up. The first transport enabled
on the machine wins:

1. `ccmsg`: used where `~/.claude/ccmsg` exists. The message is written
   into ccmsg's store and ccmsg's own hooks inject it.
2. `mailbox`: fleet-mesh's own spool and hook, enabled by `fleet install-hooks`.
   Used everywhere else.

Either way the session reads the same thing: a header naming the sender and the
message id, the body, and the exact `fleet reply` command to answer with.

## Security model

- **Enrolment.** A machine joins by presenting the hub's enrol token once. The
  hub answers with a per-machine token and keeps only its SHA-256 hash. Every
  other call carries that per-machine token. Enrolling a name that already
  exists rotates its token, so the enrol token is as powerful as any machine's:
  once the fleet is enrolled, remove `FLEETMESH_ENROLL_TOKEN` from
  `~/fleet-mesh/deploy/.env` on the Pi and restart the hub. With no token set,
  the hub refuses all enrolment.
- **Pinned TLS.** The hub makes its own self-signed certificate on first start.
  There is no CA. Each agent stores the certificate's SHA-256 fingerprint at
  enrolment and checks it on every connection before sending its token.
- **No plain HTTP off localhost.** The client refuses an `http://` hub unless it
  is on localhost, because the bearer token would cross the LAN in the clear.
- **Policy is enforced by the target machine.** Each machine has
  `~/.claude/fleet-mesh/policy.json`, read by that machine's own agent for every
  command, so neither the hub nor a peer can exceed it. Messaging and read-only
  search are on by default. Anything that writes or runs (sync-in, spawn) is
  off until it is turned on for that machine. Spawn only runs inside the
  directories listed in `spawn_dirs`, and `bypassPermissions` is never honoured.
- **The dashboard port serves nothing that writes.** The hub decides what a
  request may reach by the port it arrived on: `/api/*` exists only on 8640, the
  dashboard only on 8641. The Teleport app points at 8641, so nothing reachable
  from outside the LAN can change fleet state.
- **Reads are confined.** `fleet read` and `fleet search` only see
  `~/.claude/projects/*/memory/*.md` and `~/.claude/skills/`, by relative id.
  The owning agent resolves every path and refuses anything that lands outside
  those trees.
- **Limits.** 8 KB per message body, a reply chain at most 6 deep, 5 messages a
  minute and 30 an hour from one session to another, 64 KB per `fleet read`,
  200 files or 2 MB per sync. The hub keeps an audit row for every enrolment,
  message, search, read, sync and spawn.

Policy keys (`~/.claude/fleet-mesh/policy.json`; a missing file means the defaults):

| Key | Default | Meaning |
|---|---|---|
| `allow_messages` | `true` | accept fleet messages for local sessions |
| `allow_search` | `true` | answer `search`, `read`, and be the source of a sync |
| `allow_sync_in` | `false` | let a sync write skills or memory on this machine |
| `allow_spawn` | `false` | let the fleet start, list, read and stop background sessions here |
| `spawn_dirs` | `[]` | absolute directories a spawned session may run in |
| `spawn_permission_mode` | `"default"` | permission mode for spawned sessions |

What turning these on means:

- `allow_sync_in` lets **any enrolled machine** put a skill, or a memory file
  and its `MEMORY.md` line, on this machine. Skills and memory are instructions
  Claude follows, so this is as much trust as letting that machine run code
  here. Turn it on only where every enrolled machine is one you would let do
  that.
- `allow_spawn` lets any enrolled machine start a Claude Code session here, in
  `spawn_dirs`, with `spawn_permission_mode`. `bypassPermissions` is always
  refused.
- `allow_search` (on by default) lets any enrolled machine read memory files
  and every non-hidden file in a skill directory. Files and directories whose
  names start with a dot are never served or synced.

The dashboard shows session titles, last prompts, working directories and the
first 160 characters of recent messages to anyone who can open it, so the
Teleport app's access rules decide who sees those.

## Install and deploy

Everything is run from a workstation's bash (Git Bash on Windows) unless it
says otherwise.

### 0. Site settings

Your network's addresses and names are kept out of the repository, in
`deploy/fleet.env` (gitignored). Start from the example and fill it in:

```bash
cp deploy/fleet.env.example deploy/fleet.env
```

It holds the hub host's ssh target and address, the names for its
certificate, the certificate fingerprint once the hub exists, and the
Teleport details if you publish the dashboard. The deploy and install scripts
read it; commands below that use `$FLEETMESH_HUB_SSH` assume it is loaded
(`set -a; . deploy/fleet.env; set +a`). It holds no secrets.

### 1. Hub

```bash
deploy/deploy-hub.sh
```

It copies the repo to `~/fleet-mesh` on the Pi, creates
`~/fleet-mesh/deploy/.env` with a random enrol token on first deploy, builds and
starts the container, waits for it to be healthy, and prints the TLS
fingerprint. The token is never printed; the script shows the command that
reads it. Re-running it upgrades the hub and keeps the token, the database and
the certificate.

Load the token into the shell for the next step:

```bash
export FLEETMESH_ENROLL_TOKEN="$(ssh "$FLEETMESH_HUB_SSH" "sed -n 's/^FLEETMESH_ENROLL_TOKEN=//p' ~/fleet-mesh/deploy/.env")"
```

### 2. Agents on the Pis

```bash
deploy/install-agent.sh pi-kitchen --hooks
deploy/install-agent.sh user@192.0.2.21 --hub https://192.0.2.10:8640 --fingerprint <sha256> --hooks
```

This copies `agent/` to `~/.claude/fleet-mesh/app/`, writes the
`~/.local/bin/fleet` wrapper, enrols the machine, and installs and starts the
`fleet-mesh-agent` systemd user service. `--hooks` also runs
`fleet install-hooks`, which adds two hook entries to that machine's
`~/.claude/settings.json`; without a transport the machine can list sessions
but cannot receive mail. `--name` sets the machine name (default: its
hostname). `--hub` and `--fingerprint` default to the values in
`deploy/fleet.env`. Re-running upgrades the code and restarts the service without
enrolling again.

On the Pis `~/.local/bin` is not on `PATH` in non-login shells. Enrolment
records the wrapper's full path, and that is the path injected messages tell a
session to use.

### 3. Agents on Windows

Run on the machine itself, from the repo, in PowerShell:

```powershell
$env:FLEETMESH_ENROLL_TOKEN = (ssh user@hub-host "sed -n 's/^FLEETMESH_ENROLL_TOKEN=//p' ~/fleet-mesh/deploy/.env")
.\deploy\install-agent.ps1    # -Hub and -Fingerprint default to deploy\fleet.env
```

It copies `agent\` to `%USERPROFILE%\.claude\fleet-mesh\app\`, writes
`%USERPROFILE%\.local\bin\fleet.cmd`, enrols, and registers the scheduled task
`fleet-mesh-agent`, which runs the agent with `pythonw.exe` at logon. The
agent's output goes to `%USERPROFILE%\.claude\fleet-mesh\agent.log`. Add
`-Hooks` where ccmsg is not installed, `-Python <path>` to choose the
interpreter, `-Name` to set the machine name.

### 4. Tell the machine's sessions about it

Sessions only use `fleet` if something tells them it exists. On each machine:

```bash
~/.local/bin/fleet install-notice          # Windows: %USERPROFILE%\.localinleet.cmd install-notice
```

This writes a short section into that machine's `~/.claude/CLAUDE.md` (what
fleet-mesh is, when to use it, the main commands with that machine's CLI path,
and how to treat incoming mail). It sits between two marker comments: running
the command again refreshes it in place, `--remove` takes it out, and nothing
else in the file is touched. `--dry-run` prints the section.

### 5. Dashboard through Teleport

The dashboard is at `http://127.0.0.1:8641` on the hub host. To publish it as a
Teleport app, set the `FLEETMESH_TELEPORT_*` values in `deploy/fleet.env`,
mint an app join token on the Teleport auth host, put it in
`~/fleet-mesh/deploy/teleport/app-token` on the hub host, and run:

```bash
deploy/deploy-hub.sh --teleport
```

Without the token file the script stops and prints the commands to create it.
The sidecar's config is `deploy/teleport/teleport.yaml` on the Pi, created from
`deploy/teleport.yaml.example`. Its identity is kept in a volume, so the token
is needed once.

### 6. Turn on sync-in or spawn where wanted

Both are off everywhere until a machine's own `policy.json` says otherwise:

```json
{
  "allow_sync_in": true,
  "allow_spawn": true,
  "spawn_dirs": ["/home/me/projects"],
  "spawn_permission_mode": "acceptEdits"
}
```

The agent reads the file for every command, so no restart is needed.

### Check, upgrade, remove

- Check a machine: `fleet doctor` (config, transports, policy, hub reachability).
- Upgrade: re-run the same deploy or install command.
- Remove an agent: `fleet install-hooks --remove` and `fleet install-notice --remove`, then
  `systemctl --user disable --now fleet-mesh-agent` (Linux) or
  `Unregister-ScheduledTask fleet-mesh-agent` (Windows), then delete
  `~/.claude/fleet-mesh/`.

## Command reference

A target is `<machine>/<session>`, where the session is its name, its id, or an
id prefix of at least 6 characters. A bare session is accepted only if it is
unambiguous across the whole fleet; otherwise the command fails and lists the
candidates. `fleet --as <id|name> <command>` acts as a given local session
instead of the one detected from the calling process.

### Sessions and messages

```
fleet sessions [--machine M] [--all] [--json]
fleet send --to <machine>/<session> [--type update|query] [--subject S] --body "..."
fleet reply --to-msg <msgid> --body "..."
fleet wait --reply-to <msgid> [--timeout 180]
fleet status <msgid>
```

- `sessions` lists every online machine's sessions and what each is doing.
  `--all` includes sessions that never took a turn.
- `send` sends an `update` (context or direction, no answer expected) or a
  `query`. `--body -` reads stdin; `--body-file PATH` reads a file.
- `reply` answers a message this machine received.
- `wait` blocks until the reply to a query arrives and prints it. A reply read
  this way is not also injected into the session. The timeout is capped at
  240 s; run it again to keep waiting.
- `status` shows whether a message is queued, delivered, answered, failed or
  expired, and by which transport it was delivered.

Exit codes: 0 success, 1 failure, 2 something the caller can fix, 3 `wait` timed out.

### Memory and skills

```
fleet search <query...> [--kind memory|skills|all] [--machine M] [--json]
fleet read <machine> <path>
fleet inventory [--machine M]
```

- `search` asks every online machine (or one) for memory files and skills in
  which every word appears, and prints name, description and a snippet.
- `read` prints one file from one machine. The path is the id `search` shows:
  `memory/<project>/<file>.md` or `skills/<skill>/SKILL.md`.
- `inventory` lists the memory and skills each machine last reported.

### Sync

```
fleet sync skill <name> --from <machine> --to <machine>[,...]|all [--dry-run] [--force]
fleet sync memory <file> --from <machine>:<project> --to <machine>:<project> [--dry-run] [--force]
```

Nothing syncs on its own. The target must have `allow_sync_in` on. A file that
exists on the target with different content is a conflict and is left alone
unless `--force` is given; every file that is replaced is first copied to
`~/.claude/fleet-mesh/backups/<timestamp>/` on the target. `--dry-run` shows
what would change and writes nothing. A memory sync also adds the file's line
to the target project's `MEMORY.md`. Files that exist only on the target are
never touched.

### Remote work

```
fleet spawn --on <machine> --cwd <dir> --name <name> --prompt "..."
fleet bg --on <machine>
fleet logs --on <machine> <id>
fleet stop --on <machine> <id>
```

`spawn` runs `claude --bg` on the target machine in `<dir>`, which must be
inside that machine's `spawn_dirs`, and prints the background session's id. The
new session appears in `fleet sessions`. `bg` lists the machine's background
sessions, `logs` prints one's recent output, `stop` stops it. All four need
`allow_spawn` on the target.

### Setup and diagnostics

```
fleet enroll --hub URL [--enroll-token T] [--fingerprint SHA256] [--name N] [--cli PATH]
fleet agent
fleet install-hooks [--remove] [--dry-run]
fleet install-notice [--remove] [--dry-run]
fleet whoami
fleet doctor
fleet hook SessionStart|UserPromptSubmit
```

- `enroll` registers this machine and writes `config.json`. The token comes
  from `--enroll-token` or `FLEETMESH_ENROLL_TOKEN`; prefer the variable, since
  arguments show in the process list. `--fingerprint` is required for an
  `https://` hub. `--cli` records how sessions on this machine should invoke
  the CLI.
- `agent` runs the machine agent in the foreground. The service and the
  scheduled task run exactly this.
- `install-hooks` adds or removes the mailbox hooks in `~/.claude/settings.json`.
- `install-notice` adds, refreshes or removes the fleet-mesh section in
  `~/.claude/CLAUDE.md`.
- `whoami` prints this machine's name and the calling session's address.
- `doctor` prints the install's state and checks the hub.
- `hook` is what the installed hooks call. It never fails a session: any error
  is swallowed and it exits 0.

## Configuration

Hub environment (set in the image or in `deploy/.env`):

| Variable | Default | Meaning |
|---|---|---|
| `FLEETMESH_DATA` | `./data` (`/data` in the image) | database, TLS key and certificate, `tls.fingerprint` |
| `FLEETMESH_API_HOST` / `FLEETMESH_API_PORT` | `0.0.0.0` / `8640` | machine API listener |
| `FLEETMESH_DASH_HOST` / `FLEETMESH_DASH_PORT` | `127.0.0.1` (`0.0.0.0` in the image) / `8641` | dashboard listener |
| `FLEETMESH_ENROLL_TOKEN` | unset | enrolment is refused while unset |
| `FLEETMESH_TLS` | `1` | `0` serves the API over plain HTTP (development only) |
| `FLEETMESH_TLS_NAMES` | `127.0.0.1,localhost` (deploy-hub.sh sets it from `deploy/fleet.env`) | names on the certificate (informational; agents pin the fingerprint) |

Agent and CLI environment:

| Variable | Meaning |
|---|---|
| `FLEETMESH_ENROLL_TOKEN` | enrol token for `fleet enroll` |
| `FLEETMESH_NAME` | machine name to enrol as, instead of the hostname |
| `FLEETMESH_HOME` | state directory, instead of `~/.claude/fleet-mesh` |
| `FLEETMESH_CLAUDE_HOME` | Claude home, instead of `~/.claude` |
| `FLEETMESH_TRANSPORTS` | transport order, e.g. `mailbox,ccmsg` |
| `FLEETMESH_CLAUDE_BIN` | the `claude` binary `spawn` runs, instead of the one on `PATH` |
| `FLEETMESH_ALLOW_HTTP` | `1` allows a plain-HTTP hub off localhost (do not use on the fleet) |

Files on each machine, under `~/.claude/fleet-mesh/`:

| Path | Contents |
|---|---|
| `app/` | the agent and CLI code, replaced on upgrade |
| `config.json` | `hub`, `fingerprint`, `machine`, `token`, `cli` (mode 600) |
| `policy.json` | optional; see the policy table |
| `mail/` | the mailbox transport's spool |
| `backups/` | files replaced by a sync |
| `agent.log` | Windows only; on Linux use `journalctl --user -u fleet-mesh-agent` |

## Known limits

- **Mail arrives at the session's next turn, not while it is idle.** Both
  transports inject through hooks that run when a session starts or a prompt is
  submitted. A session sitting idle does not see a message until something
  prompts it. There is no interrupt, and no driver for Claude Code's built-in
  peer socket, which could wake an idle session but has no documented wire
  format for an outside process.
- **A send to an offline machine is refused.** The hub only knows a machine's
  sessions from its reports. Once a machine has not polled for 60 s its
  snapshot is treated as the past, so there is no session to resolve the target
  against and the send fails with "is offline, so its sessions are unknown". A
  message accepted while the machine was online stays queued for up to 6 hours
  if the machine drops before delivery, and is delivered when it returns
  provided the session is still running.
- **Agents are native, not containerised.** An agent has to see the host's
  process table to know which sessions are alive, write into the host's
  `~/.claude`, and launch the host's signed-in `claude` binary. A container can
  fake the first two on Linux and none of them on Windows. Only the hub is
  containerised.
- **The Windows agent runs only while its user is logged on.** The scheduled
  task starts at logon in the user's own session.
- **The hub is the single relay.** While it is down nothing is delivered;
  agents retry with backoff and reconnect on their own. Queued messages survive
  a hub restart; a search, sync or spawn in flight does not.
- **Replies to fleet mail go through `fleet reply`.** `ccmsg reply` and
  `SendMessage` cannot reach a sender on another machine, even where ccmsg is
  the transport that delivered the message.
- **Deploys do not delete.** `deploy-hub.sh` copies over the tree on the Pi; a
  file removed from the repo stays there until it is removed by hand.

## Development

`python -m pytest tests -q` runs the suite against a real hub subprocess and
fake machines; it never touches the real `~/.claude`. `python hub/dev.py` runs a
local hub without TLS. See `CLAUDE.md` for the layout, the constraints on
`agent/`, and the extension points.
