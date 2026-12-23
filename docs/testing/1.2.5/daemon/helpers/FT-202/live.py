#!/usr/bin/env python3
"""FT-202, the live part. Runs on the runner beside the machine containers of the 1.2.5 fixture.

    live.py check OUT | rollback OUT | retire-early OUT

`check` watches 720 s and deploys the working v2; the two controls watch 90 s. EXPECTED.md says
what each sentence needs. Needs FIX_WORK, FIX_SUBNET, FIX_PREFIX. Exit 0: every sentence true
(`check`), or the control was caught."""
import concurrent.futures
import gzip
import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "../../../../../.."))
sys.path.insert(0, os.path.join(ROOT, "sdk/python/src"))
from nabedra_container_apps import App, Cluster, Route  # noqa: E402

MODE, OUT = sys.argv[1], sys.argv[2]
assert MODE in ("check", "rollback", "retire-early")
os.makedirs(OUT, exist_ok=True)
SUBNET, PREFIX, WORK = os.environ["FIX_SUBNET"], os.environ["FIX_PREFIX"], os.environ["FIX_WORK"]
REG = f"{SUBNET}.29:5000"
PUSH = open(f"{WORK}/registry-push-ref").read().strip().split("/live/")[0]
KEY = open(f"{WORK}/api_key").read().strip()
MACHINES = ["m1", "m2", "m3"]
APPS = ["ft-a", "ft-b", "ft-c"]
WATCH = 720 if MODE == "check" else 90
FAILED_BY_LIVE, FAILED_BY, FIXED_BY, FIXED_BY_120 = 660, 605, 180, 120
PSFORMAT = '{{.ID}} {{.State}} {{.Label "nca.alloc"}} {{.Label "nca.generation"}}'
started = time.time()


def say(text):
    print(f"[{time.time() - started:8.1f}s] {text}", flush=True)


def load():
    return open("/proc/loadavg").read().split()[0]


def client():
    return Cluster(f"https://{SUBNET}.11:7400", api_key=KEY, timeout="10s")


# ── images ──────────────────────────────────────────────────────────────────────────────────────

HEALTH_OK = "#!/bin/sh\nprintf 'Content-Type: text/plain\\r\\n\\r\\nok\\n'\n"
HEALTH_NEVER = """#!/bin/sh
case "$QUERY_STRING" in
*probe=ready*) printf 'Status: 503 Service Unavailable\\r\\nContent-Type: text/plain\\r\\n\\r\\nnot ready\\n' ;;
*) printf 'Content-Type: text/plain\\r\\n\\r\\nlive\\n' ;;
esac
"""
SERVE = 'CMD ["httpd","-f","-p","8080","-h","/www"]\n'


def sh(*command, timeout=180):
    return subprocess.run(command, capture_output=True, text=True, timeout=timeout, check=True).stdout.strip()


def build(name, body, health, command=SERVE):
    with tempfile.TemporaryDirectory() as directory:
        os.makedirs(f"{directory}/www/cgi-bin")
        with open(f"{directory}/www/index.html", "w") as file:
            file.write(body + "\n")
        with open(f"{directory}/www/cgi-bin/health", "w") as file:
            file.write(health)
        os.chmod(f"{directory}/www/cgi-bin/health", 0o755)
        with open(f"{directory}/Dockerfile", "w") as file:
            file.write("FROM busybox:stable\nCOPY www /www\n" + command)
        sh("docker", "build", "-q", "-t", f"{PUSH}/ft/app:{name}", directory)
    sh("docker", "push", "-q", f"{PUSH}/ft/app:{name}")
    return f"{REG}/ft/app:{name}"


def probes(name):
    """The two probe statuses of an image, asked on the runner before the cluster gets it."""
    box = sh("docker", "run", "-d", "-p", "127.0.0.1::8080", f"{PUSH}/ft/app:{name}")
    try:
        port = int(sh("docker", "port", box, "8080/tcp").splitlines()[0].rsplit(":", 1)[1])
        time.sleep(1)
        out = []
        for kind in ("ready", "live"):
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            connection.request("GET", f"/cgi-bin/health?probe={kind}")
            out.append(connection.getresponse().status)
            connection.close()
        return out
    finally:
        sh("docker", "rm", "-f", box)


