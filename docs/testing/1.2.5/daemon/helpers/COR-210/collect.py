#!/usr/bin/env python3
"""COR-210: the live parts, on the machines the shared 1.2.5 fixture made (run.sh). It drives and
records, in the layout analyze.py reads; it judges nothing.

    collect.py OUT PART...      PART: p1 p2 p3 p5live p6live
"""

import collections
import concurrent.futures
import gzip
import http.client
import json
import os
import subprocess
import sys
import threading
import time
import traceback
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", "..", "..", "..", "..", "sdk", "python", "src"))
from nabedra_container_apps import App, Cluster, Route, Volume  # noqa: E402

PREFIX, SUBNET, WORK = os.environ["FIX_PREFIX"], os.environ["FIX_SUBNET"], os.environ["FIX_WORK"]
MACHINES = ["m1", "m2", "m3"]
INGRESS = ["m1", "m2"]
OUT = None


def container(m):
    return f"{PREFIX}-{m}"


def ip_of(m):
    return f"{SUBNET}.{10 + int(m[1:])}"


def mx(m, *cmd, check=True, timeout=120):
    p = subprocess.run(["docker", "exec", container(m), *cmd], capture_output=True, text=True, timeout=timeout)
    if check and p.returncode:
        raise RuntimeError(f"{m}: {cmd[0]} exit {p.returncode}: {p.stderr[-400:]}")
    return p.stdout


def cli(m, *args):
    return json.loads(mx(m, "nca", "--json", *args))


def image(tag):
    return f"{SUBNET}.29:5000/live/cor210:{tag}"


def say(*a):
    print(f"[{time.strftime('%H:%M:%S')}]", *a, flush=True)


def client(machine="m1"):
    with open(os.path.join(WORK, "api_key")) as f:
        return Cluster(f"https://{ip_of(machine)}:7400", api_key=f.read().strip())


def leader_machine():
    lead = cli("m1", "cluster", "status")["leader_id"]
    for m in cli("m1", "machines")["items"]:
        if m["id"] == lead:
            return f"m{int(m['address'].rsplit(':', 1)[0].rsplit('.', 1)[1]) - 10}"
    raise RuntimeError("no leader machine")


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
    """The Docker events of every machine (with each container's mounts, image and address), a
    listing of each machine's containers every second, and each ingress's upstream hosts file every
    100 ms."""

    def __init__(self):
        self.events, self.listings, self.hosts = [], [], []
        self.lock = threading.Lock()
        self.procs = []
        self.pool = concurrent.futures.ThreadPoolExecutor(12)

    def spawn(self, machine, script, sink):
        p = subprocess.Popen(["docker", "exec", container(machine), "bash", "-c", script],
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
            self.spawn(m, "echo $$ > /tmp/cor210-events.pid; exec docker events --filter type=container "
                          "--format '{{json .}}'", self.event)
            self.spawn(m, LIST_LOOP, self.listing)
        for m in INGRESS:
            self.spawn(m, HOSTS_LOOP, self.host)

    def stop(self):
        for m in MACHINES:
            mx(m, "bash", "-c", "kill $(cat /tmp/cor210-*.pid) 2>/dev/null; rm -f /tmp/cor210-*.pid", check=False)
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
               "at": int(attrs.get("nca.allocated_at", 0)), "ip": attrs.get("nca.ip")}
        if action == "kill":
            rec["signal"] = attrs.get("signal")
        with self.lock:
            self.events.append(rec)
        if action == "create":
            self.pool.submit(self.mounts, machine, rec)

    def mounts(self, machine, rec):
        try:
            info = json.loads(mx(machine, "docker", "inspect", "--format",
                                 '{"mounts":{{json .Mounts}},"image":{{json .Config.Image}}}', rec["c"]))
            rec["mounts"] = [{"destination": x["Destination"], "source": x.get("Source")} for x in info["mounts"]]
            rec["image"] = info["image"]
        except Exception as exc:
            rec["inspect_error"] = repr(exc)[:200]

    def listing(self, machine, line):
        t, _, rest = line.partition("|")
        with self.lock:
            self.listings.append((float(t), machine, [tuple(x.split(",")) for x in rest.split()]))

    def host(self, machine, line):
        t, _, rest = line.partition("|")
        table = collections.defaultdict(list)
        for entry in rest.split(";"):
            parts = entry.split()
            for name in parts[1:]:
                table[name.rsplit("-", 1)[0]].append(parts[0])
        with self.lock:
            self.hosts.append((float(t), machine, {k: sorted(v) for k, v in table.items() if k.startswith("c210")}))

    def app_events(self, app):
        with self.lock:
            return [dict(e) for e in self.events if e["alloc"].split("/")[0] == app]

    def live_containers(self, app):
        out = {}
        for e in self.app_events(app):
            c = out.setdefault(e["c"], {"gen": e["gen"], "destroyed": False})
            if e["a"] == "destroy":
                c["destroyed"] = True
        return [c for c in out.values() if not c["destroyed"]]

    def upstreams(self, machine, app):
        with self.lock:
            for _, m, table in reversed(self.hosts):
                if m == machine:
                    return table.get(app, [])
        return []


