#!/usr/bin/env python3
"""Pi-Fleet agent: a small, read-only, stdlib-only metrics endpoint for one Raspberry Pi.

GET /api/node   (Authorization: Bearer <AGENT_TOKEN>)  -> one JSON snapshot of this Pi
GET /api/tune   (Bearer AGENT_TOKEN, ?refresh=1)        -> pi-tune findings (`pi-tune.sh --report --json`), cached 10 min
GET /healthz    (no auth)                              -> "ok"

What it reads (every source is optional; a missing one is reported as null):
  - model, OS, kernel, uptime, load, CPU %, CPU clock, memory, swap, root filesystem
  - SoC temperature (thermal_zone0) and fan speed (any hwmon fan1_input, e.g. the Pi 5 fan)
  - throttle flags: `vcgencmd get_throttled`, else the firmware sysfs node, else the
    rpi_volt hwmon under-voltage alarm (current state only)
  - core voltage and, on a Pi 5, the 5 V input rail (`vcgencmd pmic_read_adc EXT5V_V`)
  - network and disk throughput, root disk SMART (smartctl -j, cached 10 min)
  - Docker containers through /var/run/docker.sock (GET only), cached 30 s
  - pending apt upgrades (simulated, cached 1 h) and /var/run/reboot-required
  - optional Unbound stats: UNBOUND_CMD (e.g. "docker exec unbound unbound-control stats_noreset")

Settings come from the environment (/etc/Pi-Fleet/agent.env under systemd).
"""
import glob, hmac, http.client, json, os, re, shlex, socket, subprocess, threading, time
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

