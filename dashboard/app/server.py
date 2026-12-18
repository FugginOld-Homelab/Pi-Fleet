"""Pi-Fleet dashboard backend (stdlib only).

Polls, in background threads:
  - each Pi's Pi-Fleet-agent  (GET /api/node, Bearer AGENT_TOKEN)            every POLL_SECONDS
  - each Pi-hole v6 API       (POST /api/auth once, then X-FTL-SID)          summary 30 s, lists 60 s, config 5 min
  - optional nebula-sync container state through a read-only Docker API      every 60 s
Keeps 30 days of per-Pi samples (temp, CPU, memory, ...) in SQLite under DATA_DIR.

Serves static/index.html plus:
  GET  /api/live                    everything the page needs, from cache
  GET  /api/history?node=X&range=R  per-Pi history, R = 24h | 7d | 30d
  POST /api/blocking                pause / resume blocking on every Pi-hole (ALLOW_PAUSE=1 only)
  GET  /api/tune?node=X[&refresh=1] pi-tune findings, from that Pi's agent (read-only)
  GET  /api/tune/runs?node=X        \
  GET  /api/tune/log?node=X&run=..   > passed through to that Pi's Pi-Fleet-tune runner. The browser sends
  POST /api/tune/run?node=X         /  the tune token as X-Tune-Token; this server never stores it.
  GET  /healthz
"""
import hashlib, ipaddress, json, os, sqlite3, threading, time
import urllib.error, urllib.parse, urllib.request
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

SITE_NAME = os.environ.get("SITE_NAME") or "Pi-Fleet"
BIND = os.environ.get("BIND", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8821"))
NODES_FILE = os.environ.get("NODES_FILE", "/config/nodes.json")
DATA_DIR = os.environ.get("DATA_DIR", "/data")
AGENT_TOKEN = os.environ.get("AGENT_TOKEN", "")
PIHOLE_PASSWORD = os.environ.get("PIHOLE_PASSWORD", "")
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "10"))
SAMPLE_SECONDS = int(os.environ.get("SAMPLE_SECONDS", "60"))
RETENTION_DAYS = int(os.environ.get("RETENTION_DAYS", "30"))
ALLOW_PAUSE = os.environ.get("ALLOW_PAUSE", "0") == "1"
TUNE_PORT = int(os.environ.get("TUNE_PORT", "8823"))
DOCKER_API = os.environ.get("DOCKER_API", "").rstrip("/")          # e.g. http://192.168.2.248:2375 (a read-only socket proxy)
NEBULA_SYNC_CONTAINER = os.environ.get("NEBULA_SYNC_CONTAINER", "nebula-sync")
TEMP_WARN = float(os.environ.get("TEMP_WARN", "70"))
TEMP_CRIT = float(os.environ.get("TEMP_CRIT", "80"))
GRAVITY_MAX_AGE_DAYS = float(os.environ.get("GRAVITY_MAX_AGE_DAYS", "8"))
STATE_DIR = os.environ.get("STATE_DIR", "/state")
STATIC = os.path.join(os.path.dirname(__file__), "static")
BACKUP_MAX_AGE = {"hourly": 3 * 3600, "daily": 36 * 3600, "weekly": 8 * 86400, "monthly": 32 * 86400}
TAILNET = ipaddress.ip_network("100.64.0.0/10")


def load_nodes():
    with open(NODES_FILE) as f:
        cfg = json.load(f)
    nodes = cfg.get("nodes", cfg if isinstance(cfg, list) else [])
    for n in nodes:
        n.setdefault("role", "")
        for k in ("agent", "pihole"):
            if n.get(k):
                n[k] = n[k].rstrip("/")
        # Tune runner: "tune": "http://host:8823" in nodes.json, "tune": false to hide it, else the
        # agent's host on TUNE_PORT.
        if n.get("tune") is None and n.get("agent"):
            p = urllib.parse.urlparse(n["agent"])
            n["tune"] = f"{p.scheme}://{p.hostname}:{TUNE_PORT}"
        elif n.get("tune"):
            n["tune"] = n["tune"].rstrip("/")
    return nodes


NODES = load_nodes()
RESOLVERS = [n for n in NODES if n.get("pihole")]
STATE = {"nodes": {}, "pihole": {}, "drift": None, "nebula": None, "started": time.time()}
LOCK = threading.Lock()