REC = Recorder()


class Load(threading.Thread):
    """20 requests a second, open loop, a new connection each, to the two ingress machines in turn.
    No retries."""

    def __init__(self, domain, rate=20):
        super().__init__(daemon=True)
        self.domain, self.rate = domain, rate
        self.stopping = threading.Event()
        self.results = []
        self.pool = concurrent.futures.ThreadPoolExecutor(200)

    def one(self, ingress):
        r = {"t": time.time(), "in": ingress}
        conn = http.client.HTTPConnection(ip_of(ingress), 80, timeout=10)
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
            "m": p.machine_id, "addr": [str(a) for a in p.addresses], "image": str(p.image)}


class Sampler(threading.Thread):
    """`apps.pods(app)` every `interval` seconds."""

    def __init__(self, app, interval):
        super().__init__(daemon=True)
        self.app, self.interval = app, interval
        self.cluster = client("m2")
        self.stopping = threading.Event()
        self.samples, self.errors = [], []

    def run(self):
        nxt = time.monotonic()
        while not self.stopping.is_set():
            t = time.time()
            try:
                self.samples.append({"t": t, "pods": [pod_row(p) for p in self.cluster.apps.pods(self.app)],
                                     "t_end": time.time()})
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
def sql(machine, query, timeout=600):
    return mx(machine, "sqlite3", "-cmd", ".timeout 10000", "-separator", "|", "/var/lib/nca/state.db", query,
              timeout=timeout)


def audit_seq(machine):
    return int(sql(machine, "SELECT coalesce(max(seq),0) FROM cor210_audit").strip())


def manifest_digest(tag):
    port = subprocess.run(["docker", "port", f"{PREFIX}-registry", "5000/tcp"], capture_output=True, text=True,
                          check=True).stdout.split()[0]
    req = urllib.request.Request(f"http://{port}/v2/live/cor210/manifests/{tag}", method="HEAD", headers={
        "Accept": "application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json, "
                  "application/vnd.docker.distribution.manifest.list.v2+json, "
                  "application/vnd.docker.distribution.manifest.v2+json"})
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


def settled(cluster, app, scale, above=0, routed=False):
    pods = cluster.apps.pods(app)
    cons = REC.live_containers(app)
    if len(pods) != scale or len(cons) != scale or not all(p.ready and p.generation > above for p in pods):
        return None
    if any(c["gen"] <= above for c in cons):
        return None
    if routed:
        want = sorted(str(a).split("/")[0] for p in pods for a in p.addresses)
        if any(REC.upstreams(m, app) != want for m in INGRESS):
            return None
    return pods


def web(app_id, tag, scale, *, domain=None, volume=False):
    return App(app_id, image=image(tag), port=8080, health="/health", scale=scale,
               routes=[Route(domain, https=False)] if domain else None,
               volumes={"/data": Volume("data", type="local", size="1Gi", retain=False)} if volume else None,
               reserved_cpu=0.1, max_cpu=1, reserved_memory="64Mi")


def revisions(cluster, app):
    return [r.id for r in cluster.apps.history(app)]


def volume_rows(cluster, app):
    return [{"slot": v.slot, "machine": v.machine_id, "id": v.id, "state": str(v.state), "type": str(v.type)}
            for v in cluster.volumes.list(app_id=app)]


def write(directory, name, value):
    with open(os.path.join(directory, name), "w") as f:
        json.dump(value, f, default=str)


