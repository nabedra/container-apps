#!/usr/bin/env python3
"""IDM-009 on a live cluster of four Docker machines: what the machine reconciler does over a view that does not change.

Collects raw data only (analyse.py judges it). Usage: run.py OUT_DIR   with LIVE_PREFIX, LIVE_SUBNET_PREFIX,
LIVE_CLONE, NCA_BIN set (run.sh does it) and PYTHONPATH=<clone>/sdk/python/src. Needs sudo for bpftrace. The
admin key is read by the SDK and never printed or written.

Timeline: set `machine_reconcile_interval` to 2 s in /etc/nca/config.json of every machine and restart the daemon;
turn dockerd's debug log on; push the backend image; deploy `web` (3 pods, route idm9-web.test) and `api` (3 pods,
route idm9-api.test); wait for 6 ready pods and for QUIET seconds more. Then, with nothing deployed, changed or
asked of the cluster, one window of W seconds [T0, T1]:

  * on every machine: `docker events` (type container and image), a bpftrace of the daemon's planner, its status
    sender, its proxy loads and its peer calls, `nft monitor`, `ip monitor`, and dockerd's request log read after;
  * on the ingress machines m1 and m2: the proxy's configuration from its admin endpoint every 5 s, and Caddy's log;
  * one client connection through the route idm9-web.test on m2 that stays open from before T0 to after T1, a line
    sent every second, echoed by the pod, and a line pushed by the pod every second.

Then (product only) one container of `web` is killed with `docker kill`, to show the restart of an exited container.
"""
import base64
import bisect
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster, Route  # noqa: E402

OUT = os.path.abspath(sys.argv[1])
os.makedirs(OUT, exist_ok=True)
MODE = os.environ.get("IDM009_MODE", "product")
MS = ["m1", "m2", "m3", "m4"]
INGRESS = ["m1", "m2"]
INTERVAL_S = 2
W = int(os.environ.get("IDM009_W", 130))          # window, seconds (the judged run uses 130)
PRE = 14         # observers run this long before T0
POST = 10        # and this long after T1
QUIET = int(os.environ.get("IDM009_QUIET", 45))       # seconds after 6 ready pods before the observers start
KILL_WATCH = 70  # seconds of observation after the kill
SUB = live.SUBNET
IMAGE_NAME = "live/py:3.11-alpine"
IMAGE = f"{SUB}.29:5000/{IMAGE_NAME}"
HOSTS = {"web": "idm9-web.test", "api": "idm9-api.test"}
WORKBIN = os.path.join(live.WORK, "nca")

T_START = time.time()
LOG = open(os.path.join(OUT, "run.log"), "w")
TL = {"mode": MODE, "w": W, "interval_s": INTERVAL_S}  # the timeline, written at the end and at every step


def say(*a):
    line = f"{time.time() - T_START:8.1f}s " + " ".join(str(x) for x in a)
    print(line, flush=True)
    LOG.write(line + "\n")
    LOG.flush()


def save_tl():
    with open(os.path.join(OUT, "timeline.json"), "w") as f:
        json.dump(TL, f, indent=1, default=str)


def sh(*cmd, timeout=120, check=False, input=None):
    r = subprocess.run(list(cmd), capture_output=True, text=True, timeout=timeout, input=input)
    if check and r.returncode:
        raise RuntimeError(f"{' '.join(cmd)}: rc {r.returncode}: {r.stderr.strip()[:300]}")
    return r


def mx(m, *cmd, check=True, timeout=120, input=None):
    return live.mx(m, *cmd, check=check, timeout=timeout, input=input)


def loadavg():
    return open("/proc/loadavg").read().split()[0:3]


def mono_ns():
    return time.clock_gettime_ns(time.CLOCK_MONOTONIC)


