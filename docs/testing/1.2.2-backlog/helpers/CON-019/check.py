#!/usr/bin/env python3
"""CON-019: several clients set new values of one secret at once; record every version answered and
what the pods of the referencing app hold afterwards. `analyze.py` judges it. See expectations.md.

    C019_PART=seeds C019_MACHINES=m1,..,m5 C019_SEEDS=1-50 C019_CLIENTS=4 C019_ROTATIONS=100 python3 check.py OUT_DIR
    C019_PART=live  C019_MACHINES=m1,m2,m3 C019_SEEDS=1001 C019_CLIENTS=2 C019_ROTATIONS=20  python3 check.py OUT_DIR

The cluster must be up (`cluster.sh up N OUT_DIR`). Writes OUT_DIR/seeds.jsonl (one line per seed) and
OUT_DIR/run.json. Of a secret value only its SHA-256 (16 hex digits) is written; the admin API key is
read from the cluster's work directory and never written.
"""
import hashlib
import json
import os
import random
import secrets
import ssl
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, *[".."] * 5))
sys.path.insert(0, os.path.join(ROOT, "sdk", "python", "src"))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))

import live  # noqa: E402
import nabedra_container_apps as nca  # noqa: E402
from nabedra_container_apps import _transport  # noqa: E402

OUT = sys.argv[1]
PART = os.environ["C019_PART"]
MACHINES = os.environ["C019_MACHINES"].split(",")
CONTROLLERS = ["m1", "m2", "m3"]
WORKERS = [m for m in MACHINES if m not in CONTROLLERS]


def seed_list(text):
    """`1-50`, `1001`, or several of them with commas."""
    seeds = []
    for part in text.split(","):
        lo, _, hi = part.partition("-")
        seeds += range(int(lo), int(hi or lo) + 1)
    return seeds


SEEDS = seed_list(os.environ["C019_SEEDS"])
CLIENTS = int(os.environ["C019_CLIENTS"])
ROTATIONS = int(os.environ["C019_ROTATIONS"])
PARALLEL = int(os.environ.get("C019_PARALLEL", "1"))
SEED_BASE = 19000
REPLICAS = 3
BOUND = 30 + 30 * REPLICAS
HOLD = 10
GIVE_UP = 600
VARIABLE = "C019_SECRET"
IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
COMMAND = ["sh", "-c", 'trap "exit 0" TERM; while :; do sleep 1 & wait $!; done']
# Running containers of the apps whose id starts with $1: id|allocation|generation|hash of the variable, hashed in the container.
READ = ('for c in $(docker ps -q --no-trunc --filter label=nca.alloc); do '
        'l=$(docker inspect --format \'{{index .Config.Labels "nca.alloc"}}|{{index .Config.Labels "nca.generation"}}\' '
        '"$c" 2>/dev/null) || continue; case $l in "$1"*) '
        'h=$(docker exec "$c" sh -c \'printf %s "$' + VARIABLE + '" | sha256sum\' 2>/dev/null); '
        'echo "$c|$l|${h%% *}";; esac; done')
# Every container of app $1, running or not: id|state|hash of the variable in its configuration.
INSPECT = ('for c in $(docker ps -aq --no-trunc --filter label=nca.alloc); do '
           'l=$(docker inspect --format \'{{index .Config.Labels "nca.alloc"}}\' "$c" 2>/dev/null) || continue; '
           'case $l in "$1"/*) s=$(docker inspect --format \'{{.State.Status}}\' "$c" 2>/dev/null); '
           'h=$(docker inspect --format \'{{range .Config.Env}}{{println .}}{{end}}\' "$c" 2>/dev/null | '
           'sed -n \'s/^' + VARIABLE + '=//p\' | tr -d \'\\n\' | sha256sum); echo "$c|$s|${h%% *}";; esac; done')

lock = threading.Lock()
values = []  # every secret value set, in memory only
problems = []
put_attempts = {}  # secret name -> the SDK's attempts of a write of it

_attempt = _transport.Transport._attempt


def counted_attempt(self, method, target, *args, **kwargs):
    """The SDK's own attempts of a secret write, its internal retries included."""
    if method == "PUT" and target.startswith("/v3/secrets/"):
        name = target.split("?")[0].rsplit("/", 1)[1]
        with lock:
            put_attempts[name] = put_attempts.get(name, 0) + 1
    return _attempt(self, method, target, *args, **kwargs)


_transport.Transport._attempt = counted_attempt


def load():
    return os.getloadavg()[0]


def say(text):
    with lock:
        print(f"{time.strftime('%H:%M:%S')} load {load():.2f} {text}", flush=True)


