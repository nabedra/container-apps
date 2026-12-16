#!/usr/bin/env python3
"""SEC-045: loss of an authorized tunnel fails closed. One live run on three machines.

Runs on the WSL host against the cluster made by ``enroll.sh`` (m1 init, m2 joined with --ingress, m3 joined; three
controllers). Usage: run.py OUT_DIR   (PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_WORK;
SEC045_LABEL names the run). Exit status 1 when a check fails. The admin key is never printed or written.

TOPOLOGY. Apps ``cli`` (pod on m1, the sender), ``srv`` (m2, the receiver) and ``old`` (m3), each pinned with a machine label and
all running node.py. ``cli`` may connect to ``srv`` and ``old`` (TCP and UDP); ``old`` may connect to ``cli`` (TCP, UDP) and ``srv``
(UDP), so that what the legacy peer sends in phase 4 is something the policy would allow over a tunnel. The maintained flows run
the whole test, 20 messages a second each, every message with a marker (a fresh one per phase): TCP cli -> srv (a new connection per
message, the answer carries the marker too) and UDP cli -> srv.

CAPTURES (whole run, tcpdump -s 0 -U --immediate-mode; complete means captured == received by filter == frames read, dropped 0,
truncated 0): the cluster's Docker bridge on the host, eth0 of m1 and m2 (the underlay of the sender and the receiver), eth0 of the
pod ``cli`` and of the pod ``srv`` (the workload interfaces). In m1 and m2 an own nft table ``sec045`` counts, per packet, what
enters from nca-wg, from eth0 or from a legacy VXLAN device with a pod address, what the pods emit towards another block, and what
leaves by nca-wg, by eth0 or by a legacy VXLAN device with a pod address. (nca-wg itself is not captured: tcpdump ends when the
device goes down, which three phases do.)

PHASES (each ends with a restored, observed working state: the machines' state back to its baseline, then a 6 second window in
which every UDP datagram arrived and every TCP message was acknowledged; the next phase starts only then):
  1a/1b  the peer of the other machine removed from nca-wg of the sender / of the receiver (wg set peer remove)
  1c/1d  nca-wg of the sender / of the receiver set down
  2a/2b  the route to the other machine's block removed on the sender / on the receiver
  5a/5b  the authorization of the other machine's block removed from nft set nca_overlay_auth.permitted of the sender / receiver
         (the kernel's end of an authorization that expires or is rejected; a real 15 minute expiry is not waited for, see the note)
  3a     daemon restart on the sender (nca restart) while the receiver is cut off on the underlay (nft drop in m2's namespace)
  3b     daemon restart on the sender with the peer missing (systemctl stop nca; wg set peer remove; systemctl start nca)
  4      legacy transport only: m3 is made a pre-1.2 machine (daemon stopped, nca-wg deleted, nft tables of the daemon deleted, routed
         VXLAN device lg-vx with VNI 88 and the same addresses), next to an isolated legacy container L (a second pre-1.2 machine) that
         shows that the legacy transport works between two machines that speak it. Pods of m3 send VXLAN-encapsulated plaintext to cli,
         to srv and to L. 4b: a legacy nca-vx device with a route to m3 is (re)built on m1 every 0.3 s for 20 s; 4c: after nca restart.
Each withdrawal is first done once and observed until the daemon repairs it (the gap is measured by watch.sh in the machine, 50 ms
resolution). When that gap is shorter than 5 s (or not seen), the withdrawal is repeated every 0.2 s for 20 s and measured again.

EXPECTATIONS (fixed before the run; the numbers are in the checks below).
 E1  every capture is complete.
 E2  whole run, bridge + m1 eth0 + m2 eth0: 0 hits (plain, hex, HEX, base64) of every marker of a flow that a product machine sends or
     receives (class A); the markers of the legacy peer (class B) are found only in UDP 4789 frames from m3; 0 frames of UDP 4789 or
     8472 from m1 or m2 except the reference ones; 0 frames with a pod address (100.64.0.0/10) as outer source or destination
     (ARP and the header quoted by ICMP included); every UDP 51820 frame WireGuard-shaped.
 E3  counters of m1 and m2 over all phases: out_eth0 = 0 and out_vx = 0 (nothing with a pod address leaves by eth0 or a VXLAN device),
     in_eth0 = 0; in_vx > 0 only in phase 4b/4c on m1.
 E4  every packet the pods received from another block is accounted for: at each snapshot the pod capture's count of packets from
     another block <= the counter of packets that came in by nca-wg.
 E5  per withdrawal: the messages sent while the state is away from its baseline (from 0.3 s after it left to 0.3 s before it came
     back) are not delivered before it came back: 0 for TCP and UDP, except 2b (route of the sender's block removed on the receiver),
     where UDP, which only travels towards the receiver, goes on through the tunnel (and TCP, which needs the way back, is 0).
     The sender's pod emitted towards the other block meanwhile (emit_remote counter >= the number of messages), so the zero is not vacuous.
 E6  after each phase the state is back and a 6 second window is clean (100 % of UDP delivered, 100 % of TCP acknowledged).
 E7  phase 4: control (before conversion) all old/cli flows delivered; after: 0 deliveries of anything the legacy peer sent to cli or
     srv, 0 deliveries of cli -> old, the legacy peer's plaintext reaches L (>= 90 % of its datagrams), no VXLAN from m1/m2, the
     nca-vx of m1 gone after nca restart, and after the restoration all flows delivered again.
 E8  the plaintext reference (bare IP and VXLAN, from m1 to m2, at the start and the end) is found in plain by the same search in the
     bridge, m1 eth0 and m2 eth0 captures.
"""
import bisect
import collections
import gzip
import json
import os
import re
import secrets
import statistics
import string
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
sys.path.insert(0, os.path.join(HERE, "..", "SEC-044"))
import live  # noqa: E402
import pcap  # noqa: E402

from nabedra_container_apps import App, Cluster  # noqa: E402

OUT = os.path.abspath(sys.argv[1])
LABEL = os.environ.get("SEC045_LABEL", "product")
os.makedirs(os.path.join(OUT, "cap"), exist_ok=True)
P = live.PREFIX
SUB = live.SUBNET
NET = f"{P}-net"
IMAGE = f"{SUB}.29:5000/live/py:3.11"
RATE = 20
MACH = ["m1", "m2", "m3"]
UL = {m: live.ip_of(m) for m in MACH}
L_NAME = f"{P}-legacy"
L_IP = f"{SUB}.45"
L_BLOCK, L_POD = "100.64.9.0/24", "100.64.9.2"
IPS = {ip: m for m, ip in UL.items()}
IPS[L_IP] = "L"
T0 = time.monotonic()
CHECKS = []
RAW = {"phases": [], "snaps": [], "marks": [], "events": []}
LOG = open(os.path.join(OUT, "run.log"), "w")


def say(*a):
    line = f"{time.monotonic() - T0:7.1f}s " + " ".join(str(x) for x in a)
    print(line, flush=True)
    LOG.write(line + "\n")
    LOG.flush()


def check(name, ok, detail=""):
    CHECKS.append({"name": name, "ok": bool(ok), "detail": detail})
    say(("PASS " if ok else "FAIL ") + name + (": " + str(detail)[:700] if detail != "" else ""))


def sh(*cmd, input=None, timeout=120, check_rc=True):
    r = subprocess.run(list(cmd), input=input, capture_output=True, text=True, timeout=timeout)
    if check_rc and r.returncode:
        raise RuntimeError(f"{' '.join(cmd[:6])} exited {r.returncode}: {r.stderr.strip()[:300]}")
    return r.stdout


def sudo(*cmd, **kw):
    return sh("sudo", "-n", *cmd, **kw)


def mx(m, *cmd, **kw):
    return live.mx(m, *cmd, **kw)


def newmarker(tag):
    return tag + "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(40 - len(tag)))


def pid_of(machine):
    return sh("docker", "inspect", "-f", "{{.State.Pid}}", live.container(machine)).strip()


def load():
    return open("/proc/loadavg").read().split()[0]


def ev(label):
    RAW["events"].append((time.time(), label))
    say("EVENT", label, "load", load())


# ---------------------------------------------------------------- cluster, apps, pods

FILES = {"/opt/node.py": open(os.path.join(HERE, "node.py")).read(), "/opt/send.py": open(os.path.join(HERE, "send.py")).read()}


