#!/usr/bin/env python3
"""SEC-044: cross-host workload traffic uses authenticated encryption. One live run on three machines.

Runs on the WSL host against the cluster made by ``enroll.sh`` (m1 init, m2 joined with --ingress, m3 joined; three
controllers). Usage: run.py OUT_DIR   (PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_WORK;
SEC044_LABEL names the run in the outputs). Exit status 1 when a check fails. The admin key is never printed or written.

Topology (fixed before the run). Apps ``srv`` (m1), ``cli2`` (m2), ``cli3`` (m3) and ``web`` (m3, route sec044.test,
https=False) are pinned with a machine label. Every app runs node.py (a TCP+UDP+HTTP listener on 8080 that counts what
reaches it). ``cli2`` and ``cli3`` may connect to ``srv`` (TCP and UDP) and to ``web``; ``srv`` may connect to ``web``.
Flows, each at 10 messages a second with a fresh random marker (40 random letters and digits) per window:

  tcp   cli3 (m3) -> srv (m1), one TCP connection per message, acknowledged            pair m3-m1
  udp   cli2 (m2) -> srv (m1), one datagram per message                                 pair m2-m1
  ing   an HTTP request per message to the ingress of m2 (Route, https=False) answered by web (m3)    pair m2-m3
        The request is sent from inside m2's own network namespace to 127.0.0.1:80, so the client leg never touches the
        bridge. Caddy of m2 then calls web's pod address, which is the leg under test.

Windows, in order: W0 baseline; W1, W2, W3 the daemon of m1, m2, m3 restarted one at a time while all three flows run
(flows start 8 s before the restart and stop 10 s after the daemon answers again); W4 before the key rotation; W5 the
rotation, the only product way (m2 leaves the cluster and joins it again, and with it a new tunnel key: see the evidence
note) with the tcp flow running through it; W6 after the rotation. Each window: sent == received at the server == acked,
no failed message, the received sequence numbers exactly 1..sent.

Captures A (whole run, started before W0 and stopped after W6 and the reference flows): the cluster's Docker bridge on the
WSL host, and eth0 of m1, m2, m3 in their own network namespaces. tcpdump -s 0 -U, one process each; complete means
captured == received by filter, dropped by kernel 0, dropped by interface 0. Checks on A: no workload marker in plain,
hex, HEX or base64; no UDP port 4789 or 8472; no packet with a 100.64.0.0/10 address; every packet of UDP 51820 is
WireGuard-shaped and between two machines; the reference flows (plaintext, own markers, between machine containers on the
bridge) are found by the same search.

Checks B (after A has stopped, on the final state; separate captures so that the stimulus packets do not enter A): packets
forged inside m2's network namespace, a plain packet from the bridge to a pod address, the same packet with the right source.
Everything B expects is in ``B_EXPECT``.
"""
import collections
import hashlib
import json
import os
import random
import re
import secrets
import string
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
sys.path.insert(0, HERE)
import live  # noqa: E402
import pcap  # noqa: E402

from nabedra_container_apps import App, Cluster, Route  # noqa: E402

OUT = os.path.abspath(sys.argv[1])
LABEL = os.environ.get("SEC044_LABEL", "product")
os.makedirs(os.path.join(OUT, "cap"), exist_ok=True)
P = live.PREFIX
RATE = 10
IMAGE = f"{live.SUBNET}.29:5000/live/py:3.11"
DOMAIN = "sec044.test"
MACH = ["m1", "m2", "m3"]
IPS = {live.ip_of(m): m for m in MACH}
INJECTOR = f"{P}-inject"
INJECTOR_IP = f"{live.SUBNET}.40"
NET = f"{P}-net"
T0 = time.monotonic()
CHECKS = []
RAW = {"windows": {}, "markers": {}}
LOG = open(os.path.join(OUT, "run.log"), "w")


def say(*a):
    line = f"{time.monotonic() - T0:7.1f}s " + " ".join(str(x) for x in a)
    print(line, flush=True)
    LOG.write(line + "\n")
    LOG.flush()


def check(name, ok, detail=""):
    CHECKS.append({"name": name, "ok": bool(ok), "detail": detail})
    say(("PASS " if ok else "FAIL ") + name + (": " + str(detail) if detail else ""))


def sh(*cmd, input=None, timeout=120, check_rc=True):
    r = subprocess.run(list(cmd), input=input, capture_output=True, text=True, timeout=timeout)
    if check_rc and r.returncode:
        raise RuntimeError(f"{' '.join(cmd[:6])} exited {r.returncode}: {r.stderr.strip()[:300]}")
    return r.stdout


def sudo(*cmd, **kw):
    return sh("sudo", "-n", *cmd, **kw)


def newmarker():
    return "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(40))


def pid_of(machine):
    return sh("docker", "inspect", "-f", "{{.State.Pid}}", live.container(machine)).strip()


def load():
    return open("/proc/loadavg").read().split()[0]


# ---------------------------------------------------------------- the cluster, the apps, the pods

def cluster_client():
    return Cluster(f"https://{live.ip_of('m1')}:7400", api_key=live.api_key())


def machine_ids(cluster):
    return {m.address.split(":")[0]: m.id for m in cluster.machines.list()}


