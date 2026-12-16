#!/usr/bin/env python3
"""Shared parts of the REC-016 check: running things in a machine, the units installed on M, parsers of what they write.

M is machine m4. Everything runs on the WSL host with `docker exec` into the machine containers, so it works whatever
happens to a machine's daemon, network or Docker. Nothing here prints or logs the API key.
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

M = "m4"
VOTERS = ["m1", "m2", "m3"]
ALL = ["m1", "m2", "m3", "m4", "m5"]
SF = "stateful"
SL = "stateless"
LOGDIR = "/var/log/rec016"
FLAG = "/etc/rec016/cut.enabled"


def mid(m):
    return "%016d" % int(m[1:])


# ---------------------------------------------------------------------------------------------- units on M

CUT_SH = r"""#!/bin/sh
# rec016-cut.sh arm | apply [who] | lift | status
# The voter cut: for every address in /etc/rec016/cut.ips, drop every packet from it (INPUT) and to it (OUTPUT) in this
# machine's own network namespace. `apply` does nothing unless the flag file exists; the unit rec016-cut runs it at boot,
# before docker.service and nca.service, so the cut is in place before the daemon starts.
mkdir -p /var/log/rec016 /etc/rec016
case "$1" in
arm) touch /etc/rec016/cut.enabled ;;
apply)
  [ -e /etc/rec016/cut.enabled ] || { echo "no flag, nothing applied"; exit 0; }
  for ip in $(cat /etc/rec016/cut.ips); do
    iptables -C INPUT -s $ip -j DROP 2>/dev/null || iptables -I INPUT -s $ip -j DROP
    iptables -C OUTPUT -d $ip -j DROP 2>/dev/null || iptables -I OUTPUT -d $ip -j DROP
  done
  echo "$(date +%s.%N) applied by ${2:-?}" | tee -a /var/log/rec016/cut.log
  ;;
lift)
  echo "LIFT_BEGIN $(date +%s.%N)"
  rm -f /etc/rec016/cut.enabled
  for ip in $(cat /etc/rec016/cut.ips); do
    while iptables -C INPUT -s $ip -j DROP 2>/dev/null; do iptables -D INPUT -s $ip -j DROP; done
    while iptables -C OUTPUT -d $ip -j DROP 2>/dev/null; do iptables -D OUTPUT -d $ip -j DROP; done
  done
  echo "LIFT_END $(date +%s.%N)"
  echo "$(date +%s.%N) lifted" >> /var/log/rec016/cut.log
  ;;
status)
  iptables -nvxL INPUT; iptables -nvxL OUTPUT ;;
esac
"""

SAMPLER_SH = r"""#!/bin/sh
# One sample per second of M's own docker: `T <epoch>`, then one `PS` line per container from `docker ps -a` and one `IN`
# line per container from `docker inspect`.
while :; do
  echo "T $(date +%s.%N)"
  docker ps -a --no-trunc --format 'PS {{.ID}} {{.State}} {{.Names}}' 2>&1
  ids=$(docker ps -aq --no-trunc 2>/dev/null)
  if [ -n "$ids" ]; then
    docker inspect --format 'IN {{.Id}} {{.State.Status}} {{.State.StartedAt}} {{.State.FinishedAt}} {{.RestartCount}} {{.State.ExitCode}} {{.Name}}' $ids 2>&1
  fi
  sleep 1
done
"""

UNITS = {
    "/etc/systemd/system/rec016-cut.service": """[Unit]
Description=REC-016 voter cut at boot
DefaultDependencies=no
After=local-fs.target
Before=network-pre.target docker.service nca.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/bin/rec016-cut.sh apply boot

[Install]
WantedBy=multi-user.target
""",
    "/etc/systemd/system/rec016-sampler.service": """[Unit]
Description=REC-016 container sampler
Wants=docker.service
After=docker.service
Before=nca.service

[Service]
ExecStart=/bin/sh /usr/local/bin/rec016-sampler.sh
StandardOutput=append:/var/log/rec016/samples.txt
StandardError=append:/var/log/rec016/samples.txt
Restart=always

[Install]
WantedBy=multi-user.target
""",
    "/etc/systemd/system/rec016-journal.service": """[Unit]
Description=REC-016 daemon journal of this boot
Before=nca.service

[Service]
ExecStart=/usr/bin/journalctl -b -u nca -n all -f -o short-precise --no-pager
StandardOutput=append:/var/log/rec016/nca.log
Restart=always
RestartSec=1

[Install]
WantedBy=multi-user.target
""",
    "/etc/systemd/system/rec016-events.service": """[Unit]
Description=REC-016 docker events
Wants=docker.service
After=docker.service
Before=nca.service

[Service]
ExecStart=/usr/bin/docker events --format '{{json .}}'
StandardOutput=append:/var/log/rec016/events.jsonl
Restart=always
RestartSec=1