def _http(url, method="GET", headers=None, body=None, timeout=8):
    data = json.dumps(body).encode() if body is not None else None
    h = {"Accept": "application/json", **(headers or {})}
    if data is not None:
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        return json.loads(raw) if raw else None


# ---------------- history (SQLite) ----------------
DB = None
DB_LOCK = threading.Lock()


def db_open():
    global DB
    os.makedirs(DATA_DIR, exist_ok=True)
    DB = sqlite3.connect(os.path.join(DATA_DIR, "Pi-Fleet.db"), check_same_thread=False)
    DB.execute("""CREATE TABLE IF NOT EXISTS samples (
        node TEXT, ts INTEGER, temp REAL, cpu REAL, mem REAL, load1 REAL, mhz REAL, fs REAL,
        net_rx REAL, net_tx REAL, disk_w REAL, throttle INTEGER)""")
    DB.execute("CREATE INDEX IF NOT EXISTS samples_node_ts ON samples(node, ts)")
    DB.commit()


def db_record(name, d):
    mem = d.get("mem") or {}
    fs = d.get("fs") or {}
    net = d.get("net") or {}
    disk = d.get("disk_io") or {}
    thr = d.get("throttle") or {}
    try:
        raw = int(thr.get("raw") or "0x0", 16)
    except (TypeError, ValueError):
        raw = 0
    row = (name, int(time.time()), d.get("temp_c"), d.get("cpu_pct"),
           round(100 * mem["used"] / mem["total"], 1) if mem.get("used") is not None and mem.get("total") else None,
           (d.get("load") or [None])[0], d.get("cpu_mhz"), fs.get("pct"),
           sum(v.get("rx_bps", 0) for v in net.values()), sum(v.get("tx_bps", 0) for v in net.values()),
           sum(v.get("write_bps", 0) for v in disk.values()), raw)
    with DB_LOCK:
        DB.execute("INSERT INTO samples VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", row)
        DB.commit()


def db_prune():
    with DB_LOCK:
        DB.execute("DELETE FROM samples WHERE ts < ?", (int(time.time()) - RETENTION_DAYS * 86400,))
        DB.commit()


RANGES = {"24h": (86400, 300), "7d": (7 * 86400, 1800), "30d": (30 * 86400, 7200)}


def db_history(node, rng):
    span, bucket = RANGES.get(rng, RANGES["24h"])
    since = int(time.time()) - span
    with DB_LOCK:
        rows = DB.execute(
            """SELECT (ts / ?) * ? AS b, AVG(temp), MAX(temp), AVG(cpu), AVG(mem), AVG(load1), AVG(mhz),
                      AVG(net_rx), AVG(net_tx), AVG(disk_w), MAX(throttle & 15)
               FROM samples WHERE node = ? AND ts >= ? GROUP BY b ORDER BY b""",
            (bucket, bucket, node, since)).fetchall()
    keys = ["ts", "temp", "temp_max", "cpu", "mem", "load1", "mhz", "net_rx", "net_tx", "disk_w", "throttle_now"]
    return {"node": node, "range": rng, "bucket": bucket,
            "points": [dict(zip(keys, (round(v, 2) if isinstance(v, float) else v for v in r))) for r in rows]}


# ---------------- agents ----------------
def poll_agents():
    last_sample = 0
    while True:
        sample = time.time() - last_sample >= SAMPLE_SECONDS
        for n in NODES:
            if not n.get("agent"):
                continue
            t0 = time.time()
            try:
                d = _http(f"{n['agent']}/api/node", headers={"Authorization": f"Bearer {AGENT_TOKEN}"} if AGENT_TOKEN else {})
                res = {"ok": True, "data": d, "at": time.time(), "ms": round((time.time() - t0) * 1000)}
                if sample:
                    db_record(n["name"], d)
            except urllib.error.HTTPError as e:
                res = {"ok": False, "error": "token rejected (401)" if e.code == 401 else f"HTTP {e.code}", "at": time.time()}
            except Exception as e:
                res = {"ok": False, "error": str(getattr(e, "reason", e))[:160], "at": time.time()}
            with LOCK:
                prev = STATE["nodes"].get(n["name"])
                if not res["ok"] and prev and prev.get("data"):
                    res["data"], res["data_at"] = prev["data"], prev.get("data_at", prev.get("at"))   # keep the last good snapshot
                elif res["ok"]:
                    res["data_at"] = res["at"]
                STATE["nodes"][n["name"]] = res
        if sample:
            last_sample = time.time()
            if int(last_sample) % 3600 < SAMPLE_SECONDS:
                db_prune()
        time.sleep(POLL_SECONDS)


