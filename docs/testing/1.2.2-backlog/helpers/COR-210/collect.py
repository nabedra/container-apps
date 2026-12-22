#!/usr/bin/env python3
"""COR-210: drive the parts on the live cluster and write what was observed. It judges nothing
(`analyze.py` does), so the raw data can be read again.

    collect.py OUT PART...      PART: p1 p2 p3 p4 p5live p5seeds p6live p6seeds
    COR210_SEEDS=1              the seeds of p5seeds and p6seeds (default 1..50)

Run on the WSL host on a cluster made by `up.sh`.
"""

import collections
import concurrent.futures
import gzip
import http.client
import json
import os
import random
import subprocess
import sys
import threading
import time
import traceback
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
sys.path.insert(0, os.path.join(HERE, "..", "..", "..", "..", "..", "sdk", "python", "src"))
import live  # noqa: E402
from nabedra_container_apps import App, Cluster, Job, Route, Volume  # noqa: E402

MACHINES = ["m1", "m2", "m4"]
INGRESS = ["m1", "m2"]
REGISTRY = f"{live.SUBNET}.29:5000"
NFS_IP = f"{live.SUBNET}.40"
NFS_CTR = f"{live.PREFIX}-nfs"
OUT = None
RETRIES = []


def image(name, tag):
    return f"{REGISTRY}/live/{name}:{tag}"


def load1():
    return float(open("/proc/loadavg").read().split()[0])


def uptime():
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


def say(*a):
    print(f"[{time.strftime('%H:%M:%S')}]", *a, flush=True)


def wait_quiet(limit=8.0, minutes=30):
    if os.environ.get("COR210_NO_WAIT"):  # the uncounted shake-out only
        return {"limit": limit, "skipped": True, "load1": load1()}
    deadline = time.monotonic() + minutes * 60
    waited = time.monotonic()
    while load1() >= limit and time.monotonic() < deadline:
        time.sleep(30)
    res = {"limit": limit, "waited_s": round(time.monotonic() - waited), "load1": load1(), "under": load1() < limit}
    say("quiet wait", res)
    return res


def client(machine):
    return Cluster(f"https://{live.ip_of(machine)}:7400", api_key=live.api_key())


def call(fn, *a, **kw):
    """A call answered 503 that names no leader is sent again for up to 30 s, and counted."""
    deadline = time.monotonic() + 30
    while True:
        try:
            return fn(*a, **kw)
        except Exception as exc:
            if type(exc).__name__ == "UnavailableError" and "leader" in str(exc).lower() and time.monotonic() < deadline:
                RETRIES.append({"t": time.time(), "call": getattr(fn, "__name__", "?"), "error": str(exc)[:200]})
                time.sleep(0.5)
                continue
            raise


def leader():
    return live.cli("m1", "cluster", "status")["leader_id"]


def leader_machine():
    return f"m{int(leader(), 16)}"


# ── recorders ──────────────────────────────────────────────────────────────────────────────────
HOSTS_LOOP = r'''
echo $$ > /tmp/cor210-hosts.pid
F=/var/lib/nca/caddy/upstreams/hosts
exec 9<> <(:)
next=${EPOCHREALTIME/./}
while :; do
  l=(); [ -r $F ] && mapfile -t l < $F
  out=""; for x in "${l[@]}"; do [[ $x == \#* ]] || out+="$x;"; done
  printf '%s|%s\n' "$EPOCHREALTIME" "$out"
  next=$((next+100000)); now=${EPOCHREALTIME/./}; d=$((next-now))
  if ((d>0)); then printf -v s '0.%06d' $d; read -t $s -u 9; else next=$now; fi
done
'''
LIST_LOOP = r'''
echo $$ > /tmp/cor210-list.pid
exec 9<> <(:)
next=${EPOCHREALTIME/./}
while :; do
  at=$EPOCHREALTIME
  out=$(docker ps -a --no-trunc --filter label=nca.alloc --format '{{.ID}},{{.Label "nca.alloc"}},{{.Label "nca.generation"}},{{.State}}' | tr '\n' ' ')
  printf '%s|%s\n' "$at" "$out"
  next=$((next+1000000)); now=${EPOCHREALTIME/./}; d=$((next-now))
  if ((d>0)); then printf -v s '%d.%06d' $((d/1000000)) $((d%1000000)); read -t $s -u 9; else next=$now; fi
done
'''


