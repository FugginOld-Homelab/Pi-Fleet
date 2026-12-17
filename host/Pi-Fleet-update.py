#!/usr/bin/python3 -I
"""Pi-Fleet auto-update: bring an installed agent or dashboard up to the newest commit of its git checkout.

  Pi-Fleet-update            update now if there is a new commit (what Pi-Fleet-update.timer runs)
  Pi-Fleet-update --check    only show what would change
  Pi-Fleet-update --force    update even if CI hasn't passed for the new commit
  Pi-Fleet-update --record   record the checkout's current commit as installed (installers call this)
  Pi-Fleet-update --status   print the last result

Settings: /etc/Pi-Fleet/update.env (ROLE=agent|dashboard, REPO_DIR, BRANCH, REQUIRE_CI, STACK_DIR).
Steps: git fetch; stop if the checkout has local changes or has diverged; with REQUIRE_CI=1 wait until
every GitHub check on the new commit passed; fast-forward; re-run the installer (which never touches
.env, nodes.json, agent.env or backup.env); check health. If the new version isn't healthy, go back to
the previous commit, reinstall it and skip that commit until a newer one appears.
Status: /var/lib/Pi-Fleet/update.json (0644, no secrets). Log: /var/log/Pi-Fleet-update.log (root only).
"""
import fcntl, json, os, pwd, re, subprocess, sys, time, urllib.request

CONF = "/etc/Pi-Fleet/update.env"
STATE_DIR = "/var/lib/Pi-Fleet"
STATUS = STATE_DIR + "/update.json"
LOG = "/var/log/Pi-Fleet-update.log"


def env_file(path):
    out = {}
    try:
        with open(path) as f:
            for line in f:
                k, sep, v = line.strip().partition("=")
                if sep and not k.startswith("#"):
                    out[k.strip()] = v.split(" #")[0].strip().strip("\"'")
    except OSError:
        pass
    return out


C = env_file(CONF)
ROLE = C.get("ROLE", "agent")
REPO = C.get("REPO_DIR", "")
BRANCH = C.get("BRANCH", "main")
REQUIRE_CI = C.get("REQUIRE_CI", "1") == "1"
STACK = C.get("STACK_DIR", "/opt/stacks/Pi-Fleet")
LOGF = None


def log(msg):
    line = f"{time.strftime('%F %T')} {msg}"
    print(line, flush=True)
    if LOGF:
        LOGF.write(line + "\n")
        LOGF.flush()


def load_status():
    try:
        with open(STATUS) as f:
            return json.load(f)
    except Exception:
        return {}


def save_status(**kw):
    st = load_status()
    st.update(kw, role=ROLE, schedule=C.get("UPDATE_SCHEDULE", ""), lastRun=int(time.time()))
    os.makedirs(STATE_DIR, exist_ok=True)
    os.chmod(STATE_DIR, 0o755)
    tmp = STATUS + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f)
    os.chmod(tmp, 0o644)
    os.replace(tmp, STATUS)
    return st


def owner_env():
    """Run git as the checkout's owner, so a root timer never leaves root-owned files in a user's clone."""
    st = os.stat(REPO)
    pw = pwd.getpwuid(st.st_uid)
    env = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "HOME": pw.pw_dir, "LC_ALL": "C",
           "GIT_TERMINAL_PROMPT": "0"}
    prefix = [] if st.st_uid == 0 else ["runuser", "-u", pw.pw_name, "--"]
    return prefix, env


def git(*args, check=True):
    prefix, env = owner_env()
    p = subprocess.run(prefix + ["git", "-C", REPO, *args], capture_output=True, text=True, env=env, timeout=300)
    if check and p.returncode:
        lines = [ln.strip() for ln in (p.stderr or p.stdout).splitlines() if ln.strip()]
        msg = next((ln for ln in lines if ln.startswith(("fatal:", "error:"))), lines[-1] if lines else "failed")
        raise RuntimeError(f"git {args[0]}: {msg[:250]}")
    return p.stdout.strip()


def git_rc(*args):
    prefix, env = owner_env()
    return subprocess.run(prefix + ["git", "-C", REPO, *args], capture_output=True, env=env, timeout=60).returncode


def github_repo():
    url = git("remote", "get-url", "origin")
    m = re.search(r"github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?/?$", url)
    return (m.group(1), m.group(2)) if m else (None, None)