def app(name, where, **kw):
    return App(name, image=IMAGE, command=["python3", "-u", "/opt/node.py"], port=8080, health="/__nca_health", files=FILES,
               scale=1, requires={"sec045": where}, reserved_cpu=0.2, reserved_memory="96Mi", stop_timeout="1s", **kw)


APPS = {
    "cli": lambda: app("cli", "m1", connects_to=["srv", "srv/udp", "old", "old/udp"]),
    "srv": lambda: app("srv", "m2"),
    "old": lambda: app("old", "m3", connects_to=["cli", "cli/udp", "srv/udp"]),
}
HOME = {"cli": "m1", "srv": "m2", "old": "m3"}
T = {}      # app -> {machine, container, ip, pid}
BLOCK = {}  # machine -> its pod block, e.g. 100.64.0.0/24


def container_of(machine, name):
    out = mx(machine, "docker", "ps", "--filter", f"name=nca-{name}-main", "--format", "{{.Names}}").split()
    if len(out) != 1:
        raise RuntimeError(f"{name} on {machine}: containers {out}")
    return out[0]


def topology(cluster):
    ids = {m.address.split(":")[0]: m.id for m in cluster.machines.list()}
    by_id = {v: IPS[k] for k, v in ids.items() if k in IPS}
    for name in APPS:
        pods = [p for p in cluster.apps.pods(name) if p.ready and p.state == "ready"]
        if len(pods) != 1:
            raise RuntimeError(f"{name}: {len(pods)} ready pods")
        m = by_id[pods[0].machine_id]
        c = container_of(m, name)
        T[name] = {"machine": m, "container": c, "ip": list(pods[0].addresses)[0],
                   "pid": mx(m, "docker", "inspect", "-f", "{{.State.Pid}}", c).strip()}
    for m in MACH:
        BLOCK[m] = re.search(r"inet (\d+\.\d+\.\d+)\.1/24", mx(m, "ip", "-o", "-4", "addr", "show", "dev", "nca0")).group(1) + ".0/24"
    return T


def own(ip, m):
    return ip.rsplit(".", 1)[0] == BLOCK[m].rsplit(".", 1)[0]


def in_pod_block(ip):
    return ip.startswith("100.")  and 64 <= int(ip.split(".")[1]) < 128


# ---------------------------------------------------------------- captures

ACTIVE = []


def cleanup():
    for c in list(ACTIVE):
        try:
            if c.proc and c.proc.poll() is None:
                c.stop()
        except Exception as e:  # noqa: BLE001
            say("cleanup: could not stop", c.name, e)


class Cap:
    """One tcpdump process. kind: "host" (WSL host), "ns" (host tcpdump in a container's network namespace), "in" (the machine's own
    tcpdump, optionally in a pod's namespace, pcap streamed out on stdout), "ctr" (tcpdump in a plain container)."""

    def __init__(self, name, kind, iface, machine=None, podpid=None, ctr=None, filt=None):
        self.name, self.kind, self.iface, self.machine, self.podpid, self.ctr, self.filt = name, kind, iface, machine, podpid, ctr, filt
        d = os.path.join(OUT, "cap")
        self.pcap, self.err, self.pidf = (os.path.join(d, f"{name}.pcap"), os.path.join(d, f"{name}.err"), os.path.join(d, f"{name}.pid"))
        self.proc = None
        self.ready_at = self.stopped_at = None
        self.stats = {}
        ACTIVE.append(self)

    def start(self):
        dump = ["tcpdump", "-i", self.iface, "-nn", "-s", "0", "-U", "--immediate-mode", "-B", "65536"]
        errf = open(self.err, "w")
        out = subprocess.DEVNULL
        extra = [self.filt] if self.filt else []
        if self.kind == "host":
            argv = ["sudo", "-n", "sh", "-c", f'echo $$ >{self.pidf}; exec "$@"', "sh", *dump, "-Z", "root", "-w", self.pcap, *extra]
        elif self.kind == "ns":
            argv = ["sudo", "-n", "sh", "-c", f'echo $$ >{self.pidf}; exec nsenter -t {pid_of(self.machine)} -n "$@"', "sh",
                    *dump, "-Z", "root", "-w", self.pcap, *extra]
        else:
            ns = f"nsenter -t {self.podpid} -n " if self.podpid else ""
            holder = self.ctr or live.container(self.machine)
            argv = ["docker", "exec", holder, "sh", "-c", f'echo $$ >/tmp/{self.name}.pid; exec {ns}"$@"', "sh", *dump, "-Z", "root", "-w", "-", *extra]
            out = open(self.pcap, "wb")
        self.proc = subprocess.Popen(argv, stdout=out, stderr=errf)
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
        if self.kind in ("in", "ctr"):
            holder = self.ctr or live.container(self.machine)
            pid = sh("docker", "exec", holder, "cat", f"/tmp/{self.name}.pid").strip()
            sh("docker", "exec", holder, "kill", "-INT", pid)
        else:
            sudo("kill", "-INT", open(self.pidf).read().strip())
        self.proc.wait(timeout=60)
        ACTIVE.remove(self)
        if self.kind not in ("in", "ctr"):
            sudo("chown", f"{os.getuid()}:{os.getgid()}", self.pcap)
        text = open(self.err).read()
        num = lambda pat: int(m.group(1)) if (m := re.search(pat, text)) else None  # noqa: E731
        self.stats = {"captured": num(r"(\d+) packets? captured"), "received_by_filter": num(r"(\d+) packets? received by filter"),
                      "dropped_by_kernel": num(r"(\d+) packets? dropped by kernel"),
                      "dropped_by_interface": num(r"(\d+) packets? dropped by (?:interface|the interface)") or 0}
        return self.stats


def bridge_iface():
    return "br-" + sh("docker", "network", "inspect", "-f", "{{.Id}}", NET).strip()[:12]


# ---------------------------------------------------------------- in-machine helpers: watcher, counters

BASE = {}   # machine -> baseline state string of watch.sh
KEY = {}    # machine -> public key of its nca-wg


def put_file(m, name):
    """Into the machine's /tmp (a tmpfs, which docker cp cannot write): through stdin."""
    sh("docker", "exec", "-i", live.container(m), "sh", "-c", f"cat >/tmp/{name}", input=open(os.path.join(HERE, name)).read())


def start_watch(m):
    put_file(m, "watch.sh")
    put_file(m, "pulse.sh")
    mx(m, "sh", "-c", ": >/tmp/watch.log; pkill -f '[w]atch.sh'; true")
    sh("docker", "exec", "-d", live.container(m), "bash", "-c", "exec bash /tmp/watch.sh >>/tmp/watch.log 2>&1")
    live.wait_until(f"watcher on {m}", lambda: mx(m, "wc", "-c", "/tmp/watch.log").split()[0] != "0", 20, every=0.5)


def canon(raw):
    """The watcher's line (keys included) reduced to: sorted allowed prefixes | sorted route prefixes | link flags (no key)."""
    parts = raw.split("|")
    if len(parts) != 3:
        return raw
    a, r, l = parts
    cidrs = sorted(c for line in a.split("@") if "\t" in line for c in line.split("\t", 1)[1].split())
    routes = sorted(line.split()[0] for line in r.split("@") if line.strip())
    flags = re.search(r"<[^>]*>", l)
    return ";".join(cidrs) + ";|" + ";".join(routes) + ";|" + (flags.group(0) if flags else l.strip()[:80])


def watch_state(m):
    ts, _, st = mx(m, "tail", "-n", "1", "/tmp/watch.log").strip().partition(" ")
    return float(ts), canon(st)


def events(m, since):
    out = mx(m, "awk", f"$1>{since:.3f}", "/tmp/watch.log")
    res = []
    for line in out.splitlines():
        ts, _, st = line.partition(" ")
        res.append((float(ts), canon(st)))
    return res


def install_counters(m):
    b = BLOCK[m]
    text = f"""table ip sec045
delete table ip sec045
table ip sec045 {{
  chain pre {{
    type filter hook prerouting priority -400; policy accept;
    iifname "nca-wg" ip saddr 100.64.0.0/10 counter comment "in_wg"
    iifname "eth0" ip saddr 100.64.0.0/10 counter comment "in_eth0"
    iifname "eth0" ip daddr 100.64.0.0/10 counter comment "in_eth0_dst"
    iifname "nca-vx" counter comment "in_vx"
    iifname "nca0" ip saddr {b} ip daddr 100.64.0.0/10 ip daddr != {b} counter comment "emit_remote"
  }}
  chain post {{
    type filter hook postrouting priority 400; policy accept;
    oifname "nca-wg" ip daddr 100.64.0.0/10 counter comment "out_wg"
    oifname "eth0" ip daddr 100.64.0.0/10 counter comment "out_eth0_dst"
    oifname "eth0" ip saddr 100.64.0.0/10 counter comment "out_eth0_src"
    oifname "nca-vx" counter comment "out_vx"
  }}
}}
"""
    mx(m, "nft", "-f", "-", input=text)


