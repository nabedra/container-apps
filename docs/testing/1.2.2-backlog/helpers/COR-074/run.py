#!/usr/bin/env python3
"""COR-074 on a live cluster: the app name answers exactly the ready pods.

Runs on the WSL host against a cluster made by ``~/nca123/bin/live`` (see run.sh). It deploys app ``web``
(busybox httpd; ``?probe=ready`` answers from a flag a control request sets, ``?probe=live`` always 200)
and a querier app ``qry`` (3 pods, python:3.11-alpine, ``qry.py``) that asks ``web.internal`` every 200 ms
from the pod's own resolver. While the queries run it polls ``apps.pods`` of ``web`` from the leader
(truth: when a pod's readiness or release was committed), watches ``pod.*``/``app.*`` events, and captures
port 53 on every machine. Sequence: 3 ready; one toggled not ready (slot 2); scale to 5; scale to 2;
the remaining pods toggled not ready. It writes ``$OUT/raw.json`` and the logs; ``analyze.py`` judges.

Usage: run.py OUT_DIR   (needs PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX)
The admin key is read by live.py and never printed.
"""
import base64
import dataclasses
import datetime
import json
import os
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster  # noqa: E402

OUT = sys.argv[1]
MACHINES = ["m1", "m2", "m3", "m4"]
REGISTRY = f"{live.SUBNET}.29:5000"
IMG_WEB = f"{REGISTRY}/live/busybox:stable"
IMG_QRY = f"{REGISTRY}/live/python:alpine"
HOLD = float(os.environ.get("COR074_HOLD", "40"))  # seconds evaluated after the 5 s excluded window of the last change in a phase
POLLER = None
RAW = {"marks": {}, "uptime": {}, "toggles": [], "events": [], "snapshots": {}, "probe_logs": {}, "notes": []}
T0 = time.time()


def say(text):
    print(f"[{time.time() - T0:7.1f}s] {text}", flush=True)


def mid(m):
    return f"{int(m[1:]):016d}"


def machine_of(pod):
    return "m" + str(int(pod.machine_id))


def jdefault(v):
    if isinstance(v, (datetime.datetime, datetime.date)):
        return v.isoformat()
    return str(v)


def save():
    with open(os.path.join(OUT, "raw.json"), "w") as f:
        json.dump(RAW, f, indent=1, sort_keys=True, default=jdefault)


def uptime(tag):
    out = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
    RAW["uptime"][tag] = {"t": time.time(), "uptime": out}
    say(f"uptime {tag}: {out}")


def mark(name, **extra):
    RAW["marks"][name] = {"t": time.time(), **extra}
    say(f"mark {name} {json.dumps(extra, default=jdefault)[:200]}")
    uptime(name)
    save()


# The web test image: busybox httpd and one CGI script. `?probe=live` answers from /tmp/live (default
# 200), any other probe from /tmp/ready (default 200). `?ctl=ready:<code>` is the control endpoint: it
# sets the code the next readiness probes get. Every request is appended to /tmp/probe.log.
SCRIPT = r'''#!/bin/sh
q="$QUERY_STRING"
case "$q" in
  *ctl=ready:*) v="${q#*ctl=ready:}"; echo "$v" > /tmp/ready; c=200;;
  *probe=live*) c=$(cat /tmp/live 2>/dev/null); [ -n "$c" ] || c=200;;
  *) c=$(cat /tmp/ready 2>/dev/null); [ -n "$c" ] || c=200;;
esac
echo "$(date +%s) $q $c" >> /tmp/probe.log
printf "Status: %s X\r\n" "$c"
printf "Content-Type: text/plain\r\n\r\nok\r\n"'''


def web_command():
    b64 = base64.b64encode((SCRIPT + "\n").encode()).decode()
    return ["sh", "-c", f"mkdir -p /www/cgi-bin; echo {b64} | base64 -d > /www/cgi-bin/h; chmod +x /www/cgi-bin/h; "
                        f"echo up > /www/index.html; exec httpd -f -p 8080 -h /www"]


def qry_command():
    b64 = base64.b64encode(open(os.path.join(HERE, "qry.py"), "rb").read()).decode()
    return ["sh", "-c", f"echo {b64} | base64 -d > /q.py; exec python3 -u /q.py"]


def web(scale):
    return App("web", image=IMG_WEB, port=8080, health="/cgi-bin/h", scale=scale, command=web_command(),
               reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="1s")