def ci_state(sha):
    """'success', 'pending', 'failure' or 'unknown' for every GitHub check run on this commit."""
    owner, repo = github_repo()
    if not owner:
        return "unknown"
    req = urllib.request.Request(f"https://api.github.com/repos/{owner}/{repo}/commits/{sha}/check-runs?per_page=100",
                                 headers={"Accept": "application/vnd.github+json", "User-Agent": "Pi-Fleet-update"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            d = json.load(r)
    except Exception:
        return "unknown"
    runs = d.get("check_runs") or []
    if not runs:
        return "pending"
    if any(r.get("status") != "completed" for r in runs):
        return "pending"
    return "success" if all(r.get("conclusion") in ("success", "skipped", "neutral") for r in runs) else "failure"


def http_ok(url, timeout=3):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def healthy(wait):
    if ROLE == "agent":
        a = env_file("/etc/Pi-Fleet/agent.env")
        host = a.get("BIND", "0.0.0.0")
        host = "127.0.0.1" if host in ("", "0.0.0.0", "::") else host
        urls = [f"http://{host}:{a.get('PORT', '8822')}/healthz"]
    else:
        e = env_file(os.path.join(STACK, ".env"))
        host = e.get("PI_FLEET_BIND", "0.0.0.0")
        host = "127.0.0.1" if host in ("", "0.0.0.0", "::") else host
        base = f"http://{host}:{e.get('PI_FLEET_PORT', '8821')}"
        urls = [base + "/healthz", base + "/api/live"]
    end = time.time() + wait
    while time.time() < end:
        if all(http_ok(u) for u in urls):
            return True
        time.sleep(3)
    return False


def install():
    if ROLE == "agent":
        cmd = [os.path.join(REPO, "agent", "install-agent.sh"), "--quiet"]
        env = {**os.environ}
    else:
        cmd = [os.path.join(REPO, "install.sh")]
        env = {**os.environ, "STACK_DIR": STACK}
    p = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=900, stdin=subprocess.DEVNULL)
    if LOGF:
        LOGF.write(p.stdout + p.stderr)
    if p.returncode:
        raise RuntimeError(f"installer failed: {(p.stderr or p.stdout).strip().splitlines()[-1:] or ['?']}")


def main():
    global LOGF
    args = set(sys.argv[1:])
    if "--status" in args:
        print(json.dumps(load_status(), indent=2))
        return 0
    if os.geteuid() != 0:
        sys.exit("run as root")
    if not REPO or not os.path.isdir(os.path.join(REPO, ".git")):
        save_status(lastResult="error", message=f"REPO_DIR in {CONF} is not a git checkout")
        sys.exit(f"REPO_DIR ({REPO!r}) in {CONF} is not a git checkout")
    if "--record" in args:
        head = git("rev-parse", "HEAD")
        save_status(commit=head[:12], installedAt=int(time.time()), lastResult="ok", message="Installed")
        return 0

    os.makedirs(STATE_DIR, exist_ok=True)
    lock = open(os.path.join(STATE_DIR, "update.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit("another update is running")
    LOGF = open(LOG, "a")
    os.chmod(LOG, 0o600)
    LOGF.write(f"\n===== {time.strftime('%F %T %Z')} role={ROLE} {' '.join(sorted(args))}\n")
    check_only, force = "--check" in args, "--force" in args
    st = load_status()
    try:
        git("fetch", "--quiet", "origin", BRANCH)
        head = git("rev-parse", "HEAD")
        new = git("rev-parse", f"origin/{BRANCH}")
        dirty = git("status", "--porcelain", "--untracked-files=no")
        if head == new:
            log(f"up to date at {head[:7]}")
            if not check_only:
                save_status(lastResult="ok", message="Up to date", commit=head[:12], behind=0)
            return 0
        anc = git_rc("merge-base", "--is-ancestor", "HEAD", f"origin/{BRANCH}") == 0
        subjects = git("log", "--format=%h %s", f"HEAD..origin/{BRANCH}").splitlines()
        log(f"{len(subjects)} new commit(s) on {BRANCH}:")
        for s in subjects[:20]:
            log("  " + s)
        if dirty:
            raise RuntimeError("the checkout has local changes; commit or discard them (git -C %s status)" % REPO)
        if not anc:
            raise RuntimeError(f"the checkout has commits that aren't on origin/{BRANCH}; fix it by hand")
        if check_only:
            return 0
        if st.get("skip") == new and not force:
            log(f"{new[:7]} failed its health check before; waiting for a newer commit")
            save_status(lastResult="skipped", message=f"{new[:7]} was rolled back earlier; waiting for a newer commit", behind=len(subjects))
            return 0
        if REQUIRE_CI and not force:
            ci = ci_state(new)
            if ci != "success":
                log(f"CI for {new[:7]} is {ci}; not updating yet")
                save_status(lastResult="waiting", message=f"New commit {new[:7]}: CI {ci}, not installed yet", behind=len(subjects))
                return 0
        log(f"updating {head[:7]} -> {new[:7]}")
        git("merge", "--ff-only", "--quiet", f"origin/{BRANCH}")
        try:
            install()
            ok = healthy(90 if ROLE == "dashboard" else 30)
        except Exception as e:
            log(f"install failed: {e}")
            ok = False
        if not ok:
            log(f"new version not healthy; rolling back to {head[:7]}")
            git("reset", "--hard", "--quiet", head)
            try:
                install()
                back = healthy(90 if ROLE == "dashboard" else 30)
            except Exception as e:
                log(f"reinstalling {head[:7]} failed: {e}")
                back = False
            save_status(lastResult="error", commit=head[:12], skip=new, behind=len(subjects),
                        message=f"{new[:7]} wasn't healthy, rolled back to {head[:7]}" + ("" if back else " (rollback ALSO unhealthy: check the log)"))
            return 1
        save_status(lastResult="ok", commit=new[:12], previous=head[:12], updatedAt=int(time.time()), behind=0, skip=None,
                    message=f"Updated {head[:7]} → {new[:7]} ({len(subjects)} commit{'s' if len(subjects) != 1 else ''})",
                    changes=subjects[:20])
        log("ok")
        return 0
    except Exception as e:
        log(f"error: {e}")
        if not check_only:
            save_status(lastResult="error", message=str(e)[:300])
        return 1


if __name__ == "__main__":
    sys.exit(main())
