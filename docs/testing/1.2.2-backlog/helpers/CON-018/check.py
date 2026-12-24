#!/usr/bin/env python3
"""CON-018: drive rollouts, rotate the referenced secret at chosen moments and record what every
container holds. `analyze.py` judges it.

    CON018_PART=seeds CON018_MACHINES=m1,...,m6 CON018_SEEDS=1-50 CON018_PARALLEL=5 python3 check.py OUT_DIR
    CON018_PART=live  CON018_MACHINES=m1,m2,m3  CON018_SEEDS=1001                   python3 check.py OUT_DIR

The cluster must be up (`cluster.sh up N OUT_DIR`), with proxy.py on every machine's Docker socket.

A rotation is `cluster.secrets.set(name, <new random value>)`. One seed is one app and one secret of
its own. `seeds`: the secret is set and the app deployed (image a), then three rounds in an order the
seed draws, each a deploy of the next image (b, c, d) with one rotation:

  commit  the set is sent as soon as the deploy call has answered;
  first   0 to 0.3 s after the first container of the deploy's generation has been started;
  retry   after a start attempt of the deploy's generation has failed: 0 to 0.8 s after the first
          failure, or 0 to 1.8 s after a failed `start` (the second failure of its allocation).

After each rotation the variable is read again inside every running container of the app, and one
running container of an older generation is then killed or removed with `docker rm -f` (the seed
draws), so that a pod of that generation is restarted after the rotation.
`live`: one rollout with one rotation at the `first` moment, and no kill.

Recorded in OUT_DIR: every write with the version it gave (driver.jsonl), each machine's Docker events
(docker-events-*.jsonl), the hash of the variable read inside every running container after every start
(samples.jsonl). Of every secret value only its SHA-256 is written. The admin API key is read from the
cluster's work directory and never written.
"""
import copy
import hashlib
import json
import os
import random
import secrets
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, *[".."] * 5))
sys.path.insert(0, os.path.join(ROOT, "sdk", "python", "src"))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))

import live  # noqa: E402
import nabedra_container_apps as nca  # noqa: E402

OUT = sys.argv[1]
PART = os.environ["CON018_PART"]
MACHINES = os.environ["CON018_MACHINES"].split(",")
CONTROLLERS = ["m1", "m2", "m3"]


def seed_list(text):
    lo, _, hi = text.partition("-")
    return list(range(int(lo), int(hi or lo) + 1))


SEEDS = seed_list(os.environ["CON018_SEEDS"])
PARALLEL = int(os.environ.get("CON018_PARALLEL", "5"))
SAMPLE = float(os.environ.get("CON018_SAMPLE", "1"))
REPLICAS = 3
SEED_BASE = 18000
TAGS = "abcd" if PART == "seeds" else "ab"
REG = f"{live.SUBNET}.29:5000"
VARIABLE = "C018_SECRET"
COMMAND = ["sh", "-c", 'trap "exit 0" TERM; while :; do sleep 1 & wait $!; done']
LIST = ("ids=$(docker ps -q --no-trunc --filter label=nca.alloc); [ -z \"$ids\" ] && exit 0; "
        "docker inspect --format '{{.Id}}|{{.State.StartedAt}}|{{index .Config.Labels \"nca.alloc\"}}|"
        "{{index .Config.Labels \"nca.generation\"}}|{{index .Config.Labels \"nca.allocated_at\"}}|"
        "{{.State.Status}}' $ids 2>/dev/null; true")
# The value is hashed inside the container; only the hash leaves it.
HASH = 'for c in "$@"; do echo "$c $(docker exec "$c" sh -c \'printf %s "$' + VARIABLE + '" | sha256sum\' 2>/dev/null)"; done'

lock = threading.Lock()
retries = []
problems = []
rows_seen = []         # the proxy's lines, tailed from attempts.jsonl
values = []            # every secret value set, in memory only


def say(text):
    line = f"{time.strftime('%H:%M:%S')} load {open('/proc/loadavg').read().split()[0]} {text}"
    with lock:
        print(line, flush=True)


