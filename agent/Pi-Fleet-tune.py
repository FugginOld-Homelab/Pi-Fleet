#!/usr/bin/env python3
"""Pi-Fleet tune runner: starts pi-tune runs on this Pi for the dashboard's Tune tab, and serves their output.

Separate from Pi-Fleet-agent on purpose: the agent only reads; this is the one piece that changes the Pi,
so it has its own port and its own token (TUNE_TOKEN), which the dashboard never stores.

It never runs a command it was sent. The only things it will start are:
  pi-tune.sh --apply [--dry-run] --ids <ids pi-tune itself lists>
  pi-tune.sh --revert <YYYYmmdd-HHMMSS | last>
Each run is a transient systemd unit (systemd-run), so it keeps going if the page, the network or this
service goes away, and pi-tune's own lock stops two runs from overlapping.

All endpoints need "Authorization: Bearer <TUNE_TOKEN>":
  POST /api/tune/run   {"action": "apply"|"dry-run"|"revert", "ids": [...], "ts": "..."}  -> {"run": id}
  GET  /api/tune/runs                                   -> recent runs with status
  GET  /api/tune/log?run=ID&offset=N                    -> {"data", "offset", "done", "exit", "rollback"}
GET /healthz (no auth) -> "ok"
"""
import hmac, json, os, re, secrets, subprocess, sys, threading, time
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

VERSION = "0.1.0"
BIND = os.environ.get("BIND", "0.0.0.0")
PORT = int(os.environ.get("TUNE_PORT", "8823"))
TOKEN = os.environ.get("TUNE_TOKEN", "")
PI_TUNE_DIR = os.environ.get("PI_TUNE_DIR", "/opt/pi-tune")
RUN_DIR = os.environ.get("RUN_DIR", "/var/lib/Pi-Fleet/tune")
KEEP_RUNS = 50
MAX_CHUNK = 64 * 1024
SYSTEMD_RUN = os.environ.get("SYSTEMD_RUN", "systemd-run")   # overridable for tests only

ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")
TS_RE = re.compile(r"^(\d{8}-\d{6}|last)$")
RUN_RE = re.compile(r"^\d{8}-\d{6}-[0-9a-f]{4}$")
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
START_LOCK = threading.Lock()
ENV = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8", "HOME": "/root"}


def pi_tune():
    return os.path.join(PI_TUNE_DIR, "pi-tune.sh")


def known_ids():
    """Check IDs as pi-tune itself lists them; nothing else can be passed to --ids."""
    r = subprocess.run(["bash", pi_tune(), "--list", "--no-tui"], capture_output=True, text=True, timeout=60, env=ENV)
    return {line.split()[0] for line in r.stdout.splitlines() if line.strip()}


def meta_path(run):
    return os.path.join(RUN_DIR, run + ".json")


def log_path(run):
    return os.path.join(RUN_DIR, run + ".log")


def unit_name(run):
    return "Pi-Fleet-tune-run-" + run


def unit_active(run):
    r = subprocess.run(["systemctl", "is-active", "--quiet", unit_name(run) + ".service"], env=ENV)
    return r.returncode == 0


def status(run):
    """Exit code from the '@@exit N' line the wrapper prints last, plus the rollback point pi-tune names."""
    try:
        with open(meta_path(run)) as f:
            m = json.load(f)
    except (OSError, ValueError):
        return None
    tail = b""
    try:
        with open(log_path(run), "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 8192))
            tail = f.read()
    except OSError:
        pass
    text = ANSI_RE.sub("", tail.decode("utf-8", "replace"))
    ex = re.findall(r"^@@exit (\d+)$", text, re.M)
    m["exit"] = int(ex[-1]) if ex else None
    if m["exit"] is not None:
        m["state"] = "done"
    elif unit_active(run):
        m["state"] = "running"
    else:
        m["state"] = "lost"        # unit gone without the exit line (killed, or the Pi rebooted mid-run)
    rb = re.findall(r"rollback point: --revert (\d{8}-\d{6})", text)
    m["rollback"] = rb[-1] if rb and m["action"] == "apply" else None
    m["reboot"] = "reboot is required" in text
    return m


def runs():
    names = sorted((f[:-5] for f in os.listdir(RUN_DIR) if f.endswith(".json") and RUN_RE.match(f[:-5])), reverse=True)
    return [s for s in (status(r) for r in names[:20]) if s]


def prune():
    names = sorted(f[:-5] for f in os.listdir(RUN_DIR) if f.endswith(".json") and RUN_RE.match(f[:-5]))
    for r in names[:-KEEP_RUNS]:
        for p in (meta_path(r), log_path(r)):
            try:
                os.unlink(p)
            except OSError:
                pass


def start(body):
    action = body.get("action")
    if action not in ("apply", "dry-run", "revert"):
        return 400, {"error": "action must be apply, dry-run or revert"}
    if not os.path.isfile(pi_tune()):
        return 503, {"error": f"pi-tune is not installed at {PI_TUNE_DIR}"}
    if action == "revert":
        ts = str(body.get("ts") or "")
        if not TS_RE.match(ts):
            return 400, {"error": "bad rollback point"}
        args, ids = ["--revert", ts], []
    else:
        ids = body.get("ids")
        if not isinstance(ids, list) or not 0 < len(ids) <= 20 or not all(isinstance(i, str) and ID_RE.match(i) for i in ids):
            return 400, {"error": "ids must be a list of 1-20 check IDs"}
        unknown = sorted(set(ids) - known_ids())
        if unknown:
            return 400, {"error": "unknown check(s): " + ", ".join(unknown)}
        args = ["--apply"] + (["--dry-run"] if action == "dry-run" else []) + ["--ids", ",".join(ids)]
        ts = None
    with START_LOCK:
        busy = [r for r in runs() if r["state"] == "running"]
        if busy:
            return 409, {"error": "a run is already in progress", "run": busy[0]["run"]}
        run = time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2)
        meta = {"run": run, "action": action, "ids": ids, "ts": ts, "started": int(time.time()), "args": args}
        with open(meta_path(run), "w") as f:
            json.dump(meta, f)
        log = log_path(run)
        open(log, "w").close()
        cmd = [SYSTEMD_RUN, "--unit=" + unit_name(run), "--collect", "--quiet",
               "-p", "StandardOutput=append:" + log, "-p", "StandardError=append:" + log,
               "-p", "RuntimeMaxSec=1800", "-p", "Description=pi-tune run from Pi-Fleet (" + action + ")",
               "--setenv=PI_TUNE_COLOR=1", "--setenv=PATH=" + ENV["PATH"],
               "/bin/bash", "-c", 'bash "$0" "$@" </dev/null; echo "@@exit $?"', pi_tune(), "--no-tui", *args]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30, env=ENV)
        if r.returncode != 0:
            with open(log, "a") as f:
                f.write(f"could not start the run: {r.stderr.strip()}\n@@exit 125\n")
            return 500, {"error": "systemd-run failed: " + r.stderr.strip()[:200], "run": run}
    prune()
    return 200, {"run": run}


