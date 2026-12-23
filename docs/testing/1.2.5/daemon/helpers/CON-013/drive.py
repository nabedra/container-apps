#!/usr/bin/env python3
"""CON-013, the live cluster: drive the rollout sequence and record what every machine does.
`analyze.py` judges it.

    CON013_MACHINES=m1,m2,m3 CON013_SEEDS=1001 python3 drive.py OUT_DIR

The cluster must be up (`run.sh`): proxy.py stands on every machine's Docker socket, fails the first
two start attempts of every allocation and moves the tag before each failure.

First the record's sequence: one seed, one app of 6 replicas in its own repository with four tags: a, b, c, d
(generations 1 to 4). It deploys a and waits for 6 ready, deploys b, deploys c once 2 replicas are
ready at b, deploys d once 1 replica is ready at c, and waits until all 6 are ready at d with no other
pod left. `random.Random(13000 + seed)` draws the controller of each deploy, and for c and d when
exactly the deploy is sent after its condition holds: "now" (0 to 0.5 s after it), or "retry" (0 to
2.5 s after the next new pod of the generation being superseded has failed a start attempt, so its
retry races the deploy).

Then, after every daemon was restarted, the directed rounds: three, each one app of one replica: deploy a, deploy b, hold the first start of
b's container, deploy c, answer that start with a failure once the machine's view no longer lists the
allocation, and record what is created or started for it afterwards.

Recorded in OUT_DIR: the deploys and conditions (driver.jsonl), every change of each machine's own
view (views-*.jsonl), each machine's Docker events (docker-events-*.jsonl), a listing with
`docker inspect` of every machine's pod containers every second (samples.json), the committed cluster
events (events.jsonl). The admin API key is read from the cluster's work directory and never written.
"""
import copy
import hashlib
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
import uuid
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, *[".."] * 6))
sys.path.insert(0, os.path.join(ROOT, "sdk", "python", "src"))

import nabedra_container_apps as nca  # noqa: E402
from nabedra_container_apps._key import ApiKey  # noqa: E402


class Live:
    """The machines of the 1.2.5 fixture (`helpers/shared/cluster.sh`)."""
    PREFIX = os.environ["FIX_PREFIX"]
    SUBNET = os.environ["FIX_SUBNET"]
    ADMIN_PORT = 7400

    def container(self, m):
        return f"{self.PREFIX}-{m}"

    def ip_of(self, m):
        return f"{self.SUBNET}.{10 + int(m[1:])}"

    def mx(self, m, *args, timeout=90, check=True):
        return subprocess.run(["docker", "exec", self.container(m), *args], capture_output=True, text=True,
                              timeout=timeout, check=check).stdout

    def cli(self, m, *args):
        return json.loads(self.mx(m, "nca", "--json", *args))

    def api_key(self):
        with open(os.path.join(os.environ["FIX_WORK"], "api_key")) as f:
            return f.read().strip()


live = Live()

OUT = sys.argv[1]
MACHINES = os.environ["CON013_MACHINES"].split(",")
CONTROLLERS = ["m1", "m2", "m3"]
MACHINES_ALL = MACHINES


def seed_list(text):
    lo, _, hi = text.partition("-")
    return list(range(int(lo), int(hi or lo) + 1))


SEEDS = seed_list(os.environ.get("CON013_SEEDS", "1-50"))
PARALLEL = int(os.environ.get("CON013_PARALLEL", "1"))
SAMPLE = float(os.environ.get("CON013_SAMPLE", "1"))
REPLICAS = 6
SEED_BASE = 13000
REG = f"{live.SUBNET}.29:5000"
COMMAND = ["sh", "-c", 'trap "exit 0" TERM; while :; do sleep 1 & wait $!; done']
INSPECT = ('{{.Id}}|{{.Image}}|{{.Config.Image}}|{{index .Config.Labels "nca.alloc"}}|'
           '{{index .Config.Labels "nca.generation"}}|{{index .Config.Labels "nca.allocated_at"}}|{{.State.Status}}')
LIST = ("docker ps -aq --no-trunc --filter label=nca.alloc | xargs -r docker inspect --format '%s' 2>/dev/null; true"
        % INSPECT)

lock = threading.Lock()
retries = []
problems = []
injected = []          # the proxy's injected lines, tailed from attempts.jsonl