def rollout(part, app, scale, *, interval, routed=False, volume=False):
    """One rollout of v1 to v2 with every recorder on."""
    directory = os.path.join(OUT, part)
    os.makedirs(directory, exist_ok=True)
    domain = f"{app}.test" if routed else None
    res = {"part": part, "app": app, "scale": scale, "interval": interval, "domain": domain,
           "uptime_start": open("/proc/loadavg").read().strip()}
    began = time.time()
    cluster = client("m1")
    try:
        res["digest_v1"], res["digest_v2"] = manifest_digest("v1"), manifest_digest("v2")
        if part == "p6live":
            persistent = App("c210pp", image=image("v1"), scale=3,
                             volumes={"/data": Volume("data", type="persistent", size="1Gi")})
            try:
                cluster.deploy(persistent, dry_run=True)
                res["persistent_without_handler"] = "accepted by the preview"
            except Exception as exc:
                res["persistent_without_handler"] = f"{type(exc).__name__}: {exc}"[:600]
        res["leader_start"] = leader_machine()
        cluster.deploy(web(app, "v1", scale, domain=domain, volume=volume)).wait_ready(timeout="5m")
        first = wait_for(f"{app} settled on v1", lambda: settled(cluster, app, scale, routed=routed), 180)
        time.sleep(3)
        res["before"] = [pod_row(p) for p in first]
        res["history_before"] = revisions(cluster, app)
        if volume:
            res["volumes_before"] = volume_rows(cluster, app)
        loader = Load(domain) if routed else None
        sampler = Sampler(app, interval)
        if loader:
            loader.start()
        sampler.start()
        time.sleep(3)
        leader = leader_machine()
        res["audit_machine"] = leader
        res["seq_start"] = audit_seq(leader)
        res["t_window_start"] = time.time()
        old = max(p.generation for p in first)
        try:
            res["t_deploy"] = time.time()
            deployment = cluster.deploy(web(app, "v2", scale, domain=domain, volume=volume))
            res["t_deploy_answered"] = time.time()
            last = wait_for(f"{app} on v2", lambda: settled(cluster, app, scale, old, routed), 300, interval)
            res["t_done_seen"] = time.time()
            res["after"] = [pod_row(p) for p in last]
            deployment.wait_ready(timeout="5m")
            res["deployment_state"] = str(deployment.status().state)
        except Exception:
            res["error"] = traceback.format_exc()[-1500:]
        time.sleep(5)
        res["t_window_end"] = time.time()
        res["seq_end"] = audit_seq(leader)
        sampler.finish()
        if loader:
            loader.finish()
            res["load"] = loader.results
        res["samples"], res["sample_errors"] = sampler.samples, sampler.errors
        res["history_after"] = revisions(cluster, app)
        if volume:
            res["volumes_after"] = volume_rows(cluster, app)
        res["containers_after"] = {m: mx(m, "docker", "ps", "-a", "--filter", "label=nca.alloc", "--format",
                                         '{{.ID}} {{.Label "nca.alloc"}} {{.Label "nca.generation"}} {{.State}}')
                                      .split("\n") for m in MACHINES}
        res["leader_end"] = leader_machine()
        res["recorders_alive"] = REC.alive()
        # What the files hold ends here: the removal below is not part of the rollout.
        write(directory, "events.json", REC.app_events(app))
        with REC.lock:
            write(directory, "hosts.json", list(REC.hosts))
            write(directory, "listings.json", list(REC.listings))
        for m in MACHINES:
            with gzip.open(os.path.join(directory, f"audit-{m}.txt.gz"), "wt") as f:
                f.write(sql(m, "SELECT seq,t,tbl,op,instance,generation,allocated_at,state,status,machine,num "
                               "FROM cor210_audit ORDER BY seq"))
        cluster.apps.remove(app)
        wait_for(f"{app} containers gone", lambda: not REC.live_containers(app), 180, 0.5)
    except Exception:
        res["crash"] = traceback.format_exc()[-2000:]
        say(res["crash"])
    res["uptime_end"] = open("/proc/loadavg").read().strip()
    res["seconds"] = round(time.time() - began)
    write(directory, "part.json", res)
    with REC.lock:
        REC.hosts.clear()
        REC.listings.clear()
    say("part", part, "done in", res["seconds"], "s, load", res["uptime_end"])


PARTS = {
    "p1": lambda: rollout("p1", "c210p3", 3, interval=0.1, routed=True),
    "p2": lambda: rollout("p2", "c210p1", 1, interval=0.1, routed=True),
    "p3": lambda: rollout("p3", "c210v", 3, interval=0.1, routed=True, volume=True),
    "p5live": lambda: rollout("p5live", "c210l", 4, interval=0.2),
    "p6live": lambda: rollout("p6live", "c210w", 3, interval=0.2, volume=True),
}


def main():
    global OUT
    OUT = sys.argv[1]
    os.makedirs(OUT, exist_ok=True)
    open(os.path.join(OUT, "live"), "w").close()
    write(OUT, "cluster.json", {"machines": cli("m1", "machines"), "cluster": cli("m1", "cluster", "status")})
    REC.start()
    time.sleep(2)
    try:
        for name in sys.argv[2:]:
            say("part", name)
            PARTS[name]()
    finally:
        REC.stop()


if __name__ == "__main__":
    main()