def images():
    refs = {
        "v1": build("v1", "v1", HEALTH_OK),
        "v2": build("v2", "v2", HEALTH_OK),
        "exit1": build("exit1", "exit1", HEALTH_OK, 'CMD ["sh","-c","echo exiting with 1; exit 1"]\n'),
        "never": build("never", "never", HEALTH_NEVER),
        "pullfail": f"{REG}/live/busybox@sha256:{'0' * 63}1",
    }
    seen = {name: probes(name) for name in ("v1", "never")}
    code = subprocess.run(["docker", "run", "--rm", f"{PUSH}/ft/app:exit1"], capture_output=True,
                          timeout=60).returncode
    say(f"images: probes (ready, live) v1 {seen['v1']}, never {seen['never']}; exit1 ends with {code}")
    if seen != {"v1": [200, 200], "never": [503, 200]} or code != 1:
        say("harness fault: the images do not behave as EXPECTED.md says")
        sys.exit(3)
    return refs


def declare(app, image):
    return App(app, image=image, port=8080, health="/cgi-bin/health", scale=3,
               routes=[Route(f"{app}.test", https=False)], reserved_cpu=0.05, max_cpu=1,
               reserved_memory="32Mi", max_memory="64Mi", stop_timeout="1s")


# ── observing ───────────────────────────────────────────────────────────────────────────────────

def machine_containers(machine):
    result = subprocess.run(["docker", "exec", f"{PREFIX}-{machine}", "docker", "ps", "-a", "--no-trunc",
                             "--filter", "label=nca.alloc", "--format", PSFORMAT],
                            capture_output=True, text=True, timeout=20, check=True)
    out = []
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) == 4:
            out.append({"m": machine, "id": parts[0], "state": parts[1], "alloc": parts[2],
                        "gen": int(parts[3])})
    return out


def containers(pool):
    found = [c for rows in pool.map(machine_containers, MACHINES) for c in rows]
    return {app: [c for c in found if c["alloc"].split("/")[0] == app] for app in APPS}


def pods_of(cluster, app):
    return [{"id": p.id, "m": p.machine_id, "gen": p.generation, "state": p.state, "ready": p.ready,
             "message": p.message} for p in cluster.apps.pods(app)]


def request(app):
    begin = time.time()
    row = {"t": begin, "app": app}
    try:
        connection = http.client.HTTPConnection(f"{SUBNET}.11", 80, timeout=5)
        connection.request("GET", "/", headers={"Host": f"{app}.test"})
        response = connection.getresponse()
        row["status"], row["body"] = response.status, response.read().decode(errors="replace").strip()[:60]
        connection.close()
    except Exception as error:  # noqa: BLE001 - every failure is a row
        row["status"], row["body"] = None, f"{type(error).__name__}: {error}"[:120]
    row["ms"] = round((time.time() - begin) * 1000, 1)
    return row


class Traffic(threading.Thread):
    """One request a second to each app, started on the second whether or not the last one ended."""

    def __init__(self):
        super().__init__(daemon=True)
        self.rows, self.lock, self.halt = [], threading.Lock(), threading.Event()
        self.pool = concurrent.futures.ThreadPoolExecutor(max_workers=32)

    def one(self, app):
        row = request(app)
        with self.lock:
            self.rows.append(row)

    def run(self):
        begin, tick = time.time(), 0
        while not self.halt.is_set():
            for app in APPS:
                self.pool.submit(self.one, app)
            tick += 1
            self.halt.wait(max(0, begin + tick - time.time()))

    def stop(self):
        self.halt.set()
        self.join()
        self.pool.shutdown(wait=True)


class Waiter(threading.Thread):
    """`wait_ready` of one deployment on its own thread: what it returned or raised, and when."""

    def __init__(self, deployment, sent, timeout):
        super().__init__(daemon=True)
        self.deployment, self.sent, self.timeout, self.result = deployment, sent, timeout, None
        self.start()

    def run(self):
        try:
            status = self.deployment.wait_ready(timeout=self.timeout)
            out = {"raised": None, "state": status.state}
        except Exception as error:  # noqa: BLE001 - the class is what the record asks for
            out = {"raised": type(error).__name__, "state": getattr(error, "state", None),
                   "text": str(error)[:400]}
        out["after_s"] = round(time.time() - self.sent, 1)
        self.result = out


# ── the check ───────────────────────────────────────────────────────────────────────────────────

refs = images()
cluster = client()
pool = concurrent.futures.ThreadPoolExecutor(max_workers=8)
samples_file = gzip.open(f"{OUT}/samples.jsonl.gz", "wt")