def say(text):
    line = f"{time.strftime('%H:%M:%S')} load {open('/proc/loadavg').read().split()[0]} {text}"
    with lock:
        print(line, flush=True)


def record(row):
    with lock:
        with open(os.path.join(OUT, "driver.jsonl"), "a") as f:
            f.write(json.dumps(row, separators=(",", ":")) + "\n")


def problem(text):
    with lock:
        problems.append(text)
    say("PROBLEM " + text)


# -- the registry: one repository of four tags per seed ---------------------------------------------

PORT = subprocess.run(["docker", "port", f"{live.PREFIX}-registry", "5000/tcp"], capture_output=True, text=True,
                      check=True).stdout.split()[0]
ACCEPT = ", ".join(["application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json",
                    "application/vnd.oci.image.manifest.v1+json", "application/vnd.docker.distribution.manifest.v2+json"])
SOURCE = "live/busybox"


def reg(method, path, body=None, headers=None):
    url = path if path.startswith("http") else f"http://{PORT}{path}"
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.headers, r.read()


def manifest(repo, ref):
    headers, body = reg("GET", f"/v2/{repo}/manifests/{ref}", headers={"Accept": ACCEPT})
    return json.loads(body), headers["Docker-Content-Digest"]


def base_image():
    doc, _ = manifest(SOURCE, "stable")
    if "manifests" in doc:
        arch = {"x86_64": "amd64", "aarch64": "arm64"}[os.uname().machine]
        child = [x for x in doc["manifests"] if x.get("platform", {}).get("architecture") == arch
                 and x.get("platform", {}).get("os") == "linux"][0]
        doc, _ = manifest(SOURCE, child["digest"])
    _, config = reg("GET", f"/v2/{SOURCE}/blobs/{doc['config']['digest']}")
    return doc, json.loads(config)


def upload_blob(repo, data):
    digest = "sha256:" + hashlib.sha256(data).hexdigest()
    headers, _ = reg("POST", f"/v2/{repo}/blobs/uploads/", b"")
    location = headers["Location"]
    reg("PUT", f"{location}{'&' if '?' in location else '?'}digest={digest}", data,
        {"Content-Type": "application/octet-stream"})
    return digest


def make_images(part):
    """Each seed's repository with tags a to d, four images that differ in their config. Returns the
    pushed digest and config digest of each, and writes images.json for the proxy."""
    base_manifest, base_config = base_image()
    images = {"digests": {}, "repos": {}}
    pushed = {}
    images["tags"] = {}
    for seed in SEEDS:
        repo = f"live/c013/{part}-{seed}"
        for layer in base_manifest["layers"]:
            reg("POST", f"/v2/{repo}/blobs/uploads/?mount={layer['digest']}&from={SOURCE}", b"")
        images["repos"][repo] = {"manifest": base_manifest, "config": base_config}
        pushed[seed] = {}
        for tag in "abcd":
            config = copy.deepcopy(base_config)
            config.setdefault("config", {})["Labels"] = {"c013": f"{repo}:{tag} pinned"}
            blob = json.dumps(config, separators=(",", ":")).encode()
            doc = copy.deepcopy(base_manifest)
            doc["config"] = dict(doc["config"], digest=upload_blob(repo, blob), size=len(blob))
            reg("PUT", f"/v2/{repo}/manifests/{tag}", json.dumps(doc, separators=(",", ":")).encode(),
                {"Content-Type": doc["mediaType"]})
            _, digest = manifest(repo, tag)
            images["digests"][digest] = {"repo": repo, "tag": tag}
            images["tags"][f"{repo}:{tag}"] = digest
            pushed[seed][tag] = {"digest": digest, "config": doc["config"]["digest"]}
    directed = {}
    for n in range(1, ROUNDS + 1):
        repo = f"live/c013/directed-{n}"
        for layer in base_manifest["layers"]:
            reg("POST", f"/v2/{repo}/blobs/uploads/?mount={layer['digest']}&from={SOURCE}", b"")
        images["repos"][repo] = {"manifest": base_manifest, "config": base_config}
        for tag in "abc":
            config = copy.deepcopy(base_config)
            config.setdefault("config", {})["Labels"] = {"c013": f"{repo}:{tag} pinned"}
            blob = json.dumps(config, separators=(",", ":")).encode()
            doc = copy.deepcopy(base_manifest)
            doc["config"] = dict(doc["config"], digest=upload_blob(repo, blob), size=len(blob))
            reg("PUT", f"/v2/{repo}/manifests/{tag}", json.dumps(doc, separators=(",", ":")).encode(),
                {"Content-Type": doc["mediaType"]})
            _, digest = manifest(repo, tag)
            images["digests"][digest] = {"repo": repo, "tag": tag, "directed": True}
            images["tags"][f"{repo}:{tag}"] = digest
        directed[n] = repo
    with open(os.path.join(OUT, "images.json"), "w") as f:
        json.dump(images, f)
    return pushed