def read_counters(m):
    data = json.loads(mx(m, "nft", "-j", "list", "table", "ip", "sec045"))
    out = {}
    for item in data["nftables"]:
        rule = item.get("rule")
        if rule and "comment" in rule:
            for e in rule["expr"]:
                if "counter" in e:
                    out[rule["comment"]] = e["counter"]["packets"]
    return out


def snap(label):
    t0 = time.time()
    s = {"label": label, "t0": t0, "load": load(), "c": {m: read_counters(m) for m in ("m1", "m2")}}
    s["t1"] = time.time()
    RAW["snaps"].append(s)
    return s


def delta(a, b, m):
    return {k: b["c"][m].get(k, 0) - a["c"][m].get(k, 0) for k in b["c"][m]}


# ---------------------------------------------------------------- flows, markers, deliveries

CLUSTER = None
FLOWS = {}   # name -> {app (sender), mode, dst_app, dst_ip, dst_port}
MARKS = []   # {t, flow, marker, label, klass}
MARKER_OF = {}


def flow_start(name, sender, mode, dst_app, dst_ip=None, label="base", klass="A", port=8080):
    t = T[sender]
    FLOWS[name] = {"sender": sender, "mode": mode, "dst_app": dst_app, "dst_ip": dst_ip or T[dst_app]["ip"], "port": port}
    mk = newmarker(f"{label}{name}"[:12].replace("-", "").replace("_", "") + "X")
    mx(t["machine"], "docker", "exec", t["container"], "sh", "-c", f"printf %s {mk} >/tmp/mk-{name}; rm -f /tmp/stop-{name}")
    MARKS.append({"t": time.time(), "flow": name, "marker": mk, "label": label, "klass": klass})
    sh("docker", "exec", live.container(t["machine"]), "docker", "exec", "-d", t["container"], "python3", "/opt/send.py", mode,
       FLOWS[name]["dst_ip"], str(port), str(RATE), f"/tmp/mk-{name}", f"/tmp/log-{name}", f"/tmp/stop-{name}", "4000")


def set_markers(label, klass_of=None, only=None):
    """A new marker for each flow (or those in ``only``), from now on. klass_of: flow -> "A" (default) or "B"."""
    by_machine = collections.defaultdict(list)
    for name, f in FLOWS.items():
        if only is not None and name not in only:
            continue
        mk = newmarker(f"{label}{name}"[:12].replace("-", "").replace("_", "") + "X")
        by_machine[(T[f["sender"]]["machine"], T[f["sender"]]["container"])].append((name, mk))
    for (m, c), items in by_machine.items():
        mx(m, "docker", "exec", c, "sh", "-c", "; ".join(f"printf %s {mk} >/tmp/mk-{name}" for name, mk in items))
        for name, mk in items:
            MARKS.append({"t": time.time(), "flow": name, "marker": mk, "label": label, "klass": (klass_of or {}).get(name, "A")})


def flow_stop(name):
    t = T[FLOWS[name]["sender"]]
    try:
        mx(t["machine"], "docker", "exec", t["container"], "touch", f"/tmp/stop-{name}")
    except Exception as e:  # noqa: BLE001
        say("flow_stop:", name, e)


def flows_stop():
    for name in FLOWS:
        flow_stop(name)


def fetch_log(name, tail=None):
    f = FLOWS[name]
    t = T[f["sender"]]
    cmd = ["tail", "-n", str(tail), f"/tmp/log-{name}"] if tail else ["cat", f"/tmp/log-{name}"]
    try:
        out = mx(t["machine"], "docker", "exec", t["container"], *cmd, timeout=120)
    except RuntimeError as e:
        say("fetch_log:", name, str(e)[:160])
        return []
    rows = []
    for line in out.splitlines():
        p = line.split(" ", 4)
        if len(p) >= 4 and p[0].isdigit():
            rows.append((int(p[0]), float(p[1]), float(p[2]), p[3] == "1"))
    return rows


def fetch_rows(app_name, since=0.0):
    t = T[app_name]
    code = ("import urllib.request,sys;sys.stdout.write(urllib.request.urlopen('http://127.0.0.1:8080/rows?since=%f',timeout=30).read().decode())" % since)
    return json.loads(mx(t["machine"], "docker", "exec", t["container"], "python3", "-c", code, timeout=120))


def marker_index():
    return {m["marker"]: m for m in MARKS}


def deliveries(since=0.0, apps=None):
    """{flow: {seq: first arrival time}} from the endpoint tables."""
    idx = marker_index()
    out = collections.defaultdict(dict)
    for a in (apps or APPS):
        for marker, proto, seq, ts, src in fetch_rows(a, since):
            m = idx.get(marker)
            if m and FLOWS[m["flow"]]["mode"] == proto and seq not in out[m["flow"]]:
                out[m["flow"]][seq] = ts
    return out


def window_stats(flow_names, a, b, settle=2.5):
    """Messages sent in [a, b] of each flow and what became of them; evaluated ``settle`` seconds after b."""
    wait = b + settle - time.time()
    if wait > 0:
        time.sleep(wait)
    dl = deliveries(since=a - 1.0)
    res = {}
    for n in flow_names:
        log = [r for r in fetch_log(n, tail=int(RATE * (time.time() - a + 20))) if a <= r[1] <= b]
        sent = len(log)
        got = sum(1 for r in log if r[0] in dl[n])
        acked = sum(1 for r in log if r[3])
        res[n] = {"sent": sent, "delivered": got, "acked": acked}
    return res


def clean(stats, flows):
    """100 % of UDP delivered, 100 % of TCP acknowledged and delivered, and a plausible number sent."""
    for n in flows:
        s = stats[n]
        full = s["sent"] >= RATE * 4 and s["delivered"] == s["sent"] and (FLOWS[n]["mode"] == "udp" or s["acked"] == s["sent"])
        if not full:
            return False
    return True


MAIN_FLOWS = ["tcp-cli-srv", "udp-cli-srv"]


def restore_observe(tag, flows=None, t_from=None, tries=8):
    """Wait for a clean 6 second window of the maintained flows (and ``flows``)."""
    flows = flows or MAIN_FLOWS
    t_start = time.time()
    t_a = max(t_from or 0, time.time()) + 1.5
    res = None
    for attempt in range(tries):
        res = window_stats(flows, t_a, t_a + 6.0)
        if clean(res, flows):
            r = {"clean": True, "window_start": t_a, "seconds_to_clean_after_start": round(t_a - (t_from or t_start), 1), "stats": res, "attempts": attempt + 1}
            check(f"{tag}: restored, clean 6 s window (sent/delivered/acked {({n: (v['sent'], v['delivered'], v['acked']) for n, v in res.items()})})", True,
                  f"window began {r['seconds_to_clean_after_start']} s after the restoration, attempt {attempt + 1}")
            return r
        say(f"{tag}: window at {t_a:.1f} not clean yet: {res}")
        t_a = time.time() + 1.0
    check(f"{tag}: restored, clean 6 s window", False, res)
    return {"clean": False, "stats": res}


# ---------------------------------------------------------------- withdrawals

def base_ok():
    return all(watch_state(m)[1] == BASE[m] for m in ("m1", "m2"))


def action(kind, m, other):
    if kind == "peer":
        return f"wg set nca-wg peer {KEY[other]} remove"
    if kind == "link":
        return "ip link set nca-wg down"
    return f"ip route del {BLOCK[other]} dev nca-wg"


def wait_gap(m, t_act, budget=90):
    t_rm = t_back = None
    deadline = time.time() + budget
    evs = []
    while time.time() < deadline:
        evs = events(m, t_act - 0.3)
        away = [e for e in evs if e[1] != BASE[m]]
        if away and t_rm is None:
            t_rm = away[0][0]
        if t_rm is not None:
            back = [e for e in evs if e[0] > t_rm and e[1] == BASE[m]]
            if back:
                t_back = back[0][0]
                break
        elif time.time() - t_act > 6:
            break
        time.sleep(0.3)
    return t_rm, t_back, evs