def append(name, row):
    with lock:
        with open(os.path.join(OUT, name), "a") as f:
            f.write(json.dumps(row, separators=(",", ":")) + "\n")


def record(row):
    append("driver.jsonl", row)


def problem(text):
    with lock:
        problems.append(text)
    say("PROBLEM " + text)


def sha(value):
    return hashlib.sha256(value.encode()).hexdigest()


# -- the registry: one repository of images per seed -------------------------------------------------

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


def make_images(plans):
    """Each seed's repository with one image per tag, and images.json for the proxy: which of them the
    proxy makes fail twice per allocation."""
    base_manifest, base_config = base_image()
    images = {"digests": {}}
    for seed, plan in plans.items():
        repo = f"live/c018/{PART}-{seed}"
        for layer in base_manifest["layers"]:
            reg("POST", f"/v2/{repo}/blobs/uploads/?mount={layer['digest']}&from={SOURCE}", b"")
        for tag in TAGS:
            config = copy.deepcopy(base_config)
            config.setdefault("config", {})["Labels"] = {"c018": f"{repo}:{tag}"}
            blob = json.dumps(config, separators=(",", ":")).encode()
            doc = copy.deepcopy(base_manifest)
            doc["config"] = dict(doc["config"], digest=upload_blob(repo, blob), size=len(blob))
            reg("PUT", f"/v2/{repo}/manifests/{tag}", json.dumps(doc, separators=(",", ":")).encode(),
                {"Content-Type": doc["mediaType"]})
            _, digest = manifest(repo, tag)
            images["digests"][digest] = {"repo": repo, "tag": tag, "fail": plan["fail"][tag]}
    with open(os.path.join(OUT, "images.json"), "w") as f:
        json.dump(images, f)


def make_plan(seed):
    rng = random.Random(SEED_BASE + seed)
    if PART == "live":
        rounds = [{"point": "first", "tag": "b", "delay": rng.uniform(0, 0.3), "kill": None,
                   "deploy_via": rng.choice(CONTROLLERS), "set_via": rng.choice(CONTROLLERS)}]
        fail = {"a": False, "b": True}
    else:
        points = ["commit", "first", "retry"]
        rng.shuffle(points)
        rounds, fail = [], {"a": False}
        for tag, point in zip("bcd", points):
            after = rng.choice([1, 2]) if point == "retry" else None
            delay = {"commit": 0.0, "first": rng.uniform(0, 0.3),
                     "retry": rng.uniform(0, 0.8 if after == 1 else 1.8)}[point]
            rounds.append({"point": point, "tag": tag, "after_failure": after, "delay": delay,
                           "kill": rng.choice(["kill", "rm"]), "deploy_via": rng.choice(CONTROLLERS),
                           "set_via": rng.choice(CONTROLLERS)})
            # A commit round fails its starts in half the seeds; the other two always do.
            fail[tag] = True if point != "commit" else rng.choice([True, False])
    return {"rounds": rounds, "fail": fail, "choose": SEED_BASE + seed}


# -- the API -----------------------------------------------------------------------------------------

KEY = live.api_key()
CLIENTS = {m: nca.Cluster(f"https://{live.ip_of(m)}:{live.ADMIN_PORT}", api_key=KEY) for m in CONTROLLERS}
API = CLIENTS["m1"]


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


def wait(what, fn, timeout, every=0.2):
    deadline = time.time() + timeout
    while True:
        value = fn()
        if value:
            return value
        if time.time() > deadline:
            raise TimeoutError(f"{what}: not within {timeout} s")
        time.sleep(every)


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
                                      "at": a.get("nca.allocated_at")}, separators=(",", ":")) + "\n")

    def stop(self):
        self.proc.terminate()
        self.thread.join(timeout=10)


def listing(machine):
    """Running pod containers: [cid, started_at, alloc, generation, allocated_at, status]."""
    out = live.mx(machine, "sh", "-c", LIST, timeout=90, check=False)
    return [line.split("|") for line in out.splitlines() if line.count("|") == 5]