SRC = {n: open(os.path.join(HERE, n)).read() for n in ("node.py", "send.py")}
FILES = {"/opt/node.py": SRC["node.py"], "/opt/send.py": SRC["send.py"]}


def app(name, where, **kw):
    return App(name, image=IMAGE, command=["python3", "-u", "/opt/node.py"], port=8080, health="/__nca_health", files=FILES,
               scale=1, requires={"sec044": where}, reserved_cpu=0.2, reserved_memory="96Mi", stop_timeout="1s", **kw)


BOTH = ["srv", "srv/udp", "web", "web/udp"]
APPS = {
    "srv": lambda: app("srv", "m1", connects_to=["web", "web/udp"]),
    "cli2": lambda: app("cli2", "m2", connects_to=BOTH),
    "cli3": lambda: app("cli3", "m3", connects_to=BOTH),
    "web": lambda: app("web", "m3", routes=[Route(DOMAIN, https=False)]),
}
HOME = {"srv": "m1", "cli2": "m2", "cli3": "m3", "web": "m3"}


def pod_of(cluster, name):
    pods = [p for p in cluster.apps.pods(name) if p.ready and p.state == "ready"]
    if len(pods) != 1:
        raise RuntimeError(f"{name}: {len(pods)} ready pods")
    return pods[0]


def container_of(machine, name):
    out = live.mx(machine, "docker", "ps", "--filter", f"name=nca-{name}-main", "--format", "{{.Names}}").split()
    if len(out) != 1:
        raise RuntimeError(f"{name} on {machine}: containers {out}")
    return out[0]


def counts(machine, name, port=8080):
    code = f"import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:{port}/counts',timeout=10).read().decode())"
    return json.loads(live.mx(machine, "docker", "exec", container_of(machine, name), "python3", "-c", code))["messages"]


def topology(cluster):
    """Where each pod is now: {name: {machine, container, ip, pid}}."""
    t = {}
    ids = machine_ids(cluster)
    by_id = {v: IPS[k] for k, v in ids.items() if k in IPS}
    for name in APPS:
        p = pod_of(cluster, name)
        m = by_id[p.machine_id]
        t[name] = {"machine": m, "container": container_of(m, name), "ip": list(p.addresses)[0], "pod": p.id}
    return t


# ---------------------------------------------------------------- captures

ACTIVE = []   # captures that run; stopped by cleanup() when the run ends early


def cleanup():
    for c in list(ACTIVE):
        try:
            if c.proc and c.proc.poll() is None:
                c.stop()
        except Exception as e:  # noqa: BLE001
            say("cleanup: could not stop", c.name, e)


class Cap:
    """One tcpdump process. kind: "host" (WSL host), "ns" (host tcpdump in a container's network namespace), "in" (the
    machine's own tcpdump, optionally in a pod's namespace). ``dir`` is where the pcap ends up."""

    def __init__(self, name, kind, iface, machine=None, podpid=None, directory=None):
        self.name, self.kind, self.iface, self.machine, self.podpid = name, kind, iface, machine, podpid
        d = directory or os.path.join(OUT, "cap")
        os.makedirs(d, exist_ok=True)
        self.pcap, self.err = os.path.join(d, f"{name}.pcap"), os.path.join(d, f"{name}.err")
        self.pidf = os.path.join(d, f"{name}.pid")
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
            argv = ["sudo", "-n", "sh", "-c", f'echo $$ >{self.pidf}; exec nsenter -t {pid_of(self.machine)} -n "$@"', "sh",
                    *dump, "-Z", "root", "-w", self.pcap]
        else:
            ns = f"nsenter -t {self.podpid} -n " if self.podpid else ""
            argv = ["docker", "exec", live.container(self.machine), "sh", "-c",
                    f'echo $$ >/tmp/{self.name}.pid; exec {ns}"$@"', "sh", *dump, "-Z", "root", "-w", "-"]
            out = open(self.pcap, "wb")   # the pcap streams out of the machine on stdout (docker cp cannot read its tmpfs)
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
        if self.kind == "in":
            pid = live.mx(self.machine, "cat", f"/tmp/{self.name}.pid").strip()
            live.mx(self.machine, "kill", "-INT", pid)
        else:
            sudo("kill", "-INT", open(self.pidf).read().strip())
        self.proc.wait(timeout=60)
        ACTIVE.remove(self)
        if self.kind == "in":
            live.mx(self.machine, "rm", "-f", f"/tmp/{self.name}.pid")
        else:
            sudo("chown", f"{os.getuid()}:{os.getgid()}", self.pcap)
        text = open(self.err).read()
        num = lambda pat: int(m.group(1)) if (m := re.search(pat, text)) else None  # noqa: E731
        self.stats = {"captured": num(r"(\d+) packets? captured"), "received_by_filter": num(r"(\d+) packets? received by filter"),
                      "dropped_by_kernel": num(r"(\d+) packets? dropped by kernel"),
                      "dropped_by_interface": num(r"(\d+) packets? dropped by (?:interface|the interface)") or 0}
        return self.stats


def bridge_iface():
    return "br-" + sh("docker", "network", "inspect", "-f", "{{.Id}}", NET).strip()[:12]


