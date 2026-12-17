#!/usr/bin/python3 -I
"""Show or change how often Pi-Fleet updates itself and backs up.

  Pi-Fleet-schedule                       show both schedules and the next run
  Pi-Fleet-schedule update weekly         auto-update: off | hourly | daily | weekly | monthly | <OnCalendar>
  Pi-Fleet-schedule backup daily          backup (Pis only): same choices
  Pi-Fleet-schedule backup "*-*-* 02:00"  any systemd OnCalendar expression

The choice is written to a drop-in (/etc/systemd/system/Pi-Fleet-<job>.timer.d/schedule.conf) and to
UPDATE_SCHEDULE / BACKUP_SCHEDULE in the job's env file, so the dashboard can show it.
"""
import os, re, subprocess, sys

JOBS = {"update": ("Pi-Fleet-update.timer", "/etc/Pi-Fleet/update.env", "UPDATE_SCHEDULE", "04:15:00"),
        "backup": ("Pi-Fleet-backup.timer", "/etc/Pi-Fleet/backup.env", "BACKUP_SCHEDULE", "03:30:00")}
UNITS = "/etc/systemd/system"


def calendar(job, value):
    at = JOBS[job][3]
    named = {"hourly": "hourly", "daily": f"*-*-* {at}", "weekly": f"Sun *-*-* {at}", "monthly": f"*-*-01 {at}"}
    if value in named:
        return named[value]
    if subprocess.run(["systemd-analyze", "calendar", value], capture_output=True).returncode:
        sys.exit(f"not a valid schedule: {value!r} (use off, hourly, daily, weekly, monthly or a systemd OnCalendar expression)")
    return value


def set_env(path, key, value):
    if not os.path.exists(path):
        return
    s = open(path).read()
    line = f'{key}="{value}"'
    s = re.sub(rf"(?m)^{key}=.*$", line, s) if re.search(rf"(?m)^{key}=", s) else s.rstrip("\n") + f"\n{line}\n"
    with open(path, "w") as f:
        f.write(s)


def show():
    for job, (timer, *_rest) in JOBS.items():
        if not os.path.exists(os.path.join(UNITS, timer)):
            print(f"{job:7} not installed")
            continue
        enabled = subprocess.run(["systemctl", "is-enabled", timer], capture_output=True, text=True).stdout.strip()
        cal = ""
        dropin = os.path.join(UNITS, timer + ".d", "schedule.conf")
        if os.path.exists(dropin):
            cal = [ln.split("=", 1)[1] for ln in open(dropin) if ln.startswith("OnCalendar=") and ln.strip() != "OnCalendar="][-1:]
            cal = cal[0].strip() if cal else ""
        nxt = subprocess.run(["systemctl", "show", timer, "-p", "NextElapseUSecRealtime", "--value"], capture_output=True, text=True).stdout.strip()
        print(f"{job:7} {'on ' if enabled == 'enabled' else 'off'}  {cal or '(unit default)':24} next: {nxt or '-'}")


def main():
    a = sys.argv[1:]
    if not a:
        return show()
    if len(a) != 2 or a[0] not in JOBS:
        sys.exit(__doc__)
    if os.geteuid() != 0:
        sys.exit("run as root")
    job, value = a[0], a[1].strip()
    timer, envf, key, _ = JOBS[job]
    if not os.path.exists(os.path.join(UNITS, timer)):
        sys.exit(f"{timer} is not installed on this machine")
    if value == "off":
        subprocess.run(["systemctl", "disable", "--now", timer], capture_output=True)
        set_env(envf, key, "off")
        print(f"{job}: off")
        return
    cal = calendar(job, value)
    d = os.path.join(UNITS, timer + ".d")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "schedule.conf"), "w") as f:
        f.write(f"# written by Pi-Fleet-schedule\n[Timer]\nOnCalendar=\nOnCalendar={cal}\n")
    set_env(envf, key, value)
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "enable", "--now", timer], check=True, capture_output=True)
    subprocess.run(["systemctl", "restart", timer], check=True)
    print(f"{job}: {value} ({cal})")
    show()


if __name__ == "__main__":
    main()