for app in APPS:
    client().deploy(declare(app, refs["v1"])).wait_ready(timeout="180s")
    say(f"{app}: v1 ready")
deadline = time.time() + 60
while time.time() < deadline and any(request(app)["body"] != "v1" for app in APPS):
    time.sleep(1)

before = {}
now = containers(pool)
for app in APPS:
    pods = pods_of(cluster, app)
    before[app] = {
        "ctr": sorted(c["id"] for c in now[app] if c["state"] == "running"),
        "pods": sorted(p["id"] for p in pods if p["ready"]),
        "gen": cluster.apps.status(app).generation,
        "history": [(h.id, json.dumps(h.spec, sort_keys=True)) for h in cluster.apps.history(app)],
    }
    where = sorted(c["m"] for c in now[app])
    say(f"{app}: before: {len(before[app]['ctr'])} containers on {where}, {len(before[app]['pods'])} ready pods, "
        f"generation {before[app]['gen']}, {len(before[app]['history'])} history entries")
    if len(before[app]["ctr"]) != 3 or len(before[app]["pods"]) != 3:
        say("harness fault or product defect: v1 is not 3 pods")
        sys.exit(3)

traffic = Traffic()
traffic.start()
time.sleep(5)

updates = {"ft-a": refs["pullfail"], "ft-b": refs["exit1"], "ft-c": refs["never"]}
sent, deployed, revision, waiters, declared = {}, {}, {}, {}, {}
for app in APPS:
    declaration = declare(app, updates[app])
    declared[app] = declaration.image
    sent[app] = time.time()
    deployed[app] = client().deploy(declaration)
    revision[app] = deployed[app].revision
    waiters[app] = Waiter(deployed[app], sent[app], "11m")
    say(f"{app}: v2 deploy sent: {deployed[app].id}, revision {revision[app]}, image {declared[app]}, load {load()}")

samples, states, unread = [], {app: [] for app in APPS}, 0
t0, tick = sent["ft-a"], 0
while time.time() - t0 < WATCH + max(sent.values()) - t0:
    sample = {"t": time.time(), "apps": {}}
    try:
        now = containers(pool)
        for app in APPS:
            status = deployed[app].status()
            sample["apps"][app] = {"ctr": now[app], "pods": pods_of(cluster, app), "state": status.state,
                                   "message": status.message}
            since = round(sample["t"] - sent[app], 1)
            if not states[app] or states[app][-1][1] != status.state:
                states[app].append((since, status.state, status.message))
                say(f"{app}: deployment {status.state} {since} s after its deploy: {status.message}")
        samples.append(sample)
        samples_file.write(json.dumps(sample) + "\n")
    except Exception as error:  # noqa: BLE001 - an unread sample is counted
        unread += 1
        say(f"sample not read: {type(error).__name__}: {error}"[:300])
    if tick % 60 == 0:
        say(f"sample {tick}: load {load()}, ready old pods " + " ".join(
            f"{app}={sum(1 for p in sample['apps'].get(app, {}).get('pods', []) if p['ready'] and p['id'] in before[app]['pods'])}"
            for app in APPS))
    tick += 1
    time.sleep(max(0, t0 + tick - time.time()))
for waiter in waiters.values():
    waiter.join(timeout=60 if MODE == "check" else 0)
watch_end = time.time()
say(f"watch ended: {len(samples)} samples, {unread} not read, load {load()}")

after = {}
for app in APPS:
    history = cluster.apps.history(app)
    after[app] = {"history": [(h.id, json.dumps(h.spec, sort_keys=True)) for h in history],
                  "history_ids": [h.id for h in history], "image": cluster.apps.get(app).image,
                  "gen": cluster.apps.status(app).generation}
cluster_revision = cluster.status().revision

results, verdicts = {}, {}


def sentence(key, app, true, text):
    word = {True: "true", False: "false", None: "not observed"}[true]
    verdicts.setdefault(key, {})[app] = true
    print(f"RESULT {key} {app}: {word}: {text}", flush=True)


with traffic.lock:
    rows = list(traffic.rows)