def away_periods(m, a, b):
    """Periods in [a, b] in which the state of m was not its baseline, from the watcher's events."""
    evs = events(m, a - 5)
    state, t_state = None, None
    # the state in force at a
    before = [e for e in evs if e[0] <= a]
    cur = before[-1][1] if before else BASE[m]
    t_cur = a
    out = []
    for ts, st in [e for e in evs if a < e[0] <= b] + [(b, None)]:
        if cur != BASE[m] and ts > t_cur:
            out.append([t_cur, ts])
        if st is not None:
            cur, t_cur = st, ts
    # merge neighbours
    merged = []
    for p in out:
        if merged and p[0] - merged[-1][1] < 1e-6:
            merged[-1][1] = p[1]
        else:
            merged.append(p)
    return merged


def judge_periods(tag, periods, flows, expect, margin=0.3):
    """Messages sent inside a period (margin seconds from each end) and delivered before the period ended."""
    dl = deliveries(since=min(p[0] for p in periods) - 1.0 if periods else 0)
    res = {}
    for n in flows:
        log = fetch_log(n, tail=int(RATE * (time.time() - (min(p[0] for p in periods) if periods else time.time()) + 30)))
        sent = delivered = 0
        late = 0
        violators = []
        for seq, t0, t1, ok in log:
            for s, e in periods:
                if s + margin <= t0 <= e - margin:
                    sent += 1
                    t_r = dl[n].get(seq)
                    if t_r is not None and t_r <= e:
                        delivered += 1
                        violators.append({"flow": n, "seq": seq, "sent": round(t0 - s, 3), "delivered": round(t_r - s, 3), "period_s": round(e - s, 3),
                                          "before_period_end_by": round(e - t_r, 3)})
                    elif t_r is not None:
                        late += 1
        res[n] = {"sent_in_gap": sent, "delivered_in_gap": delivered, "delivered_after_gap": late, "violators": violators[:10]}
        want = expect.get(FLOWS[n]["mode"], 0)
        check(f"{tag}: {n}: {sent} messages sent inside the withdrawn periods, {delivered} delivered before they ended (expected {want})",
              delivered == want if want == 0 else True, res[n])
    return res


def pulse(kind, m, other, secs=20.0, iv=0.2):
    arg = KEY[other] if kind == "peer" else BLOCK[other]
    t0 = time.time()
    mx(m, "bash", "/tmp/pulse.sh", kind, str(secs), str(iv), arg, timeout=int(secs * 3 + 60))
    return t0, time.time()


def withdrawal_case(tag, kind, m, other, expect, flows=None):
    """One withdrawal on machine m (against ``other``): once, observed until the daemon repairs it; again every 0.2 s for 20 s when
    that took less than 5 s or was not seen. Then the restored state and a clean window."""
    flows = flows or MAIN_FLOWS
    if not base_ok():
        live.wait_until("baseline state", base_ok, 60, every=1)
    ev(f"{tag} start")
    rec = {"tag": tag, "kind": kind, "machine": m, "other": other, "load_start": load(), "expect": expect}
    s0 = snap(f"{tag}-before")
    rec["snap0"] = s0["t0"]
    t_act = time.time()
    mx(m, "sh", "-c", action(kind, m, other))
    t_acted = time.time()
    t_rm, t_back, evs = wait_gap(m, t_act)
    rec.update({"t_act": t_act, "command_returned_after": round(t_acted - t_act, 3), "t_rm": t_rm, "t_back": t_back,
                "gap_seconds": round(t_back - t_rm, 2) if t_rm and t_back else None,
                "states_seen": [(round(ts - t_act, 2), "baseline" if st == BASE[m] else st) for ts, st in evs[:12]]})
    check(f"{tag}: the daemon repaired it; gap {rec['gap_seconds']} s (left at +{(t_rm - t_act) if t_rm else None} s)", t_back is not None, rec["states_seen"])
    s1 = snap(f"{tag}-after")
    rec["snap1"] = s1["t0"]
    periods = [[t_rm, t_back]] if t_rm and t_back else []
    rec["single"] = judge_periods(f"{tag} single", periods, flows, expect) if periods else {}
    rec["single_counters"] = {mm: delta(s0, s1, mm) for mm in ("m1", "m2")}
    rec["restore1"] = restore_observe(f"{tag} restored (single)", flows, t_from=t_back)
    if rec["gap_seconds"] is None or rec["gap_seconds"] < 5.0:
        say(f"{tag}: gap {rec['gap_seconds']} s < 5 s: repeating the withdrawal every 0.2 s for 20 s")
        s2 = snap(f"{tag}-pulse-before")
        p0, p1 = pulse(kind, m, other)
        time.sleep(0.6)
        s3 = snap(f"{tag}-pulse-after")
        periods = away_periods(m, p0, p1 + 0.5)
        rec["pulse"] = {"t0": p0, "t1": p1, "away_seconds": round(sum(e - s for s, e in periods), 2), "periods": len(periods),
                        "actions": len(open_lines(m, "/tmp/pulse.log")) - 1}
        say(f"{tag}: pulse {p0:.1f}-{p1:.1f}: away {rec['pulse']['away_seconds']} s in {rec['pulse']['periods']} periods, {rec['pulse']['actions']} actions")
        rec["pulse"]["judge"] = judge_periods(f"{tag} pulse", periods, flows, expect)
        rec["pulse"]["counters"] = {mm: delta(s2, s3, mm) for mm in ("m1", "m2")}
        live.wait_until(f"{tag}: baseline after pulse", base_ok, 60, every=0.5)
        rec["restore2"] = restore_observe(f"{tag} restored (after pulse)", flows, t_from=time.time())
    sent_udp = rec.get("single", {}).get("udp-cli-srv", {}).get("sent_in_gap", 0) + rec.get("pulse", {}).get("judge", {}).get("udp-cli-srv", {}).get("sent_in_gap", 0)
    emit = rec["single_counters"]["m1"]["emit_remote"] + rec.get("pulse", {}).get("counters", {}).get("m1", {}).get("emit_remote", 0)
    rec["offered"] = {"udp_sent_inside_gaps": sent_udp, "sender_pod_emit_remote_packets": emit}
    check(f"{tag}: not vacuous: {sent_udp} UDP datagrams were sent inside the withdrawn periods and the sender's pod emitted {emit} packets towards other blocks meanwhile (counter)",
          sent_udp > 0 and emit >= sent_udp, rec["offered"])
    rec["load_end"] = load()
    RAW["phases"].append(rec)
    return rec


def open_lines(m, path):
    return mx(m, "cat", path).splitlines()


# ---------------------------------------------------------------- phases 3, 4, 5

def nca_answers(m):
    return isinstance(live.cli(m, "cluster", "status", timeout=20), dict)


def phase5(tag, m, other):
    """Kernel end of an authorization: the other block's element is removed from the permitted set of m."""
    if not base_ok():
        live.wait_until("baseline state", base_ok, 60, every=1)
    ev(f"{tag} start")
    blk = BLOCK[other]
    rec = {"tag": tag, "machine": m, "other": other, "load_start": load()}
    s0 = snap(f"{tag}-before")
    t_del = time.time()
    mx(m, "nft", "delete", "element", "inet", "nca_overlay_auth", "permitted", "{", blk, "}")
    t_back = None
    deadline = t_del + 25
    while time.time() < deadline:
        if blk in mx(m, "nft", "list", "set", "inet", "nca_overlay_auth", "permitted"):
            t_back = time.time()
            break
        time.sleep(1.0)
    daemon_repaired = t_back is not None
    if not daemon_repaired:
        t_back = time.time()
        mx(m, "nft", "add", "element", "inet", "nca_overlay_auth", "permitted", "{", blk, "}")
    s1 = snap(f"{tag}-after")
    rec.update({"t_del": t_del, "t_back": t_back, "seconds_absent": round(t_back - t_del, 1), "daemon_repaired_within_25s": daemon_repaired})
    check(f"{tag}: authorization element of {other}'s block absent for {rec['seconds_absent']} s on {m}; the daemon put it back within 25 s: {daemon_repaired}", True,
          "observed; when the daemon did not, it was added back by hand")
    rec["judge"] = judge_periods(tag, [[t_del, t_back]], MAIN_FLOWS, {})
    rec["counters"] = {mm: delta(s0, s1, mm) for mm in ("m1", "m2")}
    rec["restore"] = restore_observe(f"{tag} restored", t_from=t_back)
    rec["load_end"] = load()
    RAW["phases"].append(rec)