def read_variable(machine, cids):
    """{cid: sha256 of the variable read inside the container}; a container that ended is left out."""
    if not cids:
        return {}
    out = live.mx(machine, "sh", "-c", HASH, "sh", *cids, timeout=120, check=False)
    got = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and len(parts[1]) == 64:
            got[parts[0]] = parts[1]
    return got


def sample(machine, rows, why):
    """Read the variable inside each of `rows` (lines of `listing`) and record it."""
    got = read_variable(machine, [r[0] for r in rows])
    for cid, started, alloc, gen, at, _ in rows:
        append("samples.jsonl", {"t": time.time(), "m": machine, "cid": cid, "started": started, "alloc": alloc,
                                 "gen": int(gen), "at": int(at), "sha": got.get(cid), "why": why})
    return got


class Sampler:
    """Reads the variable inside every running pod container of one machine, once per start."""

    def __init__(self, machine):
        self.machine, self.done_keys, self.sweeps, self.longest = machine, set(), 0, 0.0
        self.done = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self):
        last = None
        while not self.done.is_set():
            began = time.time()
            if last is not None:
                self.longest = max(self.longest, began - last)
            last = began
            try:
                new = [r for r in listing(self.machine) if r[5] == "running" and (r[0], r[1]) not in self.done_keys]
                got = sample(self.machine, new, "sweep") if new else {}
                self.done_keys.update((r[0], r[1]) for r in new if r[0] in got)
            except Exception as e:  # noqa: BLE001
                problem(f"sampler {self.machine}: {type(e).__name__}: {e}"[:300])
            self.sweeps += 1
            self.done.wait(max(0.0, SAMPLE - (time.time() - began)))

    def stop(self):
        self.done.set()
        self.thread.join(timeout=150)
        return {"machine": self.machine, "sweeps": self.sweeps, "longest_interval": round(self.longest, 2)}


def tail_attempts(done):
    with open(os.path.join(OUT, "attempts.jsonl")) as f:
        buf = ""
        while not done.is_set():
            chunk = f.read()
            if not chunk:
                time.sleep(0.02)
                continue
            buf += chunk
            *lines, buf = buf.split("\n")
            for line in lines:
                row = json.loads(line)
                with lock:
                    rows_seen.append(row)


def of_generation(row, app, gen):
    if row.get("op") == "pull":
        return any(k[0].startswith(app + "/") and k[1] == gen for k in row.get("waiting", ()))
    return row.get("alloc", "").startswith(app + "/") and row.get("gen") == gen


def first_row(app, gen, after, test):
    with lock:
        rows = list(rows_seen)
    for row in rows:
        if row.get("t", 0) > after and test(row) and of_generation(row, app, gen):
            return row
    return None


# -- one seed ----------------------------------------------------------------------------------------