def qry():
    # connects_to: a machine's view lists the endpoints of the apps its pods host or declare as targets
    # (daemon/src/types.rs View.endpoints), and the querier must resolve web.internal on a machine with no web pod
    return App("qry", image=IMG_QRY, port=None, scale=3, command=qry_command(), connects_to=["web"],
               reserved_cpu=0.1, reserved_memory="64Mi", stop_timeout="1s")


def cluster_at(m):
    return Cluster(f"https://{live.ip_of(m)}:7400", api_key=live.api_key())


class Poller(threading.Thread):
    """Reads apps.pods('web') from the leader as fast as it answers (50 ms pause) and logs each read."""

    def __init__(self, m):
        super().__init__(daemon=True)
        self.cluster = cluster_at(m)
        self.polls = []   # (t_before, t_after, signature index)
        self.sigs = []
        self.index = {}
        self.errors = []
        self.latest = []
        self.last_listed_change_hi = time.time()
        self.listed = None
        self.stop = threading.Event()

    def run(self):
        while not self.stop.is_set():
            t0 = time.time()
            try:
                pods = self.cluster.apps.pods("web")
            except Exception as e:
                self.errors.append((t0, time.time(), type(e).__name__ + ": " + str(e)[:200]))
                time.sleep(0.2)
                continue
            t1 = time.time()
            sig = tuple(sorted((p.id, p.slot, p.machine_id, p.generation, p.state, bool(p.ready),
                                tuple(p.addresses), p.message) for p in pods))
            i = self.index.get(sig)
            if i is None:
                i = self.index[sig] = len(self.sigs)
                self.sigs.append(sig)
            self.polls.append((t0, t1, i))
            self.latest = pods
            listed = frozenset(p.id for p in pods if p.ready and p.state == "ready")
            if listed != self.listed:
                self.listed = listed
                self.last_listed_change_hi = t1
            time.sleep(max(0.0, 0.05 - (t1 - t0)))

    def dump(self):
        return {"polls": [list(p) for p in self.polls],
                "sigs": [[list(row) for row in sig] for sig in self.sigs],
                "sig_fields": ["id", "slot", "machine_id", "generation", "state", "ready", "addresses", "message"],
                "errors": self.errors}


class Events(threading.Thread):
    def __init__(self, m):
        super().__init__(daemon=True)
        self.cluster = cluster_at(m)
        self.watch = self.cluster.watch(events=["pod.*", "app.*"])

    def run(self):
        try:
            for e in self.watch:
                RAW["events"].append({"recv": time.time(), "cursor": e.cursor, "type": e.type,
                                      "ts": e.timestamp.timestamp(), "app_id": e.app_id,
                                      "machine_id": e.machine_id, "data": e.data})
        except Exception as ex:  # closed at the end
            RAW["notes"].append(f"events ended: {type(ex).__name__}")

    def close(self):
        try:
            self.watch.close()
        except Exception:
            pass


def web_container(pod):
    m = machine_of(pod)
    alloc_at = pod.id.rsplit(":", 1)[1]
    out = live.mx(m, "docker", "ps", "-q", "--filter", f"label=nca.alloc=web/main/{pod.slot}",
                  "--filter", f"label=nca.allocated_at={alloc_at}").split()
    if len(out) != 1:
        raise RuntimeError(f"{pod.id}: {len(out)} containers on {m}")
    return m, out[0]


def toggle(pod, code):
    """The control endpoint of the pod, called from inside the pod: readiness answers `code` from now on."""
    m, cid = web_container(pod)
    t0 = time.time()
    live.mx(m, "docker", "exec", cid, "wget", "-qO-", f"http://127.0.0.1:8080/cgi-bin/h?ctl=ready:{code}")
    t1 = time.time()
    RAW["toggles"].append({"pod": pod.id, "slot": pod.slot, "machine": m, "container": cid[:12], "code": code,
                           "t_before": t0, "t_after": t1})
    say(f"toggled {pod.id} on {m} to {code}")


def inspect_web():
    out = {}
    for m in MACHINES:
        ids = live.mx(m, "docker", "ps", "-q", "--no-trunc", "--filter", "label=nca.alloc").split()
        rows = []
        if ids:
            for c in json.loads(live.mx(m, "docker", "inspect", *ids)):
                alloc = c["Config"].get("Labels", {}).get("nca.alloc", "")
                if alloc.startswith("web/"):
                    rows.append({"id": c["Id"][:12], "alloc": alloc, "allocated_at": c["Config"]["Labels"].get("nca.allocated_at"),
                                 "state": c["State"]["Status"], "started_at": c["State"]["StartedAt"],
                                 "restart_count": c["RestartCount"], "pid": c["State"]["Pid"]})
        out[m] = rows
    return out


