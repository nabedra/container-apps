#!/usr/bin/env python3
"""COR-107: event order is commit order everywhere, on a cluster of five controllers (``fleet.sh`` and ``enroll.py``).

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python3 check.py [--seeds 20 | --seed-list 99] --out DIR

The expectations are in ``expectations.md``; this file carries them out. Seeds run one after the other. Each seed has
its own webhook, five SDK watches (``readers.py``, in the client container) and its own window of the log, and runs a
workload of 30 pods, 10 scheduled job runs, 3 routes and 20 apps without pods. The window is then compared as read by
11 readers: the list through each of the 5 nodes, the watch on each, and the webhook's deliveries.

The admin key is read in memory from the live work directory and is never printed or written. Exit 0 when every
required row holds (rows marked INFO are recorded and do not count).
"""
from __future__ import annotations

import argparse
import collections
import concurrent.futures as cf
import gzip
import hashlib
import http.client
import json
import os
import random
import secrets
import shutil
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
ap = argparse.ArgumentParser()
ap.add_argument("--seeds", type=int, default=20)
ap.add_argument("--seed-list", default=None, help="comma separated seeds instead of 1..N (a harness shake-out)")
ap.add_argument("--out", required=True)
ARGS = ap.parse_args()

import live  # noqa: E402

OUT = Path(ARGS.out)
(OUT / "full").mkdir(parents=True, exist_ok=True)
LOCK = threading.Lock()
ROWS: list[dict] = []
RETRIES: list[dict] = []
KEY = live.api_key()  # never printed
CTX = ssl.create_default_context(cadata=live.ca_pem())
IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
CLIENT = f"{live.PREFIX}-client"
HOOK_URL = f"https://{live.SUBNET}.30:9443"
HOOK_EVENTS = ["app.*", "pod.*", "machine.*", "run.*", "route.*", "volume.*", "certificate.*", "capacity.*", "usage.*"]
NODES = ["m1", "m2", "m3", "m4", "m5"]
READERS = [f"list-{m}" for m in NODES] + [f"watch-{m}" for m in NODES] + ["webhook"]
SECRET = "c107-hook-key"
STOP = "trap 'exit 0' TERM; "


def load():
    with open("/proc/loadavg") as f:
        return " ".join(f.read().split()[:3])


def say(tag, **fields):
    with LOCK:
        print(time.strftime("%H:%M:%S"), tag, json.dumps(fields, default=str, sort_keys=True), flush=True)


def expect(seed, name, cond, detail="", info=False):
    cond = bool(cond)
    with LOCK:
        ROWS.append(dict(seed=seed, name=name, ok=cond, detail=detail, info=info))
    say(("OK" if cond else "FAIL") if not info else ("INFO" if cond else "INFO-NO"), seed=seed, name=name, detail=detail[:300])
    return cond


def docker(*args, **kw):
    r = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=kw.pop("timeout", 120), **kw)
    if r.returncode:
        raise RuntimeError(f"docker {' '.join(args[:4])}: {r.stderr.strip()[:300]}")
    return r.stdout


# ------------------------------------------------------------------------------------------------ API
def call(machine, method, path, body=None, idem=None):
    """One request; sent again for up to 30 s after a 503, a 504 or a broken connection, and every time counted."""
    end = time.monotonic() + 30
    while True:
        why = None
        try:
            c = http.client.HTTPSConnection(live.ip_of(machine), live.ADMIN_PORT, context=CTX, timeout=60)
            headers = {"Authorization": "Bearer " + KEY, "X-NCA-API-Version": "3", "Content-Type": "application/json"}
            if idem:
                headers["Idempotency-Key"] = idem
            c.request(method, path, body=None if body is None else json.dumps(body), headers=headers)
            r = c.getresponse()
            data = r.read()
            c.close()
            js = json.loads(data) if data else None
            if r.status in (503, 504):
                why = f"{r.status} {json.dumps(js)[:160]}"
            else:
                return r.status, js
        except (OSError, http.client.HTTPException, ValueError) as e:
            why = repr(e)[:160]
        with LOCK:
            RETRIES.append(dict(machine=machine, method=method, path=path.split("?")[0], why=why))
        if time.monotonic() > end:
            raise RuntimeError(f"{method} {path.split('?')[0]} through {machine}: {why} for 30 s")
        time.sleep(1)


