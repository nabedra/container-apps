#!/usr/bin/env python3
"""Shared parts of the REC-015 check (reboot starts stateless instances from the cache).

Runs on the WSL host with `docker exec` into the machine containers, so it works whatever happens to a machine's daemon,
network or Docker. Members are m4 and m5 (not voters); voters are m1, m2, m3. Nothing here prints or logs the API key.

Units installed on each member (they live in the machine container's writable layer and survive `docker restart`):
  rec015-cut      applies the voter cut at boot, before network-pre, docker.service and nca.service, when the flag file exists
  rec015-sampler  once a second: T <epoch>, docker ps -a, docker inspect, an HTTP probe of each running container of an app
                  with a health check, the stored view in local.db (cursor, confirmed_at, sha256 of body and of the endpoint
                  rows) and the pending status reports of the daemon (rows of pending_report)
  rec015-events   docker events of the member
  rec015-journal  the daemon's journal of this boot
"""
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "COR-068"))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import lib  # noqa: E402
import live  # noqa: E402
from nabedra_container_apps import Cluster  # noqa: E402

MEMBERS = ["m4", "m5"]
VOTERS = ["m1", "m2", "m3"]
ALL = ["m1", "m2", "m3", "m4", "m5"]
LOGDIR = "/var/log/rec015"
DB = "/var/lib/nca/local.db"


def mid(m):
    return "%016d" % int(m[1:])


CUT_SH = r"""#!/bin/sh
# rec015-cut.sh arm | apply [who] | lift | status
# The voter cut: for every address in /etc/rec015/cut.ips, drop every packet from it (INPUT) and to it (OUTPUT) in this
# machine's own network namespace. `apply` does nothing unless the flag file exists; the unit rec015-cut runs it at boot,
# before network-pre, docker.service and nca.service, so the cut is in place before the daemon starts.
mkdir -p /var/log/rec015 /etc/rec015
case "$1" in
arm) touch /etc/rec015/cut.enabled ;;
apply)
  [ -e /etc/rec015/cut.enabled ] || { echo "no flag, nothing applied"; exit 0; }
  for ip in $(cat /etc/rec015/cut.ips); do
    iptables -C INPUT -s $ip -j DROP 2>/dev/null || iptables -I INPUT -s $ip -j DROP
    iptables -C OUTPUT -d $ip -j DROP 2>/dev/null || iptables -I OUTPUT -d $ip -j DROP
  done
  echo "$(date +%s.%N) applied by ${2:-?}" | tee -a /var/log/rec015/cut.log
  ;;
lift)
  echo "LIFT_BEGIN $(date +%s.%N)"
  rm -f /etc/rec015/cut.enabled
  for ip in $(cat /etc/rec015/cut.ips); do
    while iptables -C INPUT -s $ip -j DROP 2>/dev/null; do iptables -D INPUT -s $ip -j DROP; done
    while iptables -C OUTPUT -d $ip -j DROP 2>/dev/null; do iptables -D OUTPUT -d $ip -j DROP; done
  done
  echo "LIFT_END $(date +%s.%N)"
  echo "$(date +%s.%N) lifted" >> /var/log/rec015/cut.log
  ;;
status)
  iptables -nvxL INPUT; iptables -nvxL OUTPUT ;;
esac
"""