class Recorder:
    """The Docker events of every machine (with the mounts of each container at its creation), a
    listing of each machine's containers every second, and each ingress's upstream hosts file every
    100 ms."""

    def __init__(self):
        self.events = []
        self.listings = []
        self.hosts = []
        self.lock = threading.Lock()
        self.procs = []
        self.pool = concurrent.futures.ThreadPoolExecutor(12)

    def spawn(self, machine, script, sink):
        p = subprocess.Popen(["docker", "exec", live.container(machine), "bash", "-c", script],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1)
        self.procs.append(p)

        def read():
            for line in p.stdout:
                try:
                    sink(machine, line.rstrip("\n"))
                except Exception as exc:
                    say("recorder line", machine, repr(exc)[:200])

        threading.Thread(target=read, daemon=True).start()

    def start(self):
        for m in MACHINES:
            self.spawn(m, "echo $$ > /tmp/cor210-events.pid; exec docker events --filter type=container --format '{{json .}}'", self.event)
            self.spawn(m, LIST_LOOP, self.listing)
        for m in INGRESS:
            self.spawn(m, HOSTS_LOOP, self.host)

    def stop(self):
        for m in MACHINES:
            live.mx(m, "bash", "-c", "kill $(cat /tmp/cor210-*.pid) 2>/dev/null; rm -f /tmp/cor210-*.pid", check=False)
        for p in self.procs:
            p.kill()

    def alive(self):
        return [p.poll() is None for p in self.procs]

    def event(self, machine, line):
        e = json.loads(line)
        action = e.get("Action", "")
        attrs = e.get("Actor", {}).get("Attributes", {})
        if action not in ("create", "start", "kill", "die", "destroy") or "nca.alloc" not in attrs:
            return
        rec = {"m": machine, "t": e["timeNano"] / 1e9, "a": action, "c": e["Actor"]["ID"][:12],
               "alloc": attrs["nca.alloc"], "gen": int(attrs.get("nca.generation", 0)),
               "at": int(attrs.get("nca.allocated_at", 0))}
        if action == "kill":
            rec["signal"] = attrs.get("signal")
        with self.lock:
            self.events.append(rec)
        if action == "create":
            self.pool.submit(self.mounts, machine, rec)

    def mounts(self, machine, rec):
        try:
            out = live.mx(machine, "docker", "inspect", "--format",
                          '{"mounts":{{json .Mounts}},"image":{{json .Config.Image}},"image_id":{{json .Image}}}', rec["c"])
            info = json.loads(out)
            rec["mounts"] = [{"destination": x["Destination"], "source": x.get("Source"), "type": x["Type"]} for x in info["mounts"]]
            rec["image"] = info["image"]
        except Exception as exc:
            rec["inspect_error"] = repr(exc)[:200]

    def listing(self, machine, line):
        t, _, rest = line.partition("|")
        rows = [tuple(x.split(",")) for x in rest.split()]
        with self.lock:
            self.listings.append((float(t), machine, rows))

    def host(self, machine, line):
        t, _, rest = line.partition("|")
        table = collections.defaultdict(list)
        for entry in rest.split(";"):
            parts = entry.split()
            for name in parts[1:]:
                table[name.rsplit("-", 1)[0]].append(parts[0])
        with self.lock:
            self.hosts.append((float(t), machine, {k: sorted(v) for k, v in table.items() if k.startswith("c210")}))

    # views -------------------------------------------------------------------------------------
    def app_events(self, app):
        with self.lock:
            return [e for e in self.events if e["alloc"].split("/")[0] == app]

    def containers(self, app):
        """cid -> (generation, destroyed, died) from the events."""
        out = {}
        for e in self.app_events(app):
            c = out.setdefault(e["c"], {"gen": e["gen"], "alloc": e["alloc"], "destroyed": False})
            if e["a"] == "destroy":
                c["destroyed"] = True
        return out