# ---------------- Pi-hole v6 API ----------------
class Pihole:
    def __init__(self, node):
        self.name, self.base = node["name"], node["pihole"] + "/api"
        self.password = os.environ.get(node.get("password_env") or "", "") or PIHOLE_PASSWORD
        self.sid, self.lock = None, threading.Lock()

    def _auth(self):
        if not self.password:
            self.sid = None
            return
        r = _http(f"{self.base}/auth", "POST", body={"password": self.password})
        s = (r or {}).get("session") or {}
        if not s.get("valid"):
            raise RuntimeError(s.get("message") or "Pi-hole login failed (check the app password)")
        self.sid = s.get("sid")

    def call(self, path, method="GET", body=None):
        with self.lock:
            for attempt in (0, 1):
                if self.password and not self.sid:
                    self._auth()
                h = {"X-FTL-SID": self.sid} if self.sid else {}
                try:
                    return _http(self.base + path, method, headers=h, body=body)
                except urllib.error.HTTPError as e:
                    if e.code == 401 and attempt == 0:
                        self.sid = None
                        continue
                    raise


PH = {n["name"]: Pihole(n) for n in RESOLVERS}


def _set_ph(name, key, fn):
    try:
        val, err = fn(), None
    except Exception as e:
        val, err = None, str(getattr(e, "reason", e))[:160]
    with LOCK:
        cur = STATE["pihole"].setdefault(name, {})
        if err is None:
            cur[key] = val
            cur["ok"], cur["at"] = True, time.time()
            cur.pop("error", None)
        else:
            cur["ok"], cur["error"] = False, err


def _cfg(c, path):
    r = c.call(f"/config/{path}") or {}
    v = r.get("config") or {}
    for part in path.split("/"):
        v = v.get(part, {}) if isinstance(v, dict) else {}
    return v


def _digest(items):
    blob = json.dumps(sorted(json.dumps(i, sort_keys=True) for i in items)).encode()
    return hashlib.sha1(blob).hexdigest()[:12]


def _config_facts(c):
    lists = (c.call("/lists") or {}).get("lists", [])
    domains = (c.call("/domains") or {}).get("domains", [])
    groups = (c.call("/groups") or {}).get("groups", [])
    clients = (c.call("/clients") or {}).get("clients", [])
    hosts = _cfg(c, "dns/hosts") or []
    cnames = _cfg(c, "dns/cnameRecords") or []
    return {
        "lists": {"n": len(lists), "d": _digest([[x.get("address"), x.get("type"), x.get("enabled")] for x in lists])},
        "domains": {"n": len(domains), "d": _digest([[x.get("domain"), x.get("type"), x.get("kind"), x.get("enabled")] for x in domains])},
        "groups": {"n": len(groups), "d": _digest([[x.get("name"), x.get("enabled")] for x in groups])},
        "clients": {"n": len(clients), "d": _digest([[x.get("client"), sorted(x.get("groups") or [])] for x in clients])},
        "hosts": {"n": len(hosts), "d": _digest(hosts)},
        "cnames": {"n": len(cnames), "d": _digest(cnames)},
        "listening": {"v": _cfg(c, "dns/listeningMode") or None},
        "upstreams": {"v": ", ".join(_cfg(c, "dns/upstreams") or []) or None},
    }


def poll_piholes():
    n_loop = 0
    while True:
        for name, c in PH.items():
            _set_ph(name, "summary", lambda c=c: c.call("/stats/summary"))
            _set_ph(name, "blocking", lambda c=c: c.call("/dns/blocking"))
            _set_ph(name, "upstreams", lambda c=c: c.call("/stats/upstreams"))
            if n_loop % 2 == 0:
                _set_ph(name, "history", lambda c=c: (c.call("/history") or {}).get("history", []))
                _set_ph(name, "top_blocked", lambda c=c: (c.call("/stats/top_domains?blocked=true&count=15") or {}).get("domains", []))
                _set_ph(name, "top_permitted", lambda c=c: (c.call("/stats/top_domains?blocked=false&count=15") or {}).get("domains", []))
                _set_ph(name, "top_clients", lambda c=c: (c.call("/stats/top_clients?count=50") or {}).get("clients", []))
                _set_ph(name, "query_types", lambda c=c: (c.call("/stats/query_types") or {}).get("types", {}))
            if n_loop % 10 == 0:
                _set_ph(name, "version", lambda c=c: (c.call("/info/version") or {}).get("version", {}))
                _set_ph(name, "config", lambda c=c: _config_facts(c))
        n_loop += 1
        time.sleep(30)


