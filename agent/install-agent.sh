#!/usr/bin/env bash
# Install or update the Pi-Fleet agent on this Pi. Run as root from the repo:
#   sudo ./agent/install-agent.sh [--token TOKEN] [--role "DNS primary"] [--port 8822]
#                                 [--auto-update off|hourly|daily|weekly|monthly] [--backup off|daily|...]
#                                 [--tune on|off] [--tune-token TOKEN]
# --tune on also installs pi-tune (/opt/pi-tune) and the Pi-Fleet-tune runner behind the dashboard's Tune tab.
# Never overwrites /etc/Pi-Fleet/agent.env, backup.env or update.env (only fills in values you pass).
# Re-running without --auto-update / --backup keeps whatever schedule is already set.
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
repo="$(cd "$here/.." && pwd)"
token="" role="" port="" auto="" backup="" tune="" tunetoken="" quiet=0
while [ $# -gt 0 ]; do
  case "$1" in
    --token) token="$2"; shift 2 ;;
    --role)  role="$2";  shift 2 ;;
    --port)  port="$2";  shift 2 ;;
    --auto-update) auto="$2"; shift 2 ;;
    --backup) backup="$2"; shift 2 ;;
    --tune) tune="$2"; shift 2 ;;
    --tune-token) tunetoken="$2"; shift 2 ;;
    --quiet) quiet=1; shift ;;
    -h|--help) sed -n '2,8p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done

[ "$(id -u)" -eq 0 ] || { echo "run as root (sudo)" >&2; exit 1; }
command -v python3 >/dev/null || { echo "python3 is required: apt install python3" >&2; exit 1; }
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' || { echo "python3 >= 3.9 required" >&2; exit 1; }

install -m 0755 "$here/Pi-Fleet-agent.py" /usr/local/sbin/Pi-Fleet-agent
install -m 0755 "$here/Pi-Fleet-backup.sh" /usr/local/sbin/Pi-Fleet-backup
install -m 0755 "$repo/host/Pi-Fleet-update.py" /usr/local/sbin/Pi-Fleet-update
install -m 0755 "$repo/host/Pi-Fleet-schedule.py" /usr/local/sbin/Pi-Fleet-schedule
install -m 0644 "$here/Pi-Fleet-agent.service" "$here/Pi-Fleet-backup.service" "$here/Pi-Fleet-backup.timer" \
  "$repo/host/systemd/Pi-Fleet-update.service" "$repo/host/systemd/Pi-Fleet-update.timer" /etc/systemd/system/
install -d -m 0700 /etc/Pi-Fleet
install -d -m 0755 /var/lib/Pi-Fleet

setkv() { # setkv FILE KEY VALUE: replace KEY=... in FILE (or append it)
  python3 - "$1" "$2" "$3" <<'EOF'
import sys, re
path, k, v = sys.argv[1:4]
s = open(path).read()
s = re.sub(rf"(?m)^{re.escape(k)}=.*$", lambda m: f"{k}={v}", s) if re.search(rf"(?m)^{re.escape(k)}=", s) else s.rstrip("\n") + f"\n{k}={v}\n"
open(path, "w").write(s)
EOF
}

env=/etc/Pi-Fleet/agent.env
newtoken=0
if [ ! -f "$env" ]; then
  install -m 0600 "$here/agent.env.example" "$env"
  [ -n "$token" ] || { token="$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"; newtoken=1; }
  echo "created $env"
fi
[ -n "$token" ] && setkv "$env" AGENT_TOKEN "$token"
[ -n "$role" ]  && setkv "$env" ROLE "$role"
[ -n "$port" ]  && setkv "$env" PORT "$port"
chmod 600 "$env"

upd=/etc/Pi-Fleet/update.env
if [ ! -f "$upd" ]; then
  install -m 0600 "$repo/host/update.env.example" "$upd"
  setkv "$upd" ROLE agent
  setkv "$upd" REPO_DIR "$repo"
  setkv "$upd" UPDATE_SCHEDULE '"off"'
fi

systemctl daemon-reload
systemctl enable Pi-Fleet-agent.service >/dev/null
systemctl restart Pi-Fleet-agent.service