# -- the API -----------------------------------------------------------------------------------------

KEY = live.api_key()
CTX = ApiKey.parse(KEY).tls_context()
CLIENTS = {m: nca.Cluster(f"https://{live.ip_of(m)}:{live.ADMIN_PORT}", api_key=KEY) for m in CONTROLLERS}


def call(what, fn):
    """`fn()`; an answer that names no leader (503) or a broken connection is retried for up to 30 s,
    each retry counted. An unknown outcome is never resent."""
    first = time.time()
    while True:
        try:
            return fn()
        except nca.UnknownOutcomeError:
            raise
        except (nca.UnavailableError, nca.TransportError) as e:
            if time.time() - first > 30:
                raise
            with lock:
                retries.append({"t": time.time(), "what": what, "error": f"{type(e).__name__}: {e}"[:200]})
            time.sleep(0.5)


def get_json(path):
    headers = {"Authorization": "Bearer " + ApiKey.parse(KEY).bearer(), "Accept": "application/json", "X-NCA-API-Version": "3",
               "X-Request-Id": "req_" + uuid.uuid4().hex}
    conn = http.client.HTTPSConnection(live.ip_of("m1"), live.ADMIN_PORT, context=CTX, timeout=60)
    try:
        conn.request("GET", path, headers=headers)
        r = conn.getresponse()
        text = r.read().decode("utf-8", "replace")
        if r.status != 200:
            raise RuntimeError(f"GET {path}: {r.status} {text[:200]}")
        return json.loads(text)
    finally:
        conn.close()


def write_events():
    token, cursor, n = None, 0, 0
    with open(os.path.join(OUT, "events.jsonl"), "w") as f:
        while True:
            path = f"/v3/events?limit=1000&cursor={cursor}" + (f"&page_token={token}" if token else "")
            page = call("events", lambda: get_json(path))
            for e in page["items"]:
                if e["type"].startswith(("pod.", "app.")):
                    f.write(json.dumps({k: e[k] for k in ("id", "type", "timestamp", "app_id", "data")},
                                       separators=(",", ":")) + "\n")
                    n += 1
            token = page.get("next_page_token")
            if not token:
                return n


# -- observers ---------------------------------------------------------------------------------------

class DockerEvents:
    def __init__(self, machine):
        self.path = os.path.join(OUT, f"docker-events-{machine}.jsonl")
        self.proc = subprocess.Popen(
            ["docker", "exec", live.container(machine), "docker", "events", "--format", "{{json .}}",
             "--filter", "type=container", "--filter", "event=create", "--filter", "event=start",
             "--filter", "event=die", "--filter", "event=destroy"], stdout=subprocess.PIPE, text=True)
        self.thread = threading.Thread(target=self.read, daemon=True)
        self.thread.start()

    def read(self):
        with open(self.path, "w", buffering=1) as out:
            for line in self.proc.stdout:
                e = json.loads(line)
                a = e["Actor"]["Attributes"]
                if "nca.alloc" not in a:
                    continue
                out.write(json.dumps({"ns": e["timeNano"], "e": e["Action"], "id": e["Actor"]["ID"],
                                      "alloc": a.get("nca.alloc"), "gen": a.get("nca.generation"),
                                      "at": a.get("nca.allocated_at"), "image": a.get("image")},
                                     separators=(",", ":")) + "\n")

    def stop(self):
        self.proc.terminate()
        self.thread.join(timeout=10)


def inspect_all(machine):
    return [line.split("|") for line in live.mx(machine, "sh", "-c", LIST, timeout=90, check=False).splitlines()
            if line.count("|") == 6]