def poll_nebula():
    if not DOCKER_API:
        return
    while True:
        try:
            ins = _http(f"{DOCKER_API}/containers/{urllib.parse.quote(NEBULA_SYNC_CONTAINER)}/json")
            st = ins.get("State") or {}
            val = {"ok": True, "status": st.get("Status"), "health": (st.get("Health") or {}).get("Status"),
                   "restarts": ins.get("RestartCount"), "started": st.get("StartedAt"), "image": (ins.get("Config") or {}).get("Image")}
        except Exception as e:
            val = {"ok": False, "error": str(getattr(e, "reason", e))[:160]}
        with LOCK:
            STATE["nebula"] = val
        time.sleep(60)


# ---------------- assembling /api/live ----------------
def _drift(ph):
    """Compare every resolver's config facts against the first resolver's."""
    names = [n["name"] for n in RESOLVERS if (ph.get(n["name"]) or {}).get("config")]
    if len(names) < 2:
        return None
    ref = names[0]
    rows = []
    labels = [("gravity", "Gravity domains"), ("gravity_update", "Last gravity update"), ("lists", "Adlists"),
              ("domains", "Allow / deny rules"), ("groups", "Groups"), ("clients", "Client assignments"),
              ("hosts", "Local DNS records"), ("cnames", "CNAME records"), ("listening", "Listening mode"),
              ("upstreams", "Upstream DNS")]
    for key, label in labels:
        vals = {}
        for nm in names:
            p = ph[nm]
            if key == "gravity":
                vals[nm] = {"v": ((p.get("summary") or {}).get("gravity") or {}).get("domains_being_blocked")}
            elif key == "gravity_update":
                vals[nm] = {"v": ((p.get("summary") or {}).get("gravity") or {}).get("last_update")}
            else:
                vals[nm] = p["config"].get(key) or {}
        def same(a, b):
            if "d" in a or "d" in b:
                return a.get("d") == b.get("d")
            if key == "gravity_update":   # same day is close enough
                return a.get("v") is not None and b.get("v") is not None and abs(a["v"] - b["v"]) < 86400
            return a.get("v") == b.get("v")
        match = all(same(vals[ref], vals[nm]) for nm in names[1:])
        rows.append({"key": key, "label": label, "values": {nm: vals[nm].get("n", vals[nm].get("v")) for nm in names}, "match": match})
    return {"reference": ref, "resolvers": names, "rows": rows, "in_sync": all(r["match"] for r in rows if r["key"] not in ("gravity", "gravity_update"))}


