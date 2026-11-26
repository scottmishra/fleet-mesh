#!/usr/bin/env bash
# Install or upgrade the fleet-mesh agent on a Linux machine. Run from a workstation's bash.
#
#   deploy/install-agent.sh <ssh-host> --hub <url> --fingerprint <sha256>
#                           [--name <machine>] [--hooks] [--reenroll]
#
#   <ssh-host>      anything ssh accepts: pi-kitchen, user@192.0.2.21, ...
#   --hub           the hub's machine API, e.g. https://192.0.2.10:8640
#                   (default: https://$FLEETMESH_HUB_ADDR:8640 from deploy/fleet.env)
#   --fingerprint   SHA-256 of the hub's TLS certificate (deploy-hub.sh prints it)
#                   (default: $FLEETMESH_FINGERPRINT from deploy/fleet.env)
#   --name          machine name on the fleet (default: the host's own hostname)
#   --hooks         also run `fleet install-hooks`, which edits ~/.claude/settings.json
#                   on that machine to enable the mailbox transport
#   --reenroll      enrol again even if the machine already has a token (rotates it)
#
# The enrol token is read from FLEETMESH_ENROLL_TOKEN in this shell. It is only
# needed the first time: re-running upgrades the code and restarts the service
# without enrolling again, and then --hub and --fingerprint may be left out.
#
# For Windows machines use deploy/install-agent.ps1 on the machine itself.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# Site settings (addresses, names) live in deploy/fleet.env, which is gitignored.
# Copy deploy/fleet.env.example to start one.
if [ -f "$ROOT/deploy/fleet.env" ]; then set -a; . "$ROOT/deploy/fleet.env"; set +a; fi
SSH_OPTS="-o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new"
SSH="ssh $SSH_OPTS"

usage() { sed -n '2,21p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; }
die()   { echo "install-agent: $*" >&2; exit 2; }

HOST="" HUB="" FINGERPRINT="" NAME="" HOOKS=0 REENROLL=0
while [ $# -gt 0 ]; do
    case "$1" in
        --hub)         [ $# -ge 2 ] || die "--hub needs a value";         HUB="$2"; shift 2 ;;
        --fingerprint) [ $# -ge 2 ] || die "--fingerprint needs a value"; FINGERPRINT="$2"; shift 2 ;;
        --name)        [ $# -ge 2 ] || die "--name needs a value";        NAME="$2"; shift 2 ;;
        --hooks)       HOOKS=1; shift ;;
        --reenroll)    REENROLL=1; shift ;;
        -h|--help)     usage; exit 0 ;;
        -*)            die "unknown option $1 (try --help)" ;;
        *)             [ -z "$HOST" ] || die "more than one ssh host given"; HOST="$1"; shift ;;
    esac
done
[ -n "$HOST" ] || { usage >&2; exit 2; }
[ -n "$HUB" ] || { [ -z "${FLEETMESH_HUB_ADDR:-}" ] || HUB="https://${FLEETMESH_HUB_ADDR}:8640"; }
[ -n "$FINGERPRINT" ] || FINGERPRINT="${FLEETMESH_FINGERPRINT:-}"