def again(machine, method, path, once):
    """``once()`` until it gives ``(value, None)``; a ``(None, why)`` is counted and tried again for up to 30 s."""
    end = time.monotonic() + 30
    while True:
        try:
            value, why = once()
        except (OSError, http.client.HTTPException, ValueError, RuntimeError, KeyError, TypeError) as e:
            value, why = None, repr(e)[:160]
        if why is None:
            return value
        with LOCK:
            RETRIES.append(dict(machine=machine, method=method, path=path, why=why))
        if time.monotonic() > end:
            raise RuntimeError(f"{method} {path} through {machine}: {why} for 30 s")
        time.sleep(1)


def head(machine="m1"):
    def once():
        c = http.client.HTTPSConnection(live.ip_of(machine), live.ADMIN_PORT, context=CTX, timeout=30)
        try:
            c.request("GET", "/v3/events?follow=true", headers={"Authorization": "Bearer " + KEY, "X-NCA-API-Version": "3"})
            r = c.getresponse()
            cursor = r.getheader("X-NCA-Event-Cursor")
            if r.status != 200 or cursor is None:
                return None, f"{r.status} {r.read()[:160]!r}"
            return int(cursor), None
        finally:
            c.close()

    return again(machine, "GET", "/v3/events?follow=true", once)


def status(machine, *args, field):
    """``nca <args>`` on the machine, once its answer holds ``field``."""
    def once():
        out = live.cli(machine, *args)
        return (out, None) if isinstance(out, dict) and field in out else (None, str(out)[:160])

    return again(machine, "CLI", "nca " + " ".join(args), once)


def still_head():
    """The newest event id once it has not moved for 3 s."""
    last, since, end = head(), time.monotonic(), time.monotonic() + 60
    while time.monotonic() - since < 3 and time.monotonic() < end:
        time.sleep(0.5)
        now = head()
        if now != last:
            last, since = now, time.monotonic()
    return last


def read_events(machine, cursor=None):
    """Every event after ``cursor`` (``None``: from the oldest retained one), all pages."""
    items, token = [], None
    while True:
        if token is not None:
            q = "/v3/events?limit=1000&page_token=" + urllib.parse.quote(token, safe="")
        else:
            q = "/v3/events?limit=1000" + ("" if cursor is None else f"&cursor={cursor}")
        st, js = call(machine, "GET", q)
        if st != 200:
            raise RuntimeError(f"events through {machine}: {st} {str(js)[:200]}")
        items += js["items"]
        token = js.get("next_page_token")
        if not token:
            return items


# ------------------------------------------------------------------------------------------------ declarations
def app_spec(aid, scale, command, routes=None, port=None, labels=None):
    spec = {"id": aid, "image": IMAGE, "command": ["sh", "-c", command], "port": port, "scale": scale,
            "reserved_cpu": 0.02, "reserved_memory": "16Mi", "stop_timeout": "2s"}
    if routes:
        spec["routes"] = [{"domain": d, "path": "/", "https": False} for d in routes]
    if labels:
        spec["labels"] = labels
    return {"kind": "app", "spec": spec}


def web_spec(aid, domains):
    return app_spec(aid, 4, STOP + "httpd -f -p 8080 -h /tmp & wait", routes=domains, port=8080)


def job_spec(jid, command, retries):
    return {"kind": "job", "spec": {"id": jid, "image": IMAGE, "command": ["sh", "-c", command], "schedule": "* * * * *",
                                    "retries": retries, "reserved_cpu": 0.02, "reserved_memory": "16Mi",
                                    "stop_timeout": "2s"}}


JOB_COMMANDS = ["exit 0", "exit 0", "exit 0", "sleep 2; exit 0", "sleep 2; exit 0", "sleep 2; exit 0",
                ("exit 3", 0), ("sleep 2; exit 3", 1),
                "trap 'exit 143' TERM; sleep 600 & wait", "trap 'exit 143' TERM; sleep 600 & wait"]