def problem(text):
    with lock:
        problems.append(text)
    say("PROBLEM " + text)


def sha(value):
    return hashlib.sha256(value.encode()).hexdigest()


KEY = live.api_key()


def client(machine):
    return nca.Cluster(f"https://{live.ip_of(machine)}:{live.ADMIN_PORT}", api_key=KEY)


APIS = {m: client(m) for m in CONTROLLERS}
API = APIS["m1"]


def call(what, fn, retries):
    """`fn()`; an answer that names no leader (503) or a broken connection is sent again for up to 30 s,
    each time counted in `retries`."""
    first = time.monotonic()
    while True:
        try:
            return fn()
        except nca.UnknownOutcomeError:
            raise
        except (nca.UnavailableError, nca.TransportError) as e:
            if time.monotonic() - first > 30:
                raise
            with lock:
                retries.append({"t": time.time(), "what": what, "error": f"{type(e).__name__}: {e}"[:200]})
            time.sleep(0.5)


def new_value():
    value = secrets.token_hex(24)
    with lock:
        values.append(value)
    return value


def on_machines(script, app):
    def one(m):
        out = live.mx(m, "sh", "-c", script, "sh", app, timeout=90, check=False)
        return [(m, line.split("|")) for line in out.splitlines() if "|" in line]

    with ThreadPoolExecutor(len(MACHINES)) as pool:
        return [row for rows in pool.map(one, MACHINES) for row in rows]


class Sweeper:
    """One reading of every app's running containers at a time, shared by the seeds of a batch: a
    caller gets a sweep that began no earlier than it asked."""

    def __init__(self):
        self.busy = threading.Lock()
        self.began, self.rows = 0.0, []

    def since(self, moment):
        with self.busy:
            if self.began < moment:
                began = time.monotonic()
                self.rows = on_machines(READ, f"c019-{PART}-")
                self.began = began
            return self.rows


sweeper = Sweeper()


def leader():
    return live.cli("m1", "cluster", "status")["leader_id"]


