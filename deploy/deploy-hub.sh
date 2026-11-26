#!/usr/bin/env bash
# Deploy the fleet-mesh hub to its host over ssh. Run from Git Bash or any bash.
# The host and addresses come from deploy/fleet.env (see fleet.env.example).
#
#   deploy/deploy-hub.sh              copy the repo, build and (re)start the hub
#   deploy/deploy-hub.sh --teleport   the same, then start the Teleport sidecar
#
# Safe to re-run: the enrol token and the data volume (database, TLS key) are
# created once on the Pi and left alone afterwards.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# Site settings (addresses, names) live in deploy/fleet.env, which is gitignored.
# Copy deploy/fleet.env.example to start one.
if [ -f "$ROOT/deploy/fleet.env" ]; then set -a; . "$ROOT/deploy/fleet.env"; set +a; fi
: "${FLEETMESH_HUB_SSH:?set FLEETMESH_HUB_SSH in deploy/fleet.env (copy fleet.env.example)}"
: "${FLEETMESH_HUB_ADDR:?set FLEETMESH_HUB_ADDR in deploy/fleet.env}"
TARGET="$FLEETMESH_HUB_SSH"
HOST_IP="$FLEETMESH_HUB_ADDR"
TLS_NAMES="${FLEETMESH_TLS_NAMES:-$HOST_IP,127.0.0.1,localhost}"
TELEPORT_HUB="${FLEETMESH_TELEPORT_SSH:-<teleport-host>}"
TELEPORT_PROXY="${FLEETMESH_TELEPORT_PROXY:-}"
TELEPORT_APP_ADDR="${FLEETMESH_TELEPORT_APP_ADDR:-}"
[[ "$TLS_NAMES" =~ ^[A-Za-z0-9.,:_-]+$ ]] || { echo "FLEETMESH_TLS_NAMES has unexpected characters" >&2; exit 2; }
COMPOSE="docker compose -f deploy/compose.hub.yaml"
# accept-new: the node is addressed by IP, which is not in known_hosts even
# though the hostname is. accept-new pins on first use rather than disabling
# checking.
SSH_OPTS="-o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new"
SSH="ssh $SSH_OPTS"

TELEPORT=0
for arg in "$@"; do
    case "$arg" in
        --teleport) TELEPORT=1 ;;
        -h|--help)  sed -n '2,8p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *)          echo "unknown argument: $arg (try --help)" >&2; exit 2 ;;
    esac
done

$SSH "$TARGET" true || { echo "cannot reach $TARGET over ssh" >&2; exit 1; }

# Checked before anything is changed. The sidecar joins the cluster with a
# single-use token that only the owner mints, so there is nothing to fall back to.
if [ "$TELEPORT" = 1 ] && { [ -z "$TELEPORT_PROXY" ] || [ -z "$TELEPORT_APP_ADDR" ]; }; then
    echo "--teleport: set FLEETMESH_TELEPORT_PROXY and FLEETMESH_TELEPORT_APP_ADDR in deploy/fleet.env" >&2
    exit 2
fi
if [ "$TELEPORT" = 1 ] && ! $SSH "$TARGET" "test -s ~/fleet-mesh/deploy/teleport/app-token"; then
    cat >&2 <<EOF
--teleport: ~/fleet-mesh/deploy/teleport/app-token is missing on ${HOST_IP}.

Mint an app join token on the Teleport hub and write it straight to the hub host
(piped, so it is never shown or stored on this machine):

  ssh ${TELEPORT_HUB} "docker exec teleport tctl tokens add --type=app --ttl=1h --format=text" \\
    | ssh ${TARGET} "umask 077; mkdir -p ~/fleet-mesh/deploy/teleport && cat > ~/fleet-mesh/deploy/teleport/app-token"

Then run this again with --teleport. The token is single-use and short-lived:
mint it right before. Without --teleport the hub deploys on its own.
EOF
    exit 2
fi

echo "[1/5] Copying the repo to ${TARGET}:~/fleet-mesh ..."
# Never copied: git history, editor/Claude project settings, local data and
# .env files, the tests, and deploy/teleport (the sidecar's config and join
# token, which exist only on the Pi and must not be overwritten from here).
(cd "$ROOT" && tar -czf - \
    --exclude='./.git' \
    --exclude='./.claude' \
    --exclude='__pycache__' \
    --exclude='*.pyc' \
    --exclude='./.pytest_cache' \
    --exclude='./data' \
    --exclude='./hub/data' \
    --exclude='.env' \
    --exclude='fleet.env' \
    --exclude='./tests' \
    --exclude='./deploy/teleport' \
    .) | $SSH "$TARGET" "mkdir -p ~/fleet-mesh && tar -xzf - -C ~/fleet-mesh"

echo "[2/5] Enrol token ..."
# Generated on the Pi and written straight to a mode-600 file. It never
# crosses the network during a deploy and is never printed.
$SSH "$TARGET" TLS_NAMES="$TLS_NAMES" bash -s <<'REMOTE'
set -euo pipefail
cd ~/fleet-mesh/deploy
umask 077
if [ -f .env ] && grep -q '^FLEETMESH_ENROLL_TOKEN=..*' .env; then
    echo "  kept the existing token in ~/fleet-mesh/deploy/.env"