# These three end up inside a command line run by the remote shell, so they are
# held to the characters they can legitimately contain rather than escaped.
HUB="${HUB%/}"
FINGERPRINT="$(printf '%s' "$FINGERPRINT" | tr -d ': ' | tr 'A-F' 'a-f')"
NAME="$(printf '%s' "$NAME" | tr 'A-Z' 'a-z')"
if [ -n "$HUB" ] && ! [[ "$HUB" =~ ^https://[A-Za-z0-9._-]+(:[0-9]+)?$ ]]; then
    die "--hub must look like https://host:port (agents refuse plain http off localhost)"
fi
if [ -n "$FINGERPRINT" ] && ! [[ "$FINGERPRINT" =~ ^[0-9a-f]{64}$ ]]; then
    die "--fingerprint must be a SHA-256 digest (64 hex characters, colons allowed)"
fi
if [ -n "$NAME" ] && ! [[ "$NAME" =~ ^[a-z0-9][a-z0-9-]{0,62}$ ]]; then
    die "--name must be lowercase letters, digits and hyphens"
fi

echo "[1/6] Checking $HOST ..."
$SSH "$HOST" true || die "cannot reach $HOST over ssh"
[ "$($SSH "$HOST" uname -s)" = Linux ] || die "$HOST is not Linux; use deploy/install-agent.ps1 on Windows machines"
$SSH "$HOST" 'python3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)"' \
    || die "$HOST needs python3 3.8 or newer"

echo "[2/6] Copying the agent to ~/.claude/fleet-mesh/app ..."
# Unpacked beside the old copy and swapped in, so an upgrade leaves no modules
# behind from the previous version and a broken transfer leaves the old one intact.
(cd "$ROOT/agent" && tar -czf - --exclude='__pycache__' --exclude='*.pyc' .) | $SSH "$HOST" '
    set -e
    base="$HOME/.claude/fleet-mesh"
    rm -rf "$base/app.new" "$base/app.old"
    mkdir -p "$base/app.new"
    tar -xzf - -C "$base/app.new"
    if [ -d "$base/app" ]; then mv "$base/app" "$base/app.old"; fi
    mv "$base/app.new" "$base/app"
    rm -rf "$base/app.old"
'

echo "[3/6] Writing the ~/.local/bin/fleet wrapper ..."
# ~/.local/bin is not on PATH in non-login shells on the Pis, so everything that
# has to find the CLI (sessions, hooks, this script) uses the wrapper's full path.
$SSH "$HOST" 'mkdir -p ~/.local/bin && cat > ~/.local/bin/fleet && chmod 755 ~/.local/bin/fleet' <<'WRAPPER'
#!/bin/sh
# fleet-mesh CLI. Written by deploy/install-agent.sh; edits here are overwritten.
exec python3 ~/.claude/fleet-mesh/app/fleet.py "$@"
WRAPPER

echo "[4/6] Enrolment ..."
ENROLLED_HUB="$($SSH "$HOST" python3 - <<'PY'
import json, os
try:
    with open(os.path.expanduser("~/.claude/fleet-mesh/config.json"), encoding="utf-8") as fh:
        cfg = json.load(fh)
    if cfg.get("hub") and cfg.get("token"):
        print(cfg["hub"])
except (OSError, ValueError):
    pass
PY
)"
if [ -n "$ENROLLED_HUB" ] && [ "$REENROLL" = 0 ]; then
    echo "  already enrolled with $ENROLLED_HUB; keeping its token"
    if [ -n "$HUB" ] && [ "$HUB" != "$ENROLLED_HUB" ]; then
        echo "  WARNING: that is not the --hub given ($HUB). Pass --reenroll to switch." >&2
    fi
else
    [ -n "$HUB" ] || die "--hub is required to enrol"
    [ -n "$FINGERPRINT" ] || die "--fingerprint is required to enrol"
    TOKEN="${FLEETMESH_ENROLL_TOKEN:-}"
    TOKEN="${TOKEN%$'\r'}"
    [ -n "$TOKEN" ] || die "FLEETMESH_ENROLL_TOKEN is not set in this shell (deploy-hub.sh prints how to load it)"
    ENROLL="~/.local/bin/fleet enroll --hub '$HUB' --fingerprint '$FINGERPRINT' --cli \"\$HOME/.local/bin/fleet\""
    if [ -n "$NAME" ]; then ENROLL="$ENROLL --name '$NAME'"; fi
    # The token travels on ssh's stdin and reaches `fleet enroll` through its
    # environment. It is never an argument on either machine (arguments show
    # in `ps`), and printf is a shell builtin, so it is not one here either.
    printf '%s\n' "$TOKEN" | $SSH "$HOST" "IFS= read -r FLEETMESH_ENROLL_TOKEN && export FLEETMESH_ENROLL_TOKEN && $ENROLL"
    unset TOKEN
fi

echo "[5/6] Installing and (re)starting the systemd user service ..."
tr -d '\r' < "$ROOT/deploy/fleet-mesh-agent.service" \
    | $SSH "$HOST" 'mkdir -p ~/.config/systemd/user && cat > ~/.config/systemd/user/fleet-mesh-agent.service'
$SSH "$HOST" bash -s <<'REMOTE'
set -euo pipefail
# A non-interactive ssh session does not always carry the variable systemctl
# needs to find the user manager.
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
systemctl --user daemon-reload
systemctl --user --quiet enable fleet-mesh-agent.service
systemctl --user restart fleet-mesh-agent.service
sleep 3
if [ "$(systemctl --user is-active fleet-mesh-agent.service)" = active ]; then
    echo "  ok    fleet-mesh-agent is active"
else
    echo "  FAIL  fleet-mesh-agent is not active:" >&2
    systemctl --user --no-pager --lines 20 status fleet-mesh-agent.service >&2 || true
    exit 1
fi
if ! loginctl show-user "$(id -un)" -p Linger 2>/dev/null | grep -q 'Linger=yes'; then
    echo "  WARNING: lingering is off for $(id -un), so the agent stops when the last" >&2
    echo "           login session ends. Turn it on with: loginctl enable-linger $(id -un)" >&2
fi
REMOTE

if [ "$HOOKS" = 1 ]; then
    echo "[6/6] Installing the mailbox hooks and checking the install ..."
    $SSH "$HOST" "~/.local/bin/fleet install-hooks"
else
    echo "[6/6] Checking the install (hooks not requested) ..."
fi
$SSH "$HOST" "~/.local/bin/fleet doctor" | sed 's/^/  /'

cat <<EOF

Done. On $HOST:
  CLI       ~/.local/bin/fleet   (use the full path from non-login shells)
  logs      journalctl --user -u fleet-mesh-agent -f
  policy    ~/.claude/fleet-mesh/policy.json   (sync-in and spawn are off unless set there)
EOF
if [ "$HOOKS" = 0 ]; then
    echo "If 'transports' above says 'none enabled', mail cannot be delivered on $HOST until this is re-run with --hooks."
fi