# ------------------------------------------------------------------------------------------ setup
def set_interval(m, seconds):
    path = "/etc/nca/config.json"
    before = json.loads(mx(m, "cat", path))
    after = dict(before)
    after["machine_reconcile_interval"] = {"secs": int(seconds), "nanos": 0}
    mx(m, "tee", path, input=json.dumps(after, indent=2) + "\n")
    pid_before = mx(m, "systemctl", "show", "nca", "-p", "MainPID", "--value").strip()
    mx(m, "systemctl", "restart", "nca")
    live.wait_until(f"nca answers on {m}", lambda: json.loads(live.mx(m, "nca", "--json", "status", check=False)).get("daemon") == "running", 90, every=2)
    read_back = json.loads(mx(m, "cat", path))
    return {
        "key": "machine_reconcile_interval", "before": before["machine_reconcile_interval"], "read_back": read_back["machine_reconcile_interval"],
        "other_keys_unchanged": {k: v for k, v in read_back.items() if k != "machine_reconcile_interval"} == {k: v for k, v in before.items() if k != "machine_reconcile_interval"},
        "resync_interval": read_back["resync_interval"], "status_retry": read_back["status_retry"],
        "main_pid_before": pid_before, "main_pid_after": mx(m, "systemctl", "show", "nca", "-p", "MainPID", "--value").strip(),
    }


def cluster_ok():
    items = live.cli("m1", "machines")["items"]
    st = live.cli("m1", "cluster", "status")
    return len(items) == 4 and all(i["state"] == "active" for i in items) and len(st["voter_ids"]) == 3 and st.get("quorum_available")


def docker_debug(m):
    mx(m, "sh", "-c", "grep -q '\"debug\"' /etc/docker/daemon.json || sed -i 's/\"insecure-registries\"/\"debug\": true, \"insecure-registries\"/' /etc/docker/daemon.json; systemctl reload docker")


# ------------------------------------------------------------------------------------------ symbols and pids
def host_pid(m):
    main = mx(m, "systemctl", "show", "nca", "-p", "MainPID", "--value").strip()
    for line in sh("docker", "top", live.container(m), "-eo", "pid").stdout.split()[1:]:
        try:
            ns = re.search(r"NSpid:\s+(.*)", open(f"/proc/{line}/status").read()).group(1).split()
        except OSError:
            continue
        if ns[-1] == main:
            return int(line), main
    raise RuntimeError(f"no host pid for the daemon of {m}")


def load_symbols():
    a = sh("nm", "-n", WORKBIN, check=True).stdout.splitlines()
    b = sh("nm", "-n", "-C", WORKBIN, check=True).stdout.splitlines()
    assert len(a) == len(b)
    want = {
        "plan": "nabedra_container_apps::machine::reconciler::plan",
        "reconcile_deadlines": "nabedra_container_apps::machine::reconciler::reconcile_deadlines",
        "hold_for_gates": "nabedra_container_apps::machine::reconciler::hold_for_gates",
        "report": "nabedra_container_apps::machine::status::StatusSender::report",
        "status_post": "nabedra_container_apps::machine::volume_observer::persist",  # once per POST of the status sender
        "peer_client": "nabedra_container_apps::machine::peer_client",
        "load": "<nabedra_container_apps::proxy::Caddy as nabedra_container_apps::Proxy>::load",
    }
    syms, addrs, names = {}, [], []
    for x, y in zip(a, b):
        xs, ys = x.split(None, 2), y.split(None, 2)
        if len(xs) < 3 or xs[1] not in "Tt":
            continue
        addrs.append(int(xs[0], 16))
        names.append(ys[2])
        for k, dem in want.items():
            if ys[2] == dem:
                syms[k] = xs[2]
    missing = set(want) - set(syms)
    if missing:
        raise RuntimeError(f"symbols not found: {missing}")
    return syms, addrs, names


def pattern(mangled):
    # bpftrace cannot parse `$` in a probe name; the legacy-mangled hash at the end is unique.
    return "*" + mangled.split("$GT$")[-1] if "$" in mangled else mangled


def image_base(pid):
    for line in sh("sudo", "cat", f"/proc/{pid}/maps").stdout.splitlines():
        if line.rstrip().endswith("/usr/local/bin/nca") and line.split()[2] == "00000000":
            return int(line.split("-")[0], 16)
    raise RuntimeError("no image base")