SAMPLER_SH = r"""#!/bin/sh
DB=/var/lib/nca/local.db
sample() {
  echo "T $(date +%s.%N)"
  docker ps -a --no-trunc --format 'PS {{.ID}} {{.State}} {{.Names}}' 2>&1
  ids=$(docker ps -aq --no-trunc 2>/dev/null)
  if [ -n "$ids" ]; then
    out=$(docker inspect --format 'IN {{.Id}} {{.State.Status}} {{.State.StartedAt}} {{.State.FinishedAt}} {{.RestartCount}} {{.State.ExitCode}} {{.Name}} {{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' $ids 2>&1)
    echo "$out"
    if [ -s /etc/rec015/probes ]; then
      echo "$out" | while read tag id st started fin rc ec name ip; do
        [ "$tag" = IN ] && [ "$st" = running ] || continue
        n=${name#/}
        while read app port path; do
          case "$n" in nca-$app-main-*) echo "PB $n $(curl -s -m 1 -o /dev/null -w '%{http_code}' "http://$ip:$port$path")";; esac
        done < /etc/rec015/probes
      done
    fi
  fi
  v=$(sqlite3 -readonly $DB "select cursor||' '||coalesce(confirmed_at,0) from view" 2>/dev/null)
  hb=$(sqlite3 -readonly $DB "select body from view" 2>/dev/null | sha256sum | cut -c1-16)
  he=$(sqlite3 -readonly $DB "select body from view_endpoint order by key" 2>/dev/null | sha256sum | cut -c1-16)
  echo "VW ${v:-none} $hb $he"
  sqlite3 -readonly $DB "select 'PR '||instance||' '||generation||' '||body from pending_report" 2>/dev/null
}
if [ "$1" = once ]; then sample; exit 0; fi
while :; do sample; sleep 1; done
"""

UNITS = {
    "/etc/systemd/system/rec015-cut.service": """[Unit]
Description=REC-015 voter cut at boot
DefaultDependencies=no
After=local-fs.target
Before=network-pre.target docker.service nca.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/bin/rec015-cut.sh apply boot

[Install]
WantedBy=multi-user.target
""",
    "/etc/systemd/system/rec015-first.service": """[Unit]
Description=REC-015 one sample before the daemon starts
Wants=docker.service
After=docker.service
Before=nca.service

[Service]
Type=oneshot
ExecStart=/bin/sh /usr/local/bin/rec015-sampler.sh once
StandardOutput=append:/var/log/rec015/samples.txt
StandardError=append:/var/log/rec015/samples.txt

[Install]
WantedBy=multi-user.target
""",
    "/etc/systemd/system/rec015-sampler.service": """[Unit]
Description=REC-015 sampler
Wants=docker.service rec015-first.service
After=docker.service rec015-first.service
Before=nca.service

[Service]
ExecStart=/bin/sh /usr/local/bin/rec015-sampler.sh
StandardOutput=append:/var/log/rec015/samples.txt
StandardError=append:/var/log/rec015/samples.txt
Restart=always

[Install]
WantedBy=multi-user.target
""",
    "/etc/systemd/system/rec015-journal.service": """[Unit]
Description=REC-015 daemon journal of this boot
Before=nca.service

[Service]
ExecStart=/usr/bin/journalctl -u nca -n 0 -f -o short-unix --no-pager
StandardOutput=append:/var/log/rec015/nca.log
Restart=always
RestartSec=1

[Install]
WantedBy=multi-user.target
""",
    "/etc/systemd/system/rec015-events.service": """[Unit]
Description=REC-015 docker events
Wants=docker.service
After=docker.service
Before=nca.service

[Service]
ExecStart=/usr/bin/docker events --format '{{json .}}'
StandardOutput=append:/var/log/rec015/events.jsonl
Restart=always
RestartSec=1

[Install]
WantedBy=multi-user.target
""",
}


def put(machine, path, text, mode="644"):
    live.mx(machine, "sh", "-c", f"mkdir -p $(dirname {path}); cat > {path}; chmod {mode} {path}", input=text)


def install_units(m):
    live.mx(m, "mkdir", "-p", LOGDIR, "/etc/rec015")
    put(m, "/usr/local/bin/rec015-cut.sh", CUT_SH, "755")
    put(m, "/usr/local/bin/rec015-sampler.sh", SAMPLER_SH, "755")
    put(m, "/etc/rec015/cut.ips", "".join(live.ip_of(v) + "\n" for v in VOTERS))
    put(m, "/etc/rec015/probes", "")
    for path, body in UNITS.items():
        put(m, path, body)
    live.mx(m, "systemctl", "daemon-reload")
    live.mx(m, "systemctl", "enable", "rec015-cut.service", "rec015-first.service")
    live.mx(m, "systemctl", "enable", "--now", "rec015-events.service", "rec015-sampler.service", "rec015-journal.service")
    live.mx(m, "systemctl", "restart", "rec015-events.service", "rec015-sampler.service", "rec015-journal.service")
    return {"cut": live.mx(m, "systemctl", "is-enabled", "rec015-cut", check=False).strip(),
            "sampler": live.mx(m, "systemctl", "is-active", "rec015-sampler", check=False).strip(),
            "events": live.mx(m, "systemctl", "is-active", "rec015-events", check=False).strip(),
            "journal": live.mx(m, "systemctl", "is-active", "rec015-journal", check=False).strip()}