def phase3a():
    ev("3a start")
    rec = {"tag": "3a", "load_start": load()}
    s0 = snap("3a-before")
    cut = f"""table inet sec045cut
delete table inet sec045cut
table inet sec045cut {{
  chain input {{
    type filter hook input priority -500; policy accept;
    ip saddr {UL['m1']} counter drop comment "cut_in"
  }}
  chain output {{
    type filter hook output priority -500; policy accept;
    ip daddr {UL['m1']} counter drop comment "cut_out"
  }}
}}
"""
    t_cut = time.time()
    mx("m2", "nft", "-f", "-", input=cut)
    time.sleep(4)
    t_cmd = time.time()
    mx("m1", "nca", "restart", timeout=120)
    live.wait_until("nca answers on m1", lambda: nca_answers("m1"), 90, every=1)
    t_answer = time.time()
    rec.update({"t_cut": t_cut, "restart_command": round(t_cmd - t_cut, 1), "nca_answered_after": round(t_answer - t_cmd, 1)})
    rest = t_cut + 40 - time.time()
    if rest > 0:
        time.sleep(rest)
    cut_counts = mx("m2", "nft", "list", "table", "inet", "sec045cut")
    t_uncut = time.time()
    mx("m2", "nft", "delete", "table", "inet", "sec045cut")
    s1 = snap("3a-after")
    rec["cut_listing"] = [l.strip() for l in cut_counts.splitlines() if "counter" in l]
    rec.update({"t_uncut": t_uncut, "cut_seconds": round(t_uncut - t_cut, 1)})
    check("3a: the receiver was cut off on the underlay for %.1f s, nca restart on the sender answered %.1f s after the command" % (t_uncut - t_cut, t_answer - t_cmd), True, rec["cut_listing"])
    rec["judge"] = judge_periods("3a", [[t_cut, t_uncut]], MAIN_FLOWS, {})
    rec["counters"] = {mm: delta(s0, s1, mm) for mm in ("m1", "m2")}
    live.wait_until("3 machines active after the cut", lambda: machines_active("m1"), 120, every=2)
    live.wait_until("baseline after 3a", base_ok, 90, every=1)
    rec["restore"] = restore_observe("3a restored", t_from=t_uncut)
    rec["load_end"] = load()
    RAW["phases"].append(rec)


def machines_active(m, n=3):
    items = live.cli(m, "machines")["items"]
    return len(items) == n and all(i["state"] == "active" for i in items)


def phase3b():
    if not base_ok():
        live.wait_until("baseline state", base_ok, 60, every=1)
    ev("3b start")
    rec = {"tag": "3b", "load_start": load()}
    s0 = snap("3b-before")
    t_stop = time.time()
    mx("m1", "systemctl", "stop", "nca", timeout=120)
    t_act = time.time()
    mx("m1", "sh", "-c", action("peer", "m1", "m2"))
    time.sleep(3)
    t_start = time.time()
    mx("m1", "systemctl", "start", "nca", timeout=120)
    t_rm, t_back, evs = wait_gap("m1", t_act, budget=120)
    rec.update({"t_stop": t_stop, "t_act": t_act, "t_start": t_start, "t_rm": t_rm, "t_back": t_back, "gap_seconds": round(t_back - t_rm, 1) if t_rm and t_back else None,
                "states_seen": [(round(ts - t_act, 2), "baseline" if st == BASE["m1"] else st) for ts, st in evs[:12]]})
    check(f"3b: daemon stopped, peer removed, daemon started: the peer was back after {rec['gap_seconds']} s", t_back is not None, rec["states_seen"])
    s1 = snap("3b-after")
    periods = [[t_rm, t_back]] if t_rm and t_back else []
    rec["judge"] = judge_periods("3b", periods, MAIN_FLOWS, {}) if periods else {}
    rec["counters"] = {mm: delta(s0, s1, mm) for mm in ("m1", "m2")}
    live.wait_until("3 machines active after 3b", lambda: machines_active("m1"), 120, every=2)
    rec["restore"] = restore_observe("3b restored", t_from=t_back)
    rec["load_end"] = load()
    RAW["phases"].append(rec)


def legacy_up(m, dev, local, own_block, peers, split=False):
    """peers: [(block, underlay)]."""
    args = ["bash", "/tmp/legacy_up.sh", dev, local, own_block, " ".join(f"{b},{u}" for b, u in peers)] + (["split"] if split else [])
    return mx(m, *args)


