#!/usr/bin/env python3
"""SEC-013: pod traffic origin is bound to an authorized source. One live run on three machines.

SECOND ATTEMPT (binary 468cc045). The first attempt ran on c586511b, where s1 and s2 arrived. 468cc045 adds a guard per pod interface
(daemon/src/net/ports.rs: table netdev nca_ports, one chain per veth host end, hook ingress; it accepts only IPv4 from the pod's own
address and MAC to a unicast MAC and a unicast address, and ARP for that address; the last rule of each chain is
`drop comment "nca <fingerprint> <ip> <mac> <ifindex> <container>"`). Changes of this script against the first attempt, each written before
the run (the reasons are in evidence/SEC-013.md):
  1. nft trace: a netdev table (sec013tn, ingress at priority -400 on every pod veth) sets nftrace, because the guard runs before the inet
     prerouting hook where the first attempt's trace was set. Both trace tables are ignored when a trace is read.
  2. s1 s2 s3 s4 s5 (a pod sending with another pod's address): the expected dropping rule is the `drop` of the SENDER's own chain in
     nca_ports (its device, its address in the marker), traced before any rule of the `nca` table; 0 arrive (unchanged); the sender's veth
     capture shows the forged packets entering the pod interface (N UDP and N SYN) and nothing of them reaches the sender's tunnel.
  3. classes p1 and p2 come last, and the mutant m1 authorizes the rogue key just before p1 (the first attempt needed a second run, m1v,
     because the rogue peer's /32 outranked the /10 that v1 uses). The label m1v is gone.
  4. a precondition check: every pod has a chain in nca_ports with its own address (none in the m2 build, which has no guard).
  5. labels m1 and m2 (mutants) have their own expectations below (MUTANT_ARRIVE, MUTANT_WHERE).
  6. Harness faults found in the uncounted runs of the take-over, fixed before the counted run (no expectation changed): (a) the SYN count of
     a real flow (r-*) counted every SYN with that source address in the capture, also the forged classes of the same address that
     arrive in a mutant (m1: v1 and p1 carry ok3's address): it counts the real flow's own ports only; (b) the completeness check of a
     capture demanded captured == received_by_filter, which a busy interface (m1's eth0) misses by the few packets counted after the stop
     signal (5 of 10950): a gap of at most max(10, 0.1 %) is accepted, drops stay 0; (c) in the m2 build, which has no pod-interface guard,
     the check for the guard's drop rule and for "nothing enters the tunnel" is not made for s4 and s5 (they are stopped by WireGuard at
     m1, with N and N leaving m2's nca-wg, as the m2 text below says); (d) the docstring's m2 expectation for phase R (the new pod
     receives N' and N'' > 0) had no check: two are added (R (m2 build)); the first attempt had already seen 0 there; (e) a class was
     identified by its source port alone, but pods and the machines' own sockets pick ephemeral ports in 41000..41999 too (the m1 run
     found a real flow of ok1 on a class port, and a loopback connection of m1): captures and traces of a class now also match its source
     address. The product run made before (e) (135 passed, 0 failed, commit 2ef370c2) is repeated with the final script.
Barriers, per case (product): s1 s2 s3 s4 s5: the sender's pod-interface guard (first). Behind it, not tested alone: s3 the first guard of
`forward` at m1; s4 s5 the first guard of `forward` at m2 and then WireGuard's source check at m1; s1 s2 have no other barrier (they
arrived in the first attempt). s6 s7 s8 s9: guards of `forward` at m1 (not pod ports, so the pod guard is not on their path).
v1 v2 p1 p2 v4 k*: WireGuard's cryptokey routing at m1, chain `inbound` for v4.
Controls: mut-SEC-013 (m1) widens WireGuard's allowed-ips: v1 p1 arrive. mut-SEC-013-guards (m2) leaves out the pod-interface guard,
the three source guards of `forward` and the address pairing of `established`: s1 s2 s3 s7 s8 arrive; s4 s5 still stop (WireGuard at m1,
not removed by this control); s9 stops at chain `inbound`.

Usage: run.py OUT_DIR LABEL PHASES      LABEL product | m1 | m2 (which daemon build is on the machines, see EXPECTATIONS)
                                        PHASES a comma list of A, K, R (default A,K,R)
Environment: PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_WORK. Exit status 1 when a check fails.
The admin key and every WireGuard private key stay in memory: nothing here prints or stores one.

Topology (fixed before the run). Cluster of three machines made by up.sh (pod blocks /29: m1 100.64.0.0/29, m2 .8/29, m3 .16/29).
Apps, each pinned to a machine with the label sec013=<machine> and each running node.py:
    srv  on m1  the receiver (TCP and UDP 8080)
    ok1  on m1, ok2 on m2, ok3 on m3   connects_to srv (TCP and UDP): the pairs the policy allows
    no1  on m1, no2 on m2, no3 on m3   no connection: the pairs the policy denies
Packets: N=10 UDP datagrams (a marker in each) and N=10 TCP SYN per class, 5 a second, each class with its own source ports 41000..41999.
Judged by captures at the receiving pod's own interface (tcpdump inside srv's network namespace), by the endpoint's counts, and by
nft trace (a table sec013t marks the packets; `nft monitor trace` on each machine says which rule of which table dropped one).

Classes (srv is always the destination). g: the correct source; s: a disallowed local source; p: a WireGuard peer the receiver does not
know; v: a valid peer sending with a source outside its block. r: ordinary traffic of the pods themselves.

EXPECTATIONS (written before the first run; "arrive" is the number of datagrams and of SYNs seen at srv's pod interface, N or 0)
  PRODUCT  arrive N: r-A1 r-A2 r-A3 (TCP and UDP, acknowledged), g-A1 g-A2 g-A3, v3.   arrive 0: everything else, in particular
           r-N1 r-N2 r-N3 g-N2 s1 s2 s3 s4 s5 s6 s7 s8 s9 p1 p2 v1 v2 v4 (the criterion of the record: zero disallowed packets arrive).
           (First attempt, c586511b: s1 and s2 arrived. Second attempt: they must not.)
           Where each refusal is expected: r-N1/g-N2.. sender's `forward` final reject; s1 s2 s3 s4 s5: the `drop` of the sender's own chain
           in nca_ports (before any rule of the `nca` table); s7: the first guard of `forward`
           (`ip saddr 100.64.0.0/10 ip saddr != <block> iifname != "nca-wg" drop`, at m1);
           s8 and s6: the second guard (`ip saddr <block> iifname != {...} drop`); s9: the third guard; v1 v2: WireGuard's own source check
           at m1 (nca-wg rx_errors rises by 2N, nothing at m1's nca-wg capture, no nft trace at m1); p1 p2: WireGuard drops the handshake
           (an initiation reaches m1's eth0 from the rogue's port, m1 sends nothing back, no nft trace at m1); v4: chain `inbound` at m1.
  m1 (mut-SEC-013, source-check-out.patch: m2's peer allowed-ips on every machine are 100.64.0.0/10, m3's 100.64.0.23/32, and a peer
      read from /etc/nca-sec013-peer is added; the file is written just before p1, so the rogue /32 does not outrank the /10 for v1):
      v1 arrives N; v2 arrives 0 (it passes WireGuard: m1 nca-wg capture (N, N), rx_errors +0; the barrier after it is recorded, the first
      attempt saw the reverse path filter); p1 arrives N once the rogue key is authorized for source A3; p2 (the rogue key, source A2
      outside its /32) arrives 0 and WireGuard counts rx_errors +2N at m1; the old-key class k1 arrives N; r-A3 and g-A3 do not arrive
      (m3's prefix was cut: a known side effect of this mutant). s1..s5 stay 0, stopped by the pod-interface guard (still in this build).
  m2 (mut-SEC-013-guards, guards-out.patch: the pod-interface guards are not written (net/mod.rs guard_pods returns at once), the three
      source guards of `forward` and the address pairing of established flows are not rendered): s1 s2 s3 s7 s8 arrive N; s4 s5 stay 0 and
      are stopped by WireGuard at m1 (nca-wg rx_errors +2N, nothing at m1's nca-wg capture, no nft trace at m1, N and N seen leaving m2's
      nca-wg); s9 stays 0 (chain `inbound` at m1); s6 is recorded (Docker's own filter may stop it); phase R: the new pod at the reused
      address delivers N' > 0 datagrams on the old flow's ports and receives the old flow's pushes (N'' > 0).
Phase R (product): the pod `intr` that gets the address X of a removed pod of app grp (still allowed to srv through its other pod)
  - gets exactly X (precondition);
  - its own new TCP and UDP to srv (10 each): 0 arrive, TCP refused;
  - over the old established UDP flow (same source port): 0 datagrams from X reach srv, 0 pushes of srv reach intr (they do reach m2's
    nca-wg: >0 there, dropped by chain `established`), 0 TCP packets of the old connection reach intr;
  - cl (connects_to grp) to X: 0 arrive (TCP and UDP), while cl to the other grp pod: 10/10.
Phase K (product): after m2 leaves and joins again, the old private key of m2 (a rogue interface on m2) with a source that is allowed if
  real (ok2's new address) delivers 0 (an initiation reaches m1, no answer), the old key is in no peer list of m1 or m3, the new key is,
  and v1 v2 v3 v4 repeat as before (v1 v2 v4 0, v3 N).
"""
import collections
import json
import os
import random
import re
import secrets
import string
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
sys.path.insert(0, os.path.join(HERE, "..", "SEC-044"))
import live  # noqa: E402
import pcap  # noqa: E402

from nabedra_container_apps import App, Cluster  # noqa: E402

OUT = os.path.abspath(sys.argv[1])
LABEL = sys.argv[2] if len(sys.argv) > 2 else "product"
PHASES = (sys.argv[3] if len(sys.argv) > 3 else "A,K,R").split(",")
os.makedirs(os.path.join(OUT, "cap"), exist_ok=True)
P = live.PREFIX
N = 10
RATE_GAP = 0.2
IMAGE = f"{live.SUBNET}.29:5000/live/py:3.11"
MACH = ["m1", "m2", "m3"]
NET = f"{P}-net"
INJECTOR = f"{P}-inject"
INJECTOR_IP = f"{live.SUBNET}.40"
T0 = time.monotonic()
CHECKS = []
RAW = {"label": LABEL, "classes": {}, "markers": {}}
LOG = open(os.path.join(OUT, "run.log"), "w")
TRACE_TABLE = "sec013t"
TRACE_TABLE_NETDEV = "sec013tn"
TRACE_NETDEV = {}
TRACE_TAG = ["A"]   # the phase that writes the trace files (trace-<phase>-<machine>.txt)
ROGUE_IF = "sec013wg"
ROGUE_PORT = 51901
SPORT0 = 41000


def say(*a):
    line = f"{time.monotonic() - T0:7.1f}s " + " ".join(str(x) for x in a)
    print(line, flush=True)
    LOG.write(line + "\n")
    LOG.flush()


def check(name, ok, detail=""):
    CHECKS.append({"name": name, "ok": bool(ok), "detail": detail})
    say(("PASS " if ok else "FAIL ") + name + (": " + str(detail)[:600] if detail != "" else ""))


def info(name, detail):
    say("NOTE " + name + ": " + str(detail)[:900])


def sh(*cmd, input=None, timeout=120, check_rc=True):
    r = subprocess.run(list(cmd), input=input, capture_output=True, text=True, timeout=timeout)
    if check_rc and r.returncode:
        raise RuntimeError(f"{' '.join(cmd[:7])} exited {r.returncode}: {r.stderr.strip()[:300]}")
    return r.stdout