class Seed:
    def __init__(self, seed, plan):
        self.seed, self.plan = seed, plan
        self.app = f"{PART}-{seed}"
        self.secret = f"c018-{PART}-{seed}"
        self.repo = f"live/c018/{PART}-{seed}"
        self.rng = random.Random(plan["choose"] * 7919)
        self.version = 0
        self.generation = 0

    def rec(self, step, **fields):
        record({"seed": self.seed, "app": self.app, "step": step, **fields})

    def set_secret(self, via):
        value = secrets.token_hex(24)
        with lock:
            values.append(value)
        sent = time.time()
        info = call(f"set {self.secret}", lambda: CLIENTS[via].secrets.set(self.secret, value))
        answered = time.time()
        self.rec("set", sent=sent, answered=answered, via=via, version=info.version, previous=self.version,
                 sha=sha(value), generation_before=self.generation)
        self.version = info.version

    def deploy(self, tag, via):
        app = nca.App(self.app, image=f"{REG}/{self.repo}:{tag}", command=COMMAND, port=None,
                      env={VARIABLE: nca.Secret(self.secret)}, reserved_cpu=0.01, reserved_memory="16Mi",
                      scale=REPLICAS, stop_timeout="2s")
        sent = time.time()
        receipt = call(f"deploy {self.app} {tag}", lambda: CLIENTS[via].deploy(app))
        answered = time.time()
        self.rec("deploy", tag=tag, sent=sent, answered=answered, via=via, revision=receipt.revision,
                 action=receipt.action)
        return sent

    def new_generation(self, cause):
        """The app's generation after a write: recorded with the secret version it was committed at."""
        expected = self.generation + 1
        status = wait(f"generation {expected}",
                      lambda: (s := call("status", lambda: API.apps.status(self.app))).generation >= expected and s, 60,
                      0.02)
        self.generation = status.generation
        self.rec("generation", generation=status.generation, expected=expected, version=self.version, cause=cause,
                 seen=time.time())

    def pods(self):
        return call("pods", lambda: API.apps.pods(self.app))

    def settled(self):
        got = self.pods()
        return (len(got) == REPLICAS and all(p.ready and p.generation == self.generation for p in got)
                and call("status", lambda: API.apps.status(self.app)).state == "ready") and got

    def read_all(self, why):
        """Read the variable inside every running container of the app, on all machines at once."""
        def one(m):
            mine = [r for r in listing(m) if r[2].startswith(self.app + "/") and r[5] == "running"]
            got = sample(m, mine, why)
            return [[m, r[0], int(r[3]), got.get(r[0])] for r in mine]

        with ThreadPoolExecutor(len(MACHINES)) as pool:
            return [row for rows in pool.map(one, MACHINES) for row in rows]

    def converge(self, label):
        """Wait until every pod is ready at the newest generation, then read the variable in every
        container of the app once more."""
        pods = wait(f"ready at generation {self.generation} ({label})", self.settled, 420)
        time.sleep(2)
        read = self.read_all("round-end")
        self.rec("settled", label=label, t=time.time(), generation=self.generation,
                 pods=[[p.id, p.generation, p.ready, p.machine_id] for p in pods], containers=read)

    def disturb(self, how, newest):
        """Kill or remove one running container of a generation older than `newest`."""
        found = [(m, r) for m in MACHINES for r in listing(m)
                 if r[2].startswith(self.app + "/") and int(r[3]) < newest and r[5] == "running"]
        if not found:
            self.rec("restart", how=how, none=True, t=time.time())
            return
        m, row = self.rng.choice(sorted(found, key=lambda f: (f[0], f[1][0])))
        cid = row[0]
        args = ["docker", "kill", cid] if how == "kill" else ["docker", "rm", "-f", cid]
        sent = time.time()
        r = subprocess.run(["docker", "exec", live.container(m), *args], capture_output=True, text=True, timeout=60)
        self.rec("restart", how=how, t=sent, m=m, cid=cid, alloc=row[2], gen=int(row[3]), at=int(row[4]),
                 done=r.returncode == 0, newest_generation=newest)

    def round(self, spec):
        point, tag = spec["point"], spec["tag"]
        sent = self.deploy(tag, spec["deploy_via"])
        deployed_at = time.time()
        if point == "commit":
            # Nothing between the deploy's answer and the rotation; the generation is read afterwards.
            generation = self.generation + 1
            trigger = None
        else:
            self.new_generation(f"deploy {tag}")
            generation = self.generation
            if point == "first":
                def test(row):
                    return row.get("op") == "start" and row.get("status") == 204
            elif spec["after_failure"] == 1:
                def test(row):
                    return "injected" in row
            else:
                def test(row):
                    return row.get("injected") == "start"
            try:
                trigger = wait(f"{point} moment", lambda: first_row(self.app, generation, sent, test), 120, 0.01)
            except TimeoutError:
                trigger = None
                problem(f"seed {self.seed}: the {point} moment of generation {generation} was not seen")
            time.sleep(spec["delay"])
        at_rotation = None
        if PART == "live":
            at_rotation = [[p.generation, p.ready] for p in self.pods()]
        held = self.version
        self.set_secret(spec["set_via"])
        if point == "commit":
            # The deploy's generation was not read before the set: it holds the version current until then.
            self.generation += 1
            self.rec("generation", generation=generation, expected=generation, version=held,
                     cause=f"deploy {tag}", seen=None)
        self.new_generation(f"set during {point}")
        self.rec("rotation", point=point, tag=tag, deployed_generation=generation, new_generation=self.generation,
                 deploy_answered=deployed_at, trigger=trigger and trigger["t"],
                 trigger_answered=trigger and trigger.get("answered"),
                 trigger_op=trigger and (trigger.get("injected") or trigger.get("op")),
                 after_failure=spec.get("after_failure"), delay=round(spec["delay"], 3), fail=self.plan["fail"][tag],
                 pods_at_rotation=at_rotation)
        self.read_all("after-rotation")
        if spec["kill"]:
            self.disturb(spec["kill"], self.generation)
        self.converge(f"{point} round")

    def run(self):
        self.rec("plan", plan=self.plan, t=time.time(), load=os.getloadavg()[0])
        try:
            self.set_secret(CONTROLLERS[0])
            self.deploy("a", CONTROLLERS[0])
            self.new_generation("deploy a")
            self.converge("first deploy")
            for spec in self.plan["rounds"]:
                self.round(spec)
            self.rec("done", t=time.time(), generation=self.generation, version=self.version)
            say(f"seed {self.seed} done: {' '.join(r['point'] for r in self.plan['rounds'])}")
        except Exception as e:  # noqa: BLE001
            problem(f"seed {self.seed}: {type(e).__name__}: {e}")
            self.rec("failed", t=time.time(), error=f"{type(e).__name__}: {e}"[:600],
                     where=traceback.format_exc()[-800:])
        finally:
            try:
                call("remove", lambda: API.apps.remove(self.app))
                wait("containers gone", lambda: not [1 for m in MACHINES for r in listing(m)
                                                     if r[2].startswith(self.app + "/")], 180, 2)
            except Exception as e:  # noqa: BLE001
                problem(f"seed {self.seed} removal: {type(e).__name__}: {e}")