class Seed:
    def __init__(self, seed, together):
        self.seed = seed
        self.together, self.joined = together, False  # the bursts of a batch start together
        self.app = self.secret = f"c019-{PART}-{seed}"
        self.retries = []
        self.rng = random.Random(SEED_BASE + seed)
        order = self.rng.sample(CONTROLLERS, len(CONTROLLERS))
        self.via = [order[i] if i < len(order) else self.rng.choice(CONTROLLERS) for i in range(CLIENTS)]
        self.versions = {}  # sha of a value -> the version its set answered
        self.by_version = {}  # version -> value
        self.out = {"seed": seed, "part": PART, "app": self.app, "via": self.via}

    def join_batch(self):
        if not self.joined:
            self.joined = True
            self.together.wait(timeout=900)

    def api(self, what, fn):
        return call(what, fn, self.retries)

    def set_value(self, cluster, value, what):
        return call(what, lambda: cluster.secrets.set(self.secret, value), self.retries)

    def status(self):
        return self.api("status", lambda: API.apps.status(self.app))

    def reading(self, expected_generation, top):
        """One reading of the API's pods and of the running containers on every machine."""
        began = time.monotonic()
        pods = self.api("pods", lambda: API.apps.pods(self.app))
        status = self.status()
        containers = [{"m": m, "cid": p[0][:12], "gen": int(p[2]), "sha": p[3][:16] or None,
                       "version": self.versions.get(p[3])} for m, p in sweeper.since(began)
                      if len(p) == 4 and p[1].startswith(self.app + "/")]
        full = sha(self.by_version[top]) if top in self.by_version else None
        on_top = len(containers) > 0 and all(c["sha"] == full[:16] for c in containers)
        ok = (len(pods) == REPLICAS and all(p.ready and p.generation == expected_generation for p in pods)
              and status.state == "ready" and status.generation == expected_generation
              and len(containers) == REPLICAS and on_top and all(c["gen"] == expected_generation for c in containers))
        return {"began": began, "ended": time.monotonic(), "state": status.state, "generation": status.generation,
                "pods": [[p.id, p.generation, p.ready] for p in pods], "containers": containers,
                "all_on_top": on_top, "holds": ok}

    def rotate(self, index, cluster, barrier, t0, rows, errors):
        rng = random.Random(f"{self.seed}-{index}")
        offset = rng.uniform(0, 0.05)
        pauses = [rng.uniform(0, 0.02) for _ in range(ROTATIONS)]
        barrier.wait()
        time.sleep(offset)
        for k in range(ROTATIONS):
            time.sleep(pauses[k])
            value = new_value()
            sent = time.monotonic()
            try:
                info = self.set_value(cluster, value, f"set client {index} #{k}")
            except Exception as e:  # noqa: BLE001
                with lock:
                    errors.append({"client": index, "k": k, "t": time.time(),
                                   "error": f"{type(e).__name__}: {e}"[:300]})
                continue
            answered = time.monotonic()
            with lock:
                rows.append([index, k, round((sent - t0) * 1000, 1), round((answered - t0) * 1000, 1), info.version])
                self.versions[sha(value)] = info.version
                self.by_version[info.version] = value

    def burst(self):
        clusters = [client(m) for m in self.via]
        barrier = threading.Barrier(CLIENTS + 1)
        rows, errors = [], []
        before = put_attempts.get(self.secret, 0)
        t0 = time.monotonic()
        threads = [threading.Thread(target=self.rotate, args=(i, clusters[i], barrier, t0, rows, errors))
                   for i in range(CLIENTS)]
        for t in threads:
            t.start()
        barrier.wait()
        self.out["burst_started"] = time.time()
        for t in threads:
            t.join()
        stopped = t0 + max((r[3] for r in rows), default=(time.monotonic() - t0) * 1000) / 1000
        rows.sort(key=lambda r: r[2])
        self.out.update(sets=rows, errors=errors, sdk_put_attempts=put_attempts.get(self.secret, 0) - before,
                        burst_seconds=round(stopped - t0, 2), load_at_stop=round(load(), 2))
        return stopped, rows

    def converge(self, stopped, generation, top):
        polls, converged = [], None
        while True:
            r = self.reading(generation, top)
            r["after"] = round(r["ended"] - stopped, 2)
            polls.append(r)
            if r["holds"]:
                converged = r["after"]
                break
            if r["after"] > GIVE_UP:
                break
            time.sleep(max(0.0, 0.5 - (r["ended"] - r["began"])))
        first_top = next((p["after"] for p in polls if p["all_on_top"] and len(p["containers"]) == REPLICAS), None)
        for p in polls:
            p.pop("began"), p.pop("ended")
        kept = polls if len(polls) <= 60 else polls[:20] + polls[20:-20:10] + polls[-20:]
        self.out.update(converged_after=converged, three_containers_on_top_after=first_top, readings=len(polls),
                        polls=kept, load_at_converged=round(load(), 2))

    def run(self):
        out = self.out
        out.update(started=time.time(), load_at_start=round(load(), 2), leader_before=leader())
        try:
            first = new_value()
            info = self.set_value(API, first, "first set")
            self.versions[sha(first)] = info.version
            self.by_version[info.version] = first
            out["v_first"] = info.version
            app = nca.App(self.app, image=IMAGE, command=COMMAND, port=None,
                          env={VARIABLE: nca.Secret(self.secret)}, reserved_cpu=0.01, reserved_memory="16Mi",
                          max_cpu=0.5, max_memory="64Mi", scale=REPLICAS, stop_timeout="30s")
            self.api("deploy", lambda: API.deploy(app))
            deadline = time.monotonic() + 420
            while True:
                status = self.status()
                r = self.reading(status.generation, info.version)
                if r["holds"]:
                    break
                if time.monotonic() > deadline:
                    raise TimeoutError("the app did not get ready before the burst")
                time.sleep(0.5)
            v0 = self.api("get", lambda: API.secrets.get(self.secret)).version
            out.update(v0=v0, g0=r["generation"], machines_before=sorted(c["m"] for c in r["containers"]))

            self.join_batch()
            stopped, rows = self.burst()
            top = max((row[4] for row in rows), default=v0)
            generation = self.status().generation
            out.update(top=top, final_generation=generation,
                       top_sha=sha(self.by_version[top])[:16],
                       get_after={m: self.api("get", lambda m=m: APIS[m].secrets.get(self.secret)).version
                                  for m in CONTROLLERS})
            self.converge(stopped, generation, top)

            time.sleep(HOLD)
            held = self.reading(generation, top)
            held["after"] = round(held["ended"] - stopped, 2)
            held.pop("began"), held.pop("ended")
            out["held"] = held
            out["inspect"] = [{"m": m, "cid": p[0][:12], "state": p[1], "sha": p[2][:16],
                               "version": self.versions.get(p[2])}
                              for m, p in on_machines(INSPECT, self.app) if len(p) == 3]

            probes = []
            for m in CONTROLLERS:
                answered = self.set_value(APIS[m], self.by_version[top], f"same value through {m}").version
                probes.append({"via": m, "answered_version": answered, "generation_after": self.status().generation,
                               "get_after": self.api("get", lambda m=m: APIS[m].secrets.get(self.secret)).version})
            out["same_value"] = probes
        except Exception as e:  # noqa: BLE001
            problem(f"seed {self.seed}: {type(e).__name__}: {e}")
            out["failed"] = f"{type(e).__name__}: {e}"[:600]
            out["where"] = traceback.format_exc()[-800:]
        finally:
            try:
                self.join_batch()
            except threading.BrokenBarrierError:
                pass
            out["leader_after"] = leader()
            try:
                self.api("remove app", lambda: API.apps.remove(self.app))
                deadline = time.monotonic() + 240
                while on_machines(INSPECT, self.app):
                    if time.monotonic() > deadline:
                        raise TimeoutError("containers left 240 s after the removal")
                    time.sleep(3)
                self.api("remove secret", lambda: API.secrets.remove(self.secret))
            except Exception as e:  # noqa: BLE001
                problem(f"seed {self.seed} removal: {type(e).__name__}: {e}")
            out.update(retries=self.retries, ended=time.time())
            with lock:
                with open(os.path.join(OUT, "seeds.jsonl"), "a") as f:
                    f.write(json.dumps(out, separators=(",", ":")) + "\n")
            say(f"seed {self.seed}: {len(out.get('sets', []))} sets in {out.get('burst_seconds')} s, "
                f"versions {out.get('v0')}..{out.get('top')}, generation {out.get('g0')}..{out.get('final_generation')}, "
                f"converged after {out.get('converged_after')} s, {len(out.get('errors', []))} errors, "
                f"{len(self.retries)} retries, leader {(out['leader_before'] or '?')[-1]}->{(out['leader_after'] or '?')[-1]}")