# ------------------------------------------------------------------------------------------------ one seed
class Seed:
    def __init__(self, n):
        self.n = n
        self.p = f"c107-s{n:02d}"
        self.webs = [f"{self.p}-w{i}" for i in range(3)]
        self.plain = [f"{self.p}-b{i}" for i in range(6)]
        self.apps = self.webs + self.plain
        self.scale = {a: 4 for a in self.webs} | {a: 3 for a in self.plain}
        self.jobs = [f"{self.p}-j{i}" for i in range(10)]
        self.fillers = [f"{self.p}-f{i:02d}" for i in range(20)]
        self.domain = {a: f"{a}.c107.test" for a in self.webs}
        self.marker = f"{self.p}-end"
        self.hook = f"{self.p}-hook"
        rng = random.Random(f"{n}:jobs")
        kinds = list(JOB_COMMANDS)
        rng.shuffle(kinds)
        self.job_command = {}
        for j, k in zip(self.jobs, kinds):
            self.job_command[j] = k if isinstance(k, tuple) else (k, 0)
        self.calls, self.errors, self.t = [], [], {}
        self.revisions = {}  # filler -> [revision of create, change 1, change 2]; "w2" -> revision that added the route
        self.restart_pods = {}
        self.t0 = time.monotonic()

    def rng(self, task):
        return random.Random(f"{self.n}:{task}")

    def mark(self, k):
        self.t[k] = round(time.monotonic() - self.t0, 2)
        say("STEP", seed=self.n, step=k, t=self.t[k])

    def api(self, rng, method, path, body=None, want=(200,)):
        m = rng.choice(NODES)
        sent = round(time.monotonic() - self.t0, 3)
        idem = None if method == "GET" else uuid.uuid4().hex
        try:
            st, js = call(m, method, path, body, idem)
        except RuntimeError as e:
            self.errors.append(str(e))
            return None, None
        if method != "GET":
            with LOCK:
                self.calls.append([method, path, m, st, sent, round(time.monotonic() - self.t0, 3)])
        if st not in want:
            self.errors.append(f"{method} {path} through {m}: {st} {json.dumps(js)[:200]}")
        return st, js

    def deploy(self, rng, *resources):
        st, js = self.api(rng, "POST", "/v3/deploy", {"resources": list(resources)})
        return js.get("revision") if st == 200 and js else None

    def wait(self, what, fn, timeout, every=1.0):
        end, last = time.monotonic() + timeout, None
        while time.monotonic() < end:
            try:
                got = fn()
                if got:
                    return got
                last = got
            except (OSError, RuntimeError, KeyError, TypeError, ValueError, http.client.HTTPException) as e:
                last = repr(e)[:120]
            time.sleep(every)
        self.errors.append(f"wait timed out after {timeout} s: {what} ({last})")
        say("TIMEOUT", seed=self.n, what=what)
        return None

    def pods_of(self, app, rng):
        st, js = self.api(rng, "GET", f"/v3/apps/{app}/pods")
        return js["items"] if st == 200 else []

    def runs_of(self, job, rng):
        st, js = self.api(rng, "GET", f"/v3/runs?job_id={job}")
        return js["items"] if st == 200 else []

    # -- the workload ------------------------------------------------------------------------------
    def workload(self, c0, pool):
        def events():
            return read_events(random.choice(NODES), c0)

        def together(tasks):
            for f in [pool.submit(t) for t in tasks]:
                f.result()

        # phase A: everything declared at once
        def one_app(a):
            rng = self.rng(f"app:{a}")
            time.sleep(rng.uniform(0, 3))
            if a in self.webs:
                self.deploy(rng, web_spec(a, [] if a == self.webs[2] else [self.domain[a]]))
            else:
                self.deploy(rng, app_spec(a, 3, STOP + "sleep 3600 & wait"))

        def one_job(j):
            rng = self.rng(f"job:{j}")
            time.sleep(rng.uniform(0, 3))
            command, retries = self.job_command[j]
            self.deploy(rng, job_spec(j, command, retries))

        def one_filler(a):
            rng = self.rng(f"filler:{a}")
            time.sleep(rng.uniform(0, 3))
            revs = []
            for version in (None, "1", "2"):
                revs.append(self.deploy(rng, app_spec(a, 0, "exit 0", labels={"v": version} if version else None)))
                time.sleep(rng.uniform(0, 0.5))
            self.revisions[a] = revs

        together([lambda a=a: one_app(a) for a in self.apps] + [lambda j=j: one_job(j) for j in self.jobs]
                 + [lambda a=a: one_filler(a) for a in self.fillers])
        self.mark("declared")

        def all_ready(app):
            pods = self.pods_of(app, self.rng(f"poll:{app}"))
            return len(pods) == self.scale[app] and all(p["ready"] for p in pods)

        def route_ready(app):
            return any(e["type"] == "route.ready" and e["data"]["domain"] == self.domain[app] for e in events())

        def late_route():
            a = self.webs[2]
            self.wait(f"{a} ready", lambda: all_ready(a), 240)
            self.revisions["w2"] = self.deploy(self.rng("route:w2"), web_spec(a, [self.domain[a]]))
            self.wait(f"route.ready {a}", lambda: route_ready(a), 120)

        def one_run(j):
            rng = self.rng(f"run:{j}")
            self.wait(f"a run of {j}", lambda: self.runs_of(j, rng), 150)
            self.api(rng, "POST", f"/v3/jobs/{j}:pause", {})
            if "sleep 600" in self.job_command[j][0]:
                def running():
                    live_runs = [r for r in self.runs_of(j, rng) if r["state"] == "running"]
                    return live_runs
                for r in self.wait(f"a running run of {j}", running, 150) or []:
                    self.api(rng, "POST", f"/v3/runs/{r['id']}:cancel", {})

        # the routes and the runs go on side by side
        side = [pool.submit(late_route)] + [pool.submit(one_run, j) for j in self.jobs]
        for f in side:
            f.result()
        for a in self.apps:
            self.wait(f"{a} ready", lambda a=a: all_ready(a), 240)
        for a in self.webs[:2]:
            self.wait(f"route.ready {a}", lambda a=a: route_ready(a), 120)

        def runs_done():
            rng = self.rng("done")
            return all(runs and all(r["state"] in ("succeeded", "failed", "cancelled", "skipped") for r in runs)
                       for runs in (self.runs_of(j, rng) for j in self.jobs))

        self.wait("every run ended", runs_done, 180, every=2)
        self.mark("started_and_runs_ended")

        # phase B: 30 new pods
        before = {a: {p["id"] for p in self.pods_of(a, self.rng(f"before:{a}"))} for a in self.apps}
        self.restart_pods = {a: sorted(v) for a, v in before.items()}

        def restart(a):
            rng = self.rng(f"restart:{a}")
            time.sleep(rng.uniform(0, 3))
            self.api(rng, "POST", f"/v3/apps/{a}:restart", {})

        together([lambda a=a: restart(a) for a in self.apps])

        def replaced(a):
            pods = self.pods_of(a, self.rng(f"poll2:{a}"))
            return len(pods) == self.scale[a] and all(p["ready"] for p in pods) and not ({p["id"] for p in pods} & before[a])

        for a in self.apps:
            self.wait(f"{a} restarted", lambda a=a: replaced(a), 300)
        old = set().union(*before.values())

        def ended(wanted):
            gone = {e["data"]["pod_id"] for e in events() if e["type"] in ("pod.stopped", "pod.failed")}
            return wanted <= gone

        self.wait("the old pods ended", lambda: ended(old), 180, every=2)
        self.mark("restarted")

        # phase C: everything removed
        def remove(kind, rid):
            rng = self.rng(f"remove:{rid}")
            time.sleep(rng.uniform(0, 3))
            self.api(rng, "DELETE", f"/v3/{kind}/{rid}")

        together([lambda a=a: remove("apps", a) for a in self.apps + self.fillers]
                 + [lambda j=j: remove("jobs", j) for j in self.jobs])

        def every_pod_ended():
            es = events()
            seen = {e["data"]["pod_id"] for e in es if e["type"] == "pod.scheduled"}
            gone = {e["data"]["pod_id"] for e in es if e["type"] in ("pod.stopped", "pod.failed")}
            return seen and seen <= gone

        self.wait("every pod ended", every_pod_ended, 240, every=2)
        self.mark("removed")