for app in APPS:
    old_ctr, old_pods, old_gen = set(before[app]["ctr"]), set(before[app]["pods"]), before[app]["gen"]
    keep_ctr = keep_pods = 0
    first_lost = None
    most_pods = most_ctr = most_pods_after = most_ctr_after = 0
    when_most = None
    failed_at = next((since for since, state, _ in states[app] if state == "failed"), None)
    for s in samples:
        data = s["apps"].get(app)
        if data is None:
            continue
        since = s["t"] - sent[app]
        running = {c["id"] for c in data["ctr"] if c["state"] == "running"}
        ready = {p["id"] for p in data["pods"] if p["ready"]}
        keep_ctr += old_ctr <= running
        keep_pods += old_pods <= ready
        if first_lost is None and not (old_ctr <= running and old_pods <= ready):
            first_lost = round(since, 1)
        new_pods = sum(1 for p in data["pods"]
                       if p["gen"] != old_gen and p["m"] and p["state"] not in ("draining", "stopped"))
        new_ctr = sum(1 for c in data["ctr"] if c["gen"] != old_gen)
        if (new_pods, new_ctr) > (most_pods, most_ctr):
            when_most = round(since, 1)
        most_pods, most_ctr = max(most_pods, new_pods), max(most_ctr, new_ctr)
        if failed_at is not None and since > failed_at + 15:
            most_pods_after, most_ctr_after = max(most_pods_after, new_pods), max(most_ctr_after, new_ctr)
    total = len(samples)
    readable = total > 0 and unread <= (total + unread) / 100
    kept = keep_ctr == total and keep_pods == total
    sentence("L1", app, kept if readable or not kept else None,
             f"old containers all running in {keep_ctr}/{total} samples, old pods all ready in {keep_pods}/{total}, "
             f"{unread} samples not read, first loss {first_lost} s after the deploy")
    sentence("L2", app, most_pods <= 1 and most_ctr <= 1,
             f"most new pods with a machine {most_pods}, most new containers {most_ctr} (first at {when_most} s); "
             f"from 15 s after `failed`: pods {most_pods_after}, containers {most_ctr_after}")
    mine = [r for r in rows if r["app"] == app and sent[app] <= r["t"] <= sent[app] + WATCH]
    bad = [r for r in mine if r["status"] != 200 or r["body"] != "v1"]
    enough = len(mine) >= WATCH - 20
    sentence("L3", app, (not bad) if enough or bad else None,
             f"{len(mine)} requests, {len(mine) - len(bad)} answered 200 v1, {len(bad)} not; first: "
             + json.dumps([{"s": round(r['t'] - sent[app], 1), "status": r["status"], "body": r["body"]}
                           for r in bad[:5]]))
    stayed = failed_at is not None and all(
        state == "failed" for since, state, _ in states[app] if since >= failed_at)
    message = next((m for _, state, m in states[app] if state == "failed"), None)
    in_time = failed_at is not None and failed_at <= FAILED_BY_LIVE and stayed
    sentence("L4", app, in_time if MODE == "check" or failed_at is not None else None,
             f"failed first read {failed_at} s after the deploy (within 660 s: {in_time}; within 605 s: "
             f"{failed_at is not None and failed_at <= FAILED_BY}); stayed failed: {stayed}; message: {message}; "
             f"states {[(s, st) for s, st, _ in states[app]]}")
    waited = waiters[app].result
    raised = None if waited is None else (waited["raised"] == "DeploymentError" and waited["state"] == "failed")
    sentence("L5", app, raised, f"wait_ready: {json.dumps(waited)}")
    ids = after[app]["history_ids"]
    old_history = before[app]["history"]
    history_ok = (len(after[app]["history"]) == len(old_history) + 1 and ids[0] == revision[app]
                  and after[app]["history"][1:] == old_history)
    desired_ok = after[app]["image"] in (declared[app], updates[app])
    revision_ok = cluster_revision == revision["ft-c"]
    sentence("L7", app, history_ok and desired_ok and revision_ok,
             f"history {[i for i, _ in old_history]} -> {ids} (v2's revision {revision[app]}; only v2 added: "
             f"{history_ok}); desired image {after[app]['image']} (v2's: {desired_ok}); cluster revision "
             f"{cluster_revision}, last update's {revision['ft-c']} (no revision of the daemon's: {revision_ok})")
    results[app] = {"sent": sent[app], "revision": revision[app], "states": states[app], "wait_ready": waited,
                    "old": before[app]["ctr"], "history_before": [i for i, _ in old_history], "history_after": ids,
                    "failed_at_s": failed_at, "most_new_pods": most_pods, "most_new_containers": most_ctr,
                    "pods_at_end": samples[-1]["apps"].get(app, {}).get("pods") if samples else None}
    say(f"{app}: pods at the end of the watch: {json.dumps(results[app]['pods_at_end'])}")