class Bpf:
    """bpftrace on the daemon of one machine. Every probe prints its own monotonic clock."""

    def __init__(self, m, syms, seconds):
        self.m = m
        self.pid, self.ns_pid = host_pid(m)
        self.base = image_base(self.pid)
        binp = f"/proc/{self.pid}/root/usr/local/bin/nca"
        prog = []
        for key in ("plan", "reconcile_deadlines", "hold_for_gates", "report", "status_post", "load"):
            prog.append(f'uprobe:{binp}:{pattern(syms[key])} {{ printf("%llu {key}\\n", nsecs); }}')
        prog.append(f'uprobe:{binp}:{pattern(syms["peer_client"])} {{ printf("%llu peer_client %llx\\n", nsecs, *(uint64*)reg("sp")); }}')
        prog.append(f"interval:s:{seconds} {{ exit(); }}")
        self.path = os.path.join(OUT, f"bpf-{m}.bt")
        open(self.path, "w").write("\n".join(prog) + "\n")
        self.outfile = open(os.path.join(OUT, f"bpf-{m}.txt"), "w")
        self.p = subprocess.Popen(["sudo", "bpftrace", self.path], stdout=self.outfile, stderr=subprocess.PIPE, text=True)
        self.err = []
        self.ready = threading.Event()
        threading.Thread(target=self._read_err, daemon=True).start()

    def _read_err(self):
        for line in self.p.stderr:
            self.err.append(line)
            if "Attached" in line:
                self.ready.set()

    def wait(self):
        self.p.wait(timeout=60)
        self.outfile.close()
        open(os.path.join(OUT, f"bpf-{self.m}.err"), "w").write("".join(self.err))


# ------------------------------------------------------------------------------------------ observers
def start_events(m, seconds):
    f = open(os.path.join(OUT, f"events-{m}.jsonl"), "w")
    p = subprocess.Popen(["docker", "exec", live.container(m), "timeout", str(seconds), "docker", "events", "--filter", "type=container",
                          "--filter", "type=image", "--format", "{{json .}}"], stdout=f, stderr=subprocess.DEVNULL)
    return p, f


def start_monitor(m, seconds):
    """`nft monitor` and `ip monitor` of the machine's kernel, every line with the wall clock at which it arrived."""
    out = []
    for name, cmd in (("nft", "nft monitor"), ("ip", "ip monitor route link address rule")):
        f = open(os.path.join(OUT, f"{name}-monitor-{m}.txt"), "w")
        script = f'timeout {seconds} stdbuf -oL {cmd} 2>&1 | while IFS= read -r l; do echo "$(date +%s.%N) $l"; done'
        p = subprocess.Popen(["docker", "exec", live.container(m), "sh", "-c", script], stdout=f, stderr=subprocess.STDOUT)
        out.append((p, f))
    return out


def kernel_state(m):
    """Text of what the daemon writes into the kernel of this machine, by name."""
    out = {}
    tables = [t.split() for t in mx(m, "nft", "list", "tables").splitlines() if t.strip()]
    for fam, name in ((t[1], t[2]) for t in tables):
        out[f"nft {fam} {name}"] = mx(m, "nft", "list", "table", fam, name)
    out["ip route"] = mx(m, "ip", "-o", "route")
    out["ip rule"] = mx(m, "ip", "-o", "rule")
    out["ip addr"] = mx(m, "ip", "-o", "addr")
    out["wg allowed-ips"] = mx(m, "wg", "show", "all", "allowed-ips", check=False)
    out["wg endpoints"] = mx(m, "wg", "show", "all", "endpoints", check=False)
    return out


def caddy_config(m):
    t = time.time()
    r = subprocess.run(["docker", "exec", live.container(m), "docker", "exec", "nca-caddy", "wget", "-q", "-T", "4", "-O", "-",
                        "http://127.0.0.1:2019/config/"], capture_output=True, timeout=30)
    return t, r.returncode, r.stdout


class ConfigWatch(threading.Thread):
    def __init__(self, m, every=5.0):
        super().__init__(daemon=True)
        self.m, self.every, self.stop = m, every, threading.Event()
        self.samples, self.blobs = [], {}

    def run(self):
        while not self.stop.is_set():
            t, rc, data = caddy_config(self.m)
            h = hashlib.sha256(data).hexdigest()
            self.blobs.setdefault(h, data)
            self.samples.append({"t": round(t, 3), "rc": rc, "sha256": h, "bytes": len(data)})
            self.stop.wait(self.every)

    def save(self):
        for h, data in self.blobs.items():
            open(os.path.join(OUT, f"caddy-config-{self.m}-{h[:12]}.json"), "wb").write(data)
        json.dump(self.samples, open(os.path.join(OUT, f"caddy-config-{self.m}-samples.json"), "w"))