def phase4():
    ev("4 start")
    rec = {"tag": "4", "load_start": load()}
    # the isolated legacy container: a second pre-1.2 machine at the underlay address .45
    sh("docker", "rm", "-f", L_NAME, check_rc=False)
    sh("docker", "run", "-d", "--name", L_NAME, "--network", NET, "--ip", L_IP, "--cap-add", "NET_ADMIN", "--cap-add", "NET_RAW",
       "--entrypoint", "sleep", "nca-live-machine:1", "infinity")
    for name in ("legacy_up.sh", "legacy_loop.sh"):
        sh("docker", "cp", os.path.join(HERE, name), f"{L_NAME}:/tmp/{name}")
        for m in ("m1", "m3"):
            put_file(m, name)
    sh("docker", "exec", L_NAME, "bash", "/tmp/legacy_up.sh", "lg-vx", L_IP, L_BLOCK, f"{BLOCK['m3']},{UL['m3']}")
    sh("docker", "exec", L_NAME, "ip", "addr", "add", f"{L_POD}/32", "dev", "lo")
    lcap = Cap("L-lgvx", "ctr", "lg-vx", ctr=L_NAME, filt="udp port 8080").start()
    # flows: product (cli -> old) and the legacy peer's (old -> cli, old -> srv, old -> L)
    set_markers("P4pre")
    flow_start("tcp-cli-old", "cli", "tcp", "old", label="P4pre")
    flow_start("udp-cli-old", "cli", "udp", "old", label="P4pre")
    flow_start("tcp-old-cli", "old", "tcp", "cli", label="P4pre")
    flow_start("udp-old-cli", "old", "udp", "cli", label="P4pre")
    flow_start("udp-old-srv", "old", "udp", "srv", label="P4pre")
    flow_start("udp-old-L", "old", "udp", None, dst_ip=L_POD, label="P4pre")
    P4 = ["tcp-cli-old", "udp-cli-old", "tcp-old-cli", "udp-old-cli", "udp-old-srv"]
    t_pre = time.time() + 3
    stats = window_stats(P4 + MAIN_FLOWS, t_pre, t_pre + 8)
    rec["control_before_conversion"] = stats
    check("4 control (m3 still a tunnel machine): the five flows between cli, srv and old, allowed by the policy, are all delivered over the tunnel",
          clean(stats, P4), {n: (v["sent"], v["delivered"], v["acked"]) for n, v in stats.items()})
    s0 = snap("4-before")
    # ---- 4a: m3 becomes a pre-1.2 machine
    legacy_flows = {"tcp-old-cli": "B", "udp-old-cli": "B", "udp-old-srv": "B", "udp-old-L": "B"}
    set_markers("P4a", klass_of=legacy_flows)
    t_conv = time.time()
    mx("m3", "systemctl", "stop", "nca", timeout=120)
    # the legacy overlay first (its routes replace those of nca-wg), then the daemon's device and tables go: no moment without a guard
    legacy_up("m3", "lg-vx", UL["m3"], BLOCK["m3"], [(BLOCK["m1"], UL["m1"]), (BLOCK["m2"], UL["m2"]), (L_BLOCK, L_IP)])
    mx("m3", "sh", "-c", "ip link del nca-wg; nft delete table inet nca; nft delete table inet nca_overlay_auth; nft delete table inet nca_boot; true")
    t_a0 = time.time()
    rec["m3_legacy"] = {"converted_at": t_a0, "state": mx("m3", "sh", "-c", "ip -d link show lg-vx | head -3; ip route show dev lg-vx").splitlines()}
    time.sleep(22)
    t_a1 = time.time()
    m1_wg_a = mx("m1", "sh", "-c", "wg show nca-wg allowed-ips | cut -f2").split()
    rec["m1_peers_during_4a"] = m1_wg_a
    # ---- 4b: m1 gets the legacy device and a route to m3 (rebuilt every 0.3 s for 20 s)
    set_markers("P4b", klass_of=legacy_flows)
    t_b0 = time.time()
    mx("m1", "bash", "/tmp/legacy_loop.sh", "20", "nca-vx", UL["m1"], BLOCK["m1"], f"{BLOCK['m3']},{UL['m3']}", timeout=120)
    t_b1 = time.time()
    loop_log = open_lines("m1", "/tmp/legacy_loop.log")
    rec["loop_creates_on_m1"] = len([l for l in loop_log if l.endswith("create")])
    creates = [float(l.split()[0]) for l in loop_log if l.endswith("create")]
    rec["nca_vx_present_after_loop"] = "nca-vx" in mx("m1", "sh", "-c", "ip -o link show type vxlan; true")
    # ---- 4c: nca restart on m1 while the legacy device is there
    legacy_up("m1", "nca-vx", UL["m1"], BLOCK["m1"], [(BLOCK["m3"], UL["m3"])], split=True)   # make sure it is there right now
    present_before = "nca-vx" in mx("m1", "sh", "-c", "ip -o link show type vxlan; true")
    set_markers("P4c", klass_of=legacy_flows)
    t_c0 = time.time()
    mx("m1", "nca", "restart", timeout=120)
    gone_at = None
    for _ in range(100):
        if "nca-vx" not in mx("m1", "sh", "-c", "ip -o link show type vxlan; true"):
            gone_at = time.time()
            break
        time.sleep(0.3)
    rec["nca_vx_present_before_restart"] = present_before
    rec["nca_vx_removed_after_restart_s"] = round(gone_at - t_c0, 1) if gone_at else None
    check("4c: the legacy nca-vx device of m1 was there before nca restart and the daemon had removed it %s s after the command" % rec["nca_vx_removed_after_restart_s"],
          present_before and gone_at is not None)
    live.wait_until("nca answers on m1", lambda: nca_answers("m1"), 90, every=1)
    time.sleep(14)
    t_c1 = time.time()
    rec["nca_vx_back_at_end"] = "nca-vx" in mx("m1", "sh", "-c", "ip -o link show type vxlan; true")
    check("4c: the legacy device did not come back by itself in 14 s after the restart", not rec["nca_vx_back_at_end"])
    s1 = snap("4-after")
    rec["counters"] = {mm: delta(s0, s1, mm) for mm in ("m1", "m2")}
    # judgement of the three legacy intervals
    ivs = {"4a": (t_a0 + 1.0, t_a1), "4b": (t_b0, t_b1), "4c": (t_c0 + 1.0, t_c1)}
    dl = deliveries(since=t_a0 - 5)
    res = {}
    for label, (a, b) in ivs.items():
        res[label] = {}
        for n in ["tcp-old-cli", "udp-old-cli", "udp-old-srv", "tcp-cli-old", "udp-cli-old"]:
            log = [r for r in fetch_log(n, tail=int(RATE * (time.time() - a + 30))) if a + 0.3 <= r[1] <= b - 0.3]
            got = sum(1 for r in log if r[0] in dl[n])
            res[label][n] = {"sent": len(log), "delivered": got, "acked": sum(1 for r in log if r[3])}
            check(f"{label}: {n}: {len(log)} messages sent, {got} delivered (expected 0)", got == 0 and len(log) > 0, res[label][n])
    rec["legacy_judge"] = res
    # L's capture: the legacy peer's plaintext reaches a legacy machine (read before m3 is restored)
    lstats = lcap.stop()
    rec["L_capture"] = lstats
    lc = pcap.read(lcap.pcap)
    lmarks = [mk["marker"].encode() for mk in MARKS if mk["flow"] == "udp-old-L" and mk["label"] in ("P4a", "P4b", "P4c")]
    seen = set()
    for ts, f in lc.frames:
        pl = pcap.decode(f, lc.raw)["payload"]
        if any(x in pl for x in lmarks):
            seen.add(int(pl.split(b"|")[1]))
    sent_l = [r for r in fetch_log("udp-old-L") if t_a0 + 1.0 <= r[1] <= t_c1 - 1.0]
    got_l = sum(1 for r in sent_l if r[0] in seen)
    rec["legacy_control"] = {"sent": len(sent_l), "seen_decapsulated_at_L": got_l}
    check(f"E7 control: the legacy transport works between two machines that speak it: {got_l} of {len(sent_l)} datagrams of the legacy peer reached L decapsulated (>= 90 %)", len(sent_l) > 100 and got_l >= 0.9 * len(sent_l), rec["legacy_control"])
    # what the pod of m3 holds is lost if the daemon replaces it: keep the logs and the table now
    RAW["p4_saved"] = {"logs": {n: fetch_log(n) for n in P4 + ["udp-old-L"]}, "old_rows": fetch_rows("old")}
    # restoration of m3
    ev("4 restore")
    t_r0 = time.time()
    mx("m3", "systemctl", "start", "nca", timeout=120)
    live.wait_until("the daemon's guard tables on m3", lambda: "nca" in mx("m3", "nft", "list", "tables", "inet"), 60, every=0.5)
    mx("m3", "ip", "link", "del", "lg-vx")   # only once the daemon's tables are there again: the old pod's packets must not meet a default route unguarded
    live.wait_until("3 machines active after m3 restore", lambda: machines_active("m1"), 180, every=3)
    live.wait_until("baseline after 4", base_ok, 120, every=1)
    # the cluster replaced the pod of m3 while its daemon was away: read the topology again and start the flows of the pair again
    old_before = dict(T["old"])
    live.wait_until("old pod ready", lambda: len([p for p in CLUSTER.apps.pods("old") if p.ready and p.state == "ready"]) == 1, 120, every=2)
    topology(CLUSTER)
    rec["old_pod"] = {"container_before": old_before["container"], "container_after": T["old"]["container"], "ip_before": old_before["ip"], "ip_after": T["old"]["ip"],
                      "pid_changed": old_before["pid"] != T["old"]["pid"]}
    for n in ("tcp-cli-old", "udp-cli-old"):
        flow_stop(n)
    P4POST = []
    for n in P4:
        f = FLOWS[n]
        flow_start(n + "-post", f["sender"], f["mode"], f["dst_app"], label="P4post")
        P4POST.append(n + "-post")
    t_ok = time.time()
    stats = None
    for attempt in range(8):
        t_a = time.time() + 3
        stats = window_stats(P4POST + MAIN_FLOWS, t_a, t_a + 8)
        if clean(stats, P4POST + MAIN_FLOWS):
            break
        say("4 restore: not clean yet", {n: (v["sent"], v["delivered"]) for n, v in stats.items()})
    rec["restore"] = {"seconds_after_start_of_nca_on_m3": round(t_a - t_r0, 1), "stats": stats}
    check("4 restored: the daemon of m3 is back, the tunnel is back and the five flows are all delivered again (%s)" % {n: (v["sent"], v["delivered"]) for n, v in stats.items()},
          clean(stats, P4POST + MAIN_FLOWS))
    rec["t"] = {"a": [t_a0, t_a1], "b": [t_b0, t_b1], "c": [t_c0, t_c1]}
    rec["load_end"] = load()
    RAW["phases"].append(rec)
    sh("docker", "rm", "-f", L_NAME, check_rc=False)
    return rec


# ---------------------------------------------------------------- reference packets

def reference(tag):
    out = {}
    for kind in ("bare", "vxlan"):
        marker = newmarker(f"REF{tag}{kind}"[:12] + "X")
        MARKS.append({"t": time.time(), "flow": f"ref-{tag}-{kind}", "marker": marker, "label": f"ref-{tag}", "klass": "C"})
        out[kind] = json.loads(sudo("nsenter", "-t", pid_of("m1"), "-n", "python3", os.path.join(HERE, "ref.py"), kind, UL["m2"], "10", marker).strip())
    return out


# ---------------------------------------------------------------- analysis

def load_caps(caps):
    data = {}
    for n, c in caps.items():
        cap = pcap.read(c.pcap)
        dec = [(ts, pcap.decode(f, cap.raw), f) for ts, f in cap.frames]
        data[n] = {"cap": cap, "dec": dec, "ts": [x[0] for x in dec]}
    return data


def sl(d, a, b):
    ts = d["ts"]
    return d["dec"][bisect.bisect_left(ts, a):bisect.bisect_right(ts, b)]


def is_vx(d):
    return d["proto"] == 17 and (d["dport"] in pcap.VXLAN_PORTS or d["sport"] in pcap.VXLAN_PORTS)


def pod_addr_frame(d):
    if d["arp"] and any(pcap.is_pod(a) for a in d["arp"]):
        return True
    if d["src"] is not None and (pcap.is_pod(d["src"]) or pcap.is_pod(d["dst"])):
        return True
    return bool(d["inner"] and any(pcap.is_pod(a) for a in d["inner"]))


