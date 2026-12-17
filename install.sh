#!/usr/bin/env bash
# Install or update the Pi-Fleet dashboard on a Docker host (Unraid, Debian, a VPS...).
#   ./install.sh                 # copy the stack and start it
#   STACK_DIR=/somewhere ./install.sh
# Default stack dir: /mnt/user/appdata/Pi-Fleet on Unraid (its /opt lives in RAM), else /opt/stacks/Pi-Fleet.
# Never overwrites an existing .env or nodes.json. Agents go on the Pis: see agent/install-agent.sh.
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
if [ -z "${STACK_DIR:-}" ]; then
  if [ -f /etc/unraid-version ]; then STACK_DIR=/mnt/user/appdata/Pi-Fleet; else STACK_DIR=/opt/stacks/Pi-Fleet; fi
fi

command -v docker >/dev/null || { echo "docker is required" >&2; exit 1; }
docker compose version >/dev/null 2>&1 || { echo "docker compose v2 is required (Unraid: install the Compose Manager plugin)" >&2; exit 1; }

echo "Installing Pi-Fleet dashboard to $STACK_DIR"
mkdir -p "$STACK_DIR/app/static" "$STACK_DIR/data"
cp "$here/dashboard/compose.yaml" "$STACK_DIR/compose.yaml"
cp "$here/dashboard/app/server.py" "$STACK_DIR/app/server.py"
cp "$here/dashboard/app/static/"* "$STACK_DIR/app/static/"
cp "$here/dashboard/.env.example" "$here/dashboard/nodes.example.json" "$STACK_DIR/"

fresh=0
if [ ! -f "$STACK_DIR/.env" ]; then
  install -m 0600 "$here/dashboard/.env.example" "$STACK_DIR/.env"; fresh=1
  echo "created $STACK_DIR/.env"
fi
if [ ! -f "$STACK_DIR/nodes.json" ]; then
  cp "$here/dashboard/nodes.example.json" "$STACK_DIR/nodes.json"; fresh=1
  echo "created $STACK_DIR/nodes.json"
fi
chmod 600 "$STACK_DIR/.env"
# the container runs as uid 65534 and may only write its history database
chown -R 65534:65534 "$STACK_DIR/data" 2>/dev/null || echo "note: run as root so $STACK_DIR/data can be owned by uid 65534"

if [ "$fresh" -eq 1 ]; then
  echo
  echo "Next: edit $STACK_DIR/nodes.json (your Pis) and $STACK_DIR/.env (AGENT_TOKEN, PIHOLE_PASSWORD),"
  echo "then: cd $STACK_DIR && docker compose up -d"
  exit 0
fi
(cd "$STACK_DIR" && docker compose up -d)
echo "Pi-Fleet is up on port $(sed -n 's/^PI_FLEET_PORT=//p' "$STACK_DIR/.env" | head -1 | sed 's/^$/8821/')"