def snapshot(tag):
    RAW["snapshots"][tag] = {"t": time.time(), "containers": inspect_web()}
    logs = {}
    for m, rows in RAW["snapshots"][tag]["containers"].items():
        for r in rows:
            logs[f"{m}/{r['alloc']}@{r['allocated_at']}"] = live.mx(m, "docker", "exec", r["id"], "cat", "/tmp/probe.log", check=False)
    RAW["probe_logs"][tag] = logs
    save()


def containers_of(prefix):
    out = {}
    for m in MACHINES:
        for cid in live.mx(m, "docker", "ps", "-q", "--filter", "label=nca.alloc").split():
            alloc = live.mx(m, "docker", "inspect", "-f", '{{index .Config.Labels "nca.alloc"}}', cid).strip()
            if alloc.startswith(prefix):
                out[alloc] = (m, cid)
    return out


def stable_for(poller, seconds, timeout=300):
    """Wait until the set of listed pods has not changed for `seconds` (poll-visible)."""
    t_end = time.time() + timeout
    while time.time() < t_end:
        if time.time() - poller.last_listed_change_hi >= seconds:
            return
        time.sleep(1)
    raise TimeoutError("listed set kept changing")


def wait_for(description, predicate, timeout):
    live.wait_until(description, predicate, timeout, every=1)


def listed(poller):
    return [p for p in poller.latest if p.ready and p.state == "ready"]


