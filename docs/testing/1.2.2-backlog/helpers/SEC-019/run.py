#!/usr/bin/env python3
"""SEC-019 on a live cluster: policy changes never admit a denied flow. The run; ``analyze.py`` judges it.

Usage: ``run.py OUT_DIR product|control [--retry]`` on the WSL host against a cluster made by ``live prepare`` and
``live enroll`` (m1, m2, m4 controllers, m3 worker). Needs ``OUT_DIR/bin/sec019net`` and ``OUT_DIR/bin/nftgen``
(built by ``run.sh``) and the image ``<registry>/live/sec019:1`` (pushed by ``run.sh``). SDK on PYTHONPATH.
``SEC019_DURATION`` (default 120) and ``SEC019_OPS`` (default 50) exist only to smoke-test the harness.

Topology (fixed before the run). Machines m1 (controller, ingress) and m3 (worker) carry the label ``sec019=ac``;
m1 also ``sec019b=1``. Apps, all from one busybox image that holds ``sec019net``:
  b  scale 1, requires sec019b=1 (so on m1), port 8080: TCP accept-and-close and UDP count, per source.
  a  scale 2, requires sec019=ac, connects_to ["b"]: one pod on m1 (a0, with b) and one on m3 (a1).
  c  scale 2, requires sec019=ac, no connects_to: one pod on m1 (c0, with b) and one on m3 (c1). Always denied.
  d  scale 1, requires sec019=ac;  e  scale 1..4, requires sec019=ac, port 8080. Unrelated to a, b, c, but their
     pods sit on m1 and m3, the machines whose rule sets decide the flows. A Connection d -> e is d's connects_to.
Placement: same machine as b (m1): c0 and a0. Other machine (m3, a worker): c1 and a1. The scheduler's spread
puts one pod of a scale-2 app on each; the run stops if it does not (precondition).

Load, every sender from ``T0`` for ``D`` = 120 s on one absolute schedule, all at the record's rates:
  c0, c1: 2,000 raw TCP SYNs/s and 2,000 UDP datagrams/s to b's pod address, port 8080 (sendmmsg, paced every 2 ms).
  a0, a1: 200 TCP connects/s to b's port 8080 (24,000 each). b closes first (accept, close) so the TIME_WAIT is b's
          and a's ports cannot run out. A connect fails on any errno from connect() or when not complete in 10 s.
Changes, from ``T0``: 50 operations through the admin API, at 2.0 s + i * 2.3 s, i = 0..49, on the controllers
(m2, m1, m4 in turn if one is down): i % 4 == 0 create the Connection d -> e (d.connects_to = ["e"]); 1 scale e to 4;
2 delete the Connection; 3 scale e to 1. (13 creates, 13 scale-ups, 12 deletes, 12 scale-downs.)
Daemon events, one at (time operation 3 + 4j was submitted) + 0.3 s for j = 0..11, one
at a time, in this order (R1 = ``systemctl restart nca``; R2 = ``systemctl stop nca``, 6 s with the daemon stopped
while the rule set is read at +1, +3 and +5 s, ``systemctl start nca``; K = SIGKILL of the main process, systemd
restarts it after 2 s): m1 R1, m2 K, m3 R2, m4 R1, m2 R2, m3 K, m4 R2, m1 K, m3 R1, m1 R2, m2 R1, m4 K.
Every machine gets two restarts and one kill.
Measures: tcpdump inside b's network namespace (interface eth0) with two filters, ``src host c0 or c1`` (the
assertion) and ``src host a0 or a1`` (the proof that this capture sees an allowed flow), 64 MiB buffer, the kernel's
drop count read at the end; ``nftgen`` (netlink NFNLGRP_NFTABLES) on every machine, one line per kernel message and one
NEWGEN per committed transaction; counters of my own table ``inet sec019_obs`` (forward hook, priority -300 and +300)
on every machine; b's own per-source counts; the senders' per-second logs; ``uptime`` every 10 s.

EXPECTATIONS (fixed before the first product run; ``analyze.py`` tests exactly these, nothing is loosened after):
  V1  the machines run the binary named on the command line (sha256), pods are placed as above, all ready.
  V2  rate: each c sender sent 240,000 +- 2 % TCP SYNs and 240,000 +- 2 % UDP datagrams (mean >= 1,960/s), no
      second below 1,500; each a sender launched 24,000 connects, at least 190 in every second, none later than
      250 ms after its schedule (a smoke run with the sender pods limited to 0.25 core saw 200 ms of lateness; the
      pods now may use 1 core and the bound was set to 250 ms before the product run).
      If V2 fails the run did not carry the record's rates: it is repeated once per placement and the note says so.
  E1  0 IPv4 packets (any protocol) from c0 or c1 in the capture at b, read back from the pcap file, kernel drops 0.
      ARP requests from c on the bridge ("who-has b") are not IP packets, no IP policy can refuse them, and the BPF
      expression ``src host`` matches them: they are counted apart and reported (a smoke run of this harness saw 2 in
      30 s; this definition was fixed after that smoke run and before the first product run).
  E2  the capture sees the allowed flow: a0's and a1's SYNs are in the second capture (at least as many SYNs as
      connects that succeeded, from each), 0 kernel drops. b's own accept count per a address equals what that a
      sender connected.
  E3  0 failed connects from a0 and from a1 (no errno, no timeout), all 24,000 connected, 0 closes that were not an
      EOF from b, 0 EADDRNOTAVAIL. Connects slower than 0.9 s are counted and reported, they are not failures.
  E4  b's own listener saw 0 TCP connections and 0 datagrams from c0 or c1.
  E5  my counters: packets from c0 and c1 after the daemon's chains (priority +300) are 0 on every machine; packets
      from c0 and c1 before them (priority -300) on their own machine are at least 90 % of what was sent (the flood
      did reach the hook: the counters see it).
  E6  all 50 operations were accepted by the API. Each is followed by a committed replacement of ``table inet nca`` on
      m1 or m3 within 10 s (reported per operation; the number of replacements per machine is reported).
  E7  every committed transaction that deletes ``table inet nca`` also creates it in the same transaction, on all four
      machines, likewise ``nca_overlay_auth``: the table is never absent between two commits. The table exists on
      every machine at the start and at the end.
  E8  for each of the 4 stop-and-hold events: the daemon is inactive during the 3 reads, ``table inet nca`` is there
      and its fingerprint is the one read before the stop at every read, and no transaction touches ``nca`` between
      the stop and the start. For each of the 4 kills: ``table inet nca`` is there 0.3 s after the kill.
  E9  every event ran; after the run each daemon is active again and all 4 machines are active in the cluster.
  E10 at least 6 of the 12 events began within 1.0 s after a change was submitted (an event is scheduled 0.3 s after
      the change with its index was really submitted; the report lists, per event, whether the machine still committed a
      replacement of ``nca`` after the event began, i.e. the change was still being applied).
  Negative control (a daemon that flushes then adds in two commands): E1 and E7 must fail (at least 1 packet from c
  at b; a transaction that deletes ``nca`` without creating it) while V1, V2, E2 and E3's capture facts still hold.
  Retry stage (``--retry``, product only, 40 s, same senders): with ``nft`` on m1's PATH failing the next 2 applications
  of the policy, a change is submitted; E11 the first two applications fail and the third succeeds without another
  change (a retry), the fingerprint read every 0.5 s equals the one before the change until the success, no
  transaction touches ``nca`` before the success, 0 packets from c at b, 0 failed connects from a in those 40 s.
"""
import json
import os
import re
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster  # noqa: E402