class Sampler:
    """`docker inspect` of every pod container of one machine, over and over."""

    def __init__(self, machine):
        self.machine, self.seen, self.sweeps, self.rows, self.longest = machine, {}, 0, 0, 0.0
        self.done = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self):
        last = None
        while not self.done.is_set():
            began = time.time()
            try:
                rows = inspect_all(self.machine)
            except Exception as e:  # noqa: BLE001
                problem(f"sampler {self.machine}: {e}")
                rows = []
            if last is not None:
                self.longest = max(self.longest, began - last)
            last = began
            self.sweeps += 1
            self.rows += len(rows)
            for cid, image_id, config_image, alloc, gen, at, status in rows:
                key = (cid, image_id, config_image, alloc, gen, at)
                seen = self.seen.setdefault(key, {"first": began, "last": began, "n": 0, "states": []})
                seen["last"], seen["n"] = began, seen["n"] + 1
                if status not in seen["states"]:
                    seen["states"].append(status)
            self.done.wait(max(0.0, SAMPLE - (time.time() - began)))

    def stop(self):
        self.done.set()
        self.thread.join(timeout=100)
        return {"machine": self.machine, "sweeps": self.sweeps, "rows": self.rows,
                "longest_interval": round(self.longest, 2),
                "containers": [dict(zip(("cid", "image_id", "config_image", "alloc", "gen", "at"), k), **v)
                               for k, v in self.seen.items()]}


def tail_attempts(done):
    path = os.path.join(OUT, "attempts.jsonl")
    with open(path) as f:
        buf = ""
        while not done.is_set():
            chunk = f.read()
            if not chunk:
                time.sleep(0.05)
                continue
            buf += chunk
            *lines, buf = buf.split("\n")
            for line in lines:
                row = json.loads(line)
                if row.get("injected"):
                    with lock:
                        injected.append(row)


def first_failure_after(app, gen, after):
    """The first failed attempt 1 of a new allocation of `app` at `gen` that arrived after `after`. A
    failed pull names no allocation: its waiting list does."""
    with lock:
        rows = list(injected)
    for row in rows:
        if row["t"] <= after:
            continue
        if row["injected"] in ("create", "start") and row["alloc"].startswith(app + "/") and row["gen"] == gen:
            return row
        if row["injected"] == "pull" and any(k[0].startswith(app + "/") and k[1] == gen for k in row["waiting"]):
            return row
    return None


# -- one seed ----------------------------------------------------------------------------------------

def wait(what, fn, timeout, every=0.2):
    deadline = time.time() + timeout
    while True:
        value = fn()
        if value:
            return value
        if time.time() > deadline:
            raise TimeoutError(f"{what}: not within {timeout} s")
        time.sleep(every)


