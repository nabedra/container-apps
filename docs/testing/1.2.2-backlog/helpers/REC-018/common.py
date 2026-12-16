#!/usr/bin/env python3
"""Shared parts of the REC-018 check: running things in a machine, the units installed on m3, the parsers of what they write.

M is machine m3: an ingress worker, not a voter. The voters are m1, m2 and m4. Everything runs on the WSL host with
`docker exec` into the machine containers, so it works whatever happens to a machine's daemon or network. Nothing here
prints or logs the API key.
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
sys.path.insert(0, HERE)
import lib  # noqa: E402
import live  # noqa: E402
import apps as workload  # noqa: E402
from nabedra_container_apps import Cluster  # noqa: E402

M = "m3"
VOTERS = ["m1", "m2", "m4"]
ALL = ["m1", "m2", "m3", "m4"]
LOGDIR = "/var/log/rec018"
STATELESS = ("web", "stubborn", "probe")   # no volume: their pods are reallocated when m3 is lost
KEEPERS = ("vol", "keep")                  # a persistent local volume (and `requires`): never reallocated


def mid(m):
    return "%016d" % int(m[1:])


# ---------------------------------------------------------------------------------------------- units on M

CUT_SH = r"""#!/bin/sh
# rec018-cut.sh apply | lift | status
# The voter cut: for every address in /etc/rec018/cut.ips, drop every packet from it (INPUT) and to it (OUTPUT) in this
# machine's own network namespace.
mkdir -p /var/log/rec018 /etc/rec018
case "$1" in
apply)
  echo "APPLY_BEGIN $(date +%s.%N)"
  for ip in $(cat /etc/rec018/cut.ips); do
    iptables -C INPUT -s $ip -j DROP 2>/dev/null || iptables -I INPUT -s $ip -j DROP
    iptables -C OUTPUT -d $ip -j DROP 2>/dev/null || iptables -I OUTPUT -d $ip -j DROP
  done
  echo "APPLY_END $(date +%s.%N)"
  ;;
lift)
  echo "LIFT_BEGIN $(date +%s.%N)"
  for ip in $(cat /etc/rec018/cut.ips); do
    while iptables -C INPUT -s $ip -j DROP 2>/dev/null; do iptables -D INPUT -s $ip -j DROP; done
    while iptables -C OUTPUT -d $ip -j DROP 2>/dev/null; do iptables -D OUTPUT -d $ip -j DROP; done
  done
  echo "LIFT_END $(date +%s.%N)"
  ;;
status)
  iptables -nvxL INPUT; iptables -nvxL OUTPUT ;;
esac
"""

# `docker ps` and `docker ps -a` every second, each with its own exit status (a failed call voids the run), and one
# `docker inspect` line per container (id, state, StartedAt, FinishedAt, restart count, exit code).
PS_SH = r"""#!/bin/sh
while :; do
  t=$(date +%s.%N)
  p=$(docker ps --no-trunc --format '{{.ID}}' 2>&1); rc1=$?
  a=$(docker ps -a --no-trunc --format 'PS {{.ID}} {{.State}} {{.Names}} {{.Label "nca.alloc"}} {{.Label "nca.generation"}} {{.Label "nca.allocated_at"}}' 2>&1); rc2=$?
  echo "T $t rc_ps=$rc1 rc_psa=$rc2"
  [ $rc1 -eq 0 ] && [ -n "$p" ] && echo "$p" | sed 's/^/RUN /'
  [ -n "$a" ] && echo "$a"
  ids=$(docker ps -aq --no-trunc 2>/dev/null)
  [ -n "$ids" ] && docker inspect --format 'IN {{.Id}} {{.State.Status}} {{.State.StartedAt}} {{.State.FinishedAt}} {{.RestartCount}} {{.State.ExitCode}} {{.Name}}' $ids 2>&1
  sleep 1