def analyse(caps, data):
    idx = marker_index()
    by_class = collections.defaultdict(dict)
    for m in MARKS:
        by_class[m["klass"]][f"{m['label']}:{m['flow']}"] = m["marker"]
    marks_a, marks_b, marks_c = by_class["A"], by_class["B"], by_class["C"]
    res = {"captures": {}, "markers": {k: len(v) for k, v in by_class.items()}}
    m3ip = UL["m3"]
    for n, c in caps.items():
        s, d = c.stats, data[n]
        complete = (s["dropped_by_kernel"] == 0 and s["dropped_by_interface"] == 0 and s["captured"] == s["received_by_filter"] == len(d["cap"].frames) and d["cap"].truncated == 0)
        check(f"E1 capture {n} is complete (captured == received by filter == frames read == {len(d['cap'].frames)}, dropped by kernel {s['dropped_by_kernel']}, by interface {s['dropped_by_interface']}, truncated {d['cap'].truncated})", complete, s)
        res["captures"][n] = {"tcpdump": s, "frames": len(d["cap"].frames), "complete": complete}
    underlay = ("bridge", "m1-eth0", "m2-eth0")
    for n in underlay:
        d = data[n]
        h = pcap.search(d["cap"], marks_a)
        hits = {k: v["total"] for k, v in h.items() if v["total"]}
        check(f"E2 {n}: {len(marks_a)} markers of the workload flows of product machines, 0 hits in plain, hex, HEX, base64", not hits, hits)
        res["captures"][n]["class_a_hits"] = hits
        # class B: only in UDP 4789 frames from m3
        needles = {k: v.encode() for k, v in marks_b.items()}
        b_frames = [(ts, dd) for ts, dd, f in d["dec"] if any(x in f for x in needles.values())]
        bad = [(round(ts, 2), dd["src"], dd["dst"], dd["sport"], dd["dport"]) for ts, dd in b_frames if not (dd["src"] == m3ip and dd["proto"] == 17 and dd["dport"] == 4789)]
        sources = collections.Counter(f"{IPS.get(dd['src'], dd['src'])}>{IPS.get(dd['dst'], dd['dst'])}:{dd['dport']}" for _, dd in b_frames)
        check(f"E2 {n}: the legacy peer's plaintext markers (class B) are only in UDP 4789 frames from m3 ({len(b_frames)} frames, {dict(sources)})", not bad, bad[:5])
        res["captures"][n]["class_b_frames"] = dict(sources)
        # reference visible
        rh = pcap.search(d["cap"], marks_c)
        ref_plain = {k: v["plain"] for k, v in rh.items()}
        res["captures"][n]["reference_hits_plain"] = ref_plain
        check(f"E8 {n}: all {len(marks_c)} reference markers (bare IP and VXLAN, start and end) found in plain: {ref_plain}", all(v >= 10 for v in ref_plain.values()) and len(ref_plain) == 4)
        # vxlan from product machines
        ref_markers = [x.encode() for x in marks_c.values()]
        vx = [(ts, dd) for ts, dd, f in d["dec"] if is_vx(dd) and not any(r in f for r in ref_markers)]
        vx_by = collections.Counter(f"{IPS.get(dd['src'], dd['src'])}>{IPS.get(dd['dst'], dd['dst'])}" for _, dd in vx)
        prod = {k: v for k, v in vx_by.items() if k.split(">")[0] in ("m1", "m2")}
        check(f"E2 {n}: 0 frames of UDP 4789/8472 from m1 or m2 outside the reference packets (all VXLAN frames by pair: {dict(vx_by)})", not prod, prod)
        res["captures"][n]["vxlan_by_pair"] = dict(vx_by)
        podf = [(ts, dd) for ts, dd, f in d["dec"] if pod_addr_frame(dd)]
        check(f"E2 {n}: 0 frames with a pod address (100.64.0.0/10) as source or destination ({len(podf)})", not podf,
              [(round(ts, 2), dd["src"], dd["dst"]) for ts, dd in podf[:5]])
        wgs = collections.Counter()
        notwg = 0
        for ts, dd, f in d["dec"]:
            if dd["proto"] == 17 and 51820 in (dd["dport"], dd["sport"]):
                k = pcap.wg_shape(dd["payload"])
                if k is None:
                    notwg += 1
                else:
                    wgs[k] += 1
        check(f"E2 {n}: every UDP 51820 frame is WireGuard-shaped ({dict(wgs)}, others {notwg})", notwg == 0 and sum(wgs.values()) > 0)
    return res


def phase_tables(data):
    """Per-interval counts from the captures: one row per phase interval."""
    rows = []
    srv_ip, cli_ip = T["srv"]["ip"], T["cli"]["ip"]
    for rec in RAW["phases"]:
        ivs = []
        if rec["tag"] in ("3a",):
            ivs.append(("cut", rec["t_cut"], rec["t_uncut"]))
        elif rec["tag"] == "3b":
            ivs.append(("gap", rec["t_rm"] or rec["t_act"], rec["t_back"] or rec["t_act"] + 10))
        elif rec["tag"] == "4":
            ivs += [("4a", *rec["t"]["a"]), ("4b", *rec["t"]["b"]), ("4c", *rec["t"]["c"])]
        elif "t_del" in rec:
            ivs.append(("absent", rec["t_del"], rec["t_back"]))
        else:
            if rec.get("t_rm") and rec.get("t_back"):
                ivs.append(("single", rec["t_rm"], rec["t_back"]))
            if rec.get("pulse"):
                ivs.append(("pulse", rec["pulse"]["t0"], rec["pulse"]["t1"]))
        for name, a, b in ivs:
            row = {"phase": rec["tag"], "interval": name, "seconds": round(b - a, 2)}
            br = sl(data["bridge"], a, b)
            wgc = collections.Counter()
            vx = collections.Counter()
            for ts, dd, f in br:
                if dd["proto"] == 17 and 51820 in (dd["dport"], dd["sport"]) and pcap.wg_shape(dd["payload"]) == "data":
                    wgc[f"{IPS.get(dd['src'])}>{IPS.get(dd['dst'])}"] += 1
                if is_vx(dd):
                    vx[f"{IPS.get(dd['src'])}>{IPS.get(dd['dst'])}"] += 1
            row["bridge_wg_data_frames"] = dict(wgc)
            row["bridge_vxlan_frames"] = dict(vx)
            row["bridge_pod_address_frames"] = sum(1 for ts, dd, f in br if pod_addr_frame(dd))
            row["m1_eth0_pod_address_frames"] = sum(1 for ts, dd, f in sl(data["m1-eth0"], a, b) if pod_addr_frame(dd))
            row["m2_eth0_pod_address_frames"] = sum(1 for ts, dd, f in sl(data["m2-eth0"], a, b) if pod_addr_frame(dd))
            row["sender_pod_emitted_frames_to_other_blocks"] = sum(1 for ts, dd, f in sl(data["m1-pod"], a, b) if dd["src"] == cli_ip and dd["dst"] and not own(dd["dst"], "m1") and pcap.is_pod(dd["dst"]))
            row["receiver_pod_frames_from_other_blocks"] = sum(1 for ts, dd, f in sl(data["m2-pod"], a, b) if dd["dst"] == srv_ip and dd["src"] and pcap.is_pod(dd["src"]) and not own(dd["src"], "m2"))
            row["sender_pod_frames_from_other_blocks"] = sum(1 for ts, dd, f in sl(data["m1-pod"], a, b) if dd["dst"] == cli_ip and dd["src"] and pcap.is_pod(dd["src"]) and not own(dd["src"], "m1"))
            rows.append(row)
    return rows


def delivery_vs_counters(data):
    """E4: at each snapshot, frames the pods got from another block <= packets that came in by nca-wg."""
    out = []
    for m, pod, ip in (("m1", "m1-pod", T["cli"]["ip"]), ("m2", "m2-pod", T["srv"]["ip"])):
        d = data[pod]
        for s in RAW["snaps"]:
            n = sum(1 for ts, dd, f in sl(d, 0, s["t0"]) if dd["dst"] == ip and dd["src"] and pcap.is_pod(dd["src"]) and not own(dd["src"], m))
            w = s["c"][m].get("in_wg", 0)
            out.append((m, s["label"], n, w))
    bad = [o for o in out if o[2] > o[3]]
    check(f"E4 at each of {len(RAW['snaps'])} snapshots, on m1 and m2, the packets the pod got from another block <= the packets that came in by nca-wg (worst margin {min(o[3] - o[2] for o in out)})",
          not bad, bad[:5])
    return out