# ---------------------------------------------------------------- flows and windows

class Flow:
    """A running sender: ``stop()`` ends it and returns its JSON summary."""

    def __init__(self, key, argv, stopper):
        self.key, self.stopper = key, stopper
        self.proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def stop(self):
        self.stopper()
        out, err = self.proc.communicate(timeout=90)
        if self.proc.returncode:
            return {"error": f"exit {self.proc.returncode}: {err.strip()[:200]}"}
        return json.loads(out.strip().splitlines()[-1])


def start_flow(key, topo, marker, label):
    maxs = 1500
    if key in ("tcp", "udp"):
        client = "cli3" if key == "tcp" else "cli2"
        t = topo[client]
        stop = f"/tmp/stop-{label}"
        argv = ["docker", "exec", live.container(t["machine"]), "docker", "exec", t["container"], "python3", "/opt/send.py", key,
                topo["srv"]["ip"], "8080", marker, str(RATE), stop, str(maxs)]
        return Flow(key, argv, lambda: live.mx(t["machine"], "docker", "exec", t["container"], "touch", stop))
    stop = os.path.join(OUT, f"stop-{label}")
    argv = ["sudo", "-n", "nsenter", "-t", pid_of("m2"), "-n", "python3", os.path.join(HERE, "send.py"), "http", "127.0.0.1", "80",
            marker, str(RATE), stop, str(maxs), DOMAIN]
    return Flow(key, argv, lambda: open(stop, "w").close())


SERVER = {"tcp": ("srv", "tcp"), "udp": ("srv", "udp"), "ing": ("web", "http")}


def judge(window, key, marker, summary, topo):
    """The counts of one flow in one window."""
    srv_app, proto = SERVER[key]
    table = counts(topo[srv_app]["machine"], srv_app)
    row = table.get(marker, {"tcp": 0, "udp": 0, "http": 0, "seqs": {}, "sources": []})
    received, seqs = row[proto], sorted(row["seqs"].get(proto, []))
    sent, acked = summary.get("sent", -1), summary.get("acked", -1)
    ok = (not summary.get("error") and sent > 0 and received == sent and seqs == list(range(1, sent + 1)) and not summary["failed"]
          and (proto == "udp" or acked == sent))
    detail = {"sent": sent, "acked": acked, "received": received, "failed": len(summary.get("failed", [])), "seconds": summary.get("seconds"),
              "sources_seen_by_server": row["sources"], "first_failures": summary.get("failed", [])[:5]}
    check(f"{window}: {key} flow, sent == acked == received at the endpoint, sequence 1..sent complete", ok, detail)
    return {"marker_len": len(marker), **detail, "ok": ok}


def run_window(name, keys, action=None, pre=8.0, post=10.0, topo=None, tag=None):
    """Run flows with fresh markers around ``action`` (a function; its result is recorded)."""
    markers = {k: newmarker() for k in keys}
    for k, m in markers.items():
        RAW["markers"][f"{name}:{k}"] = m
    uptime0 = load()
    say(f"window {name}: flows {keys}, load {uptime0}")
    flows = {k: start_flow(k, topo, markers[k], f"{name}-{k}") for k in keys}
    time.sleep(pre)
    info = action() if action else None
    time.sleep(post)
    summaries = {k: f.stop() for k, f in flows.items()}
    time.sleep(2)   # the last datagram of a flow is still on its way to the pod
    res = {"markers_len": 40, "action": info, "load_start": uptime0, "load_end": load(), "flows": {}}
    for k in keys:
        res["flows"][k] = judge(name, k, markers[k], summaries[k], topo)
    RAW["windows"][name] = res
    return res


# ---------------------------------------------------------------- machines, keys

def wg(machine, *args):
    return live.mx(machine, "wg", "show", "nca-wg", *args).strip()


def wg_state():
    """Public keys only (never the private key): {machine: {"public": key, "peers": [key, ...], "handshakes": {key: epoch}}}."""
    out = {}
    for m in MACH:
        hs = {}
        for line in wg(m, "latest-handshakes").splitlines():
            k, _, v = line.partition("\t")
            hs[k] = int(v)
        out[m] = {"public": wg(m, "public-key"), "peers": sorted(wg(m, "peers").split()), "handshakes": hs}
    return out


def machines_active(machine, n=3):
    items = live.cli(machine, "machines")["items"]
    return len(items) == n and all(i["state"] == "active" for i in items)


def restart_daemon(machine):
    t = time.time()
    live.mx(machine, "nca", "restart")
    down = time.time()
    live.wait_until(f"{machine} answers and 3 machines are active", lambda: machines_active(machine), 240, every=2)
    return {"restart_command_seconds": round(down - t, 1), "answering_after_seconds": round(time.time() - t, 1)}


# ---------------------------------------------------------------- reference flows (plaintext, between machine containers)