def _combine(ph):
    tot = {"total": 0, "blocked": 0, "cached": 0, "forwarded": 0, "clients": 0, "gravity": None, "gravity_update": None}
    hist, clients, blocked, permitted, types = {}, {}, {}, {}, {}
    per = {}
    for n in RESOLVERS:
        p = ph.get(n["name"]) or {}
        q = (p.get("summary") or {}).get("queries") or {}
        tot["total"] += q.get("total") or 0
        tot["blocked"] += q.get("blocked") or 0
        tot["cached"] += q.get("cached") or 0
        tot["forwarded"] += q.get("forwarded") or 0
        tot["clients"] = max(tot["clients"], ((p.get("summary") or {}).get("clients") or {}).get("active") or 0)
        g = (p.get("summary") or {}).get("gravity") or {}
        if g.get("domains_being_blocked") is not None:
            tot["gravity"] = max(tot["gravity"] or 0, g["domains_being_blocked"])
            tot["gravity_update"] = min(x for x in (tot["gravity_update"], g.get("last_update")) if x) if g.get("last_update") else tot["gravity_update"]
        per[n["name"]] = q.get("total") or 0
        for h in p.get("history") or []:
            b = hist.setdefault(h["timestamp"], {"ts": h["timestamp"], "total": 0, "blocked": 0, "cached": 0})
            for k in ("total", "blocked", "cached"):
                b[k] += h.get(k) or 0
        for c in p.get("top_clients") or []:
            e = clients.setdefault(c.get("ip"), {"ip": c.get("ip"), "name": c.get("name") or "", "count": 0, "resolvers": []})
            e["count"] += c.get("count") or 0
            e["name"] = e["name"] or c.get("name") or ""
            e["resolvers"].append(n["name"])
        for src, dst in (("top_blocked", blocked), ("top_permitted", permitted)):
            for d in p.get(src) or []:
                dst[d["domain"]] = dst.get(d["domain"], 0) + (d.get("count") or 0)
        for k, v in (p.get("query_types") or {}).items():
            types[k] = types.get(k, 0) + (v or 0)
    clist = sorted(clients.values(), key=lambda c: -c["count"])
    for c in clist:
        try:
            c["tailnet"] = ipaddress.ip_address(c["ip"]) in TAILNET
        except ValueError:
            c["tailnet"] = False
    tot["blocked_pct"] = round(100 * tot["blocked"] / tot["total"], 1) if tot["total"] else None
    tot["cache_pct"] = round(100 * tot["cached"] / tot["total"], 1) if tot["total"] else None
    return {
        "totals": tot, "per_resolver": per,
        "history": [hist[k] for k in sorted(hist)],
        "top_clients": clist[:25],
        "single_resolver_clients": sum(1 for c in clist if len(RESOLVERS) > 1 and len(c["resolvers"]) == 1),
        "tailnet": {"queries": sum(c["count"] for c in clist if c["tailnet"]), "clients": sum(1 for c in clist if c["tailnet"])},
        "top_blocked": sorted(({"domain": k, "count": v} for k, v in blocked.items()), key=lambda d: -d["count"])[:15],
        "top_permitted": sorted(({"domain": k, "count": v} for k, v in permitted.items()), key=lambda d: -d["count"])[:15],
        "query_types": dict(sorted(((k, v) for k, v in types.items() if v), key=lambda kv: -kv[1])),
    }


def _problems(nodes, ph, drift, nebula):
    out = []   # (level, text, tab)
    now = time.time()
    for n in NODES:
        st = nodes.get(n["name"])
        if n.get("agent"):
            if not st:
                continue
            if not st.get("ok"):
                out.append(("bad", f"{n['name']}: agent unreachable ({st.get('error')})", "hardware"))
            d = st.get("data") or {}
            fl = ((d.get("throttle") or {}).get("flags") or {})
            uv = fl.get("under_voltage") or {}
            if uv.get("now"):
                out.append(("bad", f"{n['name']}: under-voltage right now. Check the power supply.", "hardware"))
            elif uv.get("since_boot"):
                out.append(("warn", f"{n['name']}: under-voltage since boot ({d['throttle'].get('raw')}). Check the PSU and anything drawing USB power.", "hardware"))
            if (fl.get("throttled") or {}).get("now") or (fl.get("freq_capped") or {}).get("now"):
                out.append(("warn", f"{n['name']}: CPU is throttled or frequency-capped right now", "hardware"))
            t = d.get("temp_c")
            if t is not None and t >= TEMP_CRIT:
                out.append(("bad", f"{n['name']}: {t:.1f} °C", "hardware"))
            elif t is not None and t >= TEMP_WARN:
                out.append(("warn", f"{n['name']}: running warm, {t:.1f} °C", "hardware"))
            fs = (d.get("fs") or {}).get("pct")
            if fs is not None and fs >= 85:
                out.append(("warn", f"{n['name']}: root filesystem {fs:.0f}% full", "hardware"))
            sto = d.get("storage") or {}
            if sto.get("passed") is False:
                out.append(("bad", f"{n['name']}: SMART says the boot disk is failing", "hardware"))
            for c in d.get("containers") or []:
                if c.get("health") == "unhealthy" or c.get("state") in ("restarting", "dead") or (c.get("state") == "exited" and c.get("restarts")):
                    out.append(("bad", f"{n['name']}: container {c['name']} is {c.get('health') or c.get('state')}", "hardware"))
            if d.get("reboot_required"):
                out.append(("warn", f"{n['name']}: reboot required", "maintenance"))
            pf = d.get("pifleet") or {}
            bk = pf.get("backup")
            if bk and (bk.get("schedule") or "daily") != "off":
                last = bk.get("lastSuccess")
                limit = BACKUP_MAX_AGE.get(bk.get("schedule") or "daily", 36 * 3600)
                if bk.get("lastResult") == "error":
                    out.append(("warn", f"{n['name']}: backup failed: {bk.get('message')}", "maintenance"))
                elif not last or now - last > limit:
                    out.append(("warn", f"{n['name']}: no successful backup for {'ever' if not last else str(int((now - last) / 3600)) + ' h'}", "maintenance"))
            up = pf.get("update")
            if up and up.get("lastResult") == "error":
                out.append(("warn", f"{n['name']}: auto-update: {up.get('message')}", "maintenance"))
    for n in RESOLVERS:
        p = ph.get(n["name"]) or {}
        if p and not p.get("ok", True):
            out.append(("bad", f"{n['name']}: Pi-hole API error ({p.get('error')})", "dns"))
        if (p.get("blocking") or {}).get("blocking") == "disabled":
            out.append(("warn", f"{n['name']}: ad blocking is paused", "dns"))
        lu = ((p.get("summary") or {}).get("gravity") or {}).get("last_update")
        if lu and now - lu > GRAVITY_MAX_AGE_DAYS * 86400:
            out.append(("warn", f"{n['name']}: gravity last updated {int((now - lu) / 86400)} days ago", "maintenance"))
    if drift and not drift["in_sync"]:
        diff = ", ".join(r["label"].lower() for r in drift["rows"] if not r["match"] and r["key"] not in ("gravity", "gravity_update"))
        out.append(("warn", f"Pi-holes out of sync: {diff}", "dns"))
    if nebula is not None:
        if not nebula.get("ok"):
            out.append(("warn", f"nebula-sync: can't read container state ({nebula.get('error')})", "dns"))
        elif nebula.get("status") != "running":
            out.append(("bad", f"nebula-sync container is {nebula.get('status')}", "dns"))
    du = _state("update")
    if du and du.get("lastResult") == "error":
        out.append(("warn", f"dashboard auto-update: {du.get('message')}", "maintenance"))
    return [{"level": a, "text": b, "tab": c} for a, b, c in out]


