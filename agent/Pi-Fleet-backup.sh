#!/bin/bash
# Pi-Fleet backup: encrypted restic snapshot of this Pi to a rest-server (on Golem, ideally --append-only),
# modelled on vpsdashboard's vpsdash-backup.
#   - Pi-hole config through its own API (Teleporter zip: lists, rules, groups, clients, local DNS, settings)
#   - BACKUP_PATHS, plus the bind mounts and named volumes of running containers (BACKUP_DOCKER_MOUNTS=1)
#   - consistent copies of SQLITE_DBS
# Weekly (Sundays) it also runs `restic check --read-data-subset=5%`.
# Config: /etc/Pi-Fleet/backup.env   Status (read by the agent): /var/lib/Pi-Fleet/backup.json
# Run by Pi-Fleet-backup.timer. Manual run: systemctl start Pi-Fleet-backup  (log: /var/lib/Pi-Fleet/backup-last.log)
set -uo pipefail
umask 077

CONF=/etc/Pi-Fleet/backup.env
STATE=/var/lib/Pi-Fleet
STAGE=$STATE/backup-staging
LOG=$STATE/backup-last.log
mkdir -p "$STATE"; chmod 755 "$STATE"
exec 9>"$STATE/backup.lock"
flock -n 9 || { echo "another backup is running"; exit 1; }

START=$(date +%s)
: > "$LOG"; chmod 600 "$LOG"
log() { echo "$(date '+%F %T') $*" | tee -a "$LOG"; }
mask() { sed -E 's#(://[^:/@]+:)[^@]+@#\1***@#g'; }

write_status() {  # result message [summary-json]
  python3 - "$STATE/backup.json" "$1" "$2" "${3:-{\}}" "$START" "${BACKUP_SCHEDULE:-}" <<'PY'
import json, sys, time, os
path, result, message, summary, start, sched = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4], int(sys.argv[5]), sys.argv[6]
try:
    old = json.load(open(path))
except Exception:
    old = {}
try:
    s = json.loads(summary)
except Exception:
    s = {}
now = int(time.time())
st = {"lastRun": now, "lastResult": result, "message": message, "durationSec": now - start, "schedule": sched,
      "lastSuccess": old.get("lastSuccess"), "lastSnapshot": old.get("lastSnapshot"), "lastCheck": old.get("lastCheck")}
if result == "ok":
    st["lastSuccess"] = now
    st["lastSnapshot"] = {"id": s.get("snapshot_id", "")[:8], "dataAdded": s.get("data_added"),
                          "filesNew": s.get("files_new"), "filesChanged": s.get("files_changed"),
                          "totalFiles": s.get("total_files_processed"), "totalBytes": s.get("total_bytes_processed")}
    if os.environ.get("CHECKED") == "1":
        st["lastCheck"] = now
tmp = path + ".tmp"
json.dump(st, open(tmp, "w"))
os.chmod(tmp, 0o644)
os.replace(tmp, path)
PY
}

fail() { log "FAILED: $1"; write_status error "$1"; exit 1; }