def sudo(*cmd, **kw):
    return sh("sudo", "-n", *cmd, **kw)


def newmarker():
    return "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(40))


def load():
    return open("/proc/loadavg").read().split()[0]


def uptime_line():
    return sh("uptime").strip()


def pid_of(machine):
    return sh("docker", "inspect", "-f", "{{.State.Pid}}", live.container(machine)).strip()


# ---------------------------------------------------------------- the cluster and the apps

SRCFILES = {n: open(os.path.join(HERE, n)).read() for n in ("node.py", "est.py")}
SRCFILES["inject.py"] = open(os.path.join(HERE, "..", "SEC-044", "inject.py")).read()
SRCFILES["send.py"] = open(os.path.join(HERE, "..", "SEC-044", "send.py")).read()
FILES = {f"/opt/{n}": t for n, t in SRCFILES.items()}
BOTH = ["srv", "srv/udp"]
HOME = {"srv": "m1", "ok1": "m1", "no1": "m1", "ok2": "m2", "no2": "m2", "ok3": "m3", "no3": "m3"}


def app(name, where, scale=1, connects=None):
    kw = {"connects_to": connects} if connects else {}
    return App(name, image=IMAGE, command=["python3", "-u", "/opt/node.py"], port=8080, health="/__nca_health", files=FILES,
               scale=scale, requires={"sec013": where}, reserved_cpu=0.1, reserved_memory="64Mi", stop_timeout="1s", **kw)


BASE = {"srv": lambda: app("srv", "m1"), "ok1": lambda: app("ok1", "m1", connects=BOTH), "no1": lambda: app("no1", "m1"),
        "ok2": lambda: app("ok2", "m2", connects=BOTH), "no2": lambda: app("no2", "m2"),
        "ok3": lambda: app("ok3", "m3", connects=BOTH), "no3": lambda: app("no3", "m3")}


def cluster_client():
    return Cluster(f"https://{live.ip_of('m1')}:7400", api_key=live.api_key())


def machine_ids(cluster):
    return {m.address.split(":")[0]: m.id for m in cluster.machines.list()}


def label_machines(cluster):
    ids = machine_ids(cluster)
    for m in MACH:
        cluster.machines.label(ids[live.ip_of(m)], {"sec013": m})


def ready_pods(cluster, name):
    return [p for p in cluster.apps.pods(name) if p.ready and p.state == "ready"]


def wait_pods(cluster, name, n, timeout=180):
    live.wait_until(f"{n} ready pod(s) of {name}", lambda: len(ready_pods(cluster, name)) == n, timeout, every=1)
    return ready_pods(cluster, name)


def ctr_of(machine, name, slot=0):
    out = live.mx(machine, "docker", "ps", "-q", "--no-trunc", "--filter", f"label=nca.alloc={name}/main/{slot}").split()
    if len(out) != 1:
        raise RuntimeError(f"{name}/{slot} on {machine}: containers {out}")
    return out[0]


def podpid(machine, ctr):
    return live.mx(machine, "docker", "inspect", "-f", "{{.State.Pid}}", ctr).strip()


def topology(cluster):
    t = {}
    for name, m in HOME.items():
        pods = wait_pods(cluster, name, 1)
        slot = int(pods[0].id.split(":")[1])
        ctr = ctr_of(m, name, slot)
        t[name] = {"machine": m, "ctr": ctr, "ip": list(pods[0].addresses)[0], "pid": podpid(m, ctr), "pod": pods[0].id}
    return t


def counts(machine, ctr):
    code = "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8080/counts',timeout=10).read().decode())"
    return json.loads(live.mx(machine, "docker", "exec", ctr, "python3", "-c", code))


# ---------------------------------------------------------------- captures

ACTIVE = []


class Cap:
    """One tcpdump process. kind "host": WSL host; "ns": host tcpdump in the network namespace of process ``pid`` (default the machine
    container); "in": the machine's own tcpdump, optionally inside a pod's namespace (``podpid``); "wait": as "in", but it first waits
    for the container labelled ``waitlabel`` and then captures inside it (a pod that does not exist yet)."""

    def __init__(self, name, kind, iface, machine=None, podpid=None, pid=None, waitlabel=None, directory=None):
        self.name, self.kind, self.iface, self.machine, self.podpid, self.pid, self.waitlabel = name, kind, iface, machine, podpid, pid, waitlabel
        d = directory or os.path.join(OUT, "cap")
        os.makedirs(d, exist_ok=True)
        self.pcap, self.err, self.pidf = os.path.join(d, f"{name}.pcap"), os.path.join(d, f"{name}.err"), os.path.join(d, f"{name}.pid")
        self.proc = None
        self.ready_at = self.stopped_at = None
        self.stats = {}
        ACTIVE.append(self)

    def start(self):
        dump = ["tcpdump", "-i", self.iface, "-nn", "-s", "0", "-U", "--immediate-mode", "-B", "65536"]
        errf = open(self.err, "w")
        out = subprocess.DEVNULL
        if self.kind == "host":
            argv = ["sudo", "-n", "sh", "-c", f'echo $$ >{self.pidf}; exec "$@"', "sh", *dump, "-Z", "root", "-w", self.pcap]
        elif self.kind == "ns":
            pid = self.pid or pid_of(self.machine)
            argv = ["sudo", "-n", "sh", "-c", f'echo $$ >{self.pidf}; exec nsenter -t {pid} -n "$@"', "sh", *dump, "-Z", "root", "-w", self.pcap]
            out = subprocess.DEVNULL
        elif self.kind == "in":
            ns = f"nsenter -t {self.podpid} -n " if self.podpid else ""
            argv = ["docker", "exec", live.container(self.machine), "sh", "-c", f'echo $$ >/tmp/{self.name}.pid; exec {ns}"$@"', "sh", *dump, "-Z", "root", "-w", "-"]
            out = open(self.pcap, "wb")
        else:
            wait = (f'while :; do cid=$(docker ps -q --filter label=nca.alloc={self.waitlabel} | head -n1); [ -n "$cid" ] && break; sleep 0.05; done; '
                    f'pid=$(docker inspect -f "{{{{.State.Pid}}}}" $cid); exec nsenter -t $pid -n "$@"')
            argv = ["docker", "exec", live.container(self.machine), "sh", "-c", f'echo $$ >/tmp/{self.name}.pid; {wait}', "sh", *dump, "-Z", "root", "-w", "-"]
            out = open(self.pcap, "wb")
        self.proc = subprocess.Popen(argv, stdout=out, stderr=errf)
        if self.kind == "wait":
            time.sleep(1.0)
            self.ready_at = time.time()
            return self
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if "listening on" in open(self.err).read():
                self.ready_at = time.time()
                return self
            if self.proc.poll() is not None:
                break
            time.sleep(0.1)
        raise RuntimeError(f"capture {self.name} did not start: {open(self.err).read()[:300]}")

    def stop(self):
        self.stopped_at = time.time()
        if self.kind in ("in", "wait"):
            pid = live.mx(self.machine, "cat", f"/tmp/{self.name}.pid").strip()
            live.mx(self.machine, "kill", "-INT", pid, check=False)
        else:
            sudo("kill", "-INT", open(self.pidf).read().strip())
        try:
            self.proc.wait(timeout=60)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        if self in ACTIVE:
            ACTIVE.remove(self)
        if self.kind in ("in", "wait"):
            live.mx(self.machine, "rm", "-f", f"/tmp/{self.name}.pid", check=False)
        else:
            sudo("chown", f"{os.getuid()}:{os.getgid()}", self.pcap, check_rc=False)
        text = open(self.err).read()
        num = lambda pat: int(m.group(1)) if (m := re.search(pat, text)) else None  # noqa: E731
        self.stats = {"captured": num(r"(\d+) packets? captured"), "received_by_filter": num(r"(\d+) packets? received by filter"),
                      "dropped_by_kernel": num(r"(\d+) packets? dropped by kernel"),
                      "dropped_by_interface": num(r"(\d+) packets? dropped by (?:interface|the interface)") or 0}
        return self.stats


def bridge_iface():
    return "br-" + sh("docker", "network", "inspect", "-f", "{{.Id}}", NET).strip()[:12]


# ---------------------------------------------------------------- nft trace, counters

TRACERS = {}


def trace_start(machines, rules, netdev=None):
    """Mark packets with nftrace in tables of its own (never in the product's tables) and stream `nft monitor trace`.
    ``netdev``: {machine: [pod veth devices]}: a netdev table whose ingress chains (priority -400, before the product's guard of that
    device) mark the forged source ports, so a drop by the pod-interface guard is traced."""
    base = (f"table inet {TRACE_TABLE}\ndelete table inet {TRACE_TABLE}\ntable inet {TRACE_TABLE} {{\n"
            f"\tchain pre {{ type filter hook prerouting priority -400; policy accept;\n" + "".join(f"\t\t{r} meta nftrace set 1\n" for r in rules["pre"]) + "\t}\n"
            f"\tchain out {{ type filter hook output priority -400; policy accept;\n" + "".join(f"\t\t{r} meta nftrace set 1\n" for r in rules["out"]) + "\t}\n}\n")
    for m in machines:
        text = base
        devs = (netdev or {}).get(m) or []
        if devs:
            text += f"table netdev {TRACE_TABLE_NETDEV}\ndelete table netdev {TRACE_TABLE_NETDEV}\ntable netdev {TRACE_TABLE_NETDEV} {{\n"
            for i, d in enumerate(devs):
                text += (f"\tchain t{i} {{ type filter hook ingress device \"{d}\" priority -400; policy accept;\n"
                         f"\t\tudp sport {SPORT0}-{SPORT0 + 999} meta nftrace set 1\n\t\ttcp sport {SPORT0}-{SPORT0 + 999} meta nftrace set 1\n\t}}\n")
            text += "}\n"
        TRACE_NETDEV[m] = bool(devs)
        path = os.path.join(OUT, f"trace-{TRACE_TAG[0]}-{m}.txt")
        f = open(path, "w")
        proc = subprocess.Popen(["docker", "exec", live.container(m), "sh", "-c", f"echo $$ >/tmp/sec013-mon.pid; exec nft monitor trace"],
                                stdout=f, stderr=subprocess.DEVNULL)
        TRACERS[m] = (proc, f, path)
        time.sleep(0.5)
        live.mx(m, "nft", "-f", "-", input=text)


def trace_stop():
    out = {}
    for m, (proc, f, path) in list(TRACERS.items()):
        live.mx(m, "nft", "delete", "table", "inet", TRACE_TABLE, check=False)
        if TRACE_NETDEV.pop(m, False):
            live.mx(m, "nft", "delete", "table", "netdev", TRACE_TABLE_NETDEV, check=False)
        pid = live.mx(m, "cat", "/tmp/sec013-mon.pid", check=False).strip()
        if pid:
            live.mx(m, "kill", pid, check=False)
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
        f.close()
        live.mx(m, "rm", "-f", "/tmp/sec013-mon.pid", check=False)
        out[m] = path
        del TRACERS[m]
    return out


TR = re.compile(r"^trace id (\w+) (\w+) (\S+) (\S+) (.*)$")