# ------------------------------------------------------------------------------------------------ the 11 sequences
def cut(events, marker):
    for i, e in enumerate(events):
        if e.get("type") == "app.created" and e.get("app_id") == marker:
            return events[: i + 1], True
    return events, False


def project(e):
    return [e.get("id"), e.get("type"), e.get("data")]


def canon(x):
    return json.dumps(x, sort_keys=True, separators=(",", ":"))


def digest(seq, full=False):
    f = (lambda e: project(e) + ([e.get("app_id"), e.get("machine_id"), e.get("timestamp")] if full else []))
    return hashlib.sha256("\n".join(canon(f(e)) for e in seq).encode()).hexdigest()


def increasing(seq):
    """(steps where the id does not grow, ids seen more than once, events whose cursor is not their id)."""
    ids = [e["id"] for e in seq]
    down = sum(1 for a, b in zip(ids, ids[1:]) if b <= a)
    rep = sum(c - 1 for c in collections.Counter(ids).values() if c > 1)
    other = sum(1 for e in seq if e["cursor"] != e["id"])
    return down, rep, other


def inversions(seq, seed):
    found = []
    pods, runs = {}, collections.defaultdict(list)
    for i, e in enumerate(seq):
        t, d = e["type"], e.get("data") or {}
        if t in ("pod.scheduled", "pod.started", "pod.ready"):
            pods.setdefault(d.get("pod_id"), {}).setdefault(t, i)
        elif t.startswith("run."):
            runs[d.get("run_id")].append((i, t))
    for pod, at in pods.items():
        if "pod.started" in at and not ("pod.scheduled" in at and at["pod.scheduled"] < at["pod.started"]):
            found.append(["pod started without a scheduled before it", pod])
        if "pod.ready" in at and not ("pod.started" in at and at["pod.started"] < at["pod.ready"]):
            found.append(["pod ready without a started before it", pod])
    for run, seen in runs.items():
        term = [i for i, t in seen if t != "run.started"]
        starts = [i for i, t in seen if t == "run.started"]
        if term and not any(s < term[0] for s in starts):
            found.append(["run ended without a started before it", run])
        if term and any(s > term[0] for s in starts):
            found.append(["run started after its end", run])
    for i, e in enumerate(seq):
        if e["type"] != "route.ready":
            continue
        app = e["data"]["app_id"]
        before = seq[:i]
        if app == seed.webs[2]:
            ok = any(x["type"] == "app.updated" and x["app_id"] == app and x["data"].get("revision") == seed.revisions.get("w2")
                     for x in before)
        else:
            ok = any(x["type"] == "app.created" and x["app_id"] == app for x in before)
        if not ok:
            found.append(["route ready without the app event that added it before it", e["data"].get("domain")])
    return found