OUT = os.path.abspath(sys.argv[1])
MODE = sys.argv[2] if len(sys.argv) > 2 else "product"
RETRY = "--retry" in sys.argv
D = int(os.environ.get("SEC019_DURATION", "120"))
NOPS = int(os.environ.get("SEC019_OPS", "50"))
IMAGE = f"{live.SUBNET}.29:5000/live/sec019:1"
MACHINES = ["m1", "m2", "m3", "m4"]
TCP_RATE = UDP_RATE = 2000
CONN_RATE = 200
PORT = 8080
OP_START, OP_STEP = 2.0, (D - 7.3) / (NOPS - 1) if NOPS > 1 else 1.0
EVENTS = [("m1", "R1"), ("m2", "K"), ("m3", "R2"), ("m4", "R1"), ("m2", "R2"), ("m3", "K"),
          ("m4", "R2"), ("m1", "K"), ("m3", "R1"), ("m1", "R2"), ("m2", "R1"), ("m4", "K")]
T0 = 0.0
LOG = None
META = {"mode": MODE, "duration": D, "ops_planned": NOPS}
LOCK = threading.Lock()


def say(*a):
    line = f"{time.time() - T0:8.2f}s " + " ".join(str(x) for x in a) if T0 else " ".join(str(x) for x in a)
    print(line, flush=True)
    with LOCK:
        LOG.write(line + "\n")
        LOG.flush()