def _state(name):
    try:
        with open(os.path.join(STATE_DIR, f"{name}.json")) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def live():
    with LOCK:
        nodes = json.loads(json.dumps(STATE["nodes"]))
        ph = json.loads(json.dumps(STATE["pihole"]))
        nebula = STATE["nebula"]
    drift = _drift(ph)
    return {
        "site": SITE_NAME, "now": time.time(), "poll": POLL_SECONDS, "allow_pause": ALLOW_PAUSE,
        "nodes": [{**n, "state": nodes.get(n["name"])} for n in NODES],
        "resolvers": [{"name": n["name"], "role": n.get("role"), "url": n["pihole"],
                       **{k: (ph.get(n["name"]) or {}).get(k) for k in ("ok", "error", "at", "summary", "blocking", "upstreams", "version")}}
                      for n in RESOLVERS],
        "dns": _combine(ph) if RESOLVERS else None,
        "drift": drift, "nebula": nebula, "nebula_configured": bool(DOCKER_API), "dashboard_update": _state("update"),
        "problems": _problems(nodes, ph, drift, nebula),
    }


def set_blocking(enable, seconds):
    res = {}
    for name, c in PH.items():
        try:
            body = {"blocking": enable, "timer": None if enable else int(seconds)}
            res[name] = c.call("/dns/blocking", "POST", body)
            _set_ph(name, "blocking", lambda c=c: c.call("/dns/blocking"))
        except Exception as e:
            res[name] = {"error": str(getattr(e, "reason", e))[:160]}
    return res


# ---------------- Tune tab (pi-tune) ----------------
def _proxy(url, method="GET", headers=None, body=None, timeout=15):
    """Forward one request; returns (status, json body), passing the far end's errors through."""
    try:
        return 200, _http(url, method, headers, body, timeout)
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {"error": f"HTTP {e.code}"}
    except (urllib.error.URLError, OSError, ValueError) as e:
        return 502, {"error": f"cannot reach {urllib.parse.urlparse(url).netloc}: {getattr(e, 'reason', e)}"}


def tune_node(name):
    return next((n for n in NODES if n["name"] == name and n.get("agent")), None)