REC = Recorder()


class Load(threading.Thread):
    """`rate` requests a second, open loop, a new connection each, to the two ingress machines in turn.
    No retries."""

    def __init__(self, domain, rate=20):
        super().__init__(daemon=True)
        self.domain, self.rate = domain, rate
        self.stopping = threading.Event()
        self.results = []
        self.pool = concurrent.futures.ThreadPoolExecutor(200)

    def one(self, ingress):
        r = {"t": time.time(), "in": ingress}
        conn = http.client.HTTPConnection(live.ip_of(ingress), 80, timeout=10)
        try:
            conn.request("GET", "/", headers={"Host": self.domain})
            resp = conn.getresponse()
            body = resp.read()
            r["status"] = resp.status
            if resp.status == 200:
                d = json.loads(body)
                r.update(v=d["version"], slot=d["slot"], ip=d["ip"], ready_at=d["ready_at"], now=d["now"],
                         history=d["history"])
            else:
                r["body"] = body[:200].decode(errors="replace")
        except Exception as exc:
            r["error"] = repr(exc)[:200]
        finally:
            conn.close()
        r["done"] = time.time()
        self.results.append(r)

    def run(self):
        start = time.monotonic()
        i = 0
        while not self.stopping.is_set():
            self.pool.submit(self.one, INGRESS[i % 2])
            i += 1
            time.sleep(max(0.0, start + i / self.rate - time.monotonic()))

    def finish(self):
        self.stopping.set()
        self.join()
        self.pool.shutdown(wait=True)


def pod_row(p):
    return {"id": p.id, "slot": p.slot, "gen": p.generation, "state": str(p.state), "ready": p.ready,
            "m": p.machine_id, "addr": p.addresses, "image": p.image}


class PodSampler(threading.Thread):
    """`apps.pods(app)` every `interval` seconds."""

    def __init__(self, app, interval, machine="m2"):
        super().__init__(daemon=True)
        self.app, self.interval = app, interval
        self.cluster = client(machine)
        self.stopping = threading.Event()
        self.samples = []
        self.errors = []

    def run(self):
        nxt = time.monotonic()
        while not self.stopping.is_set():
            t = time.time()
            try:
                self.samples.append({"t": t, "pods": [pod_row(p) for p in call(self.cluster.apps.pods, self.app)], "t_end": time.time()})
            except Exception as exc:
                self.errors.append({"t": t, "error": repr(exc)[:200]})
            nxt += self.interval
            d = nxt - time.monotonic()
            if d > 0:
                time.sleep(d)
            else:
                nxt = time.monotonic()

    def finish(self):
        self.stopping.set()
        self.join()


# ── the committed record ───────────────────────────────────────────────────────────────────────
def audit_seq(machine):
    out = live.mx(machine, "sqlite3", "-cmd", ".timeout 10000", "/var/lib/nca/state.db",
                  "SELECT coalesce(max(seq),0) FROM cor210_audit")
    return int(out.strip())


def audit_dump(machine):
    out = live.mx(machine, "sqlite3", "-cmd", ".timeout 10000", "-separator", "|", "/var/lib/nca/state.db",
                  "SELECT seq,t,tbl,op,instance,generation,allocated_at,state,status,machine,num FROM cor210_audit ORDER BY seq",
                  timeout=600)
    return out