def set_probes(m, probes):
    """probes: list of (app, port, path) of apps with a health check; read by the sampler on every sample."""
    put(m, "/etc/rec015/probes", "".join(f"{a} {p} {path}\n" for a, p, path in probes))


# ---------------------------------------------------------------------------------------------- running things

def run(machine, *cmd, timeout=90):
    t = time.time()
    try:
        r = subprocess.run(["docker", "exec", live.container(machine), *cmd], capture_output=True, text=True, timeout=timeout)
        return {"rc": r.returncode, "out": r.stdout.strip(), "err": r.stderr.strip(), "t0": t, "t1": time.time()}
    except subprocess.TimeoutExpired:
        return {"rc": None, "out": "", "err": f"timed out after {timeout} s", "t0": t, "t1": time.time()}


def nca(machine, *args, timeout=60):
    r = run(machine, "nca", "--json", *args, timeout=timeout)
    try:
        r["json"] = json.loads(r["out"])
    except ValueError:
        r["json"] = None
    return r


def sdk(machine="m1", timeout="20s"):
    return Cluster(f"https://{live.ip_of(machine)}:{live.ADMIN_PORT}", api_key=live.api_key(), timeout=timeout)


def curl_voters(m):
    """From member m: https to each voter's admin port. rc 28 is a timeout: the packets do not get through."""
    res = {}
    for v in VOTERS:
        r = run(m, "curl", "-sk", "-m", "4", "-o", "/dev/null", "-w", "%{http_code}", f"https://{live.ip_of(v)}:{live.ADMIN_PORT}/", timeout=30)
        res[v] = r["rc"]
    return res


def drop_counters(m):
    """DROP rule counters on m: {"INPUT <ip>": packets}."""
    out = {}
    for chain in ("INPUT", "OUTPUT"):
        for line in live.mx(m, "iptables", "-nvxL", chain).splitlines():
            f = line.split()
            if len(f) > 8 and f[2] == "DROP":
                out[f"{chain} {f[7] if chain == 'INPUT' else f[8]}"] = int(f[0])
    return out


def systemd_stamps(m):
    r = run(m, "systemctl", "show", "rec015-cut", "docker", "nca", "-p", "Id", "-p", "InactiveExitTimestampMonotonic", "-p", "ActiveEnterTimestampMonotonic")
    out, cur = {}, None
    for line in r["out"].splitlines():
        if line.startswith("Id="):
            cur = line[3:].replace(".service", "")
            out[cur] = {}
        elif "=" in line and cur:
            k, v = line.split("=", 1)
            out[cur][k] = int(v or 0)
    return out


def alive(m):
    """True when the machine container answers and docker and the daemon of the machine are active."""
    r = subprocess.run(["docker", "exec", live.container(m), "systemctl", "is-active", "docker", "nca"], capture_output=True, text=True)
    return r.returncode == 0 and r.stdout.split() == ["active", "active"]


def docker_ps(m):
    r = run(m, "docker", "ps", "-a", "--no-trunc", "--format", "{{.ID}} {{.State}} {{.Names}}")
    return {"rc": r["rc"], "lines": r["out"].splitlines(), "at": r["t0"]}


def workload(lines):
    """[(id, state, name)] of the containers whose name starts with nca-r<digits> (the apps of this check)."""
    out = []
    for line in lines:
        f = line.split()
        if len(f) >= 3 and re.match(r"nca-r\d\d", f[-1]):
            out.append((f[0], f[1], f[-1]))
    return out