def leaks():
    """Occurrences of any secret value in the files of OUT_DIR."""
    found = 0
    for name in os.listdir(OUT):
        path = os.path.join(OUT, name)
        if os.path.isfile(path):
            with open(path, "rb") as f:
                data = f.read()
            found += sum(data.count(v.encode()) for v in values)
    return found


def main():
    say(f"part {PART}: seeds {SEEDS[0]}-{SEEDS[-1]}, {PARALLEL} at a time, machines {','.join(MACHINES)}")
    status = live.cli("m1", "cluster", "status")
    say(f"leader {status['leader_id']}, voters {status['voter_ids']}")
    record({"step": "cluster", "part": PART, "leader": status["leader_id"], "voters": status["voter_ids"],
            "machines": [[x["id"], x["role"]] for x in live.cli("m1", "machines")["items"]], "replicas": REPLICAS,
            "t": time.time()})
    plans = {seed: make_plan(seed) for seed in SEEDS}
    make_images(plans)
    events = [DockerEvents(m) for m in MACHINES]
    samplers = [Sampler(m) for m in MACHINES]
    done = threading.Event()
    tail = threading.Thread(target=tail_attempts, args=(done,), daemon=True)
    tail.start()
    time.sleep(2)
    began = time.time()
    with ThreadPoolExecutor(PARALLEL) as pool:
        list(pool.map(lambda s: Seed(s, plans[s]).run(), SEEDS))
    time.sleep(10)
    say(f"seeds done in {time.time() - began:.0f} s")
    stats = [s.stop() for s in samplers]
    for e in events:
        e.stop()
    done.set()
    leader = live.cli("m1", "cluster", "status")["leader_id"]
    found = leaks()
    say(f"{len(retries)} API retries, {len(problems)} problems, {len(values)} values set, "
        f"{found} occurrences of a value in the output files")
    record({"step": "end", "t": time.time(), "retries": retries, "problems": problems, "leader": leader,
            "samplers": stats, "values": len(values), "value_occurrences": found})
    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    main()