# ── declarations ───────────────────────────────────────────────────────────────────────────────
def web(app_id, tag, scale, *, domain=None, volume=None):
    volumes = {}
    if volume == "local":
        volumes = {"/data": Volume("data", type="local", size="1Gi", retain=False)}
    elif volume == "ephemeral":
        volumes = {"/data": Volume("data", type="ephemeral")}
    elif volume == "shared":
        volumes = {"/data": Volume("data", type="shared", size="64Mi", retain=False)}
    return App(app_id, image=image("app", tag), port=8080, health="/health", scale=scale,
               routes=[Route(domain, https=False)] if domain else None, volumes=volumes or None,
               reserved_cpu=0.1, reserved_memory="64Mi")


def manifest_digest(name, tag):
    port = subprocess.run(["docker", "port", f"{live.PREFIX}-registry", "5000/tcp"], capture_output=True, text=True,
                          check=True).stdout.split()[0]
    req = urllib.request.Request(f"http://{port}/v2/live/{name}/manifests/{tag}", method="HEAD", headers={
        "Accept": "application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json, "
                  "application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.docker.distribution.manifest.v2+json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.headers["Docker-Content-Digest"]


def wait_for(what, predicate, timeout, every=0.3):
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise TimeoutError(f"{what}: not true after {timeout} s")
        time.sleep(every)


def live_containers(app):
    return [c for c in REC.containers(app).values() if not c["destroyed"]]


def settled(cluster, app, scale, gen=None):
    """`scale` pods, all ready (of generation `gen`), and `scale` containers, all of them theirs."""
    pods = call(cluster.apps.pods, app)
    cons = live_containers(app)
    if len(pods) != scale or len(cons) != scale or not all(p.ready for p in pods):
        return None
    g = gen(pods) if gen else True
    return pods if g and {c["gen"] for c in cons} == {p.generation for p in pods} else None


def addresses(machine, app):
    with REC.lock:
        for t, m, table in reversed(REC.hosts):
            if m == machine:
                return table.get(app, [])
    return []


def remove(cluster, app):
    call(cluster.apps.remove, app)
    wait_for(f"{app} containers gone", lambda: not live_containers(app), 180, 0.5)


def revisions(cluster, app):
    return [r.id for r in call(cluster.apps.history, app)]


def volume_rows(cluster, app):
    return [{"slot": v.slot, "machine": v.machine_id, "id": v.id, "state": str(v.state), "backing": v.backing,
             "type": v.type} for v in call(cluster.volumes.list, app_id=app)]


def rollout(part, app, scale, v1, v2, *, interval, domain=None, load=False, volumes=False, quiet=True):
    """One live rollout of v1 to v2 with every recorder on."""
    res = {"part": part, "app": app, "scale": scale, "interval": interval, "domain": domain}
    cluster = client("m1")
    res["quiet"] = wait_quiet() if quiet else None
    res["uptime_start"] = uptime()
    res["leader_start"] = leader()
    dep = call(cluster.deploy, v1)
    dep.wait_ready(timeout="10m")
    first = wait_for(f"{app} settled on v1", lambda: settled(cluster, app, scale), 180)
    if domain:
        wait_for(f"{app} routed", lambda: all(len(addresses(m, app)) == scale for m in INGRESS), 120)
    time.sleep(3)
    res["before"] = [pod_row(p) for p in first]
    res["history_before"] = revisions(cluster, app)
    res["digest_v2"] = manifest_digest("app", "v2")
    res["digest_v1"] = manifest_digest("app", "v1")
    if volumes:
        res["volumes_before"] = volume_rows(cluster, app)
    loader = Load(domain) if load else None
    sampler = PodSampler(app, interval)
    if loader:
        loader.start()
    sampler.start()
    time.sleep(3)
    lm = leader_machine()
    res["audit_machine"] = lm
    res["seq_start"] = audit_seq(lm)
    res["t_window_start"] = time.time()
    try:
        res["t_deploy"] = time.time()
        dep2 = call(cluster.deploy, v2)
        res["t_deploy_answered"] = time.time()
        old = max(p.generation for p in first)

        def done():
            pods = settled(cluster, app, scale)
            return pods if pods and all(p.generation > old for p in pods) else None

        last = wait_for(f"{app} on v2", done, 600, interval)
        res["t_done_seen"] = time.time()
        res["after"] = [pod_row(p) for p in last]
        dep2.wait_ready(timeout="5m")
        res["deployment_state"] = str(dep2.status().state)
        if domain:  # the window ends only once every ingress sends traffic to all the new pods
            want = sorted(a.split("/")[0] for p in last for a in p.addresses)
            wait_for(f"{app} new pods in the upstreams",
                     lambda: all(addresses(m, app) == want for m in INGRESS), 120)
            res["t_upstreams_new"] = time.time()
    except Exception:
        res["error"] = traceback.format_exc()[-1500:]
    time.sleep(5)
    res["t_window_end"] = time.time()
    res["seq_end"] = audit_seq(lm)
    sampler.finish()
    if loader:
        loader.finish()
        res["load"] = loader.results
    res["samples"], res["sample_errors"] = sampler.samples, sampler.errors
    res["history_after"] = revisions(cluster, app)
    if volumes:
        res["volumes_after"] = volume_rows(cluster, app)
    res["containers_after"] = {m: live.mx(m, "docker", "ps", "-a", "--filter", "label=nca.alloc", "--format",
                                          '{{.ID}} {{.Label "nca.alloc"}} {{.Label "nca.generation"}} {{.State}}').split("\n")
                               for m in MACHINES}
    res["app_status"] = repr(call(cluster.apps.status, app))[:600]
    res["leader_end"] = leader()
    res["uptime_end"] = uptime()
    res["recorders_alive"] = REC.alive()
    remove(cluster, app)
    res["uptime_removed"] = uptime()
    return res


# ── shared volume handler (part 4) ─────────────────────────────────────────────────────────────
def nfsx(*cmd):
    subprocess.run(["docker", "exec", NFS_CTR, *cmd], check=True, capture_output=True, timeout=90)


class Handler(threading.Thread):
    """Answers the volume requests of the shared volume with a directory of the NFS server."""

    def __init__(self, infra):
        super().__init__(daemon=True)
        self.infra = infra
        self.stopping = threading.Event()
        self.answered = set()
        self.log = []

    def run(self):
        while not self.stopping.is_set():
            try:
                for row in self.infra.volumes.list():
                    if not row.app_id.startswith("c210") or row.request_id is None or row.request_id in self.answered:
                        continue
                    state = str(row.state)
                    if state not in ("creating", "attaching", "detaching", "deleting", "resizing"):
                        continue
                    if state in ("creating", "attaching"):
                        nfsx("mkdir", "-p", f"/export/{row.id}")
                        self.infra.volumes.done(row.request_id, external_id=f"c210-{row.id}", nfs=f"{NFS_IP}:/{row.id}")
                    else:
                        if state == "deleting":
                            nfsx("rm", "-rf", f"/export/{row.id}")
                        self.infra.volumes.done(row.request_id)
                    self.answered.add(row.request_id)
                    self.log.append({"t": time.time(), "op": state, "app": row.app_id, "volume": row.id})
            except Exception as exc:
                self.log.append({"t": time.time(), "error": repr(exc)[:300]})
            time.sleep(0.5)


# ── parts ──────────────────────────────────────────────────────────────────────────────────────
def p1():
    return rollout("p1", "c210p3", 3, web("c210p3", "v1", 3, domain="c210p3.test"),
                   web("c210p3", "v2", 3, domain="c210p3.test"), interval=0.1, domain="c210p3.test", load=True)


def p2():
    return rollout("p2", "c210p1", 1, web("c210p1", "v1", 1, domain="c210p1.test"),
                   web("c210p1", "v2", 1, domain="c210p1.test"), interval=0.1, domain="c210p1.test", load=True)


def p3():
    d = "c210v.test"
    return rollout("p3", "c210v", 3, web("c210v", "v1", 3, domain=d, volume="local"),
                   web("c210v", "v2", 3, domain=d, volume="local"), interval=0.1, domain=d, load=True, volumes=True)


def p4():
    out = {"part": "p4"}
    eph = "c210e"
    out["ephemeral"] = rollout("p4", eph, 3, web(eph, "v1", 3, domain="c210e.test", volume="ephemeral"),
                               web(eph, "v2", 3, domain="c210e.test", volume="ephemeral"), interval=0.1,
                               domain="c210e.test", load=True)
    cluster = client("m1")
    token = call(cluster.tokens.create, scope="infrastructure", expires_in="90m")
    infra = Cluster(f"https://{live.ip_of('m1')}:7400", api_key=token.value)
    handler = Handler(infra)
    handler.start()
    job = Job("c210-vh", image=image("seed", "v1"),
              on=[f"volume.{o}" for o in ("create", "resize", "detach", "attach", "delete")], infrastructure=True,
              command=["sh", "-c", "exit 0"], reserved_cpu=0.05, reserved_memory="32Mi", timeout="30s")
    call(cluster.deploy, job)
    try:
        sh = "c210sh"
        out["shared"] = rollout("p4", sh, 3, web(sh, "v1", 3, domain="c210sh.test", volume="shared"),
                                web(sh, "v2", 3, domain="c210sh.test", volume="shared"), interval=0.1,
                                domain="c210sh.test", load=True, volumes=True)
        wait_for("shared volume deleted", lambda: not call(cluster.volumes.list, app_id=sh), 120, 2)
    finally:
        out["handler"] = handler.log
        try:
            call(cluster.jobs.remove, "c210-vh")
        except Exception as exc:
            out["job_remove_error"] = repr(exc)[:300]
        time.sleep(3)
        handler.stopping.set()
        handler.join(15)
        call(cluster.tokens.revoke, token.id)
    return out


def p5live():
    return rollout("p5live", "c210l", 4, web("c210l", "v1", 4), web("c210l", "v2", 4), interval=0.2)


def p6live():
    res = rollout("p6live", "c210w", 3, web("c210w", "v1", 3, volume="local"), web("c210w", "v2", 3, volume="local"),
                  interval=0.2, volumes=True)
    cluster = client("m1")
    persistent = App("c210pp", image=image("app", "v1"), scale=3,
                     volumes={"/data": Volume("data", type="persistent", size="1Gi")})
    try:
        call(cluster.deploy, persistent, dry_run=True)
        res["persistent_without_handler"] = "accepted by the preview"
    except Exception as exc:
        res["persistent_without_handler"] = f"{type(exc).__name__}: {exc}"[:600]
    return res


def seed_run(kind, seed):
    rng = random.Random(seed)
    app = f"c210s{kind}-{seed:02d}"
    if kind == 5:
        scale = (seed - 1) % 6 + 1
        first, second = rng.choice(MACHINES), rng.choice(MACHINES)
        routed = rng.random() < 0.5
    else:
        scale = 3
        first, second = rng.choice(MACHINES), rng.choice(MACHINES)
        routed = False
    pause = rng.random()

    def decl(tag):
        kw = {}
        if kind == 6:
            kw["volumes"] = {"/data": Volume("data", type="local", size="16Mi", retain=False)}
        if routed:
            kw["routes"] = [Route(f"{app}.test", https=False)]
        return App(app, image=image("seed", tag), port=8080, health="/health", scale=scale, reserved_cpu=0.05,
                   reserved_memory="32Mi", **kw)

    res = {"seed": seed, "app": app, "scale": scale, "v1_through": first, "v2_through": second, "routed": routed,
           "pause": pause, "uptime_start": uptime()}
    one, two = client(first), client(second)
    try:
        lm = leader_machine()
        res["leader"] = lm
        dep = call(one.deploy, decl("v1"))
        dep.wait_ready(timeout="10m")
        pods = wait_for(f"{app} settled", lambda: settled(one, app, scale), 300, 0.5)
        res["before"] = [pod_row(p) for p in pods]
        old = max(p.generation for p in pods)
        res["history_before"] = revisions(one, app)
        if kind == 6:
            res["volumes_before"] = volume_rows(one, app)
        time.sleep(pause)
        res["seq_start"] = audit_seq(lm)
        res["t_deploy"] = time.time()
        dep2 = call(two.deploy, decl("v2"))
        dep2.wait_ready(timeout="10m")

        def done():
            p = settled(two, app, scale)
            return p if p and all(x.generation > old for x in p) else None

        pods = wait_for(f"{app} on v2", done, 600, 0.5)
        res["t_done_seen"] = time.time()
        res["after"] = [pod_row(p) for p in pods]
        res["seq_end"] = audit_seq(lm)
        res["history_after"] = revisions(two, app)
        if kind == 6:
            res["volumes_after"] = volume_rows(two, app)
    except Exception:
        res["error"] = traceback.format_exc()[-1500:]
    try:
        remove(one, app)
    except Exception:
        res["remove_error"] = traceback.format_exc()[-800:]
    res["uptime_end"] = uptime()
    say("seed", kind, seed, "scale", scale, "error" if "error" in res else "ok")
    return res


def seeds(kind):
    chosen = [int(x) for x in os.environ.get("COR210_SEEDS", ",".join(map(str, range(1, 51)))).split(",")]
    out = {"part": f"p{kind}seeds", "seeds": chosen, "parallel": 6, "uptime_start": uptime(), "leader_start": leader(),
           "digest_v2": manifest_digest("seed", "v2")}
    with concurrent.futures.ThreadPoolExecutor(6) as pool:
        out["runs"] = list(pool.map(lambda s: seed_run(kind, s), chosen))
    out["containers_after"] = {m: live.mx(m, "docker", "ps", "-a", "--filter", "label=nca.alloc", "--format",
                                          '{{.ID}} {{.Label "nca.alloc"}} {{.Label "nca.generation"}} {{.State}}').split("\n")
                               for m in MACHINES}
    out.update(uptime_end=uptime(), leader_end=leader(), recorders_alive=REC.alive())
    return out


PARTS = {"p1": p1, "p2": p2, "p3": p3, "p4": p4, "p5live": p5live, "p5seeds": lambda: seeds(5),
         "p6live": p6live, "p6seeds": lambda: seeds(6)}


def dump(name, value):
    with gzip.open(os.path.join(OUT, name + ".json.gz"), "wt") as f:
        json.dump(value, f)


def main():
    global OUT
    OUT = sys.argv[1]
    os.makedirs(OUT, exist_ok=True)
    meta = {"prefix": live.PREFIX, "subnet": live.SUBNET, "uptime_start": uptime(), "quiet_start": wait_quiet(12.0),
            "machines": live.cli("m1", "machines"), "cluster": live.cli("m1", "cluster", "status")}
    dump("meta", meta)
    REC.start()
    time.sleep(2)
    failed = []
    try:
        for name in sys.argv[2:]:
            say("part", name, uptime())
            start = time.time()
            try:
                result = PARTS[name]()
            except Exception:
                result = {"part": name, "crash": traceback.format_exc()[-2000:], "uptime": uptime()}
                say(result["crash"])
                failed.append(name)
            result["seconds"] = round(time.time() - start)
            result["retries_503"] = list(RETRIES)
            dump(name, result)
            with REC.lock:
                dump("events", REC.events)
                dump("hosts", REC.hosts)
                dump("listings", REC.listings)
            for m in MACHINES:
                with gzip.open(os.path.join(OUT, f"audit-{m}.txt.gz"), "wt") as f:
                    f.write(audit_dump(m))
            say("part", name, "done in", result["seconds"], "s", uptime())
    finally:
        REC.stop()
        say("503 retries:", len(RETRIES), "uptime", uptime())
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