def worker_probes():
    """One `set` sent to each worker: the record's "different nodes" (reading 3)."""
    got = []
    for m in WORKERS:
        name = f"c019-probe-{m}"
        try:
            version = client(m).secrets.set(name, new_value()).version
            answer = f"version {version}"
        except Exception as e:  # noqa: BLE001
            answer = f"{type(e).__name__}: {e}"[:200]
        request = urllib.request.Request(f"https://{live.ip_of(m)}:{live.ADMIN_PORT}/v3/secrets/{name}", method="PUT",
                                         data=b'{"value":"no-key-probe"}', headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=30, context=ssl._create_unverified_context()) as r:
                raw = str(r.status)
        except urllib.error.HTTPError as e:
            raw = str(e.code)
        except Exception as e:  # noqa: BLE001
            raw = f"{type(e).__name__}: {e}"[:200]
        exists = [s.name for s in API.secrets.list() if s.name == name]
        got.append({"machine": m, "answer": answer, "without_key_unverified": raw, "secret_exists": bool(exists)})
        say(f"set through worker {m}: {answer}; without a key, TLS unverified: {raw}; secret exists: {bool(exists)}")
    return got


def leaks():
    found = 0
    for base, _, names in os.walk(OUT):
        for name in names:
            with open(os.path.join(base, name), "rb") as f:
                data = f.read()
            found += sum(data.count(v.encode()) for v in set(values))
    return found


def main():
    say(f"part {PART}: seeds {SEEDS[0]}-{SEEDS[-1]}, {PARALLEL} at a time, {CLIENTS} clients x {ROTATIONS}, "
        f"machines {','.join(MACHINES)}")
    status = live.cli("m1", "cluster", "status")
    machines = [[x["id"], x["role"], x["state"]] for x in live.cli("m1", "machines")["items"]]
    say(f"leader {status['leader_id']}, voters {status['voter_ids']}")
    run = {"part": PART, "seeds": SEEDS, "clients": CLIENTS, "rotations": ROTATIONS, "replicas": REPLICAS,
           "bound_seconds": BOUND, "parallel": PARALLEL, "voters": status["voter_ids"], "leader": status["leader_id"], "machines": machines,
           "worker_probes": worker_probes(), "started": time.time()}
    open(os.path.join(OUT, "seeds.jsonl"), "w").close()
    for i in range(0, len(SEEDS), PARALLEL):
        batch = SEEDS[i:i + PARALLEL]
        together = threading.Barrier(len(batch))
        threads = [threading.Thread(target=Seed(seed, together).run) for seed in batch]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    # A value is kept in memory until the end so that the output can be searched for it.
    run.update(ended=time.time(), problems=problems, values_set=len(set(values)), leader_at_end=leader())
    with open(os.path.join(OUT, "run.json"), "w") as f:
        json.dump(run, f)
    found = leaks()
    run["value_occurrences"] = found
    with open(os.path.join(OUT, "run.json"), "w") as f:
        json.dump(run, f)
    say(f"{len(SEEDS)} seeds, {len(problems)} problems, {len(set(values))} values set, "
        f"{found} occurrences of a value in the output files")
    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    main()