else
    printf 'FLEETMESH_ENROLL_TOKEN=%s\n' "$(python3 -c 'import secrets; print(secrets.token_hex(32))')" >> .env
    echo "  created ~/fleet-mesh/deploy/.env with a new random token"
fi
# Names for the certificate. Used only when the hub first creates it.
touch .env
grep -v '^FLEETMESH_TLS_NAMES=' .env > .env.new || true
printf 'FLEETMESH_TLS_NAMES=%s\n' "$TLS_NAMES" >> .env.new
mv .env.new .env
chmod 600 .env
REMOTE

echo "[3/5] Building and starting the hub ..."
$SSH "$TARGET" "cd ~/fleet-mesh && $COMPOSE up -d --build hub"

echo "[4/5] Waiting for the hub to report healthy ..."
$SSH "$TARGET" bash -s <<REMOTE
set -uo pipefail
cd ~/fleet-mesh
state=missing
for _ in \$(seq 1 45); do
    cid="\$($COMPOSE ps -q hub </dev/null)"
    if [ -n "\$cid" ]; then
        state="\$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "\$cid" </dev/null)"
        [ "\$state" = healthy ] && break
    fi
    sleep 2
done
if [ "\$state" != healthy ]; then
    echo "  FAIL  hub is '\$state' after 90 s. Last log lines:" >&2
    $COMPOSE logs --tail 40 hub </dev/null >&2
    exit 1
fi
echo "  ok    hub container is healthy"

fail=0
check() {  # name, expected, actual
    if [ "\$2" = "\$3" ]; then echo "  ok    \$1 (\$3)"; else echo "  FAIL  \$1: expected \$2, got \$3"; fail=1; fi
}
code() { curl -sk -o /dev/null -w '%{http_code}' --max-time 8 "\$@" </dev/null || true; }
check "api health over https"          200 "\$(code https://127.0.0.1:8640/healthz)"
check "api without a token"            401 "\$(code https://127.0.0.1:8640/api/sessions)"
check "dashboard on its own port"      200 "\$(code http://127.0.0.1:8641/)"
check "dashboard absent from api port" 404 "\$(code https://127.0.0.1:8640/)"
check "api absent from dashboard port" 404 "\$(code http://127.0.0.1:8641/api/sessions)"
check ".env mode"                      600 "\$(stat -c %a deploy/.env 2>/dev/null || echo missing)"
exit \$fail
REMOTE

if [ "$TELEPORT" = 1 ]; then
    echo "[5/5] Starting the Teleport sidecar ..."
    $SSH "$TARGET" bash -s <<REMOTE
set -euo pipefail
cd ~/fleet-mesh
if [ ! -f deploy/teleport/teleport.yaml ]; then
    sed -e "s|teleport.example.com:443|${TELEPORT_PROXY}|" -e "s|fleet-mesh.teleport.example.com|${TELEPORT_APP_ADDR}|" \
        deploy/teleport.yaml.example > deploy/teleport/teleport.yaml
    echo "  created deploy/teleport/teleport.yaml from the example"
fi
$COMPOSE --profile teleport up -d teleport-app </dev/null
sleep 8
$COMPOSE --profile teleport ps teleport-app </dev/null
echo "  last sidecar log lines:"
$COMPOSE --profile teleport logs --tail 8 teleport-app </dev/null 2>&1 | sed 's/^/    /'
REMOTE
else
    echo "[5/5] Teleport sidecar not requested (re-run with --teleport once an app token exists)."
fi

# Read through the container so this works whatever the volume is called.
FINGERPRINT="$($SSH "$TARGET" "cd ~/fleet-mesh && $COMPOSE exec -T hub cat /data/tls.fingerprint" </dev/null | tr -d '\r\n ')"

cat <<EOF

Done.
  Machine API      https://${HOST_IP}:8640
  TLS fingerprint  ${FINGERPRINT}
  Dashboard        http://127.0.0.1:8641 on the Pi only
                   (from here: ssh -L 8641:127.0.0.1:8641 ${TARGET}, then http://127.0.0.1:8641)
                   https://${TELEPORT_APP_ADDR:-<teleport app address>} once the sidecar is running

The enrol token was not printed. To read it:
  ssh ${TARGET} "sed -n 's/^FLEETMESH_ENROLL_TOKEN=//p' ~/fleet-mesh/deploy/.env"

To install an agent, load the token into this shell without displaying it:
  export FLEETMESH_ENROLL_TOKEN="\$(ssh ${TARGET} "sed -n 's/^FLEETMESH_ENROLL_TOKEN=//p' ~/fleet-mesh/deploy/.env")"
  deploy/install-agent.sh <ssh-host> --hub https://${HOST_IP}:8640 --fingerprint ${FINGERPRINT}

Put the fingerprint in deploy/fleet.env as FLEETMESH_FINGERPRINT and --hub and
--fingerprint can be left out.
EOF