def pod_starts(seq):
    """(pods with more than one pod.started, pods with exactly one, pods whose pod.ready directly follows their
    pod.started with the same timestamp: the next id and the same millisecond)."""
    starts, ready = collections.defaultdict(list), {}
    for e in seq:
        if e["type"] == "pod.started":
            starts[e["data"].get("pod_id")].append(e)
        elif e["type"] == "pod.ready":
            ready.setdefault(e["data"].get("pod_id"), e)
    more = sorted(p for p, v in starts.items() if len(v) > 1)
    one = sum(1 for v in starts.values() if len(v) == 1)
    together = sum(1 for p, v in starts.items() if p in ready and ready[p]["id"] == v[0]["id"] + 1
                   and ready[p].get("timestamp") == v[0].get("timestamp"))
    return more, one, together


def client_order(seq, seed):
    bad = []
    for a in seed.fillers:
        got = [(e["type"], e["data"].get("revision")) for e in seq if e.get("app_id") == a and e["type"].startswith("app.")]
        r = seed.revisions.get(a) or [None] * 3
        want_head = [("app.created", r[0]), ("app.updated", r[1]), ("app.updated", r[2])]
        if not (got[:3] == want_head and len(got) == 4 and got[3][0] == "app.deleted" and (got[3][1] or 0) > (r[2] or 0)):
            bad.append([a, got, r])
    return bad


# ------------------------------------------------------------------------------------------------ readers
def start_receiver():
    docker("exec", CLIENT, "sh", "-c", "pkill -f /tmp/c107/receiver.py; rm -rf /tmp/c107; mkdir -p /tmp/c107; true")
    for f in ("readers.py", "receiver.py"):
        docker("cp", str(HERE / f), f"{CLIENT}:/tmp/c107/{f}")
    for f in ("srv.crt", "srv.key"):
        docker("cp", str(Path(live.WORK) / "pki" / f), f"{CLIENT}:/tmp/c107/{f}")
    docker("exec", "-d", CLIENT, "python3", "/tmp/c107/receiver.py", "/tmp/c107/rx.jsonl")
    for _ in range(30):
        if subprocess.run(["docker", "exec", CLIENT, "test", "-e", "/tmp/c107/rx.jsonl.ready"]).returncode == 0:
            return
        time.sleep(1)
    raise RuntimeError("the receiver did not start")


def hook_has_marker(seed):
    r = subprocess.run(["docker", "exec", CLIENT, "sh", "-c",
                        f"grep -F '\"/s{seed.n:02d}\"' /tmp/c107/rx.jsonl | grep -F '\"{seed.marker}\"' | grep -c app.created"],
                       capture_output=True, text=True, timeout=60)
    return r.stdout.strip() not in ("", "0")


def jsonl(path):
    with open(path) as f:
        return [json.loads(line) for line in f if line.strip()]


