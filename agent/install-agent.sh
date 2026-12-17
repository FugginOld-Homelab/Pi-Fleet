#!/usr/bin/env bash
# Install or update the Pi-Fleet agent on this Pi. Run as root from the repo:
#   sudo ./agent/install-agent.sh [--token TOKEN] [--role "DNS primary"] [--port 8822]
# Never overwrites an existing /etc/Pi-Fleet/agent.env (only fills in values you pass).
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
token="" role="" port=""
while [ $# -gt 0 ]; do
  case "$1" in
    --token) token="$2"; shift 2 ;;
    --role)  role="$2";  shift 2 ;;
    --port)  port="$2";  shift 2 ;;
    -h|--help) sed -n '2,4p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done

[ "$(id -u)" -eq 0 ] || { echo "run as root (sudo)" >&2; exit 1; }
command -v python3 >/dev/null || { echo "python3 is required: apt install python3" >&2; exit 1; }
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' || { echo "python3 >= 3.9 required" >&2; exit 1; }

install -m 0755 "$here/Pi-Fleet-agent.py" /usr/local/sbin/Pi-Fleet-agent
install -m 0644 "$here/Pi-Fleet-agent.service" /etc/systemd/system/Pi-Fleet-agent.service
install -d -m 0700 /etc/Pi-Fleet

env=/etc/Pi-Fleet/agent.env
if [ ! -f "$env" ]; then
  install -m 0600 "$here/agent.env.example" "$env"
  [ -n "$token" ] || token="$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"
  echo "created $env"
fi
setkv() { # setkv KEY VALUE: replace KEY=... in $env
  local k="$1" v="$2"
  python3 - "$env" "$k" "$v" <<'EOF'
import sys, re
path, k, v = sys.argv[1:4]
s = open(path).read()
s = re.sub(rf"(?m)^{re.escape(k)}=.*$", f"{k}={v}", s) if re.search(rf"(?m)^{re.escape(k)}=", s) else s + f"\n{k}={v}\n"
open(path, "w").write(s)
EOF
}
[ -n "$token" ] && setkv AGENT_TOKEN "$token"
[ -n "$role" ]  && setkv ROLE "$role"
[ -n "$port" ]  && setkv PORT "$port"
chmod 600 "$env"

systemctl daemon-reload
systemctl enable Pi-Fleet-agent.service >/dev/null
systemctl restart Pi-Fleet-agent.service
sleep 1
systemctl --no-pager --lines=0 status Pi-Fleet-agent.service || true

p="$(sed -n 's/^PORT=//p' "$env")"
echo
echo "Pi-Fleet-agent is running on port ${p:-8822}."
echo "Token (put it in the dashboard .env as AGENT_TOKEN): $(sed -n 's/^AGENT_TOKEN=//p' "$env")"
for t in smartctl vcgencmd docker; do
  command -v "$t" >/dev/null || echo "note: $t not found; that part of the card will show as unavailable"
done
echo "test: curl -s -H \"Authorization: Bearer <token>\" http://127.0.0.1:${p:-8822}/api/node | head -c 300"