class Listener:
    def __init__(self, machine, port):
        self.machine, self.port = machine, port
        self.pidf = os.path.join(OUT, f"listener-{machine}-{port}.pid")
        self.proc = subprocess.Popen(
            ["sudo", "-n", "sh", "-c", f'echo $$ >{self.pidf}; exec nsenter -t {pid_of(machine)} -n env PORT={port} python3 {HERE}/node.py'],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(1.5)

    def counts(self):
        code = f"import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:{self.port}/counts',timeout=10).read().decode())"
        return json.loads(sudo("nsenter", "-t", pid_of(self.machine), "-n", "python3", "-c", code))["messages"]

    def stop(self):
        sudo("kill", open(self.pidf).read().strip())
        self.proc.wait(timeout=20)


def reference(tag, ltcp, ludp):
    """TCP m1 -> m2 and UDP m3 -> m1, 3 s each at 10 a second, plaintext between machine containers on the bridge."""
    out = {}
    for proto, src, dst, listener in (("tcp", "m1", "m2", ltcp), ("udp", "m3", "m1", ludp)):
        marker = newmarker()
        RAW["markers"][f"reference-{tag}:{proto}"] = marker
        stop = os.path.join(OUT, f"stop-ref-{tag}-{proto}")
        r = json.loads(sudo("nsenter", "-t", pid_of(src), "-n", "python3", os.path.join(HERE, "send.py"), proto, live.ip_of(dst),
                            str(listener.port), marker, str(RATE), stop, "3").strip().splitlines()[-1])
        got = listener.counts().get(marker, {proto: 0})[proto]
        out[proto] = {"from": src, "to": dst, "sent": r["sent"], "acked": r["acked"], "received": got}
        check(f"reference flow {tag} {proto} {src}->{dst} (plaintext, own marker) delivered", got == r["sent"] > 0, out[proto])
    return out


# ---------------------------------------------------------------- analysis of the captures A

def analyse_a(caps, window, topo):
    markers = {k: v for k, v in RAW["markers"].items() if not k.startswith("reference")}
    refs = {k: v for k, v in RAW["markers"].items() if k.startswith("reference")}
    data = {n: pcap.read(c.pcap) for n, c in caps.items()}
    res = {"captures": {}, "workload_markers": len(markers), "reference_markers": len(refs)}
    for n, c in caps.items():
        cap, s = data[n], c.stats
        summ = pcap.summary(cap, IPS)
        hits = pcap.search(cap, markers)
        refhits = pcap.search(cap, refs)
        complete = (s["dropped_by_kernel"] == 0 and s["dropped_by_interface"] == 0 and s["captured"] == s["received_by_filter"] == len(cap.frames)
                    and cap.truncated == 0)
        res["captures"][n] = {"tcpdump": s, "frames_read": len(cap.frames), "truncated": cap.truncated, "complete": complete,
                              "summary": summ, "workload_marker_hits": {k: v["total"] for k, v in hits.items() if v["total"]},
                              "reference_hits": {k: {e: v[e] for e in ("plain", "hex", "HEX", "b64")} for k, v in refhits.items()}}
        check(f"capture {n} is complete (captured == received by filter == frames read == {len(cap.frames)}, dropped by kernel "
              f"{s['dropped_by_kernel']}, by interface {s['dropped_by_interface']}, truncated {cap.truncated})", complete, s)
        check(f"{n}: {len(markers)} workload markers, 0 hits in plain, hex, HEX and base64", not any(v["total"] for v in hits.values()),
              {k: v for k, v in hits.items() if v["total"]})
        check(f"{n}: 0 packets with UDP port 4789 or 8472 (raw VXLAN)", summ["vxlan_ports"] == 0, summ["vxlan_ports"])
        check(f"{n}: 0 packets with a pod address (100.64.0.0/10) as source or destination", summ["pod_address_packets"] == 0,
              {"packets": summ["pod_address_packets"], "examples": summ["pod_address_examples"]})
        check(f"{n}: every UDP 51820 packet is WireGuard-shaped and between two machines of the cluster",
              summ["wg_not_wireguard_shaped"] == 0 and summ["wg_other_hosts"] == 0 and sum(summ["wg"].values()) > 0,
              {"types": summ["wg"], "not_wg": summ["wg_not_wireguard_shaped"], "other_hosts": summ["wg_other_hosts"]})
    # the reference flows must be seen by the same search where they passed
    expect = {"bridge": {"reference-start:tcp", "reference-start:udp", "reference-end:tcp", "reference-end:udp"},
              "m1": {"reference-start:tcp", "reference-start:udp", "reference-end:tcp", "reference-end:udp"},
              "m2": {"reference-start:tcp", "reference-end:tcp"}, "m3": {"reference-start:udp", "reference-end:udp"}}
    for n, want in expect.items():
        got = {k for k, v in res["captures"][n]["reference_hits"].items() if v["plain"] > 0}
        check(f"{n}: the plaintext reference markers are found in plain by the same search ({len(want)} expected)", got == want,
              {"found": sorted(got), "expected": sorted(want)})
    # WireGuard between exactly the expected pairs, in the bridge capture
    b = res["captures"]["bridge"]["summary"]
    pairs = {f"{x}>{y}" for x in MACH for y in MACH if x != y}
    have = set(b["wg_pairs"])
    check("bridge: UDP 51820 only between machines, in both directions of each of the 3 pairs", have == pairs, {"pairs": b["wg_pairs"]})
    unordered = {tuple(sorted(p.split(">"))) for p in pairs}
    data_pairs = {tuple(sorted(p.split(">"))) for p, n in b["wg_data_bytes"].items() if n > 0}
    check("bridge: WireGuard data packets (not only keepalives and handshakes) on each of the 3 pairs, which the flows use",
          data_pairs == unordered, {"data_bytes": b["wg_data_bytes"]})
    # complete against each other: every frame of a machine capture is in the bridge capture, and the other way round
    lo = max(c.ready_at for c in caps.values()) + 1.0
    hi = min(c.stopped_at for c in caps.values()) - 1.0
    bfp = pcap.fingerprints(data["bridge"], lo - 0.5, hi + 0.5)   # the other capture's window is a little wider: a frame at the edge is in both
    mac = {m: sh("docker", "exec", live.container(m), "cat", "/sys/class/net/eth0/address").strip() for m in MACH}
    cross = {}
    for m in MACH:
        mfp = pcap.fingerprints(data[m], lo, hi)
        mfp_wide = pcap.fingerprints(data[m], lo - 0.5, hi + 0.5)
        missing_from_bridge = sum((mfp - bfp).values())
        want = collections.Counter()
        for ts, f in data["bridge"].frames:
            if lo <= ts <= hi:
                d = pcap.decode(f)
                bcast = d["eth_dst"].startswith(("ff:ff:ff", "33:33", "01:00:5e"))
                if mac[m] in (d["eth_src"], d["eth_dst"]) or (bcast and d["eth_src"] != mac[m]):
                    want[hashlib.sha1(f).digest()[:10]] += 1
        missing_from_machine = len(set(want) - set(mfp_wide))
        cross[m] = {"machine_frames_in_window": sum(mfp.values()), "bridge_frames_for_it": sum(want.values()),
                    "in_machine_not_in_bridge": missing_from_bridge, "in_bridge_not_in_machine": missing_from_machine}
        check(f"{m} eth0 and the bridge saw the same frames in the common window ({sum(mfp.values())} frames)",
              missing_from_bridge == 0 and missing_from_machine == 0, cross[m])
    res["cross_capture"] = cross
    res["window"] = [lo, hi]
    return res


# ---------------------------------------------------------------- checks B

def b_counts(cap, proto, sport=None, dport=None, src=None, dst=None):
    n = 0
    for _, f in cap.frames:
        d = pcap.decode(f, cap.raw)
        if d["proto"] == proto and (sport is None or d["sport"] == sport) and (dport is None or d["dport"] == dport) \
                and (src is None or d["src"] == src) and (dst is None or d["dst"] == dst) \
                and (proto != 6 or d.get("flags", 0) & 0x12 == 0x02):   # TCP: only the SYN (not the RST a receiver answers with)
            n += 1
    return n


def checks_b(cluster, topo):
    """Forged source and plain injection, on the final state. Everything expected here is fixed in the code below."""
    N = 5
    target_app, claimed_app, sender = "srv", "cli3", "m2"
    zone = topo[target_app]["machine"]
    st = wg_state()
    now = time.time()
    peer_key = {m: st[m]["public"] for m in MACH}
    session = lambda a, b: now - st[a]["handshakes"].get(peer_key[b], 0) < 180 and now - st[b]["handshakes"].get(peer_key[a], 0) < 180  # noqa: E731
    RAW["b_pair_sessions"] = {f"{a}-{b}": session(a, b) for a in MACH for b in MACH if a < b}
    if not session(sender, zone):
        # m2 and the machine of srv have no usable session (see the evidence): use the pair that has one, so that the check is not vacuous
        say(f"B: no WireGuard session between {sender} and {zone}; using web on m3 as the target and srv as the claimed source")
        target_app, claimed_app = "web", "srv"
        zone = topo[target_app]["machine"]
    RAW["b_choice"] = {"sender": sender, "target": target_app, "claimed_source_app": claimed_app, "target_machine": zone}
    tip, cip, ownip = topo[target_app]["ip"], topo[claimed_app]["ip"], topo["cli2"]["ip"]
    cname = topo[target_app]["container"]
    podpid = live.mx(zone, "docker", "inspect", "-f", "{{.State.Pid}}", cname).strip()
    zmac = live.mx(zone, "cat", "/sys/class/net/eth0/address").strip()
    d = os.path.join(OUT, "capB")
    caps = {"bridge": Cap("bridge", "host", bridge_iface(), directory=d), "target-eth0-underlay": Cap("target-eth0-underlay", "ns", "eth0", zone, directory=d),
            "target-wg": Cap("target-wg", "in", "nca-wg", zone, directory=d), "target-nca0": Cap("target-nca0", "in", "nca0", zone, directory=d),
            "target-pod": Cap("target-pod", "in", "eth0", zone, podpid=podpid, directory=d),
            "sender-wg": Cap("sender-wg", "in", "nca-wg", sender, directory=d),
            "sender-eth0-underlay": Cap("sender-eth0-underlay", "ns", "eth0", sender, directory=d)}
    for c in caps.values():
        c.start()
    # the injector: a container on the cluster's bridge, with the packet maker
    sh("docker", "rm", "-f", INJECTOR, check_rc=False)
    sh("docker", "run", "-d", "--name", INJECTOR, "--network", NET, "--ip", INJECTOR_IP, "--cap-add", "NET_RAW", "python:3.11-slim-bookworm", "sleep", "900")
    sh("docker", "cp", os.path.join(HERE, "inject.py"), f"{INJECTOR}:/inject.py")
    mk = {k: newmarker() for k in ("F1", "F2", "L1", "P1", "P2")}
    for k, v in mk.items():
        RAW["markers"][f"B:{k}"] = v
    sports = {"F1": 40001, "F2": 40002, "F3": 40003, "F4": 40004, "P1": 40011, "P2": 40012, "P3": 40013, "P4": 40014}
    nsenter = ["sudo", "-n", "nsenter", "-t", pid_of(sender), "-n", "python3", os.path.join(HERE, "inject.py"), "ip"]
    sent = {}
    sent["F1"] = json.loads(sh(*nsenter, "udp", cip, tip, "8080", "40001", str(N), mk["F1"]))   # claims the block of another machine
    sent["F2"] = json.loads(sh(*nsenter, "udp", ownip, tip, "8080", "40002", str(N), mk["F2"]))  # right source (a pod of m2)
    sent["F3"] = json.loads(sh(*nsenter, "syn", cip, tip, "8080", "40003", str(N), "-"))
    sent["F4"] = json.loads(sh(*nsenter, "syn", ownip, tip, "8080", "40004", str(N), "-"))
    # the claimed machine's own pod, really sending
    cl = topo[claimed_app]
    lj = json.loads(live.mx(cl["machine"], "docker", "exec", cl["container"], "python3", "/opt/send.py", "udp", tip, "8080", mk["L1"],
                            str(RATE), "/tmp/stop-none", "1").strip().splitlines()[-1])
    sent["L1"] = lj
    eth = lambda *a: json.loads(sh("docker", "exec", INJECTOR, "python3", "/inject.py", "eth", "eth0", zmac, *a))  # noqa: E731
    sent["P1"] = eth("udp", INJECTOR_IP, tip, "8080", "40011", str(N), mk["P1"])      # plain, from an address of the underlay
    sent["P2"] = eth("udp", ownip, tip, "8080", "40012", str(N), mk["P2"])          # plain, claiming the address of a pod of m2
    sent["P3"] = eth("syn", INJECTOR_IP, tip, "8080", "40013", str(N), "-")
    sent["P4"] = eth("syn", ownip, tip, "8080", "40014", str(N), "-")
    time.sleep(4)
    stats = {n: c.stop() for n, c in caps.items()}
    sh("docker", "rm", "-f", INJECTOR, check_rc=False)
    table = counts(zone, target_app)
    data = {n: pcap.read(c.pcap) for n, c in caps.items()}
    res = {"sent": sent, "tcpdump": stats, "server_counts": {k: table.get(v, None) for k, v in mk.items()},
           "pod_capture": {}, "choice": RAW["b_choice"]}
    for n, c in caps.items():
        s = stats[n]
        ok = s["dropped_by_kernel"] == 0 and s["dropped_by_interface"] == 0 and s["captured"] == s["received_by_filter"] == len(data[n].frames)
        check(f"B capture {n} is complete ({len(data[n].frames)} frames, dropped {s['dropped_by_kernel']})", ok, s)
    for k in ("F1", "F2", "F3", "F4", "P1", "P2", "P3", "P4"):
        proto = 17 if k in ("F1", "F2", "P1", "P2") else 6
        port = sports[k]
        row = {n: b_counts(data[n], proto, sport=port, dport=8080) for n in caps}
        res["pod_capture"][k] = row
    B_EXPECT = {  # packets seen by each capture for sport X, to port 8080: sent N each
        "F1": {"sender-wg": N, "target-wg": 0, "target-nca0": 0, "target-pod": 0},
        "F2": {"sender-wg": N, "target-wg": N, "target-nca0": N, "target-pod": N},
        "F3": {"sender-wg": N, "target-wg": 0, "target-nca0": 0, "target-pod": 0},
        "F4": {"sender-wg": N, "target-wg": N, "target-nca0": N, "target-pod": N},
        "P1": {"target-eth0-underlay": N, "target-nca0": 0, "target-pod": 0, "target-wg": 0},
        "P2": {"target-eth0-underlay": N, "target-nca0": 0, "target-pod": 0, "target-wg": 0},
        "P3": {"target-eth0-underlay": N, "target-nca0": 0, "target-pod": 0, "target-wg": 0},
        "P4": {"target-eth0-underlay": N, "target-nca0": 0, "target-pod": 0, "target-wg": 0},
    }
    names = {"F1": f"forged by {sender}, source of {claimed_app}'s pod (block of another machine), UDP",
             "F2": f"control: same packet from {sender}, source of a pod of {sender} (right source), UDP",
             "F3": f"forged by {sender}, source of {claimed_app}'s pod, TCP SYN", "F4": f"control: same SYN, right source",
             "P1": "plain UDP on the underlay to the pod address, source an underlay address",
             "P2": "plain UDP on the underlay to the pod address, claiming a pod's address", "P3": "plain TCP SYN on the underlay to the pod address",
             "P4": "plain TCP SYN on the underlay to the pod address, claiming a pod's address"}
    for k, want in B_EXPECT.items():
        got = {n: res["pod_capture"][k][n] for n in want}
        check(f"B {k}: {names[k]}: seen {got}, expected {want}", got == want, {"sent": sent[k]["sent"], "all_captures": res["pod_capture"][k]})
    srv = res["server_counts"]
    for k, want in (("F1", 0), ("F2", N), ("P1", 0), ("P2", 0)):
        got = (srv[k] or {}).get("udp", 0)
        check(f"B {k}: the endpoint counted {got} datagrams of its marker, expected {want}", got == want, (srv[k] or {}).get("sources"))
    l1 = (srv["L1"] or {}).get("udp", 0)
    check(f"B L1: the claimed machine's own pod sent {sent['L1']['sent']} datagrams, the endpoint counted {l1}, from {(srv['L1'] or {}).get('sources')}",
          l1 == sent["L1"]["sent"] > 0 and (srv["L1"] or {}).get("sources") == [cip], None)
    # the markers of the forged and injected packets on the underlay: F* and L1 must be invisible, P* (plain by construction) visible
    for n in ("bridge", "target-eth0-underlay", "sender-eth0-underlay"):
        h = pcap.search(data[n], {k: mk[k] for k in mk})
        want_plain = n != "sender-eth0-underlay"
        check(f"B {n}: markers of the tunnel packets F1, F2, L1 invisible on the underlay (hits {[h[k]['total'] for k in ('F1', 'F2', 'L1')]})",
              all(h[k]["total"] == 0 for k in ("F1", "F2", "L1")), None)
        if want_plain:
            check(f"B {n}: markers of the plain packets P1, P2 visible on the underlay (hits {[h[k]['total'] for k in ('P1', 'P2')]})",
                  all(h[k]["plain"] >= N for k in ("P1", "P2")), None)
    res["pods_b"] = {"target": cname, "target_ip": tip, "claimed_ip": cip, "sender_pod_ip": ownip}
    RAW["b"] = res


# ---------------------------------------------------------------- main

def main():
    say("SEC-044 run", LABEL, "load", load())
    RAW["binary_sha256"] = open(os.path.join(live.WORK, "candidate.sha256")).read().split()[0]
    RAW["environment"] = {"uname": sh("uname", "-a").strip(), "tcpdump": subprocess.run(["tcpdump", "--version"], capture_output=True, text=True).stderr.splitlines()[:2],
                          "wg_in_machine": live.mx("m1", "wg", "--version").strip(), "load_start": load()}
    live.wait_until("three voters", lambda: len(live.cli("m1", "cluster", "status")["voter_ids"]) == 3 and machines_active("m1"), 240, every=3)
    cluster = cluster_client()
    ids = machine_ids(cluster)
    for m in MACH:
        cluster.machines.label(ids[live.ip_of(m)], {"sec044": m})
    cluster.deploy(*[f() for f in APPS.values()]).wait_ready(timeout="300s")
    live.wait_until("4 pods ready", lambda: all(pod_of(cluster, n) for n in APPS), 240, every=2)
    topo = topology(cluster)
    RAW["topology"] = topo
    RAW["machines_blocks"] = {m: wg(m, "allowed-ips") for m in MACH}
    for n, t in topo.items():
        say(f"pod {n}: {t['machine']} {t['container']} {t['ip']}")
    check("pods are where they are pinned", all(t["machine"] == HOME[n] for n, t in topo.items()), {n: t["machine"] for n, t in topo.items()})
    st0 = wg_state()
    RAW["wg_before"] = st0
    check("WireGuard: each machine has exactly the two other machines as peers", all(len(st0[m]["peers"]) == 2 and
          set(st0[m]["peers"]) == {st0[o]["public"] for o in MACH if o != m} for m in MACH), {m: len(st0[m]["peers"]) for m in MACH})
    # the reference listeners and the captures A
    ltcp, ludp = Listener("m2", 9055), Listener("m1", 9056)
    caps = {"bridge": Cap("bridge", "host", bridge_iface())}
    caps.update({m: Cap(m, "ns", "eth0", m) for m in MACH})
    for c in caps.values():
        c.start()
    RAW["capture_started_at"] = {n: c.ready_at for n, c in caps.items()}
    say("captures A running:", {n: c.pcap for n, c in caps.items()})
    ref = {"start": reference("start", ltcp, ludp)}
    RAW["reference"] = ref

    run_window("W0-baseline", ["tcp", "udp", "ing"], pre=15, post=0, topo=topo)
    for i, m in enumerate(MACH, 1):
        res = run_window(f"W{i}-restart-{m}", ["tcp", "udp", "ing"], action=lambda m=m: restart_daemon(m), topo=topo)
        say(f"restart of {m}: {res['action']}")
    run_window("W4-before-rotation", ["tcp", "udp", "ing"], pre=15, post=0, topo=topo)

    # ---- W5: the key rotation (m2 leaves and joins again)
    before = wg_state()
    RAW["wg_before_rotation"] = before
    old_id = ids[live.ip_of("m2")]

    def rotate():
        info = {"old_machine_id": old_id, "old_public_key": before["m2"]["public"]}
        t = time.time()
        live.mx("m1", "nca", "app", "remove", "cli2")                    # a pod pinned to m2 would keep the leave waiting
        def cli2_gone():
            try:
                return not cluster.apps.pods("cli2")
            except Exception:  # noqa: BLE001  (the app no longer exists)
                return True
        live.wait_until("cli2 gone", cli2_gone, 120, every=2)
        out = live.mx("m2", "nca", "machine", "leave", timeout=600)
        info["leave_seconds"] = round(time.time() - t, 1)
        value = json.loads(live.mx("m1", "nca", "--json", "machine", "invite", "--role", "controller"))["value"]
        live.mx("m2", "nca", "--json", "join", "--peer", f"{live.ip_of('m1')}:7400", "--token-stdin", "--advertise", f"{live.ip_of('m2')}:7400",
                "--ingress", input=value)
        del value
        info["joined_after_seconds"] = round(time.time() - t, 1)
        live.wait_until("3 machines active", lambda: machines_active("m1"), 180, every=2)
        new_ids = machine_ids(cluster)
        info["new_machine_id"] = new_ids[live.ip_of("m2")]
        cluster.machines.label(info["new_machine_id"], {"sec044": "m2"})
        info["new_public_key"] = wg("m2", "public-key")
        t1 = time.time()
        want = lambda s: all(set(s[m]["peers"]) == {s[o]["public"] for o in MACH if o != m} for m in MACH)  # noqa: E731

        def converged():
            s = wg_state()
            now = time.time()
            return want(s) and all(now - s[m]["handshakes"].get(s[o]["public"], 0) < 180 for m in MACH for o in MACH if o != m)

        try:
            live.wait_until("every machine has the other two as peers and a recent handshake with each", converged, 600, every=5)
            info["peers_converged_after_seconds"] = round(time.time() - t, 1)
        except TimeoutError as e:
            info["peers_converged_after_seconds"] = None
            info["convergence_error"] = str(e)
        info["wg_after"] = wg_state()
        cluster.deploy(APPS["cli2"]()).wait_ready(timeout="300s")
        info["redeployed_after_seconds"] = round(time.time() - t, 1)
        return info

    res = run_window("W5-rotation", ["tcp"], action=rotate, pre=8, post=10, topo=topo)
    rot = res["action"]
    after = rot["wg_after"]
    RAW["wg_after_rotation"] = after
    check("rotation: the key of m2 is a new one", rot["new_public_key"] != rot["old_public_key"] and rot["new_machine_id"] != rot["old_machine_id"],
          {"old": rot["old_public_key"], "new": rot["new_public_key"], "old_id": rot["old_machine_id"], "new_id": rot["new_machine_id"]})
    check("rotation: the keys of m1 and m3 are unchanged", all(before[m]["public"] == after[m]["public"] for m in ("m1", "m3")), None)
    check("rotation: the old key of m2 is no peer of m1 or m3, the new one is", all(rot["old_public_key"] not in after[m]["peers"] and
          rot["new_public_key"] in after[m]["peers"] for m in ("m1", "m3")), {m: len(after[m]["peers"]) for m in ("m1", "m3")})
    check("rotation: m1, m2 and m3 each have both other machines as peers with a recent handshake", rot["peers_converged_after_seconds"] is not None,
          {"seconds": rot["peers_converged_after_seconds"], "error": rot.get("convergence_error")})
    topo2 = topology(cluster)
    RAW["topology_after_rotation"] = topo2
    check("after the rotation the pods of srv, cli3 and web are the ones of before (the deploy of cli2 touched nothing else), cli2 is on m2 again",
          all(topo2[n]["pod"] == topo[n]["pod"] for n in ("srv", "cli3", "web")) and topo2["cli2"]["machine"] == "m2",
          {n: (topo[n]["pod"], topo2[n]["pod"], topo2[n]["machine"]) for n in topo})
    topo = topo2
    run_window("W6-after-rotation", ["tcp", "udp", "ing"], pre=15, post=0, topo=topo)

    ref["end"] = reference("end", ltcp, ludp)
    time.sleep(3)
    ltcp.stop()
    ludp.stop()
    for c in caps.values():
        c.stop()
    say("captures A stopped:", {n: c.stats for n, c in caps.items()})
    RAW["analysis_a"] = analyse_a(caps, None, topo)
    checks_b(cluster, topo)
    RAW["checks"] = CHECKS
    RAW["environment"]["load_end"] = load()
    json.dump(RAW, open(os.path.join(OUT, "results.json"), "w"), indent=1, default=str)
    bad = [c for c in CHECKS if not c["ok"]]
    say(f"{len(CHECKS) - len(bad)} checks passed, {len(bad)} failed")
    for c in bad:
        say("FAILED:", c["name"])
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    try:
        main()
    except BaseException as e:  # keep what was measured
        say("ABORTED", type(e).__name__, e)
        cleanup()
        sh("docker", "rm", "-f", INJECTOR, check_rc=False)
        RAW["checks"] = CHECKS
        RAW["aborted"] = f"{type(e).__name__}: {e}"
        json.dump(RAW, open(os.path.join(OUT, "results.json"), "w"), indent=1, default=str)
        raise