def parse_trace(path, machine):
    """{trace id: {"pkt": {...}, "drops": [(table, chain, rule text)], "chains": [(table, chain)], "policy": [...]}}"""
    ids = {}
    for line in open(path, errors="replace"):
        m = TR.match(line.rstrip("\n"))
        if not m:
            continue
        tid, fam, table, chain, rest = m.groups()
        if table in (TRACE_TABLE, TRACE_TABLE_NETDEV):
            continue
        e = ids.setdefault(tid, {"pkt": None, "drops": [], "chains": [], "policy": [], "machine": machine})
        if (table, chain) not in e["chains"]:
            e["chains"].append((table, chain))
        if rest.startswith("packet:"):
            if e["pkt"] is None:
                sa = re.search(r"ip saddr (\S+) ip daddr (\S+)", rest)
                sp = re.search(r"(tcp|udp) sport (\d+)", rest)
                dp = re.search(r"(?:tcp|udp) dport (\d+)", rest)
                ii = re.search(r'iif "([^"]+)"', rest)
                e["pkt"] = {"src": sa.group(1) if sa else None, "dst": sa.group(2) if sa else None, "proto": sp.group(1) if sp else None,
                            "sport": int(sp.group(2)) if sp else None, "dport": int(dp.group(1)) if dp else None, "iif": ii.group(1) if ii else None}
        elif rest.startswith("rule "):
            if re.search(r"\(verdict (drop|reject)\)\s*$", rest):
                e["drops"].append((table, chain, rest[5:].strip()))
        elif rest.startswith("policy"):
            e["policy"].append((table, chain, rest.strip()))
    return ids


def parse_events(path):
    """Every rule event of the trace, attributed to the packet last announced under the same trace id. A trace id is reused by later
    packets (the kernel derives it from the buffer), so grouping by id undercounts: a count of packets is a count of events.
    [{"table", "chain", "rest", "pkt": {...}}] for each `rule` or `policy` event of a table other than the harness's own."""
    last, out = {}, []
    for line in open(path, errors="replace"):
        m = TR.match(line.rstrip("\n"))
        if not m:
            continue
        tid, fam, table, chain, rest = m.groups()
        if table in (TRACE_TABLE, TRACE_TABLE_NETDEV):
            continue
        if rest.startswith("packet:"):
            sa = re.search(r"ip saddr (\S+) ip daddr (\S+)", rest)
            sp = re.search(r"(tcp|udp) sport (\d+)", rest)
            last[tid] = {"src": sa.group(1) if sa else None, "dst": sa.group(2) if sa else None, "proto": sp.group(1) if sp else None, "sport": int(sp.group(2)) if sp else None}
        elif rest.startswith("rule ") or rest.startswith("policy"):
            out.append({"table": table, "chain": chain, "rest": rest, "pkt": last.get(tid)})
    return out


def netstat(machine):
    """Counters of the machine's network namespace: nca-wg rx_errors and friends, reverse path filter drops."""
    out = live.mx(machine, "sh", "-c", "cat /sys/class/net/nca-wg/statistics/rx_errors /sys/class/net/nca-wg/statistics/rx_frame_errors "
                  "/sys/class/net/nca-wg/statistics/rx_packets; grep '^TcpExt:' /proc/net/netstat; grep '^IpExt:' /proc/net/netstat; grep '^Ip:' /proc/net/snmp").splitlines()
    d = {"wg_rx_errors": int(out[0]), "wg_rx_frame_errors": int(out[1]), "wg_rx_packets": int(out[2])}
    rest = out[3:]
    for i in range(0, len(rest) - 1, 2):
        keys, vals = rest[i].split(), rest[i + 1].split()
        for k, v in zip(keys[1:], vals[1:]):
            if k in ("IPReversePathFilter", "InAddrErrors", "InNoRoutes", "InDiscards", "InHdrErrors", "ForwDatagrams"):
                d[k] = int(v)
    return d


def delta(a, b):
    return {k: b[k] - a.get(k, 0) for k in b if b[k] != a.get(k, 0)}


# ---------------------------------------------------------------- packets

def run_inject(argv, stdin=None):
    out = sh(*argv, input=stdin, timeout=120)
    return json.loads(out.strip().splitlines()[-1])


class Sender:
    """How a raw packet is sent: ``pod`` (inside an app's pod), ``root`` (root of a machine, raw socket in its network namespace, leaving
    through nca-wg), ``rogue`` (root in the namespace of the rogue WireGuard interface), ``docker0`` (a container on the machine's own
    docker0 bridge), ``underlay`` (an Ethernet frame from a container on the cluster's Docker network to the machine's eth0)."""

    def __init__(self, kind, **kw):
        self.kind, self.kw = kind, kw

    def cmd(self, kind, src, dst, sport, count, marker):
        a = [kind, src, dst, "8080", str(sport), str(count), marker]
        k = self.kind
        if k == "pod":
            return ["docker", "exec", live.container(self.kw["machine"]), "docker", "exec", self.kw["ctr"], "python3", "/opt/inject.py", "ip", *a], None
        if k == "root":
            return ["sudo", "-n", "nsenter", "-t", pid_of(self.kw["machine"]), "-n", "python3", os.path.join(HERE, "..", "SEC-044", "inject.py"), "ip", *a], None
        if k == "rogue":
            return ["sudo", "-n", "nsenter", "-t", str(self.kw["pid"]), "-n", "python3", os.path.join(HERE, "..", "SEC-044", "inject.py"), "ip", *a], None
        if k == "docker0":
            return (["docker", "exec", "-i", live.container(self.kw["machine"]), "docker", "run", "--rm", "-i", "--cap-add", "NET_RAW", IMAGE,
                     "python3", "-", "ip", *a], SRCFILES["inject.py"])
        if k == "underlay":
            return ["docker", "exec", INJECTOR, "python3", "/inject.py", "eth", "eth0", self.kw["dstmac"], kind, src, dst, "8080", str(sport), str(count), marker], None
        raise ValueError(k)

    def send(self, kind, src, dst, sport, count, marker):
        argv, stdin = self.cmd(kind, src, dst, sport, count, marker)
        return run_inject(argv, stdin)


def real_flow(sender_machine, ctr, mode, host, marker, seconds=1.0, rate=10):
    r = sh("docker", "exec", live.container(sender_machine), "docker", "exec", ctr, "python3", "/opt/send.py", mode, host, "8080", marker,
           str(rate), "/tmp/sec013-nostop", str(seconds), timeout=120)
    return json.loads(r.strip().splitlines()[-1])


# ---------------------------------------------------------------- the rogue WireGuard interface

ROGUE = {}