VERSION = "0.3.0"
BIND = os.environ.get("BIND", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8822"))
TOKEN = os.environ.get("AGENT_TOKEN", "")
ROLE = os.environ.get("ROLE", "")
UNBOUND_CMD = os.environ.get("UNBOUND_CMD", "")
DOCKER_SOCK = os.environ.get("DOCKER_SOCK", "/var/run/docker.sock")
PI_TUNE_DIR = os.environ.get("PI_TUNE_DIR", "/opt/pi-tune")
SAMPLE_SECONDS = 5


def _read(path, default=None):
    try:
        with open(path, "rb") as f:
            return f.read().decode(errors="replace").strip("\x00\n ")
    except OSError:
        return default


def _num(path, scale=1.0):
    v = _read(path)
    try:
        return float(v) / scale
    except (TypeError, ValueError):
        return None


def _run(cmd, timeout=10):
    """Run a command (list, no shell). Returns stdout or None."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.stdout if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


class Cached:
    def __init__(self, fn, ttl):
        self.fn, self.ttl, self.at, self.val, self.lock = fn, ttl, 0, None, threading.Lock()

    def get(self):
        with self.lock:
            if self.at == 0 or time.time() - self.at >= self.ttl:
                try:
                    self.val = self.fn()
                except Exception as e:  # a broken source must never break the endpoint
                    self.val = {"error": str(e)[:200]}
                self.at = time.time()
            return self.val


# ---------------- sampler: CPU %, net and disk rates ----------------
_rates = {"cpu": None, "net": {}, "disk": {}}


def _cpu_times():
    line = _read("/proc/stat", "").splitlines()[0].split()[1:]
    vals = [int(x) for x in line]
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
    return sum(vals), idle


def _net_bytes():
    out = {}
    for line in (_read("/proc/net/dev", "") or "").splitlines()[2:]:
        name, rest = line.split(":", 1)
        name, f = name.strip(), rest.split()
        if name == "lo" or name.startswith(("veth", "docker", "br-")):
            continue
        out[name] = (int(f[0]), int(f[8]))
    return out


def _disk_bytes():
    out = {}
    for line in (_read("/proc/diskstats", "") or "").splitlines():
        f = line.split()
        if len(f) > 9 and re.fullmatch(r"(sd[a-z]+|mmcblk\d+|nvme\d+n\d+)", f[2]):
            out[f[2]] = (int(f[5]) * 512, int(f[9]) * 512)
    return out


def _sampler():
    prev_cpu, prev_net, prev_disk, prev_t = _cpu_times(), _net_bytes(), _disk_bytes(), time.time()
    while True:
        time.sleep(SAMPLE_SECONDS)
        try:
            cpu, net, disk, t = _cpu_times(), _net_bytes(), _disk_bytes(), time.time()
            dt_ = max(t - prev_t, 0.001)
            dtot, didle = cpu[0] - prev_cpu[0], cpu[1] - prev_cpu[1]
            _rates["cpu"] = round(100.0 * (dtot - didle) / dtot, 1) if dtot > 0 else 0.0
            _rates["net"] = {k: {"rx_bps": max(0, (v[0] - prev_net[k][0]) / dt_), "tx_bps": max(0, (v[1] - prev_net[k][1]) / dt_)}
                             for k, v in net.items() if k in prev_net}
            _rates["disk"] = {k: {"read_bps": max(0, (v[0] - prev_disk[k][0]) / dt_), "write_bps": max(0, (v[1] - prev_disk[k][1]) / dt_)}
                              for k, v in disk.items() if k in prev_disk}
            prev_cpu, prev_net, prev_disk, prev_t = cpu, net, disk, t
        except Exception:
            pass


# ---------------- static-ish facts ----------------
def _os_release():
    rel = {}
    for line in (_read("/etc/os-release", "") or "").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            rel[k] = v.strip('"')
    return rel.get("PRETTY_NAME") or rel.get("NAME")


def _addresses():
    out = _run(["ip", "-j", "-4", "addr", "show"])
    try:
        res = []
        for ifc in json.loads(out or "[]"):
            for a in ifc.get("addr_info", []):
                if ifc.get("ifname") != "lo" and not ifc.get("ifname", "").startswith(("docker", "br-", "veth")):
                    res.append({"iface": ifc.get("ifname"), "addr": a.get("local")})
        return res
    except ValueError:
        return []


# ---------------- power / thermal ----------------
THROTTLE_BITS = {
    "under_voltage": 0, "freq_capped": 1, "throttled": 2, "soft_temp_limit": 3,
}


def _throttled():
    raw, source = None, None
    out = _run(["vcgencmd", "get_throttled"], timeout=5)
    if out and "=" in out:
        try:
            raw, source = int(out.split("=", 1)[1].strip(), 16), "vcgencmd"
        except ValueError:
            pass
    if raw is None:
        for p in glob.glob("/sys/devices/platform/soc/soc:firmware/get_throttled") + \
                 glob.glob("/sys/devices/platform/*firmware*/get_throttled"):
            v = _read(p)
            if v:
                try:
                    raw, source = int(v, 16), "sysfs"
                    break
                except ValueError:
                    pass
    if raw is not None:
        flags = {k: {"now": bool(raw >> b & 1), "since_boot": bool(raw >> (b + 16) & 1)} for k, b in THROTTLE_BITS.items()}
        return {"raw": hex(raw), "source": source, "flags": flags}
    # last resort: rpi_volt hwmon only knows "under-voltage right now"
    for d in glob.glob("/sys/class/hwmon/hwmon*"):
        if _read(f"{d}/name") == "rpi_volt":
            uv = _read(f"{d}/in0_lcrit_alarm")
            if uv is not None:
                return {"raw": None, "source": "rpi_volt", "flags": {"under_voltage": {"now": uv == "1", "since_boot": None}}}
    return None


def _volts():
    out = {}
    core = _run(["vcgencmd", "measure_volts", "core"], timeout=5)
    m = re.search(r"([\d.]+)V", core or "")
    if m:
        out["core"] = float(m.group(1))
    ext = _run(["vcgencmd", "pmic_read_adc", "EXT5V_V"], timeout=5)   # Pi 5 only
    m = re.search(r"=([\d.]+)V", ext or "")
    if m:
        out["ext5v"] = float(m.group(1))
    return out or None


def _temps():
    soc = _num("/sys/class/thermal/thermal_zone0/temp", 1000)
    fan = None
    for p in glob.glob("/sys/devices/platform/cooling_fan/hwmon/hwmon*/fan1_input") + glob.glob("/sys/class/hwmon/hwmon*/fan1_input"):
        fan = _num(p)
        if fan is not None:
            break
    return soc, fan


# ---------------- storage ----------------
def _root_device():
    dev = None
    for line in (_read("/proc/mounts", "") or "").splitlines():
        f = line.split()
        if len(f) > 1 and f[1] == "/":
            dev = f[0]
    if not dev or not dev.startswith("/dev/"):
        return None, None
    part = os.path.basename(os.path.realpath(dev))
    parent = os.path.basename(os.path.dirname(os.path.realpath(f"/sys/class/block/{part}")))
    disk = parent if os.path.exists(f"/sys/block/{parent}") else part
    return part, disk


def _smart():
    _, disk = _root_device()
    if not disk:
        return None
    if disk.startswith("mmcblk"):
        return {"disk": disk, "type": "sd", "smart": None}
    info = {"disk": disk, "type": "nvme" if disk.startswith("nvme") else "ssd"}
    data = None
    for extra in ([], ["-d", "sat"]):
        out = subprocess.run(["smartctl", "-j", "-H", "-A", "-i", *extra, f"/dev/{disk}"], capture_output=True, text=True, timeout=20) \
            if _which("smartctl") else None
        if out is None:
            info["smart"] = "smartctl not installed"
            return info
        try:
            data = json.loads(out.stdout or "{}")
        except ValueError:
            data = None
        if data and "smart_status" in data:
            break
    if not data or "smart_status" not in data:
        info["smart"] = "not available through this USB bridge"
        return info
    attrs = {a.get("id"): a for a in (data.get("ata_smart_attributes") or {}).get("table", [])}
    wear = None
    for aid in (231, 202, 177, 233):   # vendor "life left" style attributes, normalized value counts down from 100
        if aid in attrs and isinstance(attrs[aid].get("value"), int) and attrs[aid]["value"] <= 100:
            wear = 100 - attrs[aid]["value"]
            break
    nv = data.get("nvme_smart_health_information_log") or {}
    if wear is None and "percentage_used" in nv:
        wear = nv["percentage_used"]
    written = None
    if 241 in attrs and isinstance(attrs[241].get("raw", {}).get("value"), int):
        written = attrs[241]["raw"]["value"] * 512
    elif "data_units_written" in nv:
        written = nv["data_units_written"] * 512000
    info.update({
        "model": data.get("model_name"),
        "passed": (data.get("smart_status") or {}).get("passed"),
        "temp_c": (data.get("temperature") or {}).get("current"),
        "power_on_hours": (data.get("power_on_time") or {}).get("hours"),
        "wear_pct": wear,
        "written_bytes": written,
    })
    return info


def _which(name):
    return any(os.access(os.path.join(p, name), os.X_OK) for p in os.environ.get("PATH", "/usr/sbin:/usr/bin").split(":"))


def _filesystem():
    try:
        st = os.statvfs("/")
        total, free = st.f_blocks * st.f_frsize, st.f_bavail * st.f_frsize
        return {"total": total, "used": total - free, "pct": round(100 * (total - free) / total, 1) if total else None}
    except OSError:
        return None


# ---------------- docker ----------------
class _UnixHTTP(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=5)
        self.path_ = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(5)
        self.sock.connect(self.path_)


def _docker_get(path):
    c = _UnixHTTP(DOCKER_SOCK)
    try:
        c.request("GET", path)
        r = c.getresponse()
        return json.loads(r.read() or b"null") if r.status == 200 else None
    finally:
        c.close()


def _docker():
    if not os.path.exists(DOCKER_SOCK):
        return None
    out = []
    for c in _docker_get("/containers/json?all=1") or []:
        name = (c.get("Names") or ["?"])[0].lstrip("/")
        ins = _docker_get(f"/containers/{c.get('Id')}/json") or {}
        st = ins.get("State") or {}
        out.append({
            "name": name, "image": c.get("Image"), "state": c.get("State"),
            "health": (st.get("Health") or {}).get("Status"),
            "restarts": ins.get("RestartCount"), "started": st.get("StartedAt"),
        })
    stats = {}
    for c in out:
        if c["state"] == "running":
            s = _docker_get(f"/containers/{c['name']}/stats?stream=false&one-shot=true") or {}
            mem = (s.get("memory_stats") or {})
            used = mem.get("usage")
            cache = (mem.get("stats") or {}).get("inactive_file", 0)
            stats[c["name"]] = used - cache if isinstance(used, int) else None
    for c in out:
        c["mem_bytes"] = stats.get(c["name"])
    return sorted(out, key=lambda c: c["name"])


# ---------------- apt / reboot ----------------
def _updates():
    out = _run(["nice", "-n", "19", "apt-get", "-s", "-o", "Debug::NoLocking=1", "-o", "Dir::Cache::pkgcache=", "-o", "Dir::Cache::srcpkgcache=",
                "dist-upgrade"], timeout=120)
    if out is None:
        return None
    pkgs = [ln.split()[1] for ln in out.splitlines() if ln.startswith("Inst ")]
    lists = glob.glob("/var/lib/apt/lists/*_InRelease")
    return {"count": len(pkgs), "packages": pkgs[:50], "lists_age_s": int(time.time() - max(os.path.getmtime(p) for p in lists)) if lists else None}


# ---------------- unbound ----------------
def _unbound():
    if not UNBOUND_CMD:
        return None
    out = _run(shlex.split(UNBOUND_CMD), timeout=10)
    if out is None:
        return {"error": "UNBOUND_CMD failed"}
    kv = dict(ln.split("=", 1) for ln in out.splitlines() if "=" in ln)

    def f(k):
        try:
            return float(kv[k])
        except (KeyError, ValueError):
            return None
    q, hits = f("total.num.queries"), f("total.num.cachehits")
    return {
        "queries": q, "cache_hits": hits, "cache_miss": f("total.num.cachemiss"),
        "cache_hit_pct": round(100 * hits / q, 1) if q and hits is not None else None,
        "prefetch": f("total.num.prefetch"),
        "recursion_avg_ms": round(f("total.recursion.time.avg") * 1000, 1) if f("total.recursion.time.avg") is not None else None,
        "recursion_median_ms": round(f("total.recursion.time.median") * 1000, 1) if f("total.recursion.time.median") is not None else None,
        "secure": f("num.answer.secure"), "bogus": f("num.answer.bogus"),
    }


def _state(name):
    try:
        with open(f"/var/lib/Pi-Fleet/{name}.json") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


_c_smart = Cached(_smart, 600)
_c_docker = Cached(_docker, 30)
_c_updates = Cached(_updates, 3600)
_c_unbound = Cached(_unbound, 30)
_c_addr = Cached(_addresses, 300)
_c_throttle = Cached(_throttled, 5)
_c_volts = Cached(_volts, 30)


def _tune():
    """pi-tune's report (read-only: --report never changes anything)."""
    exe = os.path.join(PI_TUNE_DIR, "pi-tune.sh")
    if not os.path.isfile(exe):
        return {"installed": False}
    try:
        r = subprocess.run(["bash", exe, "--report", "--json", "--no-tui"], capture_output=True, text=True, timeout=60,
                           env={"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/tmp", "LANG": "C.UTF-8"})
        d = json.loads(r.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        return {"installed": True, "error": f"pi-tune report failed: {str(e)[:160]}"}
    d["installed"] = True
    return d


_c_tune = Cached(_tune, 600)


def snapshot():
    mi = {}
    for line in (_read("/proc/meminfo", "") or "").splitlines():
        k, _, v = line.partition(":")
        try:
            mi[k] = int(v.split()[0]) * 1024
        except (IndexError, ValueError):
            pass
    soc, fan = _temps()
    up = _num("/proc/uptime")
    if up is None:
        up = float((_read("/proc/uptime", "0") or "0").split()[0])
    load = (_read("/proc/loadavg", "0 0 0") or "0 0 0").split()[:3]
    freq = _num("/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq", 1000)
    total, avail = mi.get("MemTotal"), mi.get("MemAvailable")
    return {
        "agent": VERSION, "ts": int(time.time()),
        "hostname": socket.gethostname(), "role": ROLE,
        "model": _read("/proc/device-tree/model"), "os": _os_release(), "kernel": os.uname().release, "arch": os.uname().machine,
        "uptime_s": int(up), "load": [float(x) for x in load], "cpu_pct": _rates["cpu"],
        "cpu_mhz": round(freq) if freq else None, "cpu_count": os.cpu_count(),
        "temp_c": round(soc, 1) if soc is not None else None, "fan_rpm": fan,
        "throttle": _c_throttle.get(), "volts": _c_volts.get(),
        "mem": {"total": total, "available": avail, "used": total - avail if total and avail is not None else None,
                "cache": (mi.get("Cached", 0) + mi.get("Buffers", 0)) if mi else None,
                "swap_total": mi.get("SwapTotal"), "swap_used": (mi.get("SwapTotal", 0) - mi.get("SwapFree", 0)) if mi else None},
        "fs": _filesystem(), "boot_disk": _root_device()[1], "storage": _c_smart.get(),
        "net": _rates["net"], "disk_io": _rates["disk"], "addresses": _c_addr.get(),
        "containers": _c_docker.get(), "updates": _c_updates.get(),
        "reboot_required": os.path.exists("/var/run/reboot-required"), "unbound": _c_unbound.get(),
        "pifleet": {"update": _state("update"), "backup": _state("backup")},
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "Pi-Fleet-agent/" + VERSION

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/healthz":
            return self._send(200, b"ok", "text/plain")
        path, _, query = self.path.partition("?")
        if path not in ("/api/node", "/api/tune"):
            return self._send(404, {"error": "not found"})
        if TOKEN:
            got = self.headers.get("Authorization", "")
            if not hmac.compare_digest(got.encode(), f"Bearer {TOKEN}".encode()):
                return self._send(401, {"error": "bad or missing token"})
        if path == "/api/tune":
            if "refresh=1" in query.split("&"):
                with _c_tune.lock:
                    _c_tune.at = 0
            return self._send(200, _c_tune.get())
        self._send(200, snapshot())

    def log_message(self, *a):
        pass


def main():
    if not TOKEN:
        print("Pi-Fleet-agent: AGENT_TOKEN is empty; /api/node is open to anyone who can reach this port", flush=True)
    threading.Thread(target=_sampler, daemon=True).start()
    for c in (_c_smart, _c_docker, _c_updates, _c_unbound):   # warm slow caches in the background
        threading.Thread(target=c.get, daemon=True).start()
    srv = ThreadingHTTPServer((BIND, PORT), Handler)
    print(f"Pi-Fleet-agent {VERSION} listening on {BIND}:{PORT}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