# ---------------- HTTP ----------------
class Handler(BaseHTTPRequestHandler):
    server_version = "Pi-Fleet"

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        if u.path == "/healthz":
            return self._send(200, b"ok", "text/plain")
        if u.path == "/api/live":
            return self._send(200, live())
        if u.path == "/api/history":
            q = urllib.parse.parse_qs(u.query)
            node = (q.get("node") or [""])[0]
            if node not in {n["name"] for n in NODES}:
                return self._send(404, {"error": "unknown node"})
            return self._send(200, db_history(node, (q.get("range") or ["24h"])[0]))
        if u.path in ("/api/tune", "/api/tune/runs", "/api/tune/log"):
            q = urllib.parse.parse_qs(u.query)
            n = tune_node((q.get("node") or [""])[0])
            if not n:
                return self._send(404, {"error": "unknown node"})
            if u.path == "/api/tune":
                ref = "?refresh=1" if (q.get("refresh") or [""])[0] == "1" else ""
                return self._send(*_proxy(f"{n['agent']}/api/tune{ref}", timeout=75,
                                          headers={"Authorization": f"Bearer {AGENT_TOKEN}"} if AGENT_TOKEN else {}))
            if not n.get("tune"):
                return self._send(404, {"error": "tuning is turned off for this Pi"})
            tok = self.headers.get("X-Tune-Token", "")
            if not tok:
                return self._send(401, {"error": "tune token needed"})
            path = "/api/tune/runs"
            if u.path == "/api/tune/log":
                path = "/api/tune/log?" + urllib.parse.urlencode({"run": (q.get("run") or [""])[0], "offset": (q.get("offset") or ["0"])[0]})
            return self._send(*_proxy(n["tune"] + path, headers={"Authorization": f"Bearer {tok}"}))
        files = {"/": ("index.html", "text/html; charset=utf-8"), "/icon.svg": ("icon.svg", "image/svg+xml"),
                 "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json")}
        if u.path in files:
            fn, ctype = files[u.path]
            with open(os.path.join(STATIC, fn), "rb") as f:
                body = f.read()
            if fn != "icon.svg":
                body = body.replace(b"__SITE_NAME__", json.dumps(SITE_NAME)[1:-1].replace("<", "").encode())
            return self._send(200, body, ctype)
        self._send(404, {"error": "not found"})

    def _same_origin(self):
        if self.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
            return False
        origin = self.headers.get("Origin")
        return not origin or urllib.parse.urlparse(origin).netloc == self.headers.get("Host")

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        if u.path == "/api/tune/run":
            # Custom headers (the token) can't come from a cross-site form; check the origin as well.
            if not self._same_origin():
                return self._send(403, {"error": "forbidden"})
            n = tune_node((urllib.parse.parse_qs(u.query).get("node") or [""])[0])
            if not n or not n.get("tune"):
                return self._send(404, {"error": "unknown node, or tuning is off for it"})
            tok = self.headers.get("X-Tune-Token", "")
            if not tok:
                return self._send(401, {"error": "tune token needed"})
            try:
                body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 4096)) or b"{}")
            except (ValueError, TypeError):
                return self._send(400, {"error": "bad request"})
            return self._send(*_proxy(n["tune"] + "/api/tune/run", "POST", {"Authorization": f"Bearer {tok}"}, body, timeout=90))
        if u.path != "/api/blocking":
            return self._send(404, {"error": "not found"})
        # Same-origin only, plus a custom header a plain cross-site form can't send.
        if not ALLOW_PAUSE:
            return self._send(403, {"error": "pausing is turned off (ALLOW_PAUSE=0)"})
        if self.headers.get("X-Pi-Fleet-Action") != "blocking" or self.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
            return self._send(403, {"error": "forbidden"})
        origin = self.headers.get("Origin")
        if origin and urllib.parse.urlparse(origin).netloc != self.headers.get("Host"):
            return self._send(403, {"error": "forbidden"})
        try:
            body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 1024)) or b"{}")
            enable = bool(body.get("enable"))
            seconds = max(10, min(int(body.get("seconds") or 300), 3600))
        except (ValueError, TypeError):
            return self._send(400, {"error": "bad request"})
        self._send(200, set_blocking(enable, seconds))

    def log_message(self, *a):
        pass


def main():
    db_open()
    for fn in (poll_agents, poll_piholes, poll_nebula):
        threading.Thread(target=fn, daemon=True).start()
    print(f"Pi-Fleet dashboard on {BIND}:{PORT}: {len(NODES)} Pis, {len(RESOLVERS)} Pi-holes", flush=True)
    ThreadingHTTPServer((BIND, PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