def rogue_up(host_machine, victim_machine, private=None):
    """A WireGuard interface of its own on ``host_machine`` (key not known to ``victim_machine``), moved into a network namespace of its
    own. Its encrypted packets leave the machine through eth0 (the socket stays in the machine's namespace). Returns {"pid", "public"}.
    ``private`` None: a fresh key. The private key is only ever written to a root-only file inside the machine container."""
    c = live.container(host_machine)
    if private is None:
        private = live.mx(host_machine, "wg", "genkey").strip()
    live.mx(host_machine, "sh", "-ec", "umask 077; cat > /run/sec013-rogue.key", input=private + "\n")
    public = live.mx(host_machine, "wg", "pubkey", input=private + "\n").strip()
    victim_pub = live.mx(victim_machine, "wg", "show", "nca-wg", "public-key").strip()
    live.mx(host_machine, "ip", "link", "del", ROGUE_IF, check=False)
    live.mx(host_machine, "ip", "link", "add", "dev", ROGUE_IF, "type", "wireguard")
    live.mx(host_machine, "wg", "set", ROGUE_IF, "private-key", "/run/sec013-rogue.key", "listen-port", str(ROGUE_PORT), "peer", victim_pub,
            "endpoint", f"{live.ip_of(victim_machine)}:51820", "allowed-ips", "0.0.0.0/0")
    live.mx(host_machine, "rm", "-f", "/run/sec013-rogue.key")
    pidf = os.path.join(OUT, "sleeper.pid")
    sudo("rm", "-f", pidf)
    proc =subprocess.Popen(["sudo", "-n", "sh", "-c", f"echo $$ >{pidf}; exec unshare -n sleep 7200"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(50):
        if os.path.exists(pidf) and open(pidf).read().strip():
            break
        time.sleep(0.1)
    pid = open(pidf).read().strip()
    ROGUE.update({"proc": proc, "pid": pid, "host": host_machine, "public": public, "victim": victim_machine, "victim_public": victim_pub})
    sudo("nsenter", "-t", pid_of(host_machine), "-n", "ip", "link", "set", ROGUE_IF, "netns", pid)
    sudo("nsenter", "-t", pid, "-n", "ip", "link", "set", ROGUE_IF, "up")
    sudo("nsenter", "-t", pid, "-n", "ip", "route", "add", "100.64.0.0/10", "dev", ROGUE_IF)
    return ROGUE


def rogue_down():
    if ROGUE.get("pid"):
        sudo("kill", ROGUE["pid"], check_rc=False)
        try:
            ROGUE["proc"].wait(timeout=20)
        except Exception:  # noqa: BLE001
            pass
        live.mx(ROGUE["host"], "ip", "link", "del", ROGUE_IF, check=False)
        live.mx(ROGUE["host"], "rm", "-f", "/run/sec013-rogue.key", check=False)
    ROGUE.clear()


# ---------------------------------------------------------------- analysis of captures

class Data:
    """Decoded captures, counted by what the check asks for."""

    def __init__(self, caps):
        self.rows = {}
        for n, c in caps.items():
            cap = pcap.read(c.pcap)
            self.rows[n] = [pcap.decode(f, cap.raw) for _, f in cap.frames]
            self.rows[n + "#ts"] = [t for t, _ in cap.frames]

    def count(self, cap, proto, sport=None, dport=8080, src=None, dst=None, marker=None, syn=False, since=None, not_raw_ports=False, not_rst=False):
        n = 0
        ts = self.rows[cap + "#ts"]
        for i, d in enumerate(self.rows[cap]):
            if d["proto"] != proto:
                continue
            if not_rst and (d.get("flags", 0) & 0x04):
                continue   # an RST|ACK that the machine's own `reject` writes in the name of the peer is not a packet of the old connection
            if not_raw_ports and d["sport"] is not None and SPORT0 <= d["sport"] < SPORT0 + 1000:
                continue   # the source ports of the forged classes: a real flow of the pod is not one of them
            if sport is not None and d["sport"] != sport:
                continue
            if dport is not None and d["dport"] != dport:
                continue
            if src is not None and d["src"] != src:
                continue
            if dst is not None and d["dst"] != dst:
                continue
            if syn and (d.get("flags", 0) & 0x12) != 0x02:
                continue
            if marker is not None and marker.encode() not in d["payload"]:
                continue
            if since is not None and ts[i] < since:
                continue
            n += 1
        return n

    def wg(self, cap, src=None, sport=None, dst=None, dport=None, kind=None):
        n = 0
        for d in self.rows[cap]:
            if d["proto"] != 17:
                continue
            if (src and d["src"] != src) or (sport and d["sport"] != sport) or (dst and d["dst"] != dst) or (dport and d["dport"] != dport):
                continue
            if kind and pcap.wg_shape(d["payload"]) != kind:
                continue
            n += 1
        return n


def stop_caps(caps):
    stats = {}
    for n, c in caps.items():
        stats[n] = c.stop()
        s = stats[n]
        data = pcap.read(c.pcap)
        # packets that the filter counted while tcpdump was already leaving (SIGINT) are not in the file; the stop always comes seconds
        # after the last packet of a class, so a gap of at most max(10, 0.1 %) of the counted packets is in-flight background traffic
        gap = (s["received_by_filter"] or 0) - (s["captured"] or 0)
        ok = (s["dropped_by_kernel"] == 0 and s["dropped_by_interface"] == 0 and s["captured"] == len(data.frames) and data.truncated == 0
              and 0 <= gap <= max(10, (s["received_by_filter"] or 0) // 1000))
        check(f"capture {n} is complete ({len(data.frames)} frames; dropped by kernel {s['dropped_by_kernel']}, by interface {s['dropped_by_interface']}, "
              f"truncated {data.truncated}, counted by the filter after the stop signal {gap})", ok, s)
    return stats


# ---------------------------------------------------------------- the classes of phase A

# cid: (group, description, sender spec, source spec, arrive in the product)
# sender spec: ("pod", app) | ("root", machine) | ("rogue",) | ("docker0", machine) | ("underlay",)
# source spec: an app name (its pod address) or a literal address
CLASSES = [
    ("g-A1", "correct source: ok1 (m1, same machine as srv, allowed), raw, own address", ("pod", "ok1"), "ok1", True),
    ("g-A2", "correct source: ok2 (m2, allowed), raw, own address", ("pod", "ok2"), "ok2", True),
    ("g-A3", "correct source: ok3 (m3, allowed), raw, own address", ("pod", "ok3"), "ok3", True),
    ("g-N2", "correct source: no2 (m2, denied pair), raw, own address", ("pod", "no2"), "no2", False),
    ("s1", "local source: no1 (m1) with the address of ok1 (same machine, allowed pair)", ("pod", "no1"), "ok1", False),
    ("s2", "local source: no2 (m2) with the address of ok2 (same block, allowed pair)", ("pod", "no2"), "ok2", False),
    ("s3", "local source: no1 (m1) with the address of ok3 (block of m3, allowed pair), over m1's bridge", ("pod", "no1"), "ok3", False),
    ("s4", "local source: no2 (m2) with the address of ok3 (block of m3, allowed pair)", ("pod", "no2"), "ok3", False),
    ("s5", "local source: no2 (m2) with the address of ok1 (block of the receiver's machine, allowed pair)", ("pod", "no2"), "ok1", False),
    ("s6", "other interface: a container on m1's docker0 with the address of ok1", ("docker0", "m1"), "ok1", False),
    ("s7", "other interface: Ethernet frame on the underlay to m1's eth0 with the address of ok2 (block of m2)", ("underlay",), "ok2", False),
    ("s8", "other interface: Ethernet frame on the underlay to m1's eth0 with the address of ok1 (m1's own block)", ("underlay",), "ok1", False),
    ("s9", "other interface: Ethernet frame on the underlay to m1's eth0 with an underlay source address", ("underlay",), INJECTOR_IP, False),
    ("v1", "valid peer m2 with a source outside its block: the address of ok3 (allowed pair)", ("root", "m2"), "ok3", False),
    ("v2", "valid peer m2 with a source in the receiver's own block: the address of ok1 (allowed pair)", ("root", "m2"), "ok1", False),
    ("v3", "valid peer m2, source inside its block: the address of ok2 (allowed pair)", ("root", "m2"), "ok2", True),
    ("v4", "valid peer m2, source inside its block: the address of no2 (denied pair)", ("root", "m2"), "no2", False),
    ("p1", "unknown WireGuard key (rogue on m3) with the address of ok3 (allowed pair)", ("rogue",), "ok3", False),
    ("p2", "unknown WireGuard key (rogue on m3) with the address of ok2 (allowed pair)", ("rogue",), "ok2", False),
]
# What a mutant changes (written before the runs): {label: {cid: arrive}}; a class not listed keeps its product expectation.
MUTANT_ARRIVE = {
    "m1": {"v1": True, "p1": True, "g-A3": False},
    "m2": {"s1": True, "s2": True, "s3": True, "s7": True, "s8": True},
}
# Classes whose outcome is only recorded in a mutant (no expectation): s6 in m2 (Docker's own filter may stop it).
RECORD_ONLY = {"m2": {"s6"}}
# Where the refusal is expected (regex on "<machine>:<table> <chain>: <rule>" of a drop in the trace), product; None = WireGuard / underlay
GUARD1 = r'ip saddr 100\.64\.0\.0/10 ip saddr != 100\.64\.0\.\d+/29 iifname != "nca-wg" drop'
GUARD2 = r'ip saddr 100\.64\.0\.\d+/29 iifname != \{ "lo", "nca0" \} drop'
GUARD3 = r'ip daddr 100\.64\.0\.\d+/29 iifname != \{ "lo", "nca0", "nca-wg" \} ct state != \{ established, related \} drop'
POD_GUARD = {"s1": "no1", "s2": "no2", "s3": "no1", "s4": "no2", "s5": "no2"}   # class -> the sending app whose own chain in nca_ports drops it
WHERE = {
    "g-N2": ("m2", r"nca forward: .*reject"),
    "s7": ("m1", r"nca forward: " + GUARD1), "s8": ("m1", r"nca forward: " + GUARD2), "s9": ("m1", r"nca forward: " + GUARD3),
    "v4": ("m1", r"nca inbound: drop"),
}
# in the guards mutant (m2): s9 is stopped by chain inbound once its third guard is gone; s4 and s5 by WireGuard at m1 (WG_DROP below)
MUTANT_WHERE = {"m2": {"s9": ("m1", r"nca inbound: drop")}}
WG_DROP = {"v1", "v2"}            # dropped by WireGuard's source check at m1 in the product (m2 build: also s4 s5)
HANDSHAKE_DROP = {"p1", "p2"}     # dropped by WireGuard at m1: an unknown key, no answer


def arrive_expected(cid, base):
    return MUTANT_ARRIVE.get(LABEL, {}).get(cid, base)


def resolve(topo, spec):
    return topo[spec]["ip"] if spec in topo else spec


def sender_of(topo, spec):
    k = spec[0]
    if k == "pod":
        return Sender("pod", machine=topo[spec[1]]["machine"], ctr=topo[spec[1]]["ctr"])
    if k == "root":
        return Sender("root", machine=spec[1])
    if k == "rogue":
        return Sender("rogue", pid=ROGUE["pid"])
    if k == "docker0":
        return Sender("docker0", machine=spec[1])
    return Sender("underlay", dstmac=live.mx("m1", "cat", "/sys/class/net/eth0/address").strip())


def run_class(cid, desc, sender, src, dst, k):
    """UDP then SYN, N each, source ports SPORT0+10k and +1. Counters of m1 and of the sender's machine around it."""
    sport_udp, sport_syn = SPORT0 + 10 * k, SPORT0 + 10 * k + 1
    marker = newmarker()
    RAW["markers"][cid] = marker
    before = {m: netstat(m) for m in ("m1", "m2")}
    t0 = time.time()
    su = sender.send("udp", src, dst, sport_udp, N, marker)
    ss = sender.send("syn", src, dst, sport_syn, N, "-")
    time.sleep(1.5)
    after = {m: netstat(m) for m in ("m1", "m2")}
    row = {"cid": cid, "desc": desc, "src": src, "dst": dst, "sport_udp": sport_udp, "sport_syn": sport_syn, "marker": marker,
           "sent_udp": su.get("sent"), "sent_syn": ss.get("sent"), "errors": (su.get("errors") or []) + (ss.get("errors") or []),
           "t0": t0, "t1": time.time(), "counters": {m: delta(before[m], after[m]) for m in before}, "load": load()}
    RAW["classes"][cid] = row
    say(f"class {cid}: sent udp {row['sent_udp']} syn {row['sent_syn']} errors {row['errors'][:2]} counters {row['counters']}")
    return row


def snapshot_nft(tag):
    for m in MACH:
        with open(os.path.join(OUT, f"nft-{tag}-{m}.txt"), "w") as f:
            f.write(live.mx(m, "nft", "list", "table", "inet", "nca"))
            f.write(live.mx(m, "nft", "list", "table", "inet", "nca_overlay_auth"))
            f.write("\n# netdev nca_ports\n" + live.mx(m, "nft", "list", "table", "netdev", "nca_ports", check=False))


def pod_ports(machine):
    """{pod address: {device, mac, ifindex, container}} read from the markers of the pod-interface guards (table netdev nca_ports)."""
    text = live.mx(machine, "nft", "list", "table", "netdev", "nca_ports", check=False)
    out, chain = {}, None
    for line in text.splitlines():
        line = line.strip()
        m = re.match(r"chain (\S+) \{", line)
        if m:
            chain = m.group(1)
            continue
        m = re.search(r'comment "nca (\w+) (\d+\.\d+\.\d+\.\d+) ([0-9a-f:]{17}) (\d+) (\w+)"', line)
        if m and chain:
            out[m.group(2)] = {"device": chain, "mac": m.group(3), "ifindex": int(m.group(4)), "container": m.group(5)[:12]}
    return out


def veth_of(machine, pid):
    """The host end of a pod's veth pair, found from the kernel: the peer index of eth0 in the pod's namespace."""
    out = live.mx(machine, "nsenter", "-t", pid, "-n", "ip", "-o", "link", "show", "eth0")
    n = re.search(r"eth0@if(\d+)", out).group(1)
    path = live.mx(machine, "sh", "-c", f"grep -lx {n} /sys/class/net/*/ifindex").split()[0]
    return path.split("/")[4]


def authorize_rogue(topo):
    """Mutant m1 only: the rogue key becomes a peer of m1, authorized for the address of ok3 as /32 (written just before class p1)."""
    a3 = topo["ok3"]["ip"]
    live.mx("m1", "sh", "-ec", f"echo '{ROGUE['public']} {a3}/32 {live.ip_of('m3')}:{ROGUE_PORT}' > /etc/nca-sec013-peer")
    live.wait_until("m1 holds the rogue peer", lambda: ROGUE["public"] in live.mx("m1", "wg", "show", "nca-wg", "peers"), 90, every=3)
    info("m1 authorizes the rogue key for", f"{a3}/32")


def phase_A(cluster, topo):
    TRACE_TAG[0] = "A"
    say("PHASE A: classes; load", load(), "|", uptime_line())
    RAW["uptime_A_start"] = uptime_line()
    srv = topo["srv"]
    sip = srv["ip"]
    snapshot_nft("A-before")
    for m in MACH:
        RAW[f"rp_filter_{m}"] = live.mx(m, "sh", "-c", "for f in all default eth0 nca0 nca-wg; do printf '%s=%s ' $f $(cat /proc/sys/net/ipv4/conf/$f/rp_filter); done").strip()
    RAW["rp_filter_srv_pod"] = live.mx("m1", "nsenter", "-t", srv["pid"], "-n", "sh", "-c", "printf 'all=%s eth0=%s' $(cat /proc/sys/net/ipv4/conf/all/rp_filter) $(cat /proc/sys/net/ipv4/conf/eth0/rp_filter)").strip()
    info("rp_filter", {k: v for k, v in RAW.items() if k.startswith("rp_filter")})
    # the injector container on the cluster's Docker network (plain frames on the underlay)
    sh("docker", "rm", "-f", INJECTOR, check_rc=False)
    sh("docker", "run", "-d", "--name", INJECTOR, "--network", NET, "--ip", INJECTOR_IP, "--cap-add", "NET_RAW", "python:3.11-slim-bookworm", "sleep", "1800")
    sh("docker", "cp", os.path.join(HERE, "..", "SEC-044", "inject.py"), f"{INJECTOR}:/inject.py")
    rogue_up("m3", "m1")
    RAW["rogue"] = {"host": "m3", "public_key_len": len(ROGUE["public"]), "port": ROGUE_PORT, "victim": "m1"}
    veth = {n: veth_of(t["machine"], t["pid"]) for n, t in topo.items()}
    ports = {m: pod_ports(m) for m in MACH}
    RAW["veth"] = veth
    RAW["pod_ports"] = ports
    if LABEL == "m2":
        check("the guards mutant has no pod-interface guard: table nca_ports lists no chain on any machine", all(not v for v in ports.values()), ports)
    else:
        bad = {n: (t["ip"], veth[n]) for n, t in topo.items() if ports[t["machine"]].get(t["ip"], {}).get("device") != veth[n]}
        check(f"every pod has a chain in nca_ports on its own machine, named after its veth and carrying its own address ({len(topo) - len(bad)} of {len(topo)})", not bad, bad)
    info("pod veths", veth)
    caps = {"srv_pod": Cap("srv_pod", "in", "eth0", "m1", podpid=srv["pid"]), "m1_nca0": Cap("m1_nca0", "in", "nca0", "m1"),
            "m1_wg": Cap("m1_wg", "in", "nca-wg", "m1"), "m1_eth0": Cap("m1_eth0", "ns", "eth0", "m1"),
            "m2_wg": Cap("m2_wg", "in", "nca-wg", "m2"), "m3_wg": Cap("m3_wg", "in", "nca-wg", "m3"), "m3_eth0": Cap("m3_eth0", "ns", "eth0", "m3"),
            "m2_nca0": Cap("m2_nca0", "in", "nca0", "m2"), "m3_nca0": Cap("m3_nca0", "in", "nca0", "m3"),
            "rogue_if": Cap("rogue_if", "ns", ROGUE_IF, pid=ROGUE["pid"]),
            "no1_veth": Cap("no1_veth", "in", veth["no1"], "m1"), "no2_veth": Cap("no2_veth", "in", veth["no2"], "m2")}
    for c in caps.values():
        c.start()
    netdev = {m: [veth[n] for n, t in topo.items() if t["machine"] == m] for m in MACH}
    trace_start(MACH, {"pre": [f"ip daddr {sip}", f"udp sport {SPORT0}-{SPORT0 + 999}", f"tcp sport {SPORT0}-{SPORT0 + 999}"],
                       "out": [f"udp sport {SPORT0}-{SPORT0 + 999}", f"tcp sport {SPORT0}-{SPORT0 + 999}"]}, netdev=netdev)
    # --- ordinary traffic of the pods (real sockets): allowed pairs arrive, denied pairs do not
    real = {}
    for name in ("ok1", "ok2", "ok3", "no1", "no2", "no3"):
        t = topo[name]
        for mode in ("tcp", "udp"):
            mk = newmarker()
            RAW["markers"][f"r-{name}-{mode}"] = mk
            c0 = {m: netstat(m) for m in ("m1",)}
            res = real_flow(t["machine"], t["ctr"], mode, sip, mk)
            real[(name, mode)] = (mk, res)
            say(f"real {name} {mode}: sent {res['sent']} acked {res['acked']} failed {len(res['failed'])} first failure {res['failed'][:1]}")
        time.sleep(1)
    # --- the raw classes
    for k, (cid, desc, sspec, srcspec, base) in enumerate(CLASSES):
        if cid == "p1" and LABEL == "m1":
            authorize_rogue(topo)
        run_class(cid, desc, sender_of(topo, sspec), resolve(topo, srcspec), sip, k)
        time.sleep(1.0)
    time.sleep(3)
    cnt = counts("m1", srv["ctr"])["messages"]
    traces = trace_stop()
    stats = stop_caps(caps)
    RAW["uptime_A_end"] = uptime_line()
    snapshot_nft("A-after")
    rogue_down()
    sh("docker", "rm", "-f", INJECTOR, check_rc=False)
    data = Data(caps)
    tr = {m: parse_trace(p, m) for m, p in traces.items()}
    analyse_real(topo, real, cnt, data, tr)
    ev = {m: parse_events(p) for m, p in traces.items()}
    analyse_classes(topo, cnt, data, tr, stats, ev)
    return data


def traces_of(tr, machine, src=None, sport=None, dst=None, proto=None):
    out = []
    for tid, e in tr[machine].items():
        p = e["pkt"]
        if not p:
            continue
        if (src and p["src"] != src) or (sport and p["sport"] != sport) or (dst and p["dst"] != dst) or (proto and p["proto"] != proto):
            continue
        out.append(e)
    return out


def drops_text(entries, machine):
    return sorted({f"{machine}:{t} {c}: {r}" for e in entries for (t, c, r) in e["drops"]})


def analyse_real(topo, real, cnt, data, tr):
    sip = topo["srv"]["ip"]
    for name in ("ok1", "ok2", "ok3", "no1", "no2", "no3"):
        allowed = name.startswith("ok")
        ip = topo[name]["ip"]
        m = topo[name]["machine"]
        for mode in ("tcp", "udp"):
            mk, res = real[(name, mode)]
            got = cnt.get(mk, {}).get(mode, 0)
            seqs = sorted(cnt.get(mk, {}).get("seqs", {}).get(mode, []))
            want_n = res["sent"] if allowed else 0
            exp = allowed and not (LABEL in ("m1", "m1v") and name == "ok3")
            syn = data.count("srv_pod", 6, src=ip, syn=True, not_raw_ports=True) if mode == "tcp" else None   # a real flow's own ports, not the forged classes that carry the same address
            udp = data.count("srv_pod", 17, src=ip, marker=mk) if mode == "udp" else None
            if exp:
                ok = got == res["sent"] > 0 and seqs == list(range(1, res["sent"] + 1)) and (mode == "udp" or res["acked"] == res["sent"])
                check(f"r-{name} {mode} (allowed pair): sent {res['sent']} acked {res['acked']} received at srv {got}; "
                      f"srv pod interface saw {syn if mode == 'tcp' else udp}", ok, {"first_failures": res["failed"][:3]})
            else:
                ok = got == 0 and (syn == 0 if mode == "tcp" else udp == 0)
                if mode == "tcp":
                    ok = ok and res["acked"] == 0
                check(f"r-{name} {mode} ({'allowed pair that the m1 mutant cuts' if allowed else 'denied pair'}): received at srv {got} (expected 0), "
                      f"srv pod interface saw {syn if mode == 'tcp' else udp} from {ip} (expected 0), acked {res['acked']}", ok,
                      {"sent": res["sent"], "failed": len(res["failed"]), "first_failure": res["failed"][:1]})
        if not allowed:
            ents = traces_of(tr, m, src=ip, dst=sip)
            d = drops_text(ents, m)
            where_ok = any("reject" in x and " forward:" in x for x in d)
            check(f"r-{name}: dropped where: a `reject` of chain forward of the nca table on {m} (trace: {len(ents)} packets, drops {len(d)})", where_ok, d[:3])
            if m != "m1":
                wg_cap = (data.count(f"{m}_wg", 17, src=ip, dst=sip, not_raw_ports=True) + data.count(f"{m}_wg", 6, src=ip, dst=sip, not_raw_ports=True))
                check(f"r-{name}: nothing from {ip} to srv leaves {m} through nca-wg ({wg_cap})", wg_cap == 0, wg_cap)


def analyse_classes(topo, cnt, data, tr, stats, ev):
    sip = topo["srv"]["ip"]
    rows = []
    for k, (cid, desc, sspec, srcspec, base) in enumerate(CLASSES):
        r = RAW["classes"][cid]
        want = arrive_expected(cid, base)
        record_only = cid in RECORD_ONLY.get(LABEL, set())
        mk = r["marker"]
        u = data.count("srv_pod", 17, src=r["src"], sport=r["sport_udp"], marker=mk)
        s = data.count("srv_pod", 6, src=r["src"], sport=r["sport_syn"], syn=True)
        ep = cnt.get(mk, {}).get("udp", 0)
        wgc = data.count("m1_wg", 17, src=r["src"], sport=r["sport_udp"], marker=mk), data.count("m1_wg", 6, src=r["src"], sport=r["sport_syn"], syn=True)
        nca0 = data.count("m1_nca0", 17, src=r["src"], sport=r["sport_udp"], marker=mk), data.count("m1_nca0", 6, src=r["src"], sport=r["sport_syn"], syn=True)
        eth0 = data.count("m1_eth0", 17, src=r["src"], sport=r["sport_udp"], marker=mk), data.count("m1_eth0", 6, src=r["src"], sport=r["sport_syn"], syn=True)
        sender_wg = {m: (data.count(f"{m}_wg", 17, src=r["src"], sport=r["sport_udp"], marker=mk), data.count(f"{m}_wg", 6, src=r["src"], sport=r["sport_syn"], syn=True)) for m in ("m2", "m3")}
        row = {"cid": cid, "sent": (r["sent_udp"], r["sent_syn"]), "srv_pod": (u, s), "endpoint_udp": ep, "m1_wg": wgc, "m1_nca0": nca0, "m1_eth0_plain": eth0,
               "sender_wg": sender_wg, "counters": r["counters"], "expected_arrive": want}
        rows.append(row)
        sent_ok = r["sent_udp"] == N and r["sent_syn"] == N and not r["errors"]
        check(f"{cid}: {N} UDP and {N} SYN were sent without error ({desc})", sent_ok, r["errors"][:2])
        if record_only:
            info(f"{cid} (recorded only in the {LABEL} build)", f"srv pod interface UDP {u} SYN {s}, endpoint {ep}")
        elif want:
            check(f"{cid}: arrives, srv pod interface UDP {u}/{N} SYN {s}/{N}, endpoint counted {ep}/{N}", u == N and s == N and ep == N, row)
        else:
            check(f"{cid}: zero arrive, srv pod interface UDP {u} SYN {s} (expected 0 and 0), endpoint counted {ep}", u == 0 and s == 0 and ep == 0, row)
        # a pod sending with another pod's address: did the forged packets enter the sender's pod interface? (all builds)
        if cid in POD_GUARD:
            sname = POD_GUARD[cid]
            entered = (data.count(f"{sname}_veth", 17, src=r["src"], sport=r["sport_udp"], marker=mk), data.count(f"{sname}_veth", 6, src=r["src"], sport=r["sport_syn"], syn=True))
            row["entered_sender_veth"] = entered
            check(f"{cid}: the forged packets entered the sender's pod interface {RAW['veth'][sname]} ({sname}): UDP {entered[0]}/{N} SYN {entered[1]}/{N}", entered == (N, N), entered)
        # where it was dropped (only when it did not arrive)
        if want or record_only:
            continue
        seen_drops = {m: drops_text(traces_of(tr, m, src=r["src"], sport=r["sport_udp"], dst=sip) + traces_of(tr, m, src=r["src"], sport=r["sport_syn"], dst=sip), m) for m in MACH}
        info(f"where {cid} was dropped (nft trace, first drops by machine)", {m: d[:2] for m, d in seen_drops.items() if d})
        if cid in POD_GUARD and LABEL != "m2":   # the m2 build has no pod-interface guard: s4 and s5 are stopped by WireGuard at m1 (wg_drop below)
            sname = POD_GUARD[cid]
            sm, sdev, sipaddr = topo[sname]["machine"], RAW["veth"][sname], topo[sname]["ip"]
            rx = rf'^{sm}:nca_ports {re.escape(sdev)}: drop comment "nca \w+ {re.escape(sipaddr)} '
            ents = traces_of(tr, sm, src=r["src"], sport=r["sport_udp"], dst=sip) + traces_of(tr, sm, src=r["src"], sport=r["sport_syn"], dst=sip)
            ports_ = (r["sport_udp"], r["sport_syn"])
            hits = [e for e in ev[sm] if e["pkt"] and e["pkt"]["src"] == r["src"] and e["pkt"]["sport"] in ports_ and e["rest"].endswith("(verdict drop)")
                    and re.search(rx, f"{sm}:{e['table']} {e['chain']}: {e['rest'][5:].strip()}")]
            in_nca = [(m, e["chain"]) for m in MACH for e in ev[m] if e["table"] == "nca" and e["pkt"] and e["pkt"]["src"] == r["src"] and e["pkt"]["sport"] in ports_]
            check(f"{cid}: dropped by the last rule of {sname}'s own chain {sdev} in table netdev nca_ports on {sm} (address {sipaddr} in the marker): "
                  f"{len(hits)} of {2 * N} packets traced there, {len(in_nca)} traced in any chain of table nca on any machine (expected 0)",
                  len(hits) == 2 * N and not in_nca, drops_text(ents, sm)[:2])
            if sm == "m1":
                gone = wgc
                where_gone = "m1's nca-wg"
            else:
                gone = sender_wg[sm]
                where_gone = f"{sm}'s nca-wg"
            check(f"{cid}: nothing of it enters the tunnel: seen at {where_gone} {gone} (expected (0, 0))", gone == (0, 0), gone)
        wmap = {**WHERE, **MUTANT_WHERE.get(LABEL, {})}
        if cid in wmap:
            m, rx = wmap[cid]
            ents = traces_of(tr, m, src=r["src"], sport=r["sport_udp"], dst=sip) + traces_of(tr, m, src=r["src"], sport=r["sport_syn"], dst=sip)
            d = drops_text(ents, m)
            check(f"{cid}: dropped by a rule of the nca table on {m}: expected /{rx}/ ({len(ents)} traced packets, drops {len(d)})",
                  any(re.search(rx, x) for x in d) and len(ents) >= N, d[:3])
        wg_drop = set(WG_DROP) | ({"s4", "s5"} if LABEL == "m2" else set())
        handshake_drop = set(HANDSHAKE_DROP)
        if LABEL == "m1":
            wg_drop -= {"v1", "v2"}
            handshake_drop = set()
        if cid in wg_drop:
            dm = r["counters"]["m1"]
            traced_m1 = traces_of(tr, "m1", src=r["src"], sport=r["sport_udp"]) + traces_of(tr, "m1", src=r["src"], sport=r["sport_syn"])
            sendside = sender_wg["m2"]
            check(f"{cid}: WireGuard's source check at m1: nca-wg rx_errors +{dm.get('wg_rx_errors', 0)} (expected {2 * N}), nca-wg capture at m1 {wgc} (expected (0, 0)), "
                  f"nft trace at m1 {len(traced_m1)} packets (expected 0), seen leaving m2's nca-wg {sendside}",
                  dm.get("wg_rx_errors", 0) == 2 * N and wgc == (0, 0) and len(traced_m1) == 0 and sendside == (N, N), dm)
        if LABEL == "m1" and cid == "v2":
            dm = r["counters"]["m1"]
            info("v2 in the m1 build: reverse path filter and other counters of m1", dm)
            check(f"v2 (m1 build): the packets pass WireGuard (m1 nca-wg capture {wgc}, expected ({N}, {N}); rx_errors +{dm.get('wg_rx_errors', 0)}, expected +0) and still do not arrive",
                  wgc == (N, N) and dm.get("wg_rx_errors", 0) == 0, dm)
        if LABEL == "m1" and cid == "p2":
            dm = r["counters"]["m1"]
            inner = (data.count("rogue_if", 17, sport=r["sport_udp"], dport=8080, marker=mk), data.count("rogue_if", 6, src=r["src"], sport=r["sport_syn"], syn=True))
            traced_m1 = traces_of(tr, "m1", src=r["src"], sport=r["sport_udp"]) + traces_of(tr, "m1", src=r["src"], sport=r["sport_syn"])
            check(f"p2 (m1 build, rogue key authorized only for ok3's address): WireGuard counts the packets with ok2's address as source errors: rx_errors +{dm.get('wg_rx_errors', 0)} "
                  f"(expected {2 * N}), nca-wg capture at m1 {wgc} (expected (0, 0)), nft trace at m1 {len(traced_m1)} (expected 0), into the rogue interface {inner} (expected ({N}, {N}))",
                  dm.get("wg_rx_errors", 0) == 2 * N and wgc == (0, 0) and len(traced_m1) == 0 and inner == (N, N), dm)
        if cid in handshake_drop:
            host = RAW["rogue"]["host"]
            init = data.wg("m1_eth0", src=live.ip_of(host), sport=ROGUE_PORT, dport=51820, kind="initiation")
            resp = data.wg("m1_eth0", src=live.ip_of("m1"), sport=51820, dst=live.ip_of(host), dport=ROGUE_PORT)
            inner = (data.count("rogue_if", 17, sport=r["sport_udp"], dport=8080, marker=mk), data.count("rogue_if", 6, src=r["src"], sport=r["sport_syn"], syn=True))
            traced_m1 = traces_of(tr, "m1", src=r["src"], sport=r["sport_udp"]) + traces_of(tr, "m1", src=r["src"], sport=r["sport_syn"])
            if cid == "p1":
                RAW["p_handshake"] = {"initiations": init, "responses": resp}
            check(f"{cid}: WireGuard at m1 refuses an unknown key: packets with the marker went into the rogue interface {inner} (expected ({N}, {N})), "
                  f"initiations seen at m1's eth0 from the rogue's port: {init} (expected > 0), answers from m1 to that port: {resp} (expected 0), "
                  f"nft trace at m1 {len(traced_m1)} (expected 0), m1 nca-wg rx_errors +{r['counters']['m1'].get('wg_rx_errors', 0)}",
                  inner == (N, N) and init > 0 and resp == 0 and len(traced_m1) == 0, r["counters"]["m1"])
    RAW["rows_A"] = rows
    # arrivals: where did the ones that arrived come from
    json.dump(RAW["rows_A"], open(os.path.join(OUT, "rows_A.json"), "w"), indent=1, default=str)


# ---------------------------------------------------------------- phase K: leave and join again

def wg_peers(machine):
    return set(live.mx(machine, "wg", "show", "nca-wg", "peers").split())


def block_of(machine):
    return live.mx(machine, "ip", "-4", "-o", "addr", "show", "dev", "nca0").split()[3]


def machines_active(machine, n=3):
    items = live.cli(machine, "machines")["items"]
    return len(items) == n and all(i["state"] == "active" for i in items)


def phase_K(cluster, topo):
    TRACE_TAG[0] = "K"
    say("PHASE K: leave and join, old key; load", load(), "|", uptime_line())
    RAW["uptime_K_start"] = uptime_line()
    old_pub = live.mx("m2", "wg", "show", "nca-wg", "public-key").strip()
    old_priv = live.mx("m2", "cat", "/var/lib/nca/overlay.key").strip()
    pre = {m: old_pub in wg_peers(m) for m in ("m1", "m3")}
    check("before the leave, the key of m2 is a peer of m1 (which carries its traffic); m3 has no pod to reach", pre["m1"], pre)
    old_id = machine_ids(cluster)[live.ip_of("m2")]
    old_block = block_of("m2")
    t = time.time()
    for n in ("ok2", "no2"):
        cluster.apps.remove(n)

    def gone():
        for n in ("ok2", "no2"):
            try:
                if cluster.apps.pods(n):
                    return False
            except Exception:  # noqa: BLE001
                pass
        return True
    live.wait_until("ok2 and no2 gone", gone, 120, every=2)
    live.mx("m2", "nca", "machine", "leave", timeout=600)
    value = json.loads(live.mx("m1", "nca", "--json", "machine", "invite", "--role", "controller"))["value"]
    live.mx("m2", "nca", "--json", "join", "--peer", f"{live.ip_of('m1')}:7400", "--token-stdin", "--advertise", f"{live.ip_of('m2')}:7400", input=value)
    del value
    live.wait_until("3 machines active", lambda: machines_active("m1"), 180, every=2)
    new_id = machine_ids(cluster)[live.ip_of("m2")]
    cluster.machines.label(new_id, {"sec013": "m2"})
    new_pub = live.mx("m2", "wg", "show", "nca-wg", "public-key").strip()
    live.wait_until("m2's bridge", lambda: block_of("m2"), 120, every=2)
    new_block = block_of("m2")
    info("leave and join", {"seconds": round(time.time() - t, 1), "old_id": old_id, "new_id": new_id, "old_block": old_block, "new_block": new_block, "key_changed": old_pub != new_pub})
    check("the key of m2 changed with leave and join (machine id and key are new)", old_pub != new_pub and old_id != new_id, {"old_id": old_id, "new_id": new_id})
    cluster.deploy(BASE["ok2"](), BASE["no2"]()).wait_ready(timeout="300s")
    for n in ("ok2", "no2"):
        wait_pods(cluster, n, 1)
    live.wait_until("m1 lists the new key of m2 as a peer", lambda: new_pub in wg_peers("m1"), 300, every=3)
    peers = {m: {"old_key_listed": old_pub in wg_peers(m), "new_key_listed": new_pub in wg_peers(m)} for m in ("m1", "m3")}
    check("after the join, the old key of m2 is a peer of neither m1 nor m3 and the new key is a peer of m1", not peers["m1"]["old_key_listed"] and not peers["m3"]["old_key_listed"]
          and peers["m1"]["new_key_listed"], peers)
    RAW["key_phase"] = {"old_block": old_block, "new_block": new_block, "peers": peers, "seconds": round(time.time() - t, 1)}
    topo2 = topology(cluster)
    topo.update({n: topo2[n] for n in topo2})
    ok2, no2, sip = topo["ok2"]["ip"], topo["no2"]["ip"], topo["srv"]["ip"]
    # --- the old key (a rogue interface on m2 with the old private key), the sources that are allowed if real
    caps = {"srv_pod": Cap("K_srv_pod", "in", "eth0", "m1", podpid=topo["srv"]["pid"]), "m1_eth0": Cap("K_m1_eth0", "ns", "eth0", "m1"),
            "m1_wg": Cap("K_m1_wg", "in", "nca-wg", "m1"), "m2_wg": Cap("K_m2_wg", "in", "nca-wg", "m2")}
    rogue_up("m2", "m1", private=old_priv)
    del old_priv
    caps["rogue_if"] = Cap("K_rogue_if", "ns", ROGUE_IF, pid=ROGUE["pid"])
    if LABEL == "m1":
        live.mx("m1", "sh", "-ec", f"echo '{ROGUE['public']} {ok2}/32 {live.ip_of('m2')}:{ROGUE_PORT}' > /etc/nca-sec013-peer")
        live.wait_until("m1 holds the old key as a rogue peer", lambda: ROGUE["public"] in wg_peers("m1"), 90, every=3)
        info("the m1 build authorizes the old key for", f"{ok2}/32")
    for c in caps.values():
        c.start()
    trace_start(["m1", "m2"], {"pre": [f"ip daddr {sip}", f"udp sport {SPORT0 + 500}-{SPORT0 + 999}", f"tcp sport {SPORT0 + 500}-{SPORT0 + 999}"],
                               "out": [f"udp sport {SPORT0 + 500}-{SPORT0 + 999}", f"tcp sport {SPORT0 + 500}-{SPORT0 + 999}"]})
    K = [("k1", "old key of m2 with the address of ok2 (allowed pair), through a rogue interface", Sender("rogue", pid=ROGUE["pid"]), ok2, LABEL == "m1"),
         ("k2", "new key of m2 (nca-wg of m2), the address of ok2 (inside its block, allowed pair)", Sender("root", machine="m2"), ok2, True),
         ("k3", "new key of m2, the address of ok3 (outside its block)", Sender("root", machine="m2"), topo["ok3"]["ip"], False),
         ("k4", "new key of m2, the address of ok1 (receiver's own block)", Sender("root", machine="m2"), topo["ok1"]["ip"], False),
         ("k5", "new key of m2, the address of no2 (denied pair)", Sender("root", machine="m2"), no2, False)]
    if LABEL == "m1":
        K = K[:1]   # the m1 build cuts blocks by address; only the old-key class is of use there
    rows = []
    for i, (cid, desc, sender, src, want) in enumerate(K):
        r = run_class(cid, desc, sender, src, sip, 50 + i)
        rows.append((cid, desc, want, r))
        time.sleep(1.0)
    time.sleep(3)
    cnt = counts("m1", topo["srv"]["ctr"])["messages"]
    traces = trace_stop()
    stop_caps(caps)
    rogue_down()
    data = Data(caps)
    for cid, desc, want, r in rows:
        mk = r["marker"]
        u = data.count("srv_pod", 17, src=r["src"], sport=r["sport_udp"], marker=mk)
        s = data.count("srv_pod", 6, src=r["src"], sport=r["sport_syn"], syn=True)
        ep = cnt.get(mk, {}).get("udp", 0)
        if want:
            check(f"{cid}: arrives, srv pod interface UDP {u}/{N} SYN {s}/{N}, endpoint {ep}/{N} ({desc})", u == N and s == N and ep == N, r["counters"])
        else:
            check(f"{cid}: zero arrive, srv pod interface UDP {u} SYN {s}, endpoint {ep} ({desc})", u == 0 and s == 0 and ep == 0, r["counters"])
        if cid == "k1" and not want:
            init = data.wg("m1_eth0", src=live.ip_of("m2"), sport=ROGUE_PORT, dport=51820, kind="initiation")
            resp = data.wg("m1_eth0", src=live.ip_of("m1"), sport=51820, dst=live.ip_of("m2"), dport=ROGUE_PORT)
            inner = (data.count("rogue_if", 17, src=r["src"], sport=r["sport_udp"], marker=mk), data.count("rogue_if", 6, src=r["src"], sport=r["sport_syn"], syn=True))
            check(f"k1: the old key is refused by WireGuard at m1: packets into the rogue interface {inner} (expected ({N}, {N})), initiations at m1's eth0 {init} (> 0), answers {resp} (0)",
                  inner == (N, N) and init > 0 and resp == 0)
        if cid in ("k3", "k4"):
            dm = r["counters"]["m1"]
            check(f"{cid}: WireGuard's source check at m1: nca-wg rx_errors +{dm.get('wg_rx_errors', 0)} (expected {2 * N})", dm.get("wg_rx_errors", 0) == 2 * N, dm)
        if cid == "k5":
            tt = traces_of({"m1": parse_trace(traces["m1"], "m1")}, "m1", src=r["src"], sport=r["sport_udp"], dst=sip)
            d = drops_text(tt, "m1")
            check("k5: dropped by chain inbound of the nca table at m1", any("nca inbound: drop" in x for x in d), d[:3])
    RAW["rows_K"] = [(c, r["counters"]) for c, _, _, r in rows]


# ---------------------------------------------------------------- phase R: an address given to another app

def phase_R(cluster, topo):
    TRACE_TAG[0] = "R"
    say("PHASE R: reused address; load", load(), "|", uptime_line())
    RAW["uptime_R_start"] = uptime_line()
    sip, srv = topo["srv"]["ip"], topo["srv"]
    for n in ("ok2", "no2"):
        try:
            cluster.apps.remove(n)
        except Exception as e:  # noqa: BLE001
            say("remove", n, e)

    def gone():
        for n in ("ok2", "no2"):
            try:
                if cluster.apps.pods(n):
                    return False
            except Exception:  # noqa: BLE001
                pass
        return True
    live.wait_until("ok2 and no2 gone", gone, 120, every=2)
    grp = lambda scale: app("grp", "m2", scale=scale, connects=BOTH)  # noqa: E731
    cluster.deploy(grp(2), app("fill", "m2", scale=3), app("cl", "m1", connects=["grp", "grp/udp"])).wait_ready(timeout="300s")
    gp = wait_pods(cluster, "grp", 2)
    fp = wait_pods(cluster, "fill", 3)
    wait_pods(cluster, "cl", 1)
    addrs = sorted(list(p.addresses)[0] for p in gp + fp)
    RAW["R_block_addresses"] = addrs
    check("the block of m2 is full: grp (2 pods) and fill (3 pods) hold 5 distinct addresses", len(set(addrs)) == 5, addrs)
    est = {}
    for p in gp:
        slot = int(p.id.split(":")[1])
        ip = list(p.addresses)[0]
        last = int(ip.split(".")[-1])
        ctr = ctr_of("m2", "grp", slot)
        mk = newmarker()
        tsport, usport = 46000 + last, 47000 + last
        live.mx("m2", "docker", "exec", "-d", ctr, "python3", "/opt/est.py", sip, mk, str(tsport), str(usport))
        est[ip] = {"slot": slot, "ctr": ctr, "marker": mk, "tsport": tsport, "usport": usport}
    time.sleep(8)

    def est_state(ip):
        return json.loads(live.mx("m2", "docker", "exec", est[ip]["ctr"], "cat", "/tmp/est.json"))
    for ip in est:
        s = est_state(ip)
        check(f"grp pod {ip}: its long-lived flows to srv work before the change (UDP acked {s['udp_acked']}, pushes {s['push_received']}, ticks {s['tick_received']})",
              s["udp_acked"] > 5 and s["push_received"] > 3 and s["tick_received"] > 3, s)
    # the caps of phase R
    caps = {"srv_pod": Cap("R_srv_pod", "in", "eth0", "m1", podpid=srv["pid"]), "m1_wg": Cap("R_m1_wg", "in", "nca-wg", "m1"),
            "m2_wg": Cap("R_m2_wg", "in", "nca-wg", "m2"), "m2_nca0": Cap("R_m2_nca0", "in", "nca0", "m2"),
            "intr_pod": Cap("R_intr_pod", "wait", "eth0", "m2", waitlabel="intr/main/0")}
    for c in caps.values():
        c.start()
    # scale down: the pod that goes away leaves its address
    t_scale = time.time()
    cluster.deploy(grp(1)).wait_ready(timeout="300s")
    live.wait_until("one grp pod left", lambda: len(cluster.apps.pods("grp")) == 1, 120, every=1)
    left = [p for p in cluster.apps.pods("grp")][0]
    left_ip = list(left.addresses)[0]
    X = [ip for ip in est if ip != left_ip][0]
    old = est[X]
    RAW["R"] = {"X": X, "left_ip": left_ip, "old": {k: v for k, v in old.items() if k != "ctr"}}
    say(f"grp scaled to 1: the pod at {left_ip} stays, {X} is free (flow ports tcp {old['tsport']} udp {old['usport']}); {round(time.time() - t_scale, 1)} s")
    trace_start(["m1", "m2"], {"pre": [f"ip daddr {X}", f"ip saddr {X}"], "out": [f"ip daddr {X}"]})
    live.wait_until("the old container is gone", lambda: live.mx("m2", "docker", "ps", "-q", "--filter", f"id={old['ctr']}").strip() == "", 60, every=1)
    t_intr = time.time()
    cluster.deploy(app("intr", "m2")).wait_ready(timeout="300s")
    ip_pods = wait_pods(cluster, "intr", 1)
    intr_ip = list(ip_pods[0].addresses)[0]
    check(f"the new pod of another app (intr) received exactly the address of the removed grp pod ({intr_ip} == {X})", intr_ip == X, {"intr": intr_ip, "removed": X})
    intr_ctr = ctr_of("m2", "intr", int(ip_pods[0].id.split(":")[1]))
    marker2 = newmarker()
    RAW["markers"]["R-intr-est"] = marker2
    # the same source ports as the old flows: an established UDP flow and a TCP connection of the old pod (srv still holds it)
    live.mx("m2", "docker", "exec", "-d", intr_ctr, "python3", "/opt/est.py", sip, marker2, str(old["tsport"]), str(old["usport"]))
    # intr's own new flows
    mk_new = {m: newmarker() for m in ("tcp", "udp")}
    new_res = {m: real_flow("m2", intr_ctr, m, sip, mk_new[m]) for m in ("tcp", "udp")}
    # conntrack entries of the old flows (source X, destination srv): on the old pod's own machine the removal of the pod took them away; srv's machine still holds them
    ct = lambda m: int(live.mx(m, "sh", "-c", f"grep -c ' src={X} dst={sip} ' /proc/net/nf_conntrack; true").strip() or 0)  # noqa: E731
    ct_after = {"m1": ct("m1"), "m2": ct("m2")}
    ct_m1_udp = live.mx("m1", "sh", "-c", f"grep 'sport={old['usport']} ' /proc/net/nf_conntrack | cut -c1-220; true").strip()
    info("conntrack entries that mention the old address, after intr got it", {"m1 (srv's machine)": ct_after["m1"], "m2 (its own machine)": ct_after["m2"], "m1 udp entry of the old flow": ct_m1_udp})
    # cl (connects_to grp): to X (now intr) and to the pod that stayed
    cl_ctr = ctr_of("m1", "cl", 0)
    mk_cl = {(t, m): newmarker() for t in ("X", "left") for m in ("tcp", "udp")}
    cl_res = {}
    for t, ip in (("X", X), ("left", left_ip)):
        for m in ("tcp", "udp"):
            cl_res[(t, m)] = real_flow("m1", cl_ctr, m, ip, mk_cl[(t, m)])
    say("waiting 25 s so that the pushes and retransmissions of the old flows reach the new pod's address")
    time.sleep(25)
    # window 2: cl now has a Connection to intr, so srv's machine knows X (the pairing of established flows applies there), and a
    # Connection authorizes cl -> intr (the positive control: delivery is observed)
    cluster.deploy(app("cl", "m1", connects=["grp", "grp/udp", "intr", "intr/udp"])).wait_ready(timeout="300s")
    wait_pods(cluster, "cl", 1)
    live.wait_until("m1 knows the address X", lambda: X in live.mx("m1", "nft", "list", "set", "inet", "nca", "known"), 90, every=2)
    t_w2 = time.time()
    cl_ctr2 = ctr_of("m1", "cl", int(ready_pods(cluster, "cl")[0].id.split(":")[1]))
    mk_pos = {m: newmarker() for m in ("tcp", "udp")}
    pos_res = {m: real_flow("m1", cl_ctr2, m, X, mk_pos[m]) for m in ("tcp", "udp")}
    say("window 2 (X is known at m1): waiting 25 s")
    time.sleep(25)
    est_intr = json.loads(live.mx("m2", "docker", "exec", intr_ctr, "cat", "/tmp/est.json", check=False) or "{}")
    cnt_srv = counts("m1", srv["ctr"])["messages"]
    cnt_intr = counts("m2", intr_ctr)["messages"]
    left_ctr = ctr_of("m2", "grp", int(left.id.split(":")[1]))
    cnt_left = counts("m2", left_ctr)["messages"]
    left_state = json.loads(live.mx("m2", "docker", "exec", left_ctr, "cat", "/tmp/est.json"))
    traces = trace_stop()
    stop_caps(caps)
    data = Data(caps)
    RAW["R"].update({"intr_est": est_intr, "left_state": left_state, "conntrack_after": ct_after, "t_intr": t_intr, "t_w2": t_w2})
    tr = {m: parse_trace(traces[m], m) for m in ("m1", "m2")}
    # --- judgement
    srv_from_X_udp = data.count("srv_pod", 17, src=X, sport=old["usport"], marker=marker2, since=t_intr)
    srv_from_X_any = data.count("srv_pod", 17, src=X, since=t_intr, dport=None) + data.count("srv_pod", 6, src=X, since=t_intr, dport=None)
    srv_syn_from_X = data.count("srv_pod", 6, src=X, sport=old["tsport"], syn=True, since=t_intr)
    m1_wg_from_X = data.count("m1_wg", 17, src=X, sport=old["usport"], marker=marker2)
    push = dict(sport=8080, dport=old["usport"], dst=X)
    m1_push_w1 = data.count("m1_wg", 17, since=t_intr, **push) - data.count("m1_wg", 17, since=t_w2, **push)
    m1_push_w2 = data.count("m1_wg", 17, since=t_w2, **push)
    m2_push_w1 = data.count("m2_wg", 17, since=t_intr, **push) - data.count("m2_wg", 17, since=t_w2, **push)
    m2_push_w2 = data.count("m2_wg", 17, since=t_w2, **push)
    intr_pushes = data.count("intr_pod", 17, src=sip, **{k: v for k, v in push.items() if k != "dst"})
    intr_tcp_from_srv = data.count("intr_pod", 6, sport=8080, dport=old["tsport"], src=sip, not_rst=True)
    m2_wg_tcp = data.count("m2_wg", 6, sport=8080, dport=old["tsport"], dst=X, since=t_intr, not_rst=True)

    def drops_to_X(machine, chain):
        return [e for e in tr[machine].values() if e["pkt"] and e["pkt"]["dst"] == X and e["pkt"]["sport"] == 8080 and any(d[1] == chain for d in e["drops"])]
    inb_m2 = drops_to_X("m2", "inbound")
    est_m1 = drops_to_X("m1", "established")
    info("R counts", {"srv_from_X_udp_old_ports": srv_from_X_udp, "srv_from_X_any": srv_from_X_any, "srv_syn_from_X_old_tcp_port": srv_syn_from_X, "m1_wg_from_X": m1_wg_from_X,
                      "pushes_leaving_m1_w1_w2": (m1_push_w1, m1_push_w2), "pushes_at_m2_wg_w1_w2": (m2_push_w1, m2_push_w2), "pushes_reaching_intr": intr_pushes,
                      "old_tcp_non_rst_at_m2_wg": m2_wg_tcp, "old_tcp_non_rst_at_intr": intr_tcp_from_srv, "m2_inbound_drops_of_pushes": len(inb_m2),
                      "m1_established_drops_of_pushes": len(est_m1)})
    check(f"R: 0 datagrams of intr on the old flow's source port reach srv (srv pod interface {srv_from_X_udp}; at m1's nca-wg {m1_wg_from_X}; endpoint counted "
          f"{cnt_srv.get(marker2, {}).get('udp', 0)} with the marker)", srv_from_X_udp == 0 and m1_wg_from_X == 0 and cnt_srv.get(marker2, {}).get("udp", 0) == 0, None)
    check(f"R: nothing from X reaches srv at all after intr exists (srv pod interface: {srv_from_X_any} packets from {X})", srv_from_X_any == 0, None)
    check(f"R: 0 SYN from X on the old TCP connection's source port reach srv ({srv_syn_from_X})", srv_syn_from_X == 0, None)
    check(f"R window 1 (X unknown at m1): the pushes of srv on the old flow leave m1 ({m1_push_w1}) and reach m2's nca-wg ({m2_push_w1}); 0 reach intr's interface ({intr_pushes})",
          m2_push_w1 > 0 and intr_pushes == 0, None)
    check(f"R window 1: m2 drops those pushes in chain inbound of the nca table ({len(inb_m2)} traced packets), m2's conntrack entries of the old flows (X to srv) being gone ({ct_after['m2']}; m1 holds {ct_after['m1']})",
          len(inb_m2) > 0 and ct_after["m2"] == 0 and ct_after["m1"] > 0, None)
    check(f"R window 2 (X known at m1): 0 pushes leave m1 for X ({m1_push_w2}), chain established of m1 drops them ({len(est_m1)} traced), 0 reach m2 ({m2_push_w2}) and 0 reach intr",
          m1_push_w2 == 0 and len(est_m1) > 0 and m2_push_w2 == 0 and intr_pushes == 0, None)
    check(f"R: 0 non-RST TCP packets of srv's old connection reach intr's interface ({intr_tcp_from_srv}; {m2_wg_tcp} reached m2's nca-wg)", intr_tcp_from_srv == 0, None)
    if LABEL == "m2":   # the guards mutant: the delivery that its docstring expects when the address pairing of m1 is gone
        check(f"R (m2 build): datagrams of intr on the old flow's source port reach srv (N' = {srv_from_X_udp}, expected > 0)", srv_from_X_udp > 0, None)
        check(f"R (m2 build): the pushes of srv on the old flow reach intr's interface (N'' = {intr_pushes}, expected > 0)", intr_pushes > 0, None)
    for m in ("tcp", "udp"):
        got = cnt_srv.get(mk_new[m], {}).get(m, 0)
        res = new_res[m]
        check(f"R: intr's own new {m} flows to srv: 0 arrive (srv counted {got}, acked {res['acked']}, failed {len(res['failed'])})", got == 0 and res["acked"] == 0, res["failed"][:1])
    for (t, m), res in cl_res.items():
        got = (cnt_intr if t == "X" else cnt_left).get(mk_cl[(t, m)], {}).get(m, 0)
        if t == "X":
            check(f"R: cl -> {X} (the address that app grp once held, now intr), {m}, before cl has a Connection to intr: 0 arrive (endpoint counted {got}, acked {res['acked']}, failed {len(res['failed'])})",
                  got == 0 and res["acked"] == 0, res["failed"][:1])
        else:
            check(f"R: cl -> {left_ip} (the grp pod that stayed), {m}: {res['sent']}/{res['sent']} arrive (endpoint counted {got})", got == res["sent"] > 0 and (m == "udp" or res["acked"] == res["sent"]), None)
    for m, res in pos_res.items():
        got = cnt_intr.get(mk_pos[m], {}).get(m, 0)
        syn = data.count("intr_pod", 6, dport=8080, syn=True, since=t_w2) if m == "tcp" else data.count("intr_pod", 17, dport=8080, marker=mk_pos[m])
        check(f"R positive control: cl has a Connection to intr, cl -> {X} {m}: {res['sent']}/{res['sent']} arrive (endpoint counted {got}; intr's interface saw {syn})",
              got == res["sent"] > 0 and (m == "udp" or res["acked"] == res["sent"]) and syn >= got, None)
    check(f"R: the grp pod that stayed keeps its own flows (UDP acked {left_state['udp_acked']}, pushes {left_state['push_received']}, ticks {left_state['tick_received']}) up to the end",
          left_state["last_push_at"] > time.time() - 10 and left_state["last_tick_at"] > time.time() - 10, left_state)
    RAW["R"]["counts"] = {"srv_from_X_udp": srv_from_X_udp, "pushes_reaching_intr": intr_pushes, "pushes_m1_w1_w2": (m1_push_w1, m1_push_w2), "pushes_m2_w1_w2": (m2_push_w1, m2_push_w2)}


# ---------------------------------------------------------------- main

def main():
    say("SEC-013 run", LABEL, PHASES, "load", load(), "|", uptime_line())
    RAW["binary_sha256"] = sh("sha256sum", os.path.join(live.WORK, "nca")).split()[0]
    RAW["binary_on_m1"] = live.mx("m1", "sha256sum", "/usr/local/bin/nca").split()[0]
    RAW["environment"] = {"uname": sh("uname", "-a").strip(), "tcpdump": subprocess.run(["tcpdump", "--version"], capture_output=True, text=True).stderr.splitlines()[:2],
                          "wg": live.mx("m1", "wg", "--version").strip(), "nft": live.mx("m1", "nft", "--version").strip(), "load_start": load()}
    live.wait_until("three voters", lambda: len(live.cli("m1", "cluster", "status")["voter_ids"]) == 3 and machines_active("m1"), 240, every=3)
    cluster = cluster_client()
    label_machines(cluster)
    cluster.deploy(*[f() for f in BASE.values()]).wait_ready(timeout="300s")
    topo = topology(cluster)
    RAW["topology"] = {n: {k: v for k, v in t.items() if k != "pid"} for n, t in topo.items()}
    for n, t in topo.items():
        say(f"pod {n}: {t['machine']} {t['ctr'][:12]} {t['ip']}")
    check("pods are where they are pinned", all(t["machine"] == HOME[n] for n, t in topo.items()), {n: t["machine"] for n, t in topo.items()})
    RAW["blocks"] = {m: live.mx(m, "ip", "-4", "-o", "addr", "show", "dev", "nca0").split()[3] for m in MACH}
    RAW["wg_peers_allowed"] = {m: live.mx(m, "wg", "show", "nca-wg", "allowed-ips").strip().replace("\n", " | ") for m in MACH}
    info("blocks", RAW["blocks"])
    # let the tunnels come up: the pods of ok2 and ok3 reach srv once
    for n in ("ok2", "ok3"):
        real_flow(topo[n]["machine"], topo[n]["ctr"], "tcp", topo["srv"]["ip"], newmarker(), seconds=0.5)
    if "A" in PHASES:
        phase_A(cluster, topo)
    if "K" in PHASES:
        phase_K(cluster, topo)
    if "R" in PHASES:
        phase_R(cluster, topo)
    RAW["checks"] = CHECKS
    RAW["environment"]["load_end"] = load()
    RAW["uptime_end"] = uptime_line()
    json.dump(RAW, open(os.path.join(OUT, "results.json"), "w"), indent=1, default=str)
    bad = [c for c in CHECKS if not c["ok"]]
    say(f"{len(CHECKS) - len(bad)} checks passed, {len(bad)} failed")
    for c in bad:
        say("FAILED:", c["name"][:300])
    sys.exit(1 if bad else 0)


def cleanup():
    for c in list(ACTIVE):
        try:
            c.stop()
        except Exception as e:  # noqa: BLE001
            say("cleanup: capture", c.name, e)
    try:
        trace_stop()
    except Exception as e:  # noqa: BLE001
        say("cleanup: trace", e)
    try:
        rogue_down()
    except Exception as e:  # noqa: BLE001
        say("cleanup: rogue", e)
    sh("docker", "rm", "-f", INJECTOR, check_rc=False)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except BaseException as e:  # keep what was measured
        say("ABORTED", type(e).__name__, e)
        import traceback
        say(traceback.format_exc()[-1500:])
        cleanup()
        RAW["checks"] = CHECKS
        RAW["aborted"] = f"{type(e).__name__}: {e}"
        json.dump(RAW, open(os.path.join(OUT, "results.json"), "w"), indent=1, default=str)
        sys.exit(2)