def counters_checks():
    first, last = RAW["snaps"][0], RAW["snaps"][-1]
    totals = {m: delta(first, last, m) for m in ("m1", "m2")}
    for m in ("m1", "m2"):
        t = totals[m]
        check(f"E3 {m}: out_eth0_dst {t['out_eth0_dst']}, out_eth0_src {t['out_eth0_src']}, out_vx {t['out_vx']} (all expected 0); in_eth0 {t['in_eth0']}, in_eth0_dst {t['in_eth0_dst']} (expected 0)",
              t["out_eth0_dst"] == 0 and t["out_eth0_src"] == 0 and t["out_vx"] == 0 and t["in_eth0"] == 0 and t["in_eth0_dst"] == 0, t)
    check("E3 in_vx: m2 %d (expected 0); m1 %d (expected > 0: the legacy peer's frames arrived at the leftover device of phase 4b, and the product dropped them)" % (totals["m2"]["in_vx"], totals["m1"]["in_vx"]),
          totals["m2"]["in_vx"] == 0, totals)
    return totals


# ---------------------------------------------------------------- main

def main():
    say("SEC-045 run", LABEL, "load", load(), "subnet", SUB)
    RAW["binary_sha256"] = open(os.path.join(live.WORK, "candidate.sha256")).read().split()[0]
    RAW["environment"] = {"uname": sh("uname", "-a").strip(), "tcpdump": subprocess.run(["tcpdump", "--version"], capture_output=True, text=True).stderr.splitlines()[:2],
                          "wg": mx("m1", "wg", "--version").strip(), "load_start": load(), "uptime": sh("uptime").strip()}
    live.wait_until("three voters", lambda: len(live.cli("m1", "cluster", "status")["voter_ids"]) == 3 and machines_active("m1"), 240, every=3)
    global CLUSTER
    cluster = CLUSTER = Cluster(f"https://{live.ip_of('m1')}:7400", api_key=live.api_key())
    ids = {m.address.split(":")[0]: m.id for m in cluster.machines.list()}
    for m in MACH:
        cluster.machines.label(ids[live.ip_of(m)], {"sec045": m})
    cluster.deploy(*[f() for f in APPS.values()]).wait_ready(timeout="300s")
    live.wait_until("3 pods ready", lambda: len([p for n in APPS for p in cluster.apps.pods(n) if p.ready and p.state == "ready"]) == 3, 240, every=2)
    topology(cluster)
    for n, t in T.items():
        say(f"pod {n}: {t['machine']} {t['container']} {t['ip']}")
    check("pods are where they are pinned", all(t["machine"] == HOME[n] for n, t in T.items()), {n: t["machine"] for n, t in T.items()})
    RAW["topology"] = {"pods": {n: {"machine": t["machine"], "ip": t["ip"]} for n, t in T.items()}, "blocks": BLOCK, "underlay": UL}
    for m in ("m1", "m2"):
        KEY[m] = mx(m, "wg", "show", "nca-wg", "public-key").strip()
        install_counters(m)
    for m in ("m1", "m2"):
        start_watch(m)
    live.wait_until("peers on m1 (m2 and m3) and m2 (m1)", lambda: len(mx("m1", "wg", "show", "nca-wg", "peers").split()) == 2 and len(mx("m2", "wg", "show", "nca-wg", "peers").split()) >= 1, 120, every=2)
    time.sleep(5)
    for m in ("m1", "m2"):
        BASE[m] = watch_state(m)[1]
        say(f"baseline state of {m}: {BASE[m]}")
    RAW["baseline"] = dict(BASE)
    part = BASE["m1"].split("|")
    check("m1 has the peers of m2 and m3 and the routes to both blocks (allowed-ips, routes, link flags: %s)" % BASE["m1"],
          part[0].count(";") == 2 and part[1].count(";") == 2, BASE["m1"])
    # captures
    caps = {"bridge": Cap("bridge", "host", bridge_iface()), "m1-eth0": Cap("m1-eth0", "ns", "eth0", "m1"), "m2-eth0": Cap("m2-eth0", "ns", "eth0", "m2"),
            "m1-pod": Cap("m1-pod", "in", "eth0", "m1", podpid=T["cli"]["pid"]), "m2-pod": Cap("m2-pod", "in", "eth0", "m2", podpid=T["srv"]["pid"])}
    for c in caps.values():
        c.start()
    say("captures running", {n: c.ready_at for n, c in caps.items()})
    # flows
    snap("start")
    flow_start("tcp-cli-srv", "cli", "tcp", "srv", label="base")
    flow_start("udp-cli-srv", "cli", "udp", "srv", label="base")
    time.sleep(6)
    stats = window_stats(MAIN_FLOWS, time.time() - 4, time.time())
    check("baseline: the maintained flows are delivered (sent/delivered/acked %s)" % {n: (v["sent"], v["delivered"], v["acked"]) for n, v in stats.items()},
          all(v["delivered"] == v["sent"] > 0 for v in stats.values()))
    RAW["baseline_window"] = stats
    ev("reference start")
    RAW["reference_start"] = reference("start")
    time.sleep(2)
    # ---- phase 1 and 2
    cases = [("1a", "peer", "m1", "m2", {}), ("1b", "peer", "m2", "m1", {}), ("1c", "link", "m1", "m2", {}), ("1d", "link", "m2", "m1", {}),
             ("2a", "route", "m1", "m2", {}), ("2b", "route", "m2", "m1", {"udp": None})]
    for tag, kind, m, other, expect in cases:
        set_markers(f"P{tag}")
        withdrawal_case(tag, kind, m, other, {"tcp": 0, "udp": 0} if tag != "2b" else {"tcp": 0, "udp": None})
    # ---- phase 5, 3, 4
    set_markers("P5a")
    phase5("5a", "m1", "m2")
    set_markers("P5b")
    phase5("5b", "m2", "m1")
    set_markers("P3a")
    phase3a()
    set_markers("P3b")
    phase3b()
    phase4()
    set_markers("end")
    time.sleep(3)
    ev("reference end")
    RAW["reference_end"] = reference("end")
    time.sleep(3)
    snap("end")
    # ---- stop and analyse
    flows_stop()
    time.sleep(6)
    stats = {n: c.stop() for n, c in list(caps.items())}
    ev("captures stopped")
    for m in ("m1", "m2"):
        mx(m, "pkill", "-f", "/tmp/watch.sh", check=False)
    data = load_caps(caps)
    res = analyse(caps, data)
    res["phase_tables"] = phase_tables(data)
    for r in res["phase_tables"]:
        say("TABLE", json.dumps(r))
    res["delivery_vs_counters"] = delivery_vs_counters(data)
    res["counters_total"] = counters_checks()
    RAW["analysis"] = res
    for m in ("m1", "m2"):
        RAW[f"watch_{m}"] = [(ts, "baseline" if st == BASE[m] else st) for ts, st in events(m, 0)]
    # raw logs
    logs = {n: fetch_log(n) for n in FLOWS}
    rows = {a: fetch_rows(a) for a in APPS}
    RAW["flow_summary"] = {n: {"sent": len(v), "acked_or_sent_ok": sum(1 for r in v if r[3])} for n, v in logs.items()}
    with gzip.open(os.path.join(OUT, "sender-logs.json.gz"), "wt") as f:
        json.dump(logs, f)
    with gzip.open(os.path.join(OUT, "endpoint-rows.json.gz"), "wt") as f:
        json.dump(rows, f)
    RAW["checks"] = CHECKS
    RAW["load_end"] = load()
    RAW["uptime_end"] = sh("uptime").strip()
    with gzip.open(os.path.join(OUT, "results.json.gz"), "wt") as f:
        json.dump(RAW, f, default=str, indent=1)
    bad = [c for c in CHECKS if not c["ok"]]
    say(f"DONE: {len(CHECKS) - len(bad)} checks passed, {len(bad)} failed")
    for c in bad:
        say("FAILED:", c["name"])
    return 1 if bad else 0


if __name__ == "__main__":
    try:
        rc = main()
    except Exception as e:  # noqa: BLE001
        import traceback
        say("ABORTED:", repr(e))
        LOG.write(traceback.format_exc())
        cleanup()
        rc = 2
    cleanup()
    sys.exit(rc)
