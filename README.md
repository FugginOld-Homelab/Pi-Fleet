# Pi-Fleet

A live, single-page dashboard for a small fleet of Raspberry Pis and the Pi-hole resolvers running on them.
Same idea and look as [vpsdashboard](https://github.com/FugginOld-Homelab/vpsdashboard): stdlib-only Python,
no build step, light/dark theme, works on a phone and installs as an app.

Tabs: **Overview**, **DNS**, **Clients**, **Hardware**, **Maintenance**, **Tune**, under 6 summary tiles and a banner
that lists anything that needs a look (click a line to jump to its tab).

```
 each Pi                                     any Docker host (e.g. Golem)
┌──────────────────────────┐   GET /api/node  ┌──────────────────────────────┐
│ Pi-Fleet-agent  :8822    │◀─────────────────│ Pi-Fleet  (python:3.13-alpine│
│ (systemd, read-only)     │   Bearer token   │  read-only, uid 65534) :8821 │
├──────────────────────────┤                  │  SQLite history in ./data    │
│ Pi-hole v6 API  :8811    │◀─────────────────│                              │
├──────────────────────────┤   app password   │                              │
│ Pi-Fleet-tune   :8823    │◀─────────────────│  (passes your tune token     │
│ (optional, runs pi-tune) │   tune token     │   through, never stores it)  │
└──────────────────────────┘                  └──────────────────────────────┘
```

## What it shows and where the data comes from

| Card(s) | Source |
|---|---|
| Per-Pi card: temperature, CPU, memory, disk, throttle state | Pi-Fleet-agent: `/proc`, `/sys`, `vcgencmd` |
| Power & throttling (under-voltage, frequency cap, throttled, soft temp limit; now and since boot) | `vcgencmd get_throttled`, else the firmware sysfs node, else the `rpi_volt` hwmon alarm |
| Core voltage, Pi 5 5 V input rail, fan rpm | `vcgencmd measure_volts core`, `vcgencmd pmic_read_adc EXT5V_V`, hwmon `fan1_input` |
| Temperature, CPU/memory, network and disk-write history (24 h / 7 d / 30 d) | agent snapshots, sampled every minute into SQLite (30-day retention) |
| Boot disk health (SMART pass/fail, wear, lifetime writes, drive temp) | `smartctl -j` (tries `-d sat` for USB bridges); SD cards have no SMART |
| Containers (state, health, memory, restarts) | Docker Engine API on the Pi's `/var/run/docker.sock` (GET only) |
| OS updates pending, reboot required | `apt-get -s dist-upgrade` (simulated, hourly), `/var/run/reboot-required` |
| Queries / blocked / clients / gravity tiles, 24 h query chart, load split | Pi-hole v6 API: `/stats/summary`, `/history` |
| Config drift between Pi-holes (adlists, allow/deny rules, groups, client assignments, local DNS, CNAMEs, listening mode, upstreams) | Pi-hole v6 API: `/lists`, `/domains`, `/groups`, `/clients`, `/config/dns/*`, compared by content |
| Upstreams and their response time | `/stats/upstreams` |
| Top clients (LAN vs Tailscale, which Pi-hole they ask), top blocked / allowed domains, query types | `/stats/top_clients`, `/stats/top_domains`, `/stats/query_types` |
| Pi-hole versions and update availability | `/info/version` |
| Unbound cache hit, recursion time, DNSSEC bogus (optional) | agent runs `UNBOUND_CMD` (e.g. `unbound-control stats_noreset`) |
| nebula-sync container state (optional) | a read-only Docker API proxy on the host that runs nebula-sync |
| Pause / resume blocking on every Pi-hole (optional) | `POST /dns/blocking`, only with `ALLOW_PAUSE=1` |
| Backups (last success, snapshot size, weekly check) | `Pi-Fleet-backup` on each Pi → `/var/lib/Pi-Fleet/backup.json`, read by the agent |
| Auto-update (installed commit, schedule, last result) | `Pi-Fleet-update` on each Pi and on the dashboard host → `/var/lib/Pi-Fleet/update.json` |

Every source is optional. When one is missing, its card says so instead of breaking the page.

## 1. Install the agent on each Pi

Needs Python 3.9+ (already on Raspberry Pi OS, Armbian and Debian). As root on the Pi:

```bash
git clone https://github.com/FugginOld-Homelab/Pi-Fleet && cd Pi-Fleet
sudo ./agent/install-agent.sh --role "DNS primary"
```

The first Pi generates a token and prints it. Use **the same token** on the others:

```bash
sudo ./agent/install-agent.sh --role "DNS secondary" --token <token from the first Pi>
```

It installs `/usr/local/sbin/Pi-Fleet-agent`, `/etc/Pi-Fleet/agent.env` (chmod 600) and
`Pi-Fleet-agent.service`, and listens on port **8822**. Check it with:

```bash
curl -s -H "Authorization: Bearer <token>" http://127.0.0.1:8822/api/node | head -c 400
```

Optional extras on the Pi:

- `apt install smartmontools` for boot disk health.
- `vcgencmd` for the full throttle flags and voltages. Without it the agent falls back to the
  firmware sysfs node, which some kernels don't expose; the Power card then says what it could read.
- Unbound stats: enable `remote-control` in unbound.conf, then set
  `UNBOUND_CMD=docker exec unbound unbound-control stats_noreset` in `/etc/Pi-Fleet/agent.env`
  (use your container's name from `docker ps`) and `systemctl restart Pi-Fleet-agent`.

The service runs as root (SMART and the Docker socket need it) inside a locked-down systemd sandbox:
read-only filesystem, no new privileges, 96 MB memory cap. It never changes anything on the Pi.

## 2. Install the dashboard on a Docker host

```bash
git clone https://github.com/FugginOld-Homelab/Pi-Fleet && cd Pi-Fleet
sudo ./install.sh
```

The stack goes to `/mnt/user/appdata/Pi-Fleet` on Unraid (whose `/opt` is in RAM) or
`/opt/stacks/Pi-Fleet` elsewhere (override with `STACK_DIR=`). It never overwrites existing config. Then:

1. **`nodes.json`**: one entry per Pi. `agent` is the Pi-Fleet-agent URL; add `pihole` for Pis that run
   Pi-hole (the Pi-hole web port, e.g. `http://192.168.1.182:8811`). The first Pi-hole listed is the
   reference for the drift table. Optional `link` adds an "open →" link to that Pi's card.
2. **`.env`**: `AGENT_TOKEN` and `PIHOLE_PASSWORD`. Create a Pi-hole **app password** under
   Settings → Web interface / API. A Pi-hole with a different password gets `"password_env": "PIHOLE_PASSWORD_DNS2"`
   in its node entry and that variable in `.env`.
3. `docker compose up -d`, then open `http://<host>:8821`.

The page has **no login**. Keep port 8821 on the LAN / tailnet; don't forward it from the internet.

### On a VPS (next to vpsdashboard)

Use the Pis' Tailscale addresses in `nodes.json`, keep the port on localhost and publish it on the tailnet only:

```bash
# .env
PI_FLEET_BIND=127.0.0.1
# then
docker compose up -d
tailscale serve --bg --http=8821 http://127.0.0.1:8821
```

Docker-published ports bypass ufw, so never leave `PI_FLEET_BIND=0.0.0.0` on a public host.

If your tailnet policy limits what the VPS may reach, grant it TCP 8822 (agents) on every Pi and the Pi-hole
web port (8811) on the resolvers. Example with a `tag:vps` VPS and named hosts:

```jsonc
"hosts": {
	"adsb-pi":     "100.76.4.11",
	"pihole-dns1": "100.81.3.70",
	"pihole-dns2": "100.95.42.75",
},
"grants": [
	// VPS → Pi-Fleet: agent on every Pi, Pi-hole API on the two resolvers.
	{"src": ["tag:vps"], "dst": ["adsb-pi", "pihole-dns1", "pihole-dns2"], "ip": ["tcp:8822"]},
	{"src": ["tag:vps"], "dst": ["pihole-dns1", "pihole-dns2"], "ip": ["tcp:8811"]},
	// Only if you use the Tune tab: the tune runner on every Pi.
	// {"src": ["tag:vps"], "dst": ["adsb-pi", "pihole-dns1", "pihole-dns2"], "ip": ["tcp:8823"]},
],
"tests": [
	{
		"src": "tag:vps",
		"accept": ["adsb-pi:8822", "pihole-dns1:8822", "pihole-dns1:8811", "pihole-dns2:8822", "pihole-dns2:8811"],
		"deny":   ["pihole-dns1:22", "pihole-dns1:53", "pihole-dns2:22", "pihole-dns2:53"],
	},
],
```

Check from the VPS before installing (all five should print `200`):

```bash
for ip in 100.81.3.70 100.95.42.75 100.76.4.11; do printf "%s agent: " $ip; curl -s -m 5 -o /dev/null -w '%{http_code}\n' -H "Authorization: Bearer <token>" http://$ip:8822/api/node; done
for ip in 100.81.3.70 100.95.42.75; do printf "%s pihole: " $ip; curl -s -m 5 -o /dev/null -w '%{http_code}\n' http://$ip:8811/api/info/login; done
```

If you run vpsdashboard with `--netaudit`, add the same ports to `/etc/vpsdash-netaudit/expected.json`.

### Pause button (optional)

`ALLOW_PAUSE=1` shows **Pause 5 min / 30 min / Resume** on the DNS tab. It pauses blocking on every
Pi-hole at once. Requests must come from the page itself (same-origin plus a custom header), but anyone
who can open the page can press it.

### nebula-sync card (optional)

The drift table already tells you whether the Pi-holes match. To also see the nebula-sync container's
state, run a read-only Docker API proxy next to it, for example
[docker-socket-proxy](https://github.com/Tecnativa/docker-socket-proxy) with `CONTAINERS=1` and everything
else off, and set `DOCKER_API=http://<host>:2375` in `.env`. Never expose the raw Docker socket.

## Tune tab (pi-tune)

The **Tune** tab runs [pi-tune](https://github.com/FugginOld-Homelab/pi-tune) on a Pi: the audit
(journal caps, noatime, zram, chrony for MLAT and so on) as a table, then a watch-only terminal that streams the
dry run or apply live, with a **Roll back** button for every run.

It is off until you turn it on per Pi, because it is the one part of Pi-Fleet that changes the Pis:

```bash
cd ~/Pi-Fleet && git pull
sudo ./agent/install-agent.sh --tune on                         # first Pi: prints a new tune token
sudo ./agent/install-agent.sh --tune on --tune-token <token>     # the others
```

That clones pi-tune to `/opt/pi-tune` (updated with Pi-Fleet's auto-update) and starts `Pi-Fleet-tune` on port
**8823**. On a VPS dashboard, add the 8823 grant shown above. In the tab, type the tune token to unlock it.

How it stays contained:

- **Two tokens.** Findings come from the read-only agent with the normal `AGENT_TOKEN`. Changes need the tune
  token, which the dashboard **never stores**: the page keeps it in that browser tab only (sessionStorage) and
  sends it with each request. Someone who gets into the dashboard host can't change your Pis with what's on disk.
- **No commands.** `Pi-Fleet-tune` only starts `pi-tune.sh --apply [--dry-run] --ids <ids>` with IDs pi-tune
  itself lists, or `--revert <timestamp>`. Nothing typed in the page reaches a shell.
- **Runs survive the page.** Each run is a transient systemd unit (`Pi-Fleet-tune-run-*`), so closing the tab,
  losing Wi-Fi or restarting the runner doesn't kill an apply halfway. Reopen the tab and it re-attaches.
  `journalctl -u 'Pi-Fleet-tune-run-*'` and `/var/lib/Pi-Fleet/tune/*.log` keep the output.
- **pi-tune's own safety net still applies.** Every file is backed up first; a service that was running before
  (ssh, tailscaled, docker, readsb, pihole-FTL, unbound, …) and isn't after makes the run roll itself back;
  one run at a time per Pi, whether started here or from a shell.

`"tune": false` on a node in `nodes.json` hides it from the tab; `"tune": "http://host:port"` points somewhere
else (default: the agent's host on `TUNE_PORT`, 8823). `sudo ./agent/install-agent.sh --tune off` stops the runner.

## Auto-update

Each Pi and the dashboard host can update themselves from this repo on a schedule:

```bash
sudo ./agent/install-agent.sh --auto-update daily      # on a Pi
sudo ./install.sh --auto-update daily                  # on the dashboard host (systemd only)
```

`Pi-Fleet-update.timer` runs `Pi-Fleet-update`, which:

1. fetches the branch into the git checkout you installed from (as that checkout's owner, never as root);
2. stops if the checkout has local changes or commits that aren't on GitHub;
3. with `REQUIRE_CI=1` (the default) waits until every GitHub check on the new commit has passed;
4. fast-forwards, re-runs the installer (which never touches `.env`, `nodes.json`, `agent.env` or `backup.env`)
   and checks the agent's `/healthz` or the dashboard's `/healthz` and `/api/live`;
5. if the new version isn't healthy, goes back to the previous commit, reinstalls it and skips the bad
   commit until a newer one appears.

The result shows on the Maintenance tab, and a failure shows in the banner.

```bash
Pi-Fleet-schedule                      # show schedules and the next run
sudo Pi-Fleet-schedule update weekly   # off | hourly | daily | weekly | monthly | any systemd OnCalendar
sudo Pi-Fleet-update --check           # what would change
sudo Pi-Fleet-update                   # update now
sudo Pi-Fleet-update --force           # update now even if CI hasn't passed
```

Settings live in `/etc/Pi-Fleet/update.env`; the log is `/var/log/Pi-Fleet-update.log` (root only).
Anyone who can push to this repo's `main` can change what runs as root on your Pis, so keep branch
protection on and `REQUIRE_CI=1`.

Manual update without the timer: `git pull && sudo ./agent/install-agent.sh` on a Pi, `git pull && sudo ./install.sh`
on the dashboard host.

## Backups (restic to Golem)

Modelled on vpsdashboard's `vpsdash-backup`: an encrypted restic snapshot of each Pi to a
[rest-server](https://github.com/restic/rest-server), ideally started with `--append-only` so a compromised
Pi can add backups but never delete them.

What goes in:
- **Pi-hole Teleporter export**, through the Pi-hole API: adlists, allow/deny rules, groups, clients, local DNS
  and CNAME records, settings. Restore it in Pi-hole under Settings → Teleporter, even on a newer Pi-hole.
- `BACKUP_PATHS` (default `/etc /root /usr/local/sbin /usr/local/bin`).
- The folders running containers keep their data in (`BACKUP_DOCKER_MOUNTS=1`), so Pi-hole's and Unbound's
  config is found wherever the installer put it. Pi-hole's query database and `gravity.db` are skipped:
  they're large, constantly written and rebuilt by Pi-hole.
- Consistent copies of any `SQLITE_DBS` (e.g. adsb-monitor's `history.db` on the ADS-B Pi).

Every Sunday the job also runs `restic check --read-data-subset=5%`.

Set it up per Pi:

1. On Golem, add a rest-server user for the Pi (official image: `docker exec <rest-server> create_user pihole-dns1 <password>`).
2. On the Pi:
   ```bash
   sudo apt install -y restic
   sudo ./agent/install-agent.sh --backup daily
   sudo nano /etc/Pi-Fleet/backup.env     # repository, rest-server login, RESTIC_PASSWORD, PIHOLE_PASSWORD
   sudo systemctl start Pi-Fleet-backup && cat /var/lib/Pi-Fleet/backup.json
   ```
   `RESTIC_REPOSITORY=rest:http://100.92.100.83:8000/pihole-dns1/` with `RESTIC_REST_USERNAME` /
   `RESTIC_REST_PASSWORD` set to the rest-server user (kept out of the URL, so any characters work).
   **Keep `RESTIC_PASSWORD` somewhere other than the Pi**: without it nothing can be restored.
3. Change the frequency any time with `sudo Pi-Fleet-schedule backup weekly`.

The Maintenance tab lists every Pi's last successful backup; a failed run, or no success within the
schedule's window (36 h for daily), shows in the banner.

Restore a file: `restic -r <repo> restore latest --target /tmp/restore --include /etc/pihole`
(with `RESTIC_PASSWORD` set). Restore Pi-hole: unpack `pihole-teleporter.zip` from the snapshot's
`/var/lib/Pi-Fleet/backup-staging` folder and import it in Pi-hole.

The dashboard host isn't covered by `Pi-Fleet-backup`. On the VPS, vpsdashboard's backup already includes
`/opt/stacks`; add `/opt/stacks/Pi-Fleet/data/Pi-Fleet.db` to `SQLITE_DBS` in `/etc/vpsdash-backup/env`
so the history database is copied consistently.

## Uninstall

```bash
# on each Pi
sudo systemctl disable --now Pi-Fleet-agent Pi-Fleet-tune Pi-Fleet-update.timer Pi-Fleet-backup.timer
sudo rm -r /usr/local/sbin/Pi-Fleet-* /etc/systemd/system/Pi-Fleet-* /etc/Pi-Fleet /var/lib/Pi-Fleet
sudo rm -r /opt/pi-tune      # if you used the Tune tab (its backups stay in /var/backups/pi-tune)
# on the Docker host
cd /opt/stacks/Pi-Fleet && docker compose down   # then delete the folder
```

## Troubleshooting

| Symptom | Check |
|---|---|
| A Pi shows "agent unreachable" | `systemctl status Pi-Fleet-agent` on the Pi; firewall on port 8822; the URL in `nodes.json` |
| Tune tab: "cannot reach …:8823" | `systemctl status Pi-Fleet-tune` on the Pi (installed with `--tune on`?); the 8823 grant for the VPS |
| Tune tab: "That tune token was refused." | `sudo grep TUNE_TOKEN /etc/Pi-Fleet/tune.env` on the Pi; it differs from `AGENT_TOKEN` |
| From the VPS every check prints `000`, but `tailscale ping` to the Pi works | your tailnet policy doesn't grant the VPS ports 8822 / 8811 (see "On a VPS" above) |
| Opening the page by Tailscale IP gives an empty 404 | `tailscale serve` routes by hostname: use `http://<vps-name>:8821`, not the 100.x address |
| `curl http://<vps-name>:8821` on the VPS itself prints `000` | normal: on the VPS that name isn't the Tailscale address; test with `127.0.0.1:8821` there |
| Page says "can't reach the dashboard: Failed to fetch" | the container was restarting; it retries every 10 s, or reload with Ctrl+F5 |
| "token rejected (401)" | `AGENT_TOKEN` in the dashboard `.env` must equal the one in `/etc/Pi-Fleet/agent.env` |
| "Pi-hole login failed" | use an app password; the `pihole` URL must be the web port (Armbian's Pi-hole container uses 8811) |
| Pi-hole "API error ... seats exceeded" | too many open API sessions; Pi-Fleet reuses one session per Pi-hole, so restart other API clients |
| Throttle state unavailable | `vcgencmd` missing and the kernel has no `get_throttled` sysfs node |
| Auto-update says "CI pending" for a long time | the commit's GitHub checks haven't finished or failed; see the repo's Actions tab |
| Auto-update says "local changes" | someone edited files in the checkout: `git -C <checkout> status`, then commit or `git checkout -- .` |
| Backup: "backup receiver not reachable" | the rest-server container on Golem, its port (8000), and the IP in `RESTIC_REPOSITORY` |
| Backup: "Teleporter export failed" | `PIHOLE_PASSWORD` in `/etc/Pi-Fleet/backup.env` must be a valid app password |
| Disk card says SMART is unavailable | the USB-SATA bridge doesn't pass SMART through (common); nothing to fix on the Pi-Fleet side |

## Development

No dependencies. Run the agent with `AGENT_TOKEN=t PORT=8822 python3 agent/Pi-Fleet-agent.py`
and the dashboard with `NODES_FILE=nodes.json DATA_DIR=./data AGENT_TOKEN=t python3 dashboard/app/server.py`.
The tune runner: `TUNE_TOKEN=t TUNE_PORT=8823 PI_TUNE_DIR=../pi-tune RUN_DIR=/tmp/tune python3 agent/Pi-Fleet-tune.py` (needs systemd).
CI runs ruff, ShellCheck and a syntax check of the page's script.

## License

MIT