def main():
    os.makedirs(OUT, exist_ok=True)
    leader = "m" + str(int(live.cli("m1", "cluster", "status")["leader_id"]))
    RAW["meta"] = {"prefix": live.PREFIX, "leader": leader, "images": [IMG_WEB, IMG_QRY], "nca_bin": os.environ.get("NCA_BIN", ""),
                   "loadavg": open("/proc/loadavg").read().strip(), "hold_s": HOLD}
    say(f"leader {leader}")
    cluster = cluster_at("m2")
    uptime("start")

    # packet capture on every machine for the whole run: port 53, and every packet to the machine's own upstream
    # resolver (its /etc/resolv.conf nameserver), on any port, because Docker's embedded resolver at 127.0.0.11
    # is reached on a translated port
    RAW["machine_resolv_conf"] = {m: live.mx(m, "cat", "/etc/resolv.conf") for m in MACHINES}
    RAW["upstreams"] = {m: [l.split()[1] for l in t.splitlines() if l.startswith("nameserver")] for m, t in RAW["machine_resolv_conf"].items()}
    for m in MACHINES:
        flt = " or ".join(["port 53"] + [f"host {ns}" for ns in RAW["upstreams"][m]])
        live.mx(m, "sh", "-c", f"rm -f /tmp/dns.pcap; (tcpdump -i any -nn -tt -U -w /tmp/dns.pcap '{flt}' >/tmp/tcpdump.err 2>&1 &) ; sleep 0.5")
        RAW.setdefault("capture_filter", {})[m] = flt
    RAW["marks"]["capture_started"] = {"t": time.time()}

    web_deploy = cluster.deploy(web(3))
    global POLLER
    poller = POLLER = Poller(leader)
    events = Events(leader)
    poller.start()
    events.start()
    web_deploy.wait_ready(timeout="180s")
    wait_for("3 web pods listed", lambda: len(listed(poller)) == 3, 60)
    say("web ready x3")
    snapshot("web-ready")

    cluster.deploy(web(3), qry()).wait_ready(timeout="300s")
    pods = cluster.apps.pods("qry")
    machines = sorted(machine_of(p) for p in pods)
    RAW["qry_machines"] = machines
    say(f"qry pods on {machines}")
    if len(set(machines)) != 3:
        RAW["notes"].append(f"queriers not one per machine: {machines}")
        raise RuntimeError(f"queriers not one per machine: {machines}")
    qc = containers_of("qry/")
    RAW["qry_containers"] = {k: list(v) for k, v in qc.items()}

    def qlines(c):
        m, cid = c
        return int(live.mx(m, "docker", "exec", cid, "sh", "-c", "wc -l < /tmp/q.jsonl", check=False).strip() or 0)

    wait_for("queriers logging", lambda: all(qlines(c) >= 15 for c in qc.values()), 120)
    RAW["pod_resolv_conf"] = {k: live.mx(m, "docker", "exec", cid, "cat", "/etc/resolv.conf") for k, (m, cid) in qc.items()}
    stable_for(poller, 10)
    mark("p1", ready=len(listed(poller)))
    time.sleep(HOLD)

    # p2: one pod (slot 2) toggled not ready
    snapshot("p1-end")
    victim = next(p for p in poller.latest if p.slot == 2)
    mark("p2", toggled=victim.id)
    toggle(victim, 503)
    wait_for("slot 2 not ready", lambda: any(p.slot == 2 and not p.ready for p in poller.latest) and len(listed(poller)) == 2, 120)
    stable_for(poller, 5 + HOLD)

    # p3: scale to 5
    snapshot("p2-end")
    mark("p3", action="scale to 5")
    cluster.deploy(web(5), qry())
    wait_for("5 pods, 4 listed", lambda: len(poller.latest) == 5 and len(listed(poller)) == 4, 300)
    stable_for(poller, 5 + HOLD)

    # p4: scale to 2
    snapshot("p3-end")
    mark("p4", action="scale to 2")
    cluster.deploy(web(2), qry())
    wait_for("slots 0 and 1 listed, no other pod listed",
             lambda: sorted(p.slot for p in listed(poller)) == [0, 1], 300)
    stable_for(poller, 5 + HOLD)

    # p5: every remaining pod toggled not ready
    snapshot("p4-end")
    rest = listed(poller)
    mark("p5", toggled=[p.id for p in rest], pods_read=[(p.id, p.state, p.ready) for p in poller.latest])
    for p in rest:
        toggle(p, 503)
    wait_for("no pod listed", lambda: len(listed(poller)) == 0, 120)
    stable_for(poller, 5 + HOLD)
    snapshot("p5-end")
    mark("end", states=[(p.id, p.state, p.ready) for p in poller.latest])

    # positive control for the capture: a name outside .internal from one querier pod is forwarded
    m0, cid0 = list(qc.values())[0]
    ns = RAW["pod_resolv_conf"][list(qc)[0]].split("nameserver")[1].split()[0]
    probe = ("import socket,struct,time\n"
             "ns='NS'\n"
             "q=struct.pack('>HHHHHH',4242,0x0100,1,0,0,0)+b'\\x0bfwd-control\\x07example\\x07invalid\\x00'+struct.pack('>HH',1,1)\n"
             "s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM)\n"
             "s.settimeout(6)\n"
             "t=time.time()\n"
             "s.sendto(q,(ns,53))\n"
             "try:\n"
             "    r=s.recv(4096)\n"
             "    print('answer rcode',r[3]&15,'sent at',t,'after',round(time.time()-t,3))\n"
             "except Exception as e:\n"
             "    print('no answer',type(e).__name__,'sent at',t)\n").replace("NS", ns)
    RAW["forward_control"] = {"container": cid0[:12], "machine": m0, "out": live.mx(m0, "docker", "exec", cid0, "python3", "-c", probe, check=False).strip()}
    say(f"forward control: {RAW['forward_control']['out']}")
    time.sleep(1)

    # stop and collect
    RAW["marks"]["collect"] = {"t": time.time()}
    for k, (m, cid) in qc.items():
        data = live.mx(m, "docker", "exec", cid, "cat", "/tmp/q.jsonl", timeout=300)
        name = k.replace("/", "_") + "_" + m + ".jsonl"
        with open(os.path.join(OUT, name), "w") as f:
            f.write(data)
        say(f"{name}: {data.count(chr(10))} lines")
    for m in MACHINES:
        live.mx(m, "pkill", "tcpdump", check=False)
    time.sleep(1)
    for m in MACHINES:
        txt = live.mx(m, "tcpdump", "-nn", "-tt", "-r", "/tmp/dns.pcap", check=False, timeout=120)
        with open(os.path.join(OUT, f"dns-{m}.txt"), "w") as f:
            f.write(txt)
        say(f"capture {m}: {txt.count(chr(10))} packets")
        RAW.setdefault("bridge_addrs", {})[m] = live.mx(m, "ip", "-4", "-o", "addr", check=False)
        up = RAW["upstreams"][m]
        if up:
            txt = live.mx(m, "tcpdump", "-nn", "-tt", "-A", "-r", "/tmp/dns.pcap", "dst", "host", up[0], check=False, timeout=120)
            with open(os.path.join(OUT, f"upstream-{m}.txt"), "w", errors="replace") as f:
                f.write(txt)
    poller.stop.set()
    events.close()
    time.sleep(0.5)
    RAW["poll"] = poller.dump()
    uptime("collected")
    save()


if __name__ == "__main__":
    try:
        main()
    except BaseException as e:
        RAW["notes"].append(f"FAILED {type(e).__name__}: {e}")
        if POLLER is not None and "poll" not in RAW:
            POLLER.stop.set()
            RAW["poll"] = POLLER.dump()
        save()
        raise