def run_seed(part, seed, pushed):
    rng = random.Random(SEED_BASE + seed)
    app_id = f"{part}-{seed}"
    repo = f"live/c013/{part}-{seed}"
    plan = {"controllers": [rng.choice(CONTROLLERS) for _ in "abcd"], "b_delay": rng.uniform(0, 1),
            "c": {"mode": rng.choice(["now", "retry", "retry"]), "now": rng.uniform(0, 0.5),
                  "retry": rng.uniform(0, 2.5)},
            "d": {"mode": rng.choice(["now", "retry", "retry"]), "now": rng.uniform(0, 0.5),
                  "retry": rng.uniform(0, 2.5)}}
    record({"seed": seed, "app": app_id, "step": "plan", "rng": SEED_BASE + seed, "plan": plan,
            "tags": list("abcd"), "pushed": pushed[seed], "t": time.time(), "load": os.getloadavg()[0]})
    pins = {}
    api = CLIENTS["m1"]

    def deploy(tag, index):
        controller = plan["controllers"][index]
        app = nca.App(app_id, image=f"{REG}/{repo}:{tag}", command=COMMAND, port=None, reserved_cpu=0.01,
                      reserved_memory="16Mi", scale=REPLICAS, stop_timeout="2s")
        sent = time.time()
        receipt = call(f"deploy {app_id} {tag}", lambda: CLIENTS[controller].deploy(app))
        answered = time.time()
        history = call("history", lambda: api.apps.history(app_id))
        entry = [r for r in history if r.id == receipt.revision][0]
        resolved = list(entry.resolved_images.values())
        pins[tag] = resolved[0].split("@", 1)[1]
        record({"seed": seed, "app": app_id, "step": f"deploy {tag}", "t": sent, "answered": answered,
                "controller": controller, "revision": receipt.revision, "action": receipt.action,
                "pin": pins[tag], "resolved_images": entry.resolved_images})

    def pods():
        return call("pods", lambda: api.apps.pods(app_id))

    def ready_at(tag):
        return [p for p in pods() if p.ready and p.image.endswith("@" + pins[tag])]

    def all_at(tag):
        got = pods()
        return len(got) == REPLICAS and all(p.ready and p.image.endswith("@" + pins[tag]) for p in got) and got

    def superseding(tag, need, previous, key, index):  # noqa: E306
        """Deploy `tag` once `need` replicas are ready at `previous`."""
        ready = wait(f"{need} ready at {previous}", lambda: len(r := ready_at(previous)) >= need and r, 300)
        held = time.time()
        generation = ready[0].generation
        choice = plan[key]
        trigger = None
        if choice["mode"] == "retry":
            try:
                trigger = wait("a failed first attempt", lambda: first_failure_after(app_id, generation, held),
                               45, 0.05)
            except TimeoutError:
                trigger = None
        delay = choice["retry"] if trigger else choice["now"]
        time.sleep(delay)
        got = pods()
        record({"seed": seed, "app": app_id, "step": f"condition {tag}", "t": held, "ready_at_previous": len(ready),
                "previous_generation": generation, "mode": choice["mode"], "trigger": trigger and trigger["t"],
                "delay": round(delay, 3), "need": need,
                "pods_at_deploy": [[p.id, p.generation, p.ready, str(p.state)] for p in got]})
        deploy(tag, index)

    try:
        deploy("a", 0)
        wait("6 ready at a", lambda: all_at("a"), 300)
        time.sleep(plan["b_delay"])
        deploy("b", 1)
        superseding("c", 2, "b", "c", 2)
        superseding("d", 1, "c", "d", 3)
        final = wait("6 ready at d, no other pod", lambda: all_at("d"), 600)
        state = wait("app ready", lambda: call("status", lambda: api.apps.status(app_id)).state == "ready" and "ready", 120)
        time.sleep(3)
        containers = []
        for m in MACHINES:
            containers += [[m] + row for row in inspect_all(m) if row[3].startswith(app_id + "/")]
        record({"seed": seed, "app": app_id, "step": "final", "t": time.time(), "state": state,
                "pods": [[p.id, p.generation, p.ready, p.image, p.machine_id] for p in final],
                "containers": containers})
        say(f"seed {seed} done: c {plan['c']['mode']}, d {plan['d']['mode']}, {len(containers)} containers")
    except Exception as e:  # noqa: BLE001
        problem(f"seed {seed}: {type(e).__name__}: {e}")
        record({"seed": seed, "app": app_id, "step": "failed", "t": time.time(), "error": f"{type(e).__name__}: {e}",
                "where": traceback.format_exc()[-600:]})
    finally:
        try:
            call("remove", lambda: api.apps.remove(app_id))
            wait("containers gone", lambda: not [1 for m in MACHINES for row in inspect_all(m)
                                                 if row[3].startswith(app_id + "/")], 180, 2)
        except Exception as e:  # noqa: BLE001
            problem(f"seed {seed} removal: {type(e).__name__}: {e}")


ROUNDS = 3


def restart_daemons():
    """A daemon gives up its own pod network after three pods that started only on Docker's; the
    directed rounds begin with daemons that have it."""
    for m in MACHINES:
        live.mx(m, "systemctl", "restart", "nca")
        wait(f"NCA socket on {m}", lambda: subprocess.run(
            ["docker", "exec", live.container(m), "test", "-S", "/run/nca/nca.sock"]).returncode == 0, 60, 1)

    def all_active():
        try:
            items = live.cli("m1", "machines")["items"]
            return live.cli("m1", "cluster", "status")["leader_id"] and \
                len(items) == len(MACHINES) and all(x["state"] == "active" for x in items)
        except (subprocess.CalledProcessError, ValueError, KeyError):
            return False

    wait("every machine active again", all_active, 120, 2)
    time.sleep(15)
    record({"step": "restarted", "t": time.time()})