class Stream(threading.Thread):
    """One connection through a route, open for the whole window, bytes both ways."""

    def __init__(self, ip, host):
        super().__init__(daemon=True)
        self.ip, self.host = ip, host
        self.stop = threading.Event()
        self.sent, self.got, self.errors = [], [], []
        self.opened = None
        self.local = None
        self.closed = None
        self.handshake = None

    def run(self):
        try:
            s = socket.create_connection((self.ip, 80), timeout=5)
            self.local = list(s.getsockname())
            key = base64.b64encode(os.urandom(16)).decode()
            s.sendall((f"GET /stream HTTP/1.1\r\nHost: {self.host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                       f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = s.recv(4096)
                if not chunk:
                    raise ConnectionError("closed during the handshake")
                buf += chunk
            head, _, rest = buf.partition(b"\r\n\r\n")
            self.handshake = head.decode("latin-1").splitlines()[0]
            if " 101 " not in self.handshake:
                raise ConnectionError(f"handshake answered {self.handshake}")
            self.opened = time.time()
            s.settimeout(0.5)
            pending = rest
            n = 0
            nxt = time.time()
            while not self.stop.is_set():
                if time.time() >= nxt:
                    n += 1
                    s.sendall(f"c{n}\n".encode())
                    self.sent.append((time.time(), n))
                    nxt += 1.0
                try:
                    chunk = s.recv(4096)
                    if not chunk:
                        self.errors.append((time.time(), "EOF"))
                        break
                    pending += chunk
                except socket.timeout:
                    pass
                while b"\n" in pending:
                    line, _, pending = pending.partition(b"\n")
                    self.got.append((time.time(), line.decode("latin-1")))
            self.closed = time.time()
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            s.close()
        except Exception as e:  # noqa: BLE001
            self.errors.append((time.time(), f"{type(e).__name__}: {e}"))
            self.closed = time.time()

    def save(self):
        json.dump({"ip": self.ip, "host": self.host, "local": self.local, "opened": self.opened, "closed": self.closed,
                   "handshake": self.handshake, "sent": self.sent, "got": self.got, "errors": self.errors},
                  open(os.path.join(OUT, "stream.json"), "w"))


def http_get(ip, host, path="/", timeout=5):
    import http.client
    c = http.client.HTTPConnection(ip, 80, timeout=timeout)
    try:
        c.request("GET", path, headers={"Host": host})
        r = c.getresponse()
        return r.status, r.read().decode("latin-1")[:200]
    finally:
        c.close()


# ------------------------------------------------------------------------------------------ main
def main():
    TL["started"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(T_START))
    TL["load_start"] = loadavg()
    TL["binary_sha256"] = hashlib.sha256(open(WORKBIN, "rb").read()).hexdigest()
    say("binary", TL["binary_sha256"][:16], "mode", MODE, "load", TL["load_start"])
    cluster = Cluster(f"https://{live.ip_of('m2')}:7400", api_key=live.api_key())
    machines = cluster.machines.list()
    TL["machines"] = [{"id": m.id[-2:], "ingress": m.ingress, "role": m.role, "state": m.state} for m in machines]
    say("machines", json.dumps(TL["machines"]))
    assert cluster_ok()

    # 1. the reconcile timer through the configuration file, one machine after the other
    TL["interval"] = {}
    for m in MS:
        TL["interval"][m] = set_interval(m, INTERVAL_S)
        say("interval", m, json.dumps(TL["interval"][m]))
        live.wait_until("cluster ok", cluster_ok, 120, every=3)
    for m in MS:
        docker_debug(m)
    save_tl()

    # 2. the apps
    port = sh("docker", "port", f"{live.PREFIX}-registry", "5000/tcp", check=True).stdout.split()[0]
    ref = f"{port}/{IMAGE_NAME}"
    sh("docker", "tag", "python:3.11-alpine", ref, check=True)
    r = sh("docker", "push", ref, timeout=300)
    TL["push_rc"] = r.returncode
    sh("docker", "image", "rm", ref)
    assert r.returncode == 0, r.stderr[-300:]
    src = open(os.path.join(HERE, "backend.py")).read()
    apps = [App(n, image=IMAGE, command=["python3", "-u", "-c", src], port=8080, health="/__nca_health", scale=3, env={"APP_NAME": n},
                routes=[Route(HOSTS[n], https=False)], reserved_cpu=0.2, reserved_memory="96Mi", stop_timeout="1s") for n in ("web", "api")]
    TL["pods_ready_wait"] = "ok"
    deployments = []
    try:
        if MODE == "product":
            for a in apps:
                cluster.deploy(a).wait_ready(timeout="300s")
        else:
            # The control: a reconciler that removes every container each pass may never report `web` ready, and the
            # waiting would then stop `api` from being deployed at all (first control run, 2026-12-20). Both apps are
            # deployed first, then each is waited for.
            deployments = [cluster.deploy(a) for a in apps]
            for d in deployments:
                try:
                    d.wait_ready(timeout="60s")
                except Exception as e:  # noqa: BLE001
                    say("control: a deployment was not ready:", f"{type(e).__name__}: {e}"[:200])
        live.wait_until("6 ready pods", lambda: sum(1 for n in ("web", "api") for p in cluster.apps.pods(n) if p.ready and p.state == "ready") == 6,
                        300 if MODE == "product" else 30, every=2)
    except Exception as e:  # noqa: BLE001
        if MODE == "product":
            raise
        # the control removes and creates the containers all the time: they need not stay ready
        TL["pods_ready_wait"] = f"{type(e).__name__}: {e}"
        say("control: the pods were not all ready:", TL["pods_ready_wait"])
    pods = {n: [{"id": p.id, "machine": p.machine_id[-2:], "state": p.state, "ready": p.ready, "gen": p.generation} for p in cluster.apps.pods(n)] for n in ("web", "api")}
    TL["pods_setup"] = pods
    say("pods", json.dumps(pods))
    for n, h in HOSTS.items():
        for m in INGRESS:
            try:
                code, body = http_get(live.ip_of(m), h)
            except Exception as e:  # noqa: BLE001
                code, body = f"{type(e).__name__}", ""
            say("route", n, "via", m, code, body.strip()[:80])
            TL.setdefault("route_probe_setup", []).append({"app": n, "via": m, "status": code})
    save_tl()
    say(f"quiet for {QUIET} s")
    time.sleep(QUIET)

    # 3. observers, then the window
    syms, addrs, names = load_symbols()
    TL["symbols"] = syms
    total = PRE + W + POST
    bpfs = {m: Bpf(m, syms, total + 40) for m in MS}
    TL["host_pids"] = {m: b.pid for m, b in bpfs.items()}
    TL["image_base"] = {m: hex(b.base) for m, b in bpfs.items()}
    for m, b in bpfs.items():
        assert b.ready.wait(60), f"bpftrace on {m} did not attach: {''.join(b.err)[-300:]}"
    evs = {m: start_events(m, total + 300) for m in MS}
    mons = {m: start_monitor(m, total + 30) for m in MS}
    watches = {m: ConfigWatch(m) for m in MS}
    for w in watches.values():
        w.start()
    ks_before = {m: kernel_state(m) for m in MS}
    stream = Stream(live.ip_of("m2"), HOSTS["web"])
    stream.start()
    t_obs = time.time()
    time.sleep(max(0, PRE - 3))
    # the reference reading of each proxy's configuration, just before the window
    reference = {m: caddy_config(m) for m in MS}
    TL["reference_config_sha256"] = {m: hashlib.sha256(reference[m][2]).hexdigest() for m in MS}
    T0 = time.time() + 3
    time.sleep(max(0, T0 - time.time()))
    mono0, wall0 = mono_ns(), time.time()
    T1 = T0 + W
    TL.update({"t_obs": t_obs, "T0": T0, "T1": T1, "mono0": mono0, "wall0": wall0, "load_T0": loadavg()})
    say("WINDOW start", W, "s; load", loadavg())
    save_tl()
    time.sleep(max(0, T1 - time.time()))
    TL["load_T1"] = loadavg()
    say("WINDOW end; load", loadavg())
    time.sleep(POST - 2)
    stream.stop.set()
    stream.join(10)
    for w in watches.values():
        w.stop.set()
    for w in watches.values():
        w.join(30)
        w.save()
    stream.save()
    ks_after = {m: kernel_state(m) for m in MS}
    TL["after_config_sha256"] = {m: hashlib.sha256(caddy_config(m)[2]).hexdigest() for m in MS}
    for m in MS:
        for name, text in ks_before[m].items():
            open(os.path.join(OUT, f"kernel-{m}-{re.sub('[^a-z0-9]+', '_', name)}-before.txt"), "w").write(text)
        for name, text in ks_after[m].items():
            open(os.path.join(OUT, f"kernel-{m}-{re.sub('[^a-z0-9]+', '_', name)}-after.txt"), "w").write(text)
    for b in bpfs.values():
        b.wait()
    for m in MS:
        for p, f in mons[m]:
            p.wait(timeout=60)
            f.close()
    # dockerd's request log and Caddy's log of the whole observation
    since, until = t_obs - 3, time.time() + 2
    TL["journal_range"] = [since, until]
    for m in MS:
        out = mx(m, "journalctl", "-u", "docker", "--since", f"@{int(since)}", "--until", f"@{int(until) + 1}", "--no-pager", "-o", "cat", timeout=300)
        open(os.path.join(OUT, f"dockerd-{m}.log"), "w").write(out)
    for m in INGRESS:
        out = mx(m, "sh", "-c", f"docker logs --since {int(t_obs - 3)} nca-caddy 2>&1", check=False, timeout=120)
        open(os.path.join(OUT, f"caddy-log-{m}.txt"), "w").write(out)
    # the nca unit's own log over the window (warnings and errors only are of interest)
    for m in MS:
        out = mx(m, "journalctl", "-u", "nca", "--since", f"@{int(t_obs - 3)}", "--until", f"@{int(until) + 1}", "--no-pager", "-o", "short-iso", check=False, timeout=120)
        open(os.path.join(OUT, f"nca-journal-{m}.txt"), "w").write(out)
    for n, h in HOSTS.items():
        for m in INGRESS:
            try:
                code = http_get(live.ip_of(m), h)[0]
            except Exception as e:  # noqa: BLE001
                code = type(e).__name__
            TL.setdefault("route_probe_after", []).append({"app": n, "via": m, "status": code})
    TL["load_collected"] = loadavg()
    save_tl()
    say("window data collected")

    # 4. the restart of an exited container (product only)
    if MODE == "product":
        victim = cluster.apps.pods("web")[0]
        vm = "m" + str(int(victim.machine_id[-2:]))
        alloc = f"{victim.id.split(':')[0]}/main/{victim.id.split(':')[1]}"  # nca.alloc label: app/pod/ordinal
        cid = mx(vm, "docker", "ps", "-q", "--no-trunc", "--filter", f"label=nca.alloc={alloc}").split()
        assert cid, f"no container with nca.alloc={alloc} on {vm}"
        say("victim", victim.id, "on", vm, "containers", cid)
        TL["kill"] = {"pod": victim.id, "machine": vm, "container_ids": cid}
        t_kill = time.time()
        mx(vm, "docker", "kill", cid[0])
        TL["kill"]["t_kill"] = t_kill
        deadline = time.time() + KILL_WATCH
        ready_at = None
        while time.time() < deadline:
            try:
                p = [x for x in cluster.apps.pods("web") if x.id == victim.id][0]
                if p.ready and p.state == "ready" and time.time() - t_kill > 1.5:
                    ready_at = time.time()
                    break
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.5)
        TL["kill"]["ready_at"] = ready_at
        say("pod ready again after", None if ready_at is None else round(ready_at - t_kill, 2), "s")
        time.sleep(max(0, min(15, deadline - time.time())))
        TL["kill"]["t_end_watch"] = time.time()
        TL["kill_machine_containers_after"] = mx(vm, "docker", "ps", "-a", "--no-trunc", "--format", "{{.ID}} {{.Names}} {{.Status}}")
        save_tl()
    for m in MS:
        p, f = evs[m]
        p.terminate()  # the event stream is long on purpose: it covers the window and the restart part
        try:
            p.wait(timeout=30)
        except subprocess.TimeoutExpired:
            p.kill()
        f.close()
    # after the events stream ended, the second part of the journal
    TL["journal_range_2"] = [until, time.time() + 1]
    for m in MS:
        out = mx(m, "journalctl", "-u", "docker", "--since", f"@{int(until) - 1}", "--until", f"@{int(time.time()) + 2}", "--no-pager", "-o", "cat", timeout=300)
        open(os.path.join(OUT, f"dockerd2-{m}.log"), "w").write(out)
    TL["load_end"] = loadavg()
    save_tl()
    say("done; load", loadavg())


if __name__ == "__main__":
    try:
        main()
    finally:
        save_tl()
        LOG.close()