def view_snapshot(m):
    """The stored view of member m: cursor, confirmed_at, body text and endpoint rows text, with their sha256 (first 16)."""
    import hashlib
    head = live.mx(m, "sqlite3", "-readonly", DB, "select cursor, coalesce(confirmed_at,0) from view").strip()
    body = live.mx(m, "sqlite3", "-readonly", DB, "select body from view")
    eps = live.mx(m, "sqlite3", "-readonly", DB, "select body from view_endpoint order by key")
    cur, conf = (head.split("|") + ["", ""])[:2]
    return {"at": time.time(), "cursor": int(cur) if cur else None, "confirmed_at": int(conf) if conf else None,
            "body": body, "endpoints": eps, "body_sha": hashlib.sha256(body.encode()).hexdigest()[:16],
            "endpoints_sha": hashlib.sha256(eps.encode()).hexdigest()[:16]}


def active_allocations(body_text):
    """[(container name, instance, generation, allocated_at)] of the Active allocations of a stored view."""
    v = json.loads(body_text)
    out = []
    for a in v["allocations"]:
        r = a["record"]
        if r["state"] == "active":
            out.append((f"nca-{r['instance'].replace('/', '-')}-g{r['generation']}", r["instance"], r["generation"], r["allocated_at"]))
    return sorted(out)


# ---------------------------------------------------------------------------------------------- parsers

def iso_epoch(s):
    """Docker's RFC 3339 time with nanoseconds, to epoch seconds (microsecond precision). 0001-01-01 is 0."""
    if not s or s.startswith("0001-"):
        return 0.0
    m = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?Z", s)
    if not m:
        return 0.0
    frac = (m.group(2) or ".0")[:7]
    return datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp() + float(frac)


def parse_samples(text):
    out = []
    cur = None
    for line in text.splitlines():
        if line.startswith("T "):
            try:
                cur = {"t": float(line[2:]), "ps": {}, "in": {}, "pb": {}, "vw": None, "pr": {}}
            except ValueError:
                cur = None
                continue
            out.append(cur)
        elif cur is None:
            continue
        elif line.startswith("PS "):
            f = line.split(None, 3)
            if len(f) == 4:
                cur["ps"][f[1]] = {"state": f[2], "name": f[3]}
        elif line.startswith("IN "):
            f = line.split(None, 8)
            if len(f) >= 8:
                cur["in"][f[1]] = {"status": f[2], "started": iso_epoch(f[3]), "finished": iso_epoch(f[4]), "restarts": int(f[5]),
                                   "exit": int(f[6]), "name": f[7].lstrip("/"), "ip": f[8] if len(f) > 8 else ""}
        elif line.startswith("PB "):
            f = line.split()
            if len(f) == 3:
                cur["pb"][f[1]] = f[2]
        elif line.startswith("VW "):
            f = line.split()
            cur["vw"] = {"cursor": f[1], "confirmed_at": f[2] if len(f) > 2 else None, "body": f[-2] if len(f) > 3 else None, "endpoints": f[-1]}
        elif line.startswith("PR "):
            f = line.split(None, 3)
            if len(f) == 4:
                cur["pr"][f"{f[1]}#{f[2]}"] = f[3]
    return out


def parse_events(text):
    out = []
    for line in text.splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("Type") != "container":
            continue
        a = e.get("Actor", {}).get("Attributes", {})
        out.append({"t": e.get("timeNano", 0) / 1e9, "action": e.get("Action", "").split(":")[0], "id": e.get("id", e.get("Actor", {}).get("ID", "")),
                    "name": a.get("name", ""), "exit": a.get("exitCode")})
    return out


def pull(machine, path):
    return live.mx(machine, "cat", path, check=False)


def daemon_start_epoch(m):
    """Epoch (microseconds) of the last `Started nca.service` line of the journal of member m (the unit is Type=simple, so
    this is the exec of the daemon; the journal survives the restart of the machine container)."""
    r = run(m, "sh", "-c", "journalctl -u nca -o short-unix --no-pager | grep 'Started nca.service' | tail -2")
    last = None
    for line in r["out"].splitlines():
        mm = re.match(r"(\d+\.\d+) ", line)
        if mm:
            last = float(mm.group(1))
    return last, r["out"]