[Install]
WantedBy=multi-user.target
""",
}


def put(machine, path, text, mode="644"):
    live.mx(machine, "sh", "-c", f"mkdir -p $(dirname {path}); cat > {path}; chmod {mode} {path}", input=text)


def install_units():
    live.mx(M, "mkdir", "-p", LOGDIR, "/etc/rec016")
    put(M, "/usr/local/bin/rec016-cut.sh", CUT_SH, "755")
    put(M, "/usr/local/bin/rec016-sampler.sh", SAMPLER_SH, "755")
    put(M, "/etc/rec016/cut.ips", "".join(live.ip_of(v) + "\n" for v in VOTERS))
    for path, body in UNITS.items():
        put(M, path, body)
    live.mx(M, "systemctl", "daemon-reload")
    live.mx(M, "systemctl", "enable", "rec016-cut.service")
    live.mx(M, "systemctl", "enable", "--now", "rec016-events.service", "rec016-sampler.service", "rec016-journal.service")
    lib.log("UNITS", {"cut": live.mx(M, "systemctl", "is-enabled", "rec016-cut", check=False).strip(),
                      "sampler": live.mx(M, "systemctl", "is-active", "rec016-sampler", check=False).strip(),
                      "events": live.mx(M, "systemctl", "is-active", "rec016-events", check=False).strip()})


def install_counters():
    """A counting rule on each voter: packets whose source is M, with no target (they are counted and go on)."""
    for v in VOTERS:
        live.mx(v, "sh", "-c", f"iptables -C INPUT -s {live.ip_of(M)} -m comment --comment rec016-count 2>/dev/null || "
                               f"iptables -I INPUT 1 -s {live.ip_of(M)} -m comment --comment rec016-count")
        # The same packets split by kind (added after run 1 of the product showed one packet at each voter): a TCP SYN is a
        # connection attempt; the other kinds are replies the kernel of M gives to what a voter sent it.
        for tag, match in (("syn", "-p tcp --syn"), ("tcp", "-p tcp ! --syn"), ("udp", "-p udp"), ("icmp", "-p icmp")):
            live.mx(v, "sh", "-c", f"iptables -C INPUT -s {live.ip_of(M)} {match} -m comment --comment rec016-{tag} 2>/dev/null || "
                                   f"iptables -I INPUT 1 -s {live.ip_of(M)} {match} -m comment --comment rec016-{tag}")


def counters_by_kind():
    out = {}
    for v in VOTERS:
        text = live.mx(v, "iptables", "-nvxL", "INPUT")
        d = {}
        for line in text.splitlines():
            for tag in ("syn", "tcp", "udp", "icmp"):
                if f"rec016-{tag} " in line + " ":
                    d[tag] = int(line.split()[0])
        out[v] = d
    return out


def zero_counters():
    for v in VOTERS:
        live.mx(v, "iptables", "-Z", "INPUT")


def counters():
    """Packets counted at each voter whose source is M."""
    out = {}
    for v in VOTERS:
        text = live.mx(v, "iptables", "-nvxL", "INPUT")
        n = None
        for line in text.splitlines():
            if "rec016-count" in line:
                n = int(line.split()[0])
        out[v] = n
    return out


def drop_counters():
    """DROP rule counters on M: {(chain, voter ip): packets}."""
    out = {}
    for chain in ("INPUT", "OUTPUT"):
        for line in live.mx(M, "iptables", "-nvxL", chain).splitlines():
            f = line.split()
            if len(f) > 8 and f[2] == "DROP":
                out[f"{chain} {f[7] if chain == 'INPUT' else f[8]}"] = int(f[0])
    return out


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


def curl_voters():
    """From M: https to each voter's admin port. rc 28 is a timeout: the packets do not get through."""
    res = {}
    for v in VOTERS:
        r = run(M, "curl", "-sk", "-m", "4", "-o", "/dev/null", "-w", "%{http_code}", f"https://{live.ip_of(v)}:{live.ADMIN_PORT}/", timeout=30)
        res[v] = r["rc"]
    return res


def state(c):
    """Both apps' pods as the API lists them, and M's own container list."""
    s = {"at": time.time(), "pods": {}}
    for a in (SF, SL):
        s["pods"][a] = [lib.pod_row(p) for p in c.apps.pods(a)]
    return s


def ready_on_m(s):
    for a in (SF, SL):
        rows = s["pods"][a]
        if len(rows) != 1 or not rows[0]["ready"] or rows[0]["machine_id"] != mid(M):
            return False
    return True


def docker_ps_m():
    r = run(M, "docker", "ps", "-a", "--no-trunc", "--format", "{{.ID}} {{.State}} {{.Status}} {{.Names}}")
    return {"rc": r["rc"], "lines": r["out"].splitlines(), "at": r["t0"]}


def container_of(app, ps_lines):
    """(id, state) of the container of ``app`` in the ps lines, or None."""
    for line in ps_lines:
        f = line.split()
        if len(f) >= 4 and f[-1].startswith(f"nca-{app}-"):
            return f[0], f[1]
    return None


def mach_up():
    r = subprocess.run(["docker", "exec", live.container(M), "systemctl", "is-active", "docker"], capture_output=True, text=True)
    return r.returncode == 0 and r.stdout.strip() == "active"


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
                cur = {"t": float(line[2:]), "ps": {}, "in": {}}
            except ValueError:
                cur = None
                continue
            out.append(cur)
        elif cur is not None and line.startswith("PS "):
            f = line.split(None, 3)
            if len(f) == 4:
                cur["ps"][f[1]] = {"state": f[2], "name": f[3]}
        elif cur is not None and line.startswith("IN "):
            f = line.split(None, 7)
            if len(f) == 8:
                cur["in"][f[1]] = {"status": f[2], "started": iso_epoch(f[3]), "finished": iso_epoch(f[4]), "restarts": int(f[5]),
                                   "exit": int(f[6]), "name": f[7].lstrip("/")}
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