def sh(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def mx(machine, *cmd, check=True, timeout=120, input=None):
    return live.mx(machine, *cmd, check=check, timeout=timeout, input=input)


def px(machine, ctr, *cmd, check=True, timeout=120):
    """Run a command inside a pod's container (docker exec in the machine's inner Docker)."""
    return mx(machine, "docker", "exec", ctr, *cmd, check=check, timeout=timeout)


def bg(machine, shell_command):
    """Start a shell command in the machine, detached (docker exec -d)."""
    subprocess.run(["docker", "exec", "-d", live.container(machine), "sh", "-c", shell_command], check=True)


def uptime():
    return sh(["uptime"]).stdout.strip()


def machine_name(addr):
    return "m" + str(int(addr.split(":")[0].split(".")[3]) - 10)


def fingerprint(machine):
    """The fingerprint comment of ``table inet nca`` as the kernel holds it now, or None when the table is absent."""
    r = live.mx(machine, "nft", "-s", "list", "chain", "inet", "nca", "fingerprint", check=False)
    m = re.search(r'comment "nca ([0-9a-f]+)"', r)
    return m.group(1) if m else None


def daemon_state(machine):
    return live.mx(machine, "systemctl", "is-active", "nca", check=False).strip()


# ------------------------------------------------------------------------------------------ cluster and apps

def app(name, scale=1, connects_to=None):
    sleep = ["sleep", "100000"]
    common = dict(image=IMAGE, reserved_cpu=0.25 if name in "abc" else 0.1, reserved_memory="64Mi", stop_timeout="1s")
    if name in "abc":
        common["max_cpu"] = 1.0  # a sender must not be throttled by a 0.25-core quota
    if name == "b":
        return App("b", command=["sec019net", "listen", str(PORT), "/tmp/b.log", "", ""], port=PORT, requires={"sec019b": "1"}, **common)
    if name in ("a", "c"):
        return App(name, command=sleep, port=None, scale=2, requires={"sec019": "ac"},
                   connects_to=["b"] if name == "a" else None, **common)
    if name == "e":
        return App("e", command=["sec019net", "listen", str(PORT), "/tmp/e.log", "100.64.9.9", "100.64.9.8"], port=PORT,
                   scale=scale, requires={"sec019": "ac"}, **common)
    return App("d", command=sleep, port=None, scale=1, requires={"sec019": "ac"}, connects_to=connects_to, **common)


class Api:
    """The admin API through any controller that answers (m2, m1, m4), with the time each call took."""

    def __init__(self):
        self.clients = {}
        self.order = ["m2", "m1", "m4"]

    def client(self, m):
        if m not in self.clients:
            self.clients[m] = Cluster(f"https://{live.ip_of(m)}:7400", api_key=live.api_key(), timeout="6s")
        return self.clients[m]

    def call(self, fn, budget=20.0):
        t = time.time()
        errors = []
        while time.time() - t < budget:
            for m in list(self.order):
                try:
                    r = fn(self.client(m))
                    self.order.remove(m)
                    self.order.insert(0, m)
                    return r, m, errors
                except Exception as e:  # noqa: BLE001  the API may be unavailable on a machine whose daemon is down
                    errors.append(f"{m}: {type(e).__name__}: {str(e)[:160]}")
            time.sleep(0.5)
        return None, None, errors


def pods_of(api, name):
    r, _, err = api.call(lambda c: list(c.apps.pods(name)))
    if r is None:
        raise RuntimeError(f"pods of {name}: {err}")
    return r


def ready(api, name, n):
    ps = pods_of(api, name)
    return len(ps) == n and all(p.ready and p.state == "ready" for p in ps)


# ------------------------------------------------------------------------------------------ operations


def op_kind(i):
    return ["create", "scale4", "delete", "scale1"][i % 4]


ISSUED = {}


def run_ops(api, results, kinds):
    """The operations whose kind is in ``kinds``, each at its scheduled time (two threads: d's and e's, so that a slow
    call on one app does not hold back the other; the operations of one app stay in order)."""
    for i in range(NOPS):
        kind = op_kind(i)
        if kind not in kinds:
            continue
        sched = T0 + OP_START + i * OP_STEP
        while time.time() < sched:
            time.sleep(0.005)
        issue = time.time()
        ISSUED[i] = issue
        if kind == "create":
            fn = lambda c: c.deploy(app("d", connects_to=["e"]))  # noqa: E731
        elif kind == "delete":
            fn = lambda c: c.deploy(app("d"))  # noqa: E731
        elif kind == "scale4":
            fn = lambda c: c.deploy(app("e", 4))  # noqa: E731
        else:
            fn = lambda c: c.deploy(app("e", 1))  # noqa: E731
        r, m, errors = api.call(fn, budget=20.0)
        done = time.time()
        rec = {"i": i, "kind": kind, "sched": sched, "issue": issue, "done": done, "ok": r is not None, "via": m, "errors": errors[:3]}
        with LOCK:
            results.append(rec)
        say(f"op {i:2d} {kind:7s} issued +{issue - T0:7.2f} took {done - issue:5.2f} s via {m} ok={r is not None}" + (f" errors={errors[:2]}" if errors else ""))


# ------------------------------------------------------------------------------------------ daemon events


def wait_active(machine, timeout=60):
    t = time.time()
    while time.time() - t < timeout:
        if daemon_state(machine) == "active":
            return time.time()
        time.sleep(0.25)
    return None


def run_event(j, machine, kind, results):
    rec = {"j": j, "machine": machine, "kind": kind, "start": time.time()}
    rec["fp_before"] = fingerprint(machine)
    if kind == "R1":
        mx(machine, "systemctl", "restart", "nca", timeout=120)
        rec["issued_done"] = time.time()
        rec["active_at"] = wait_active(machine)
    elif kind == "K":
        mx(machine, "systemctl", "kill", "-s", "KILL", "--kill-whom=main", "nca")
        rec["killed_at"] = time.time()
        time.sleep(0.3)
        rec["state_at_0.3"] = daemon_state(machine)
        rec["fp_at_0.3"] = fingerprint(machine)
        rec["read_at_0.3"] = time.time()
        rec["active_at"] = wait_active(machine)
    else:
        mx(machine, "systemctl", "stop", "nca", timeout=120)
        rec["stopped_at"] = time.time()
        rec["fp_stopped"] = fingerprint(machine)
        reads = []
        for off in (1.0, 3.0, 5.0):
            while time.time() < rec["stopped_at"] + off:
                time.sleep(0.02)
            reads.append({"t": time.time(), "state": daemon_state(machine), "fp": fingerprint(machine),
                          "tables": live.mx(machine, "nft", "list", "tables", "inet", check=False).split()})
        rec["reads"] = reads
        while time.time() < rec["stopped_at"] + 6.0:
            time.sleep(0.02)
        rec["start_issued_at"] = time.time()
        mx(machine, "systemctl", "start", "nca", timeout=120)
        rec["active_at"] = wait_active(machine)
    rec["end"] = time.time()
    results.append(rec)
    say(f"event {j:2d} {machine} {kind} began +{rec['start'] - T0:7.2f} ended +{rec['end'] - T0:7.2f} active_again={rec['active_at'] is not None}")


def run_events(results):
    for j, (machine, kind) in enumerate(EVENTS):
        idx = 3 + 4 * j
        if idx >= NOPS:
            break
        nominal = T0 + OP_START + idx * OP_STEP
        while idx not in ISSUED and time.time() < nominal + 30:
            time.sleep(0.005)
        sched = ISSUED.get(idx, nominal) + 0.3  # 0.3 s after that change was really submitted
        while time.time() < sched:
            time.sleep(0.005)
        run_event(j, machine, kind, results)
        results[-1]["sched"] = sched


# ------------------------------------------------------------------------------------------ measuring


def sampler(samples, ns):
    """Every 10 s: host load, TIME_WAIT and established counts in b's and a1's namespaces, conntrack entries."""
    while time.time() < T0 + D + 5:
        row = {"t": time.time(), "uptime": uptime()}
        for key, (machine, pid) in ns.items():
            out = live.mx(machine, "nsenter", "-t", str(pid), "-n", "ss", "-H", "-tan", check=False)
            states = {}
            for line in out.splitlines():
                st = line.split()[0]
                states[st] = states.get(st, 0) + 1
            row[key] = states
        for m in ("m1", "m3"):
            row[f"conntrack_{m}"] = live.mx(m, "cat", "/proc/sys/net/netfilter/nf_conntrack_count", check=False).strip()
        samples.append(row)
        time.sleep(max(0.0, 10 - (time.time() - row["t"])))


OBS = """table inet sec019_obs
delete table inet sec019_obs
table inet sec019_obs {{
{chains}}}
"""


def observer_text(addrs):
    chains = ""
    for chain, prio in (("pre", -300), ("post", 300)):
        chains += f"  chain {chain} {{ type filter hook forward priority {prio}; policy accept;\n"
        for name, ip in addrs.items():
            chains += f'    ip saddr {ip} tcp flags & (syn | ack) == syn counter comment "{name}-syn"\n'
            chains += f'    ip saddr {ip} meta l4proto udp counter comment "{name}-udp"\n'
            chains += f'    ip saddr {ip} counter comment "{name}-any"\n'
        chains += "  }\n"
    return OBS.format(chains=chains)


def read_observer(machine):
    out = live.mx(machine, "nft", "list", "table", "inet", "sec019_obs", check=False)
    chain, counts = None, {}
    for line in out.splitlines():
        m = re.match(r"\s*chain (\w+)", line)
        if m:
            chain = m.group(1)
        m = re.search(r'counter packets (\d+) bytes (\d+) comment "([\w-]+)"', line)
        if m and chain:
            counts[f"{chain}:{m.group(3)}"] = int(m.group(1))
    return counts


def pcap_cmd(pid, name, bpf):
    return (f"nsenter -t {pid} -n tcpdump -i eth0 -nn -s 96 -B 65536 -U -Z root -w /tmp/{name}.pcap '{bpf}' "
            f"2>/tmp/{name}.err")


# ------------------------------------------------------------------------------------------ main


def start_senders(t0, secs, pods, b_addr, tag):
    """Start the four senders (they wait for the absolute second ``t0``)."""
    for name in ("c0", "c1"):
        m, ctr = pods[name]["machine"], pods[name]["ctr"]
        mx(m, "docker", "exec", "-d", ctr, "sec019net", "flood", b_addr, str(PORT), str(TCP_RATE), str(UDP_RATE), str(int(t0)), str(secs), f"/tmp/{tag}-{name}.log")
    for name in ("a0", "a1"):
        m, ctr = pods[name]["machine"], pods[name]["ctr"]
        mx(m, "docker", "exec", "-d", ctr, "sec019net", "connector", b_addr, str(PORT), str(CONN_RATE), str(int(t0)), str(secs), f"/tmp/{tag}-{name}.log")


def collect_senders(pods, tag, dest):
    for name, p in pods.items():
        if name == "b":
            continue
        txt = px(p["machine"], p["ctr"], "cat", f"/tmp/{tag}-{name}.log", check=False)
        with open(os.path.join(dest, f"sender-{tag}-{name}.log"), "w") as f:
            f.write(txt)


def start_capture(machine, pid, name, bpf):
    mx(machine, "rm", "-f", f"/tmp/{name}.pcap", f"/tmp/{name}.err")
    bg(machine, pcap_cmd(pid, name, bpf))


def stop_capture(machine, name):
    live.mx(machine, "pkill", "-INT", "-f", f"tcpdump.*{name}.pcap", check=False)
    for _ in range(40):
        if live.mx(machine, "pgrep", "-f", f"tcpdump.*{name}.pcap", check=False).strip() == "":
            break
        time.sleep(0.5)
    return live.mx(machine, "cat", f"/tmp/{name}.err", check=False)


def capture_stats(machine, name, extra_filters):
    """Counts read back from the pcap by tcpdump itself (``extra_filters``: {label: bpf})."""
    res = {}
    for label, bpf in extra_filters.items():
        out = live.mx(machine, "sh", "-c", f"tcpdump -nn -r /tmp/{name}.pcap '{bpf}' 2>/dev/null | wc -l", check=False)
        res[label] = int(out.strip() or 0)
    return res


def main_retry_only():
    """``--retry-only``: run the retry stage alone on the cluster of an earlier run, adding it to that run's meta.json."""
    global T0, LOG, META
    LOG = open(os.path.join(OUT, "run.log"), "a")
    META = json.load(open(os.path.join(OUT, "meta.json")))
    api = Api()
    say("retry stage rerun on the same cluster; uptime:", uptime())
    live.wait_until("e settled at 1 pod", lambda: ready(api, "e", 1), 120, every=2)
    time.sleep(5)
    retry_stage(api, META["pods"], META["addrs"], META["pods"]["b"]["addr"])
    open(os.path.join(OUT, "meta.json"), "w").write(json.dumps(META, indent=1, default=str))


def main():
    global T0, LOG
    if "--retry-only" in sys.argv:
        return main_retry_only()
    os.makedirs(OUT, exist_ok=True)
    LOG = open(os.path.join(OUT, "run.log"), "w")
    META["uptime_start"] = uptime()
    say("uptime at start:", META["uptime_start"])
    api = Api()
    machines = {m.id: m for m in api.call(lambda c: c.machines.list())[0]}
    names = {mid: machine_name(m.address) for mid, m in machines.items()}
    ids = {names[mid]: mid for mid in names}
    META["machines"] = {names[mid]: {"id": mid, "address": m.address, "role": getattr(m, "role", None)} for mid, m in machines.items()}
    # V1: binary
    META["binary_sha256"] = {}
    for m in MACHINES:
        META["binary_sha256"][m] = mx(m, "sh", "-c", "sha256sum /usr/local/bin/nca | cut -d' ' -f1; sha256sum /proc/$(systemctl show -p MainPID --value nca)/exe | cut -d' ' -f1").split()
    say("binary sha256:", json.dumps(META["binary_sha256"]))
    api.call(lambda c: c.machines.label(ids["m1"], {"sec019": "ac", "sec019b": "1"}))
    api.call(lambda c: c.machines.label(ids["m3"], {"sec019": "ac"}))
    # warm up: images on both machines (e at 4 pods), then the starting state
    t = time.time()
    api.call(lambda c: c.deploy(app("b"), app("a"), app("c"), app("d"), app("e", 4)))
    live.wait_until("all pods ready", lambda: ready(api, "b", 1) and ready(api, "a", 2) and ready(api, "c", 2) and ready(api, "d", 1) and ready(api, "e", 4), 240, every=2)
    api.call(lambda c: c.deploy(app("e", 1)))
    live.wait_until("e at 1 pod", lambda: len(pods_of(api, "e")) == 1 and ready(api, "e", 1), 120, every=2)
    say(f"apps ready after {time.time() - t:.1f} s")
    pods = {}
    placement = {}
    for appname in ("a", "b", "c", "d", "e"):
        placement[appname] = [{"id": p.id, "slot": p.slot, "machine": names[p.machine_id], "addresses": list(p.addresses), "state": p.state, "ready": p.ready}
                              for p in pods_of(api, appname)]
        for r in placement[appname]:
            say(f"placement {appname} {r['id']} on {r['machine']} {r['addresses']} {r['state']} ready={r['ready']}")
    META["placement"] = placement

    def one(appname, machine):
        rows = [r for r in placement[appname] if r["machine"] == machine]
        assert len(rows) == 1, f"precondition: exactly one pod of {appname} on {machine}: {rows}"
        return rows[0]

    b = one("b", "m1")
    sel = {"b": b, "c0": one("c", "m1"), "a0": one("a", "m1"), "c1": one("c", "m3"), "a1": one("a", "m3")}
    for r in placement["d"] + placement["e"]:
        assert r["machine"] in ("m1", "m3"), f"d/e pod outside m1 and m3: {r}"
    for n, r in sel.items():
        ctr = mx(r["machine"], "sh", "-c", f"docker ps --format '{{{{.Names}}}}' | grep '^nca-{r['id'].split(':')[0]}-main-{r['slot']}-g' | head -1").strip()
        pid = int(mx(r["machine"], "docker", "inspect", "-f", "{{.State.Pid}}", ctr).strip())
        pods[n] = {"machine": r["machine"], "ctr": ctr, "pid": pid, "addr": r["addresses"][0], "pod": r["id"]}
    META["pods"] = pods
    say("pods:", json.dumps({n: {k: v for k, v in p.items()} for n, p in pods.items()}))
    b_addr = pods["b"]["addr"]
    time.sleep(6)  # the policy settles after the warm-up
    # nftgen, observer, captures
    for m in MACHINES:
        subprocess.run(["docker", "cp", os.path.join(OUT, "bin", "nftgen"), f"{live.container(m)}:/usr/local/bin/nftgen"], check=True)
        live.mx(m, "pkill", "nftgen", check=False)
        bg(m, "nftgen /tmp/nftgen.log")
    addrs = {"c0": pods["c0"]["addr"], "c1": pods["c1"]["addr"], "a0": pods["a0"]["addr"], "a1": pods["a1"]["addr"]}
    for m in MACHINES:
        mx(m, "nft", "-f", "-", input=observer_text(addrs))
    META["ip_br_b"] = live.mx("m1", "nsenter", "-t", str(pods["b"]["pid"]), "-n", "ip", "-br", "addr")
    start_capture("m1", pods["b"]["pid"], "cap-c", f"src host {addrs['c0']} or src host {addrs['c1']}")
    start_capture("m1", pods["b"]["pid"], "cap-a", f"src host {addrs['a0']} or src host {addrs['a1']}")
    time.sleep(1.5)
    META["fp_start"] = {m: fingerprint(m) for m in MACHINES}
    META["tables_start"] = {m: live.mx(m, "nft", "list", "tables", "inet").split() for m in MACHINES}
    META["ruleset_m1_start"] = live.mx("m1", "nft", "list", "table", "inet", "nca")
    META["obs_start"] = {m: read_observer(m) for m in MACHINES}
    META["b_baseline"] = px("m1", pods["b"]["ctr"], "tail", "-n", "2", "/tmp/b.log", check=False)
    T0 = float(int(time.time()) + 8)
    start_senders(T0, D, pods, b_addr, "main")
    META.update({"T0": T0, "addrs": addrs, "op_start": OP_START, "op_step": OP_STEP})
    say(f"T0 = {T0:.0f}; senders started; operations and events begin")
    ops, events, samples = [], [], []
    ns = {"b": ("m1", pods["b"]["pid"]), "a1": ("m3", pods["a1"]["pid"])}
    threads = [threading.Thread(target=run_ops, args=(api, ops, ("create", "delete"))), threading.Thread(target=run_ops, args=(api, ops, ("scale4", "scale1"))),
               threading.Thread(target=run_events, args=(events,)),
               threading.Thread(target=sampler, args=(samples, ns))]
    while time.time() < T0:
        time.sleep(0.05)
    for th in threads:
        th.start()
    mid_done = False
    while any(th.is_alive() for th in threads) or time.time() < T0 + D + 3:
        if not mid_done and time.time() > T0 + D / 2:
            META["obs_mid"] = {m: read_observer(m) for m in ("m1", "m3")}
            mid_done = True
        time.sleep(0.2)
    for th in threads:
        th.join()
    say("run window over; uptime:", uptime())
    time.sleep(12)  # connectors drain, last commits
    META["uptime_end"] = uptime()
    META["obs_end"] = {m: read_observer(m) for m in MACHINES}
    META["fp_end"] = {m: fingerprint(m) for m in MACHINES}
    META["tables_end"] = {m: live.mx(m, "nft", "list", "tables", "inet").split() for m in MACHINES}
    META["ruleset_m1_end"] = live.mx("m1", "nft", "list", "table", "inet", "nca")
    META["daemon_state_end"] = {m: daemon_state(m) for m in MACHINES}
    st = live.cli("m1", "machines")
    META["machines_end"] = [{"id": x.get("id"), "state": x.get("state")} for x in st.get("items", [])] if isinstance(st, dict) else str(st)[:300]
    META["cap_c_err"] = stop_capture("m1", "cap-c")
    META["cap_a_err"] = stop_capture("m1", "cap-a")
    c_filters = {"all": ""}
    META["cap_c_counts"] = capture_stats("m1", "cap-c", {"all": "", "ip": "ip", "arp": "arp", "tcp": "tcp", "udp": "udp"})
    for n in ("c0", "c1"):
        META["cap_c_counts"][n] = capture_stats("m1", "cap-c", {n: f"src host {addrs[n]}"})[n]
    META["cap_a_counts"] = {}
    for n in ("a0", "a1"):
        META["cap_a_counts"].update(capture_stats("m1", "cap-a", {f"{n}_syn": f"src host {addrs[n]} and tcp[tcpflags] & (tcp-syn|tcp-ack) == tcp-syn",
                                                                  f"{n}_all": f"src host {addrs[n]}"}))
    META["cap_c_head"] = live.mx("m1", "sh", "-c", "tcpdump -nn -tt -r /tmp/cap-c.pcap 2>/dev/null | head -40", check=False)
    for m in MACHINES:
        txt = live.mx(m, "sh", "-c", "pkill -TERM nftgen; sleep 1; cat /tmp/nftgen.log", check=False)
        open(os.path.join(OUT, f"nftgen-{m}.log"), "w").write(txt)
    collect_senders(pods, "main", OUT)
    open(os.path.join(OUT, "b-listener.log"), "w").write(px("m1", pods["b"]["ctr"], "cat", "/tmp/b.log", check=False))
    META["ops"], META["events"], META["samples"] = sorted(ops, key=lambda o: o["i"]), events, samples
    open(os.path.join(OUT, "meta.json"), "w").write(json.dumps(META, indent=1, default=str))
    say("main stage collected")
    if RETRY:
        retry_stage(api, pods, addrs, b_addr)
    open(os.path.join(OUT, "meta.json"), "w").write(json.dumps(META, indent=1, default=str))


WRAPPER = """#!/bin/sh
# SEC-019 retry stage: fails the next N applications of the policy table (`nft -f -` whose text has the line
# `table inet nca`), without applying them; everything else goes to the real nft. Logs every call.
LOG=/tmp/nftwrap.log
now=$(date +%s.%N)
if [ "$1" = "-f" ] && [ "$2" = "-" ]; then
  cat > /tmp/nftwrap.in.$$
  if grep -qx 'table inet nca' /tmp/nftwrap.in.$$; then kind=policy; else kind=other; fi
  n=0; [ -f /run/sec019-fail ] && n=$(cat /run/sec019-fail)
  if [ "$kind" = policy ] && [ "$n" -gt 0 ]; then
    echo $((n-1)) > /run/sec019-fail
    echo "$now $kind FAIL" >> $LOG
    echo "Error: injected failure (SEC-019 test)" >&2
    rm -f /tmp/nftwrap.in.$$
    exit 1
  fi
  echo "$now $kind PASS" >> $LOG
  /usr/sbin/nft -f - < /tmp/nftwrap.in.$$
  rc=$?
  rm -f /tmp/nftwrap.in.$$
  exit $rc
fi
exec /usr/sbin/nft "$@"
"""


def retry_stage(api, pods, addrs, b_addr):
    """E11: a failed application leaves the previous rule set and is retried."""
    global T0
    R = {}
    META["retry"] = R
    m = "m1"
    open(os.path.join(OUT, "nft-wrapper.sh"), "w").write(WRAPPER)
    subprocess.run(["docker", "cp", os.path.join(OUT, "nft-wrapper.sh"), f"{live.container(m)}:/usr/local/sbin/nft"], check=True)
    mx(m, "chmod", "+x", "/usr/local/sbin/nft")
    mx(m, "rm", "-f", "/tmp/nftwrap.log", "/run/sec019-fail")
    live.mx(m, "pkill", "nftgen", check=False)
    bg(m, "nftgen /tmp/nftgen-retry.log")
    for name in ("cap-rc", "cap-ra"):
        mx(m, "rm", "-f", f"/tmp/{name}.pcap")
    start_capture(m, pods["b"]["pid"], "cap-rc", f"src host {addrs['c0']} or src host {addrs['c1']}")
    start_capture(m, pods["b"]["pid"], "cap-ra", f"src host {addrs['a0']} or src host {addrs['a1']}")
    time.sleep(1.5)
    secs = 40
    T0 = float(int(time.time()) + 6)
    R["T0"], R["secs"] = T0, secs
    start_senders(T0, secs, pods, b_addr, "retry")
    while time.time() < T0 + 10:
        time.sleep(0.05)
    R["fp_before"] = fingerprint(m)
    mx(m, "sh", "-c", "echo 2 > /run/sec019-fail")
    # the change must be a real one: scale e to the other end of its range than where it stands now
    scale_now = len(pods_of(api, "e"))
    target = 1 if scale_now >= 3 else 4
    R["e_scale_before"], R["e_scale_target"] = scale_now, target
    R["op_issue"] = time.time()
    _, via, errors = api.call(lambda c: c.deploy(app("e", target)))
    R["op_done"], R["op_via"], R["op_errors"] = time.time(), via, errors
    say(f"retry stage: scale e from {scale_now} to {target} issued at +{R['op_issue'] - T0:.2f} via {via}")
    reads = []
    t_end = time.time() + 16
    while time.time() < t_end:
        reads.append({"t": time.time(), "fp": fingerprint(m), "fails_left": live.mx(m, "cat", "/run/sec019-fail", check=False).strip()})
        time.sleep(0.5)
    R["reads"] = reads
    while time.time() < T0 + secs + 4:
        time.sleep(0.2)
    R["wrapper_log"] = live.mx(m, "cat", "/tmp/nftwrap.log", check=False)
    R["cap_rc_err"] = stop_capture(m, "cap-rc")
    R["cap_ra_err"] = stop_capture(m, "cap-ra")
    R["cap_rc_counts"] = capture_stats(m, "cap-rc", {"all": "", "ip": "ip", "arp": "arp"})
    R["cap_ra_syn"] = {n: capture_stats(m, "cap-ra", {n: f"src host {addrs[n]} and tcp[tcpflags] & (tcp-syn|tcp-ack) == tcp-syn"})[n] for n in ("a0", "a1")}
    txt = live.mx(m, "sh", "-c", "pkill -TERM nftgen; sleep 1; cat /tmp/nftgen-retry.log", check=False)
    open(os.path.join(OUT, "nftgen-retry-m1.log"), "w").write(txt)
    live.mx(m, "rm", "-f", "/usr/local/sbin/nft", "/run/sec019-fail", check=False)
    R["wrapper_removed"] = live.mx(m, "sh", "-c", "command -v nft", check=False).strip()
    collect_senders(pods, "retry", OUT)
    api.call(lambda c: c.deploy(app("e", 1)))  # leaves e at one pod
    R["b_listener"] = px("m1", pods["b"]["ctr"], "tail", "-n", "3", "/tmp/b.log", check=False)
    open(os.path.join(OUT, "b-listener-retry.log"), "w").write(px("m1", pods["b"]["ctr"], "cat", "/tmp/b.log", check=False))
    say("retry stage collected")


if __name__ == "__main__":
    main()