def utf8_cut(data):
    """Length of the longest prefix of data that ends on a whole UTF-8 character."""
    j = len(data) - 1
    while j >= 0 and len(data) - j <= 3 and (data[j] & 0xC0) == 0x80:
        j -= 1
    if j < 0:
        return len(data)
    lead = data[j]
    need = 1 if lead < 0x80 else 2 if lead < 0xE0 else 3 if lead < 0xF0 else 4
    return len(data) if len(data) - j >= need else j


def read_log(run, offset):
    if not RUN_RE.match(run) or not os.path.exists(meta_path(run)):
        return 404, {"error": "no such run"}
    with open(log_path(run), "rb") as f:
        f.seek(offset)
        data = f.read(MAX_CHUNK)
    cut = utf8_cut(data)   # never split a character across two polls
    data = data[:cut]
    s = status(run)
    return 200, {"run": run, "data": data.decode("utf-8", "replace"), "offset": offset + len(data),
                 "done": s["state"] != "running", "state": s["state"], "exit": s["exit"],
                 "rollback": s["rollback"], "reboot": s["reboot"], "action": s["action"]}


class Handler(BaseHTTPRequestHandler):
    server_version = "Pi-Fleet-tune/" + VERSION

    def _send(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _authed(self):
        got = self.headers.get("Authorization", "")
        if hmac.compare_digest(got.encode(), f"Bearer {TOKEN}".encode()):
            return True
        time.sleep(0.5)          # slow down guessing
        self._send(401, {"error": "bad or missing tune token"})
        return False

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/healthz":
            data = b"ok"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", "2")
            self.end_headers()
            return self.wfile.write(data)
        if u.path not in ("/api/tune/runs", "/api/tune/log"):
            return self._send(404, {"error": "not found"})
        if not self._authed():
            return
        if u.path == "/api/tune/runs":
            return self._send(200, {"runs": runs(), "installed": os.path.isfile(pi_tune())})
        q = parse_qs(u.query)
        try:
            offset = max(0, int((q.get("offset") or ["0"])[0]))
        except ValueError:
            return self._send(400, {"error": "bad offset"})
        self._send(*read_log((q.get("run") or [""])[0], offset))

    def do_POST(self):
        if urlparse(self.path).path != "/api/tune/run":
            return self._send(404, {"error": "not found"})
        if not self._authed():
            return
        try:
            body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 4096)) or b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except (ValueError, TypeError):
            return self._send(400, {"error": "bad request"})
        try:
            self._send(*start(body))
        except (OSError, subprocess.SubprocessError) as e:
            self._send(500, {"error": str(e)[:200]})

    def log_message(self, fmt, *a):
        if self.command == "POST":
            print(f"{self.client_address[0]} {fmt % a}", flush=True)


def main():
    if not TOKEN:
        print("Pi-Fleet-tune: TUNE_TOKEN is empty; refusing to start (this service changes the Pi)", file=sys.stderr, flush=True)
        sys.exit(1)
    os.makedirs(RUN_DIR, mode=0o700, exist_ok=True)
    srv = ThreadingHTTPServer((BIND, PORT), Handler)
    print(f"Pi-Fleet-tune {VERSION} listening on {BIND}:{PORT}, pi-tune at {PI_TUNE_DIR}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