done
"""

# About 6 times a second: `nca status` of this machine (the cursor and the age of its view) and the ingress upstream file
# the daemon writes for the proxy's resolver (`hosts`: the ready pods of each route; its mtime and serial say when).
VIEW_SH = r"""#!/bin/sh
H=/var/lib/nca/caddy/upstreams/hosts
while :; do
  t=$(date +%s.%N)
  s=$(nca --json status 2>&1 | tr -d ' \n' | grep -o -E '"(view_age_ms|view_cursor|leader|voter)":[^,}]*' | tr '\n' ' ')
  echo "V $t $s"
  t=$(date +%s.%N)
  m=$(stat -c %.9Y $H 2>&1)
  h=$(grep -v '^#' $H 2>&1 | tr '\n' ' ')
  echo "H $t $m $h"
  sleep 0.1
done
"""

# Five requests a second to each route through this machine's own proxy, each in its own process so that a slow answer
# does not slow the rate. One line each: `R <route> <start> <end> rc=<curl exit> <body> <http code>`.
ROUTE_SH = r"""#!/bin/sh
IP=$(cat /etc/rec018/self.ip)
while :; do
  for h in web stub; do
    ( t=$(date +%s.%N); b=$(curl -s -m 2 -o - -w ' %{http_code}' -H "Host: $h.rec018.test" http://$IP/ 2>&1); r=$?; e=$(date +%s.%N); echo "R $h $t $e rc=$r $(echo $b | tr '\n' ' ')" ) &
  done
  sleep 0.2
done
"""

# Follows the log of each running container of the apps keep and probe into one file per container id.
DNSLOG_SH = r"""#!/bin/sh
D=/var/log/rec018/dns
mkdir -p $D
while :; do
  for id in $(docker ps -q --no-trunc --filter name=nca-keep- --filter name=nca-probe-); do
    f=$D/$id.log
    if [ -f $f.pid ] && kill -0 "$(cat $f.pid)" 2>/dev/null; then continue; fi
    since=""
    [ -s $f ] && since="--since $(tail -n 1 $f | cut -d' ' -f1)"
    docker logs -f --timestamps $since $id >> $f 2>&1 &
    echo $! > $f.pid
  done
  sleep 0.5
done
"""


def unit(desc, exec_start, out, before="", extra=""):
    return f"""[Unit]
Description=REC-018 {desc}
Wants=docker.service
After=docker.service nca.service
{before}
[Service]
ExecStart={exec_start}
StandardOutput=append:{out}
StandardError=append:{out}
Restart=always
RestartSec=1
{extra}
[Install]
WantedBy=multi-user.target
"""


UNITS = {
    "/etc/systemd/system/rec018-ps.service": unit("docker ps sampler", "/bin/sh /usr/local/bin/rec018-ps.sh", f"{LOGDIR}/ps.txt"),
    "/etc/systemd/system/rec018-view.service": unit("view and ingress sampler", "/bin/sh /usr/local/bin/rec018-view.sh", f"{LOGDIR}/view.txt"),
    "/etc/systemd/system/rec018-route.service": unit("route sampler", "/bin/sh /usr/local/bin/rec018-route.sh", f"{LOGDIR}/route.txt"),
    "/etc/systemd/system/rec018-dnslog.service": unit("dns log follower", "/bin/sh /usr/local/bin/rec018-dnslog.sh", f"{LOGDIR}/dnslog.out"),
    "/etc/systemd/system/rec018-events.service": unit("docker events", "/usr/bin/docker events --format '{{json .}}'", f"{LOGDIR}/events.jsonl"),
    "/etc/systemd/system/rec018-journal.service": unit("daemon journal", "/usr/bin/journalctl -b -u nca -n all -f -o short-precise --no-pager", f"{LOGDIR}/nca.log"),
}
SERVICES = ["rec018-ps", "rec018-view", "rec018-route", "rec018-dnslog", "rec018-events", "rec018-journal"]
LOGFILES = ["ps.txt", "view.txt", "route.txt", "events.jsonl", "nca.log"]


def put(machine, path, text, mode="644"):
    live.mx(machine, "sh", "-c", f"mkdir -p $(dirname {path}); cat > {path}; chmod {mode} {path}", input=text)


def install_units():
    live.mx(M, "mkdir", "-p", LOGDIR, "/etc/rec018")
    put(M, "/usr/local/bin/rec018-cut.sh", CUT_SH, "755")
    put(M, "/usr/local/bin/rec018-ps.sh", PS_SH, "755")
    put(M, "/usr/local/bin/rec018-view.sh", VIEW_SH, "755")
    put(M, "/usr/local/bin/rec018-route.sh", ROUTE_SH, "755")
    put(M, "/usr/local/bin/rec018-dnslog.sh", DNSLOG_SH, "755")
    put(M, "/etc/rec018/cut.ips", "".join(live.ip_of(v) + "\n" for v in VOTERS))
    put(M, "/etc/rec018/self.ip", live.ip_of(M) + "\n")
    for path, body in UNITS.items():
        put(M, path, body)
    live.mx(M, "systemctl", "daemon-reload")
    live.mx(M, "systemctl", "enable", "--now", *[s + ".service" for s in SERVICES])
    lib.log("UNITS", {s: live.mx(M, "systemctl", "is-active", s, check=False).strip() for s in SERVICES})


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


def drop_counters():
    """DROP rule counters on M: {(chain, voter ip): packets}."""
    out = {}
    for chain in ("INPUT", "OUTPUT"):
        for line in live.mx(M, "iptables", "-nvxL", chain).splitlines():
            f = line.split()
            if len(f) > 8 and f[2] == "DROP":
                out[f"{chain} {f[7] if chain == 'INPUT' else f[8]}"] = int(f[0])
    return out


def local_status(machine=M):
    r = nca(machine, "status")
    loc = ((r["json"] or {}).get("local")) or {}
    return {"view_cursor": loc.get("view_cursor"), "view_age_ms": loc.get("view_age_ms"), "leader": loc.get("leader"), "rc": r["rc"]}


def pods_state(c):
    """Every app's pods as the API lists them."""
    s = {"at": time.time(), "pods": {}}
    for a in workload.NAMES:
        s["pods"][a] = [lib.pod_row(p) for p in c.apps.pods(a)]
    return s


def docker_ps_m(machine=M):
    """`docker ps -a` of a machine with the allocation labels: rc and [(id, state, name, alloc, generation, allocated_at)]."""
    r = run(machine, "docker", "ps", "-a", "--no-trunc", "--format",
            '{{.ID}} {{.State}} {{.Names}} {{.Label "nca.alloc"}} {{.Label "nca.generation"}} {{.Label "nca.allocated_at"}}')
    rows = [tuple(line.split()) for line in r["out"].splitlines() if line.strip()]
    return {"rc": r["rc"], "rows": rows, "at": r["t0"], "err": r["err"]}


def workload_rows(rows):
    """The rows of docker_ps_m that belong to an app: (id, state, name, alloc, generation, allocated_at)."""
    return [r for r in rows if len(r) >= 6 and r[3] and r[3] != "<no"]


def app_of(row):
    return row[3].split("/")[0] if len(row) > 3 and "/" in row[3] else None


def mach_up():
    r = subprocess.run(["docker", "exec", live.container(M), "systemctl", "is-active", "docker"], capture_output=True, text=True)
    return r.returncode == 0 and r.stdout.strip() == "active"


def nca_active():
    r = subprocess.run(["docker", "exec", live.container(M), "systemctl", "is-active", "nca"], capture_output=True, text=True)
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


def parse_ps(text):
    """Samples of rec018-ps: [{t, rc_ps, rc_psa, run: set(ids), ps: {id: {state, name, alloc, gen, at}}, inspect: {id: {...}}}]."""
    out = []
    cur = None
    for line in text.splitlines():
        if line.startswith("T "):
            f = line.split()
            try:
                cur = {"t": float(f[1]), "rc_ps": int(f[2].split("=")[1]), "rc_psa": int(f[3].split("=")[1]), "run": set(), "ps": {}, "in": {}}
            except (ValueError, IndexError):
                cur = None
                continue
            out.append(cur)
        elif cur is None:
            continue
        elif line.startswith("RUN "):
            cur["run"].add(line[4:].strip())
        elif line.startswith("PS "):
            f = line.split()
            # PS id state name [alloc generation allocated_at] (labels empty for the proxy and the resolver)
            if len(f) >= 4:
                rest = f[4:]
                cur["ps"][f[1]] = {"state": f[2], "name": f[3], "alloc": rest[0] if len(rest) >= 3 else None,
                                   "gen": rest[1] if len(rest) >= 3 else None, "at": rest[2] if len(rest) >= 3 else None}
        elif line.startswith("IN "):
            f = line.split(None, 7)
            if len(f) == 8:
                cur["in"][f[1]] = {"status": f[2], "started": iso_epoch(f[3]), "finished": iso_epoch(f[4]), "restarts": int(f[5]),
                                   "exit": int(f[6]), "name": f[7].lstrip("/")}
    return out


def parse_view(text):
    """([(t, cursor, age_ms, leader)], [(t, mtime, {route-name: sorted ips})]) from rec018-view."""
    v, h = [], []
    for line in text.splitlines():
        if line.startswith("V "):
            f = line.split(None, 2)
            try:
                t = float(f[1])
            except (ValueError, IndexError):
                continue
            body = f[2] if len(f) > 2 else ""
            cur = re.search(r'"view_cursor":(\d+)', body)
            age = re.search(r'"view_age_ms":(\d+)', body)
            ld = re.search(r'"leader":"(\d+)"', body)
            v.append((t, int(cur.group(1)) if cur else None, int(age.group(1)) if age else None, ld.group(1) if ld else None))
        elif line.startswith("H "):
            f = line.split(None, 3)
            try:
                t = float(f[1])
                mt = float(f[2])
            except (ValueError, IndexError):
                continue
            rest = f[3].split() if len(f) > 3 else []
            routes = {}
            for ip, name in zip(rest[0::2], rest[1::2]):
                if name.startswith("v") and name.endswith(".upstreams.nca"):
                    continue
                routes.setdefault(name.split("-")[0], []).append(ip)
            h.append((t, mt, {k: sorted(x) for k, x in routes.items()}))
    return v, h


def parse_route(text):
    """[(route, t_start, t_end, curl_rc, body, http_code)]."""
    out = []
    for line in text.splitlines():
        if not line.startswith("R "):
            continue
        f = line.split()
        if len(f) < 5:
            continue
        try:
            t0, t1 = float(f[2]), float(f[3])
            rc = int(f[4].split("=")[1])
        except (ValueError, IndexError):
            continue
        rest = f[5:]
        code = rest[-1] if rest and rest[-1].isdigit() else None
        body = " ".join(rest[:-1]) if code else " ".join(rest)
        out.append((f[1], t0, t1, rc, body, code))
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
                    "name": a.get("name", ""), "exit": a.get("exitCode"), "signal": a.get("signal")})
    return out


_DNS = re.compile(r"D (web|stubborn) rc=(\w+) (\d+\.\d+) (\d+\.\d+) ((?:\d+\.\d+\.\d+\.\d+,?)*)")


def parse_dns(text):
    """[(t_answer, name, rc, sorted ips, t_sent)] from a followed container log: records
    `D <name> rc=<rcode|timeout|err> <sent> <answered> <A records, comma separated>`. The prober's threads can write two records
    onto one line (print writes the text and the newline apart), so the records are found with a pattern, not by line."""
    out = []
    seen = set()
    for m in _DNS.finditer(text):
        name, rc, t0, t1, ips = m.groups()
        if (name, t0) in seen:
            continue
        seen.add((name, t0))
        out.append((float(t1), name, rc, sorted(x for x in ips.split(",") if x), float(t0)))
    out.sort(key=lambda x: x[0])
    return out


def pull(machine, path):
    return live.mx(machine, "cat", path, check=False, timeout=300)