mine = [r for r in rows if r["app"] == "ft-b" and sent["ft-b"] <= r["t"] <= sent["ft-b"] + 300]
if MODE == "check":
    bad = [r for r in mine if r["status"] != 200 or r["body"] != "v1"]
    sentence("L8", "ft-b", (not bad) if len(mine) >= 290 or bad else None,
             f"first 300 s after the crash-looping v2: {len(mine)} requests, {len(bad)} failed")

if MODE == "check":
    sent3, waiters3, done = {}, {}, {}
    for app in APPS:
        sent3[app] = time.time()
        deployment = client().deploy(declare(app, refs["v2"]))
        waiters3[app] = Waiter(deployment, sent3[app], f"{FIXED_BY}s")
        say(f"{app}: working v2 deploy sent: {deployment.id}, revision {deployment.revision}")
    last, generation = {}, {}
    while len(done) < 3 and time.time() - max(sent3.values()) < FIXED_BY:
        try:
            now = containers(pool)
            for app in APPS:
                if app in done:
                    continue
                generation[app] = cluster.apps.status(app).generation
                pods = pods_of(cluster, app)
                last[app] = {"pods": pods, "ctr": now[app]}
                samples_file.write(json.dumps({"t": time.time(), "fixed": app, **last[app]}) + "\n")
                clean = (len(pods) == 3 and all(p["ready"] and p["gen"] == generation[app] for p in pods)
                         and len(now[app]) == 3
                         and all(c["state"] == "running" and c["gen"] == generation[app] for c in now[app]))
                if clean and generation[app] > after[app]["gen"]:
                    done[app] = round(time.time() - sent3[app], 1)
                    say(f"{app}: 3 pods of the working v2 ready, nothing else left, {done[app]} s after its deploy")
        except Exception as error:  # noqa: BLE001
            say(f"sample not read: {type(error).__name__}: {error}"[:300])
        time.sleep(1)
    for waiter in waiters3.values():
        waiter.join(timeout=30)
    time.sleep(15)
    with traffic.lock:
        rows = list(traffic.rows)
    for app in APPS:
        waited = waiters3[app].result
        ready = waited is not None and waited["raised"] is None and waited["after_s"] <= FIXED_BY
        clean = app in done and done[app] <= FIXED_BY
        during = [r for r in rows if r["app"] == app and r["t"] >= sent3[app]]
        bad = [r for r in during if r["status"] != 200 or r["body"] not in ("v1", "v2")]
        sentence("L6", app, ready and clean,
                 f"wait_ready {json.dumps(waited)}; 3 new pods ready and no other pod or container after "
                 f"{done.get(app)} s (within 120 s: {app in done and done[app] <= FIXED_BY_120}); at the end: "
                 f"{json.dumps(last.get(app))}; requests since its deploy {len(during)}, not 200 v1/v2: {len(bad)}; "
                 f"last body {during[-1]['body'] if during else None}")
        results[app]["fixed"] = {"wait_ready": waited, "clean_after_s": done.get(app),
                                 "requests": len(during), "failed_requests": len(bad)}

traffic.stop()
samples_file.close()
with gzip.open(f"{OUT}/traffic.jsonl.gz", "wt") as file:
    for row in traffic.rows:
        file.write(json.dumps(row) + "\n")
try:
    say("machines: " + json.dumps([[m.id, m.state] for m in cluster.machines.list()]))
except Exception as error:  # noqa: BLE001
    say(f"machines not read: {error}")
with open(f"{OUT}/results.json", "w") as file:
    json.dump({"mode": MODE, "watch_s": WATCH, "samples": len(samples), "unread": unread, "apps": results,
               "sentences": verdicts}, file, indent=1)

false = [f"{k} {a}" for k, by in verdicts.items() for a, v in by.items() if v is not True]
if MODE == "check":
    print(f"SUMMARY FT-202 live: sentences not true: {false or 'none'}", flush=True)
    sys.exit(1 if false else 0)
key, app = {"rollback": ("L7", "ft-b"), "retire-early": ("L1", "ft-c")}[MODE]
caught = verdicts[key][app] is False
print(f"CONTROL {MODE}: {key} for {app} is {'false: the control was caught' if caught else 'NOT false: not caught'}",
      flush=True)
sys.exit(0 if caught else 1)