# ------------------------------------------------------------------------------------------------ one seed, end to end
def run_seed(n, pool):
    seed = Seed(n)
    raw = dict(seed=n, load_start=load(), started=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               jobs={j: list(c) for j, c in seed.job_command.items()})
    retries0 = len(RETRIES)
    rng = seed.rng("frame")
    seed.deploy(rng, {"kind": "webhook", "spec": {"id": seed.hook, "url": f"{HOOK_URL}/s{n:02d}", "events": HOOK_EVENTS,
                                                  "secret": {"secret": SECRET}}})
    c0 = still_head()
    raw["c0"] = c0
    env = dict(os.environ, NCA_API_KEY=KEY)
    proc = subprocess.Popen(["docker", "exec", "-i", "-e", "NCA_API_KEY", "-e", "PYTHONPATH=/sdk/src", CLIENT, "python3",
                             "/tmp/c107/readers.py", live.SUBNET, str(c0), seed.marker, f"/tmp/c107/s{n:02d}", "900"],
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    first = proc.stdout.readline().strip()
    if first != "READY":
        raise RuntimeError(f"readers did not start: {first} {proc.stderr.read()[-400:]}")
    seed.mark("watches_open")
    try:
        seed.workload(c0, pool)
    except Exception as e:  # noqa: BLE001
        seed.errors.append(f"workload: {type(e).__name__}: {e}"[:300])
        say("SEED-ERROR", seed=n, error=seed.errors[-1])
    seed.deploy(rng, app_spec(seed.marker, 0, "exit 0"))
    seed.mark("marker")
    out, err = "", ""
    try:
        out, err = proc.communicate(timeout=240)
    except subprocess.TimeoutExpired:
        seed.errors.append("a watch had not reached the marker after 240 s")
        subprocess.run(["docker", "exec", CLIENT, "pkill", "-f", f"/tmp/c107/s{n:02d}"])
        out, err = proc.communicate(timeout=60)
    try:
        raw["watches"] = json.loads(out.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raw["watches"] = {}
        seed.errors.append(f"readers gave no summary: {err[-300:]}")
    seed.wait("the webhook delivered the marker", lambda: hook_has_marker(seed), 240)
    seed.mark("read")

    # the 11 sequences
    seqs, reached = {}, {}
    for m in NODES:
        seqs[f"list-{m}"], reached[f"list-{m}"] = cut(read_events(m, c0), seed.marker)
    work = OUT / "full" / f"s{n:02d}"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    docker("cp", f"{CLIENT}:/tmp/c107/s{n:02d}/.", str(work))
    docker("cp", f"{CLIENT}:/tmp/c107/rx.jsonl", str(work / "rx.jsonl"))
    for m in NODES:
        seqs[f"watch-{m}"], reached[f"watch-{m}"] = cut(jsonl(work / f"watch-{m}.jsonl"), seed.marker)
        (work / f"watch-{m}.jsonl").unlink()
    requests = [r for r in jsonl(work / "rx.jsonl") if r["path"] == f"/s{n:02d}"]
    (work / "rx.jsonl").unlink()
    delivered, redelivered = [], 0
    for r in requests:
        if delivered and canon(r["event"]) == canon(delivered[-1]):
            redelivered += 1
        else:
            delivered.append(r["event"])
    seqs["webhook"], reached["webhook"] = cut(delivered, seed.marker)
    for name, seq in seqs.items():
        with gzip.open(work / f"{name}.jsonl.gz", "wt") as f:
            for e in seq:
                f.write(canon(e) + "\n")

    seed.api(rng, "DELETE", f"/v3/apps/{seed.marker}")
    seed.api(rng, "DELETE", f"/v3/webhooks/{seed.hook}")

    # judgement
    ref = seqs["list-m1"]
    types = collections.Counter(e["type"] for e in ref)
    npods = len({e["data"]["pod_id"] for e in ref if e["type"] == "pod.scheduled"})
    nruns = len({e["data"]["run_id"] for e in ref if e["type"].startswith("run.")})
    nroutes = len({e["data"]["domain"] for e in ref if e["type"] == "route.ready"})
    expect(n, "workload: at least 400 events, 30 pods, 10 cron runs, 3 routes",
           len(ref) >= 400 and npods >= 30 and nruns >= 10 and nroutes >= 3,
           f"events={len(ref)} pods={npods} runs={nruns} routes={nroutes}")
    expect(n, "scenario ran to its end and all 11 readers reached the marker", not seed.errors and all(reached.values()),
           f"errors={seed.errors[:4]} not_reached={[k for k, v in reached.items() if not v]}")
    base = [canon(project(e)) for e in ref]
    diffs = {}
    for name in READERS:
        got = [canon(project(e)) for e in seqs[name]]
        if got != base:
            i = next((k for k, (a, b) in enumerate(zip(base, got)) if a != b), min(len(base), len(got)))
            diffs[name] = dict(events=len(got), first_difference=i, list_m1=base[i][:120] if i < len(base) else None,
                               this=got[i][:120] if i < len(got) else None)
    expect(n, "the 11 sequences are identical in id, type, data and order", not diffs and len(seqs) == 11,
           f"events={len(ref)} differing={json.dumps(diffs)[:600]}")
    mono = {name: increasing(seqs[name]) for name in READERS}
    expect(n, "cursors strictly increase in each of the 11 sequences (and cursor == id)", all(v == (0, 0, 0) for v in mono.values()),
           "(steps not increasing, repeated ids, cursor != id): " + str({k: v for k, v in mono.items() if v != (0, 0, 0)} or "0,0,0 in all 11"))
    inv = {name: inversions(seqs[name], seed) for name in READERS}
    expect(n, "0 cause-order inversions in each of the 11 sequences", not any(inv.values()),
           str({k: (len(v), v[:2]) for k, v in inv.items() if v} or "0 in all 11"))
    starts = {name: pod_starts(seqs[name]) for name in READERS}
    expect(n, "no pod has more than one pod.started in any of the 11 sequences", not any(v[0] for v in starts.values()),
           str({k: (len(v[0]), v[0][:3]) for k, v in starts.items() if v[0]} or "none in all 11")
           + f"; list-m1: {starts['list-m1'][1]} pods with exactly one, of {npods} scheduled")
    expect(n, "INFO pods whose pod.ready directly follows their pod.started with the same timestamp", True,
           f"list-m1: {starts['list-m1'][2]} of {npods}", info=True)
    full = {name: digest(seqs[name], full=True) for name in READERS}
    expect(n, "INFO app_id, machine_id and timestamp also equal in the 11 sequences", len(set(full.values())) == 1,
           str(sorted(k for k, v in full.items() if v != full["list-m1"])), info=True)
    order = client_order(ref, seed)
    expect(n, "INFO the 20 apps without pods: created, change 1, change 2, deleted, with the deploys' revisions", not order,
           f"{len(order)} of 20 not so: {str(order[:2])[:300]}", info=True)
    revs = [e["data"]["revision"] for e in ref if e["type"] in ("app.created", "app.updated", "app.deleted")]
    expect(n, "INFO the revision of app events does not decrease along the log", all(a <= b for a, b in zip(revs, revs[1:])),
           f"{len(revs)} app events, {sum(1 for a, b in zip(revs, revs[1:]) if b < a)} decreases", info=True)
    cause_pods = collections.defaultdict(set)
    for e in ref:
        if e["type"] in ("pod.scheduled", "pod.started", "pod.ready"):
            cause_pods[e["data"]["pod_id"]].add(e["type"])
    raw.update(errors=seed.errors, t=seed.t, calls=seed.calls, revisions=seed.revisions, events=len(ref), pods=npods,
               pods_with_all_three=sum(1 for v in cause_pods.values() if len(v) == 3), runs=nruns, routes=nroutes,
               types=dict(sorted(types.items())), requests=len(requests), redelivered=redelivered,
               signed=sum(1 for r in requests if r["signed"]), retries=RETRIES[retries0:],
               digests={k: digest(v) for k, v in seqs.items()}, counts={k: len(v) for k, v in seqs.items()},
               monotonic=mono, inversions={k: len(v) for k, v in inv.items()}, differing=diffs, load_end=load(),
               pods_started_twice=len(starts["list-m1"][0]), pods_started_once=starts["list-m1"][1],
               ready_right_after_started=starts["list-m1"][2])
    say("SEED", seed=n, events=len(ref), pods=npods, runs=nruns, routes=nroutes, redelivered=redelivered,
        retries=len(raw["retries"]), differing=sorted(diffs), load=load(), seconds=raw["t"].get("read"))
    return raw, ref


# ------------------------------------------------------------------------------------------------ main
def role(m):
    return status(m, "status", field="local")["local"].get("role")


def main():
    seeds = [int(s) for s in ARGS.seed_list.split(",")] if ARGS.seed_list else list(range(1, ARGS.seeds + 1))
    started = time.time()
    cluster = status("m1", "cluster", "status", field="leader_id")
    roles = {m: role(m) for m in NODES}
    leader0 = f"m{int(cluster['leader_id'], 16)}"
    say("START", seeds=seeds, load=load(), roles=roles, leader_at_start=leader0, voter_ids=cluster["voter_ids"],
        version=live.mx("m1", "nca", "--version").strip(),
        binary_sha256=live.mx("m1", "sha256sum", "/usr/local/bin/nca").split()[0])
    st, js = call("m1", "PUT", f"/v3/secrets/{SECRET}", {"value": secrets.token_hex(16)}, uuid.uuid4().hex)
    if st not in (200, 201):
        raise RuntimeError(f"secret: {st} {js}")
    start_receiver()
    raws = []
    with cf.ThreadPoolExecutor(max_workers=48) as pool, gzip.open(OUT / "reference.jsonl.gz", "wt") as ref_file, \
            gzip.open(OUT / "seeds.jsonl.gz", "wt") as seed_file:
        for n in seeds:
            say("SEED-START", seed=n, load=load())
            raw, ref = run_seed(n, pool)
            raws.append(raw)
            for e in ref:
                ref_file.write(canon(dict(seed=n, id=e["id"], type=e["type"], app_id=e["app_id"],
                                          machine_id=e["machine_id"], data=e["data"])) + "\n")
            seed_file.write(canon(raw) + "\n")
            ref_file.flush()
            seed_file.flush()

    # the whole log, from the oldest retained event, through all 5 nodes
    whole = {m: read_events(m) for m in NODES}
    proj = {m: digest(es, full=True) for m, es in whole.items()}
    expect(0, "the whole log read through all 5 nodes at the end is identical", len(set(proj.values())) == 1,
           f"events={ {m: len(es) for m, es in whole.items()} } sha256={ {m: v[:16] for m, v in proj.items()} }")
    mono = {m: increasing(es) for m, es in whole.items()}
    expect(0, "the whole log has strictly increasing ids through each node", all(v == (0, 0, 0) for v in mono.values()), str(mono))
    cluster = status("m1", "cluster", "status", field="leader_id")
    leader1 = f"m{int(cluster['leader_id'], 16)}"
    with open(OUT / "digests.tsv", "w") as f:
        f.write("seed\treader\tevents\tsha256(id,type,data)\tnot_increasing\trepeated\tcursor_not_id\tinversions\n")
        for r in raws:
            for name in READERS:
                f.write("\t".join(map(str, [r["seed"], name, r["counts"][name], r["digests"][name], *r["monotonic"][name],
                                            r["inversions"][name]])) + "\n")
    with open(OUT / "cases.tsv", "w") as f:
        f.write("seed\tok\tinfo\tname\tdetail\n")
        for r in ROWS:
            f.write(f"{r['seed']}\t{int(r['ok'])}\t{int(r['info'])}\t{r['name']}\t{r['detail'][:600]}\n")
    counted = [r for r in ROWS if not r["info"]]
    bad = [r for r in counted if not r["ok"]]
    summary = dict(
        seeds=seeds, roles=roles, roles_at_end={m: role(m) for m in NODES}, leader_at_start=leader0, leader_at_end=leader1,
        events_total=sum(r["events"] for r in raws), events_min=min(r["events"] for r in raws),
        events_max=max(r["events"] for r in raws), pods_min=min(r["pods"] for r in raws),
        pods_total=sum(r["pods"] for r in raws), pods_with_all_three=sum(r["pods_with_all_three"] for r in raws),
        runs_min=min(r["runs"] for r in raws), runs_total=sum(r["runs"] for r in raws),
        routes_min=min(r["routes"] for r in raws), redelivered=sum(r["redelivered"] for r in raws),
        requests=sum(r["requests"] for r in raws), signed=sum(r["signed"] for r in raws),
        watch_stream_opens=sorted({w.get("stream_opens") for r in raws for w in r["watches"].values()}, key=str),
        retries=len(RETRIES), seeds_differing=[r["seed"] for r in raws if r["differing"]],
        seeds_not_increasing=[r["seed"] for r in raws if any(tuple(v) != (0, 0, 0) for v in r["monotonic"].values())],
        inversions_total=sum(sum(r["inversions"].values()) for r in raws), load_end=load(),
        pods_started_twice=sum(r["pods_started_twice"] for r in raws),
        pods_started_once=sum(r["pods_started_once"] for r in raws),
        ready_right_after_started=sum(r["ready_right_after_started"] for r in raws),
        seconds=round(time.time() - started), required_rows=len(counted), failed_rows=len(bad))
    with open(OUT / "summary.json", "w") as f:
        json.dump(summary, f, indent=1, sort_keys=True)
    say("SUMMARY", **summary)
    by_name = collections.Counter(r["name"] for r in bad)
    for name, c in sorted(by_name.items()):
        print(f"FAILED-ROW {c} of {len([r for r in counted if r['name'] == name])}: {name}", flush=True)
    print(f"RESULT {'PASS' if not bad else 'FAIL'}: {len(bad)} failures of {len(counted)} required rows over {len(seeds)} seeds "
          f"(recorded rows not counted: {len(ROWS) - len(counted)})", flush=True)
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