# --- pi-tune + tune runner (opt-in; re-runs keep it updated once it's on) ---
PI_TUNE_REPO="${PI_TUNE_REPO:-https://github.com/FugginOld-Homelab/pi-tune.git}"
case "$tune" in ""|on|off) ;; *) echo "--tune must be on or off" >&2; exit 2 ;; esac
if [ -z "$tune" ] && systemctl is-enabled --quiet Pi-Fleet-tune.service 2>/dev/null; then tune=keep; fi
newtunetoken=0
if [ "$tune" = on ] || [ "$tune" = keep ]; then
  tenv=/etc/Pi-Fleet/tune.env
  if [ ! -f "$tenv" ]; then
    install -m 0600 "$here/tune.env.example" "$tenv"
    [ -n "$tunetoken" ] || { tunetoken="$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"; newtunetoken=1; }
  fi
  [ -n "$tunetoken" ] && setkv "$tenv" TUNE_TOKEN "$tunetoken"
  chmod 600 "$tenv"
  ptdir="$(sed -n 's/^PI_TUNE_DIR=//p' "$tenv")"; ptdir="${ptdir:-/opt/pi-tune}"
  if [ -d "$ptdir/.git" ]; then
    git -C "$ptdir" pull -q --ff-only || echo "note: could not update $ptdir (local changes?); keeping the current version"
  elif [ ! -e "$ptdir" ]; then
    command -v git >/dev/null || { echo "git is required for --tune: apt install git" >&2; exit 1; }
    git clone -q "$PI_TUNE_REPO" "$ptdir"
  fi
  install -m 0755 "$here/Pi-Fleet-tune.py" /usr/local/sbin/Pi-Fleet-tune
  install -m 0644 "$here/Pi-Fleet-tune.service" /etc/systemd/system/
  install -d -m 0700 /var/lib/Pi-Fleet/tune
  systemctl daemon-reload
  systemctl enable Pi-Fleet-tune.service >/dev/null
  systemctl restart Pi-Fleet-tune.service
elif [ "$tune" = off ]; then
  systemctl disable --now Pi-Fleet-tune.service >/dev/null 2>&1 || true
  echo "Pi-Fleet-tune stopped and disabled (pi-tune and its backups are left in place)"
fi

if [ -n "$auto" ]; then
  /usr/local/sbin/Pi-Fleet-schedule update "$auto"
fi
if [ -n "$backup" ]; then
  benv=/etc/Pi-Fleet/backup.env
  if [ ! -f "$benv" ]; then
    install -m 0600 "$here/backup.env.example" "$benv"
    echo "created $benv: fill in RESTIC_REPOSITORY, RESTIC_PASSWORD and PIHOLE_PASSWORD"
  fi
  command -v restic >/dev/null || echo "note: restic is not installed yet: apt install restic"
  /usr/local/sbin/Pi-Fleet-schedule backup "$backup"
fi
/usr/local/sbin/Pi-Fleet-update --record >/dev/null 2>&1 || true

[ "$quiet" -eq 1 ] && exit 0
sleep 1
systemctl --no-pager --lines=0 status Pi-Fleet-agent.service || true
p="$(sed -n 's/^PORT=//p' "$env")"
echo
echo "Pi-Fleet-agent is running on port ${p:-8822}."
if [ "$newtoken" -eq 1 ]; then
  echo "New token (put it in the dashboard .env as AGENT_TOKEN, and pass it with --token on the other Pis):"
  echo "  $(sed -n 's/^AGENT_TOKEN=//p' "$env")"
else
  echo "Token: unchanged (sudo grep AGENT_TOKEN $env to see it)"
fi
if [ "$tune" = on ] || [ "$tune" = keep ]; then
  tp="$(sed -n 's/^TUNE_PORT=//p' /etc/Pi-Fleet/tune.env)"
  echo "Pi-Fleet-tune is running on port ${tp:-8823} (pi-tune: $(sed -n 's/^PI_TUNE_DIR=//p' /etc/Pi-Fleet/tune.env))."
  if [ "$newtunetoken" -eq 1 ]; then
    echo "New tune token (type it into the dashboard's Tune tab; pass it with --tune-token on the other Pis):"
    echo "  $(sed -n 's/^TUNE_TOKEN=//p' /etc/Pi-Fleet/tune.env)"
  fi
fi
for t in smartctl vcgencmd docker; do
  command -v "$t" >/dev/null || echo "note: $t not found; that part of the card will show as unavailable"
done
/usr/local/sbin/Pi-Fleet-schedule
echo "test: curl -s -H \"Authorization: Bearer <token>\" http://127.0.0.1:${p:-8822}/api/node | head -c 300"