def directed_round(n):
    """The first start of generation 2 fails only after the view has dropped its allocation."""
    app_id = f"directed{n}"
    repo = f"live/c013/directed-{n}"
    api = CLIENTS["m1"]
    row = {"step": "directed", "round": n, "app": app_id}
    hold = os.path.join(OUT, "hold.json")

    def deploy(tag):
        app = nca.App(app_id, image=f"{REG}/{repo}:{tag}", command=COMMAND, port=None, reserved_cpu=0.01,
                      reserved_memory="16Mi", scale=1, stop_timeout="2s")
        row[f"deploy_{tag}"] = time.time()
        call(f"deploy {app_id} {tag}", lambda: api.deploy(app))

    def ready(generation):
        got = call("pods", lambda: api.apps.pods(app_id))
        return len(got) == 1 and got[0].ready and got[0].generation == generation

    def rows(op):
        with open(os.path.join(OUT, "attempts.jsonl")) as f:
            return [r for line in f if (r := json.loads(line))["op"] == op and r["alloc"].startswith(app_id + "/")]

    try:
        deploy("a")
        wait("ready at a", lambda: ready(1), 120)
        with open(hold, "w") as f:
            json.dump({"repo": repo, "tag": "b"}, f)
        deploy("b")
        wait("the start of b held", lambda: rows("held"), 120, 0.05)
        deploy("c")
        wait("the held start answered", lambda: rows("released"), 60, 0.05)
        wait("ready at c, no other pod", lambda: ready(3), 120)
        time.sleep(5)
        containers = []
        for m in MACHINES:
            containers += [[m] + r for r in inspect_all(m) if r[3].startswith(app_id + "/")]
        row["containers"] = containers
        say(f"directed round {n} done")
    except Exception as e:  # noqa: BLE001
        row["error"] = f"{type(e).__name__}: {e}"
        problem(f"directed round {n}: {type(e).__name__}: {e}")
    finally:
        row["t"] = time.time()
        record(row)
        if os.path.exists(hold):
            os.unlink(hold)
        try:
            call("remove", lambda: api.apps.remove(app_id))
            wait("containers gone", lambda: not [1 for m in MACHINES for r in inspect_all(m)
                                                 if r[3].startswith(app_id + "/")], 120, 2)
        except Exception as e:  # noqa: BLE001
            problem(f"directed round {n} removal: {type(e).__name__}: {e}")


def main():
    part = os.environ.get("CON013_PART", "seeds")
    say(f"part {part}: seeds {SEEDS[0]}-{SEEDS[-1]}, {PARALLEL} at a time, machines {','.join(MACHINES)}")
    status = live.cli("m1", "cluster", "status")
    say(f"leader {status['leader_id']}, voters {status['voter_ids']}")
    record({"step": "cluster", "part": part, "leader": status["leader_id"], "voters": status["voter_ids"],
            "machines": [[x["id"], x["role"]] for x in live.cli("m1", "machines")["items"]], "t": time.time()})
    pushed = make_images(part)
    stopfile = os.path.join(OUT, "stop-observers")
    observers = [subprocess.Popen([sys.executable, os.path.join(HERE, "observe.py"), live.container(m),
                                   os.path.join(OUT, f"views-{m}.jsonl"), stopfile]) for m in MACHINES]
    events = [DockerEvents(m) for m in MACHINES]
    samplers = [Sampler(m) for m in MACHINES]
    done = threading.Event()
    tail = threading.Thread(target=tail_attempts, args=(done,), daemon=True)
    tail.start()
    time.sleep(2)
    began = time.time()
    with ThreadPoolExecutor(PARALLEL) as pool:
        list(pool.map(lambda s: run_seed(part, s, pushed), SEEDS))
    try:
        restart_daemons()
        for n in range(1, ROUNDS + 1):
            directed_round(n)
    except Exception as e:  # noqa: BLE001
        problem(f"directed rounds: {type(e).__name__}: {e}")
    time.sleep(10)
    say(f"seeds done in {time.time() - began:.0f} s")
    with open(os.path.join(OUT, "samples.json"), "w") as f:
        json.dump([s.stop() for s in samplers], f, separators=(",", ":"))
    open(stopfile, "w").close()
    for p in observers:
        p.wait(timeout=30)
    os.unlink(stopfile)
    for e in events:
        e.stop()
    done.set()
    n = write_events()
    say(f"{n} app and pod events, {len(retries)} API retries, {len(problems)} problems")
    record({"step": "end", "t": time.time(), "retries": retries, "problems": problems,
            "leader": live.cli("m1", "cluster", "status")["leader_id"]})
    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    main()