[ -r "$CONF" ] || fail "$CONF is missing (sudo ./agent/install-agent.sh --backup daily creates it)"
# Read KEY=value lines without executing anything: values may contain spaces, $, quotes or backticks.
while IFS= read -r line || [ -n "$line" ]; do
  line="${line#"${line%%[![:space:]]*}"}"          # trim leading blanks
  case "$line" in ''|'#'*) continue ;; esac
  key="${line%%=*}"; val="${line#*=}"
  [[ "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] && [ "$key" != "$line" ] || continue
  if [[ "$val" =~ ^\"(.*)\"[[:space:]]*(#.*)?$ ]] || [[ "$val" =~ ^\'(.*)\'[[:space:]]*(#.*)?$ ]]; then
    val="${BASH_REMATCH[1]}"                       # quoted value
  else
    val="${val%%[[:space:]]#*}"                    # unquoted: drop a trailing " # comment"
    val="${val%"${val##*[![:space:]]}"}"           # and trailing blanks
  fi
  export "$key=$val"
done <"$CONF"
case "${RESTIC_REPOSITORY:-}" in ""|*USER:PASS*|*100.x.y.z*) fail "set RESTIC_REPOSITORY in $CONF" ;; esac
if [ -n "${RESTIC_REST_USERNAME:-}" ] && [ -z "${RESTIC_REST_PASSWORD:-}" ]; then fail "set RESTIC_REST_PASSWORD in $CONF"; fi
[ -n "${RESTIC_PASSWORD:-}" ] && [ "${RESTIC_PASSWORD}" != "change-me" ] || fail "set RESTIC_PASSWORD in $CONF"
command -v restic >/dev/null || fail "restic is not installed (apt install restic)"

rm -rf "$STAGE"; mkdir -p "$STAGE"; chmod 700 "$STAGE"

# 1. Pi-hole Teleporter export (portable across Pi-hole versions; restore it in Pi-hole: Settings > Teleporter)
if [ -n "${PIHOLE_URL:-}" ]; then
  log "exporting Pi-hole config (Teleporter)"
  python3 - "$PIHOLE_URL" "$STAGE/pihole-teleporter.zip" >>"$LOG" 2>&1 <<'PY' || fail "Pi-hole Teleporter export failed (check PIHOLE_URL / PIHOLE_PASSWORD)"
import json, os, sys, urllib.request
base, out = sys.argv[1].rstrip("/") + "/api", sys.argv[2]
pw = os.environ.get("PIHOLE_PASSWORD", "")
h = {}
if pw:
    r = urllib.request.Request(base + "/auth", json.dumps({"password": pw}).encode(), {"Content-Type": "application/json"})
    sess = json.load(urllib.request.urlopen(r, timeout=15)).get("session") or {}
    if not sess.get("valid"):
        sys.exit("Pi-hole login failed")
    h["X-FTL-SID"] = sess["sid"]
try:
    with urllib.request.urlopen(urllib.request.Request(base + "/teleporter", headers=h), timeout=120) as r:
        data = r.read()
finally:
    if h:
        try:
            urllib.request.urlopen(urllib.request.Request(base + "/auth", headers=h, method="DELETE"), timeout=10)
        except Exception:
            pass
if not data.startswith(b"PK"):
    sys.exit("Teleporter answer is not a zip file")
open(out, "wb").write(data)
print(f"teleporter: {len(data)} bytes")
PY
fi

# 2. What the containers keep on disk (finds Pi-hole's and Unbound's data wherever the installer put it)
DOCKER_PATHS=""
if [ "${BACKUP_DOCKER_MOUNTS:-1}" = 1 ] && command -v docker >/dev/null; then
  ids=$(docker ps -q 2>/dev/null)
  if [ -n "$ids" ]; then
    # shellcheck disable=SC2086
    DOCKER_PATHS=$(docker inspect $ids 2>/dev/null | python3 -c '
import json, sys
seen = set()
for c in json.load(sys.stdin):
    for m in c.get("Mounts", []):
        src = m.get("Source") or ""
        if m.get("Type") in ("bind", "volume") and src.startswith("/") and not src.startswith(("/proc", "/sys", "/dev", "/run", "/var/run")) and src not in seen and " " not in src:
            seen.add(src); print(src)')
    docker ps --format '{{.Names}}\t{{.Image}}\t{{.Status}}' > "$STAGE/containers.txt" 2>/dev/null
    for id in $ids; do
      n=$(docker inspect -f '{{.Name}}' "$id" | tr -d /)
      docker inspect "$id" > "$STAGE/container-$n.json" 2>/dev/null
    done
    log "container data: $(echo "$DOCKER_PATHS" | grep -c . ) path(s)"
  fi
fi

# 3. Consistent copies of SQLite databases (live files are excluded below)
if [ -n "${SQLITE_DBS:-}" ]; then
  mkdir -p "$STAGE/sqlite"
  # shellcheck disable=SC2086
  python3 - "$STAGE/sqlite" $SQLITE_DBS >>"$LOG" 2>&1 <<'PY' || fail "SQLite copy failed"
import sqlite3, sys, os
out = sys.argv[1]
for src in sys.argv[2:]:
    if not os.path.exists(src):
        print("missing", src); continue
    dst = os.path.join(out, src.strip("/").replace("/", "__"))
    s = sqlite3.connect(f"file:{src}?mode=ro", uri=True); d = sqlite3.connect(dst)
    s.backup(d); d.close(); s.close()
    print("copied", src)
PY
fi

# 4. Repository (created on first run; append-only still allows init)
HOSTPORT=$(sed -E 's#^rest:https?://([^@]*@)?([^/]+)/.*#\2#' <<<"$RESTIC_REPOSITORY")
if ! curl -s -o /dev/null --max-time 10 "http://$HOSTPORT/"; then
  fail "backup receiver not reachable at $HOSTPORT (is the rest-server container on Golem running?)"
fi
if ! restic cat config >/dev/null 2>"$STATE/restic.err"; then
  mask <"$STATE/restic.err" >>"$LOG"
  log "repository not found, initialising"
  restic init 2>&1 | mask >>"$LOG"; [ "${PIPESTATUS[0]}" = 0 ] || fail "cannot reach or create the repository at $HOSTPORT"
fi

# 5. Backup (paths that don't exist are dropped, so one missing folder can't fail the whole run)
EXCL=(); set -f; for e in ${BACKUP_EXCLUDES:-}; do EXCL+=(--exclude "$e"); done; set +f   # patterns go to restic as written
PATHS=()
# BACKUP_PATHS / DOCKER_PATHS are word-split on purpose (paths must not contain spaces)
# shellcheck disable=SC2086
for p in $BACKUP_PATHS $DOCKER_PATHS /usr/local/sbin/Pi-Fleet-backup "$STAGE"; do
  if [ -e "$p" ]; then PATHS+=("$p"); else log "skipping missing path: $p"; fi
done
log "backing up: ${PATHS[*]}"
restic backup --json --tag Pi-Fleet --host "$(hostname)" "${EXCL[@]}" "${PATHS[@]}" \
  >"$STATE/restic.out" 2>"$STATE/restic.err"
rc=$?
# restic --json reports errors as JSON lines on stderr; keep them readable and without secrets
mask <"$STATE/restic.err" | grep -v '"message_type":"status"' | tail -40 >>"$LOG"
SUMMARY=$(grep '"message_type":"summary"' "$STATE/restic.out" | tail -1)
rm -f "$STATE/restic.out" "$STATE/restic.err"
# exit 3 = snapshot made but some files couldn't be read (they're listed above): still a usable backup
[ -n "$SUMMARY" ] || fail "restic backup failed with exit code $rc (see $LOG)"
[ "$rc" = 3 ] && log "warning: some files could not be read (see above)"
log "snapshot done: $SUMMARY"

# 6. Weekly integrity check (Sundays): structure plus a 5% sample of the data
export CHECKED=0
if [ "$(date +%u)" = 7 ]; then
  log "weekly check"
  restic check --read-data-subset=5% 2>&1 | mask >>"$LOG"; [ "${PIPESTATUS[0]}" = 0 ] || fail "restic check reported problems (see $LOG)"
  CHECKED=1
fi

rm -rf "$STAGE"
export CHECKED; write_status ok "Backup completed" "$SUMMARY"
log "ok"
