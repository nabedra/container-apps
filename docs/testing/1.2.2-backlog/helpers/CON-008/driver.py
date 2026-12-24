#!/usr/bin/env python3
"""CON-008 driver: sends the bursts and records what the cluster answers. It judges nothing; ``analyze.py`` does.

    driver.py --out DIR --machines m1,..,m6 --seeds 1-50 --wave 5 --bursts 100            the seeded part
    driver.py --out DIR --machines m1,m2,m3 --seeds 1001 --bursts 30 --settle-each        the live part

The expectations are in ``expectations.md``. Each seed has its own app. Raw HTTPS over ``/v3``: three client threads with
open connections; each sends its request without the last byte of the body, the three meet at a barrier and send that byte,
so that the requests of a burst reach the cluster together. The admin key is read from the live work directory and is never
printed or written."""
import argparse
import concurrent.futures as cf
import gzip
import http.client
import json
import os
import random
import socket
import ssl
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "shared"))
import live  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--out", required=True)
ap.add_argument("--machines", required=True)
ap.add_argument("--controllers", default="m1,m2,m3")
ap.add_argument("--seeds", required=True, help="a-b, or a comma separated list")
ap.add_argument("--wave", type=int, default=5)
ap.add_argument("--bursts", type=int, default=100)
ap.add_argument("--settle-each", action="store_true", help="wait for the end state after every burst, not only the last")
A = ap.parse_args()

MACHINES = A.machines.split(",")
CONTROLLERS = A.controllers.split(",")
SEEDS = (list(range(int(A.seeds.split("-")[0]), int(A.seeds.split("-")[1]) + 1)) if "-" in A.seeds
         else [int(s) for s in A.seeds.split(",")])
OUT = Path(A.out)
OUT.mkdir(parents=True, exist_ok=True)
KEY = live.api_key()  # never printed
CTX = ssl.create_default_context(cadata=live.ca_pem())
IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
BOUND = 60.0
GIVE_UP = 180.0
T0 = time.monotonic()

LOCK = threading.Lock()
FILES = {n: gzip.open(OUT / f"{n}.jsonl.gz", "wt") for n in
         ("deploys", "events", "reads", "samples", "history", "settle", "noop", "removals", "retries", "waves")}


def now():
    return time.monotonic() - T0


def load():
    with open("/proc/loadavg") as f:
        return " ".join(f.read().split()[:3])


def record(name, **row):
    with LOCK:
        FILES[name].write(json.dumps(row, sort_keys=True) + "\n")


def say(*a):
    with LOCK:
        print(f"[{now():8.1f}]", *a, flush=True)


# ------------------------------------------------------------------------------------------------ HTTP
class Conn:
    """One open connection to one controller, used by one thread at a time."""

    def __init__(self, machine):
        self.machine, self.c = machine, None

    def open(self):
        if self.c is None:
            c = http.client.HTTPSConnection(live.ip_of(self.machine), live.ADMIN_PORT, context=CTX, timeout=60)
            c.connect()
            c.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.c = c
        return self.c

    def close(self):
        if self.c is not None:
            self.c.close()
            self.c = None

    def start(self, method, path, body=b"", headers=None):
        """Send everything but the last byte of the body."""
        c = self.open()
        c.putrequest(method, path)
        h = {"Authorization": "Bearer " + KEY, "X-NCA-API-Version": "3", "Content-Type": "application/json",
             "Content-Length": str(len(body)), **(headers or {})}
        for k, v in h.items():
            c.putheader(k, v)
        c.endheaders()
        if len(body) > 1:
            c.send(body[:-1])

    def finish(self, body=b""):
        if body:
            self.c.send(body[-1:])

    def answer(self):
        r = self.c.getresponse()
        data = r.read()
        try:
            js = json.loads(data) if data else None
        except ValueError:
            js = data.decode(errors="replace")[:300]
        return r.status, js

    def call(self, method, path, body=None, headers=None):
        raw = b"" if body is None else json.dumps(body).encode()
        self.start(method, path, raw, headers)
        self.finish(raw)
        return self.answer()


LOCAL = threading.local()


def conn(machine):
    pool = LOCAL.__dict__.setdefault("pool", {})
    if machine not in pool:
        pool[machine] = Conn(machine)
    return pool[machine]


def no_leader(st, js):
    """A 503 of this API names no leader in its body, whatever its message says."""
    return st == 503


def api(machine, method, path, body=None, headers=None, what=""):
    """A call that is sent again (same headers, so the same Idempotency-Key) for up to 30 s on a broken connection or a
    503 that names no leader. Every retry is recorded."""
    deadline = time.monotonic() + 30
    while True:
        c = conn(machine)
        try:
            st, js = c.call(method, path, body, headers)
            if not no_leader(st, js) or time.monotonic() > deadline:
                return st, js
            record("retries", t=now(), machine=machine, method=method, path=path, why=f"503 {json.dumps(js)[:200]}", what=what)
        except (OSError, http.client.HTTPException) as e:
            c.close()
            record("retries", t=now(), machine=machine, method=method, path=path, why=repr(e)[:200], what=what)
            if time.monotonic() > deadline:
                return 0, {"error": repr(e)[:200]}
        time.sleep(0.5)


def get(machine, path):
    st, js = api(machine, "GET", path)
    if st != 200:
        raise RuntimeError(f"GET {path} through {machine} -> {st} {str(js)[:200]}")
    return js


def cluster_status(machine="m1"):
    return get(machine, "/v3/cluster/status")


def spec(app, scale):
    return {"resources": [{"kind": "app", "spec": {
        "id": app, "image": IMAGE, "command": ["sh", "-c", "trap 'exit 0' TERM; sleep 2147483647 & wait"],
        "reserved_cpu": 0.02, "max_cpu": 0.5, "reserved_memory": "16Mi", "max_memory": "64Mi", "scale": scale}}]}


def deploy(machine, app, scale):
    return api(machine, "POST", "/v3/deploy", spec(app, scale), {"Idempotency-Key": uuid.uuid4().hex}, what=app)


# ------------------------------------------------------------------------------------------------ observers
STOP = threading.Event()
ACTIVE: set = set()  # apps whose status is being sampled


def event_cursor(machine="m1"):
    c = http.client.HTTPSConnection(live.ip_of(machine), live.ADMIN_PORT, context=CTX, timeout=30)
    try:
        c.request("GET", "/v3/events?follow=true", headers={"Authorization": "Bearer " + KEY, "X-NCA-API-Version": "3"})
        return int(c.getresponse().getheader("X-NCA-Event-Cursor"))
    finally:
        c.close()


def read_events(machine, cursor):
    """Every event after ``cursor``."""
    out = []
    while True:
        js = get(machine, f"/v3/events?limit=1000&cursor={cursor}")
        items = js["items"]
        out += items
        if not items or not js.get("next_page_token"):
            return out
        cursor = items[-1]["id"]


def follow_events(start, stop_follow, seen):
    cursor, i = start, 0
    while True:
        last = stop_follow.is_set()
        try:
            items = read_events(CONTROLLERS[i % len(CONTROLLERS)], cursor)
        except Exception as e:  # noqa: BLE001
            say("events: ", repr(e)[:150])
            items = []
        i += 1
        for e in items:
            record("events", id=e["id"], type=e["type"], app=e.get("app_id"), machine=e.get("machine_id"), data=e.get("data"))
        if items:
            cursor = items[-1]["id"]
            seen[0] = cursor
        if last:
            return
        stop_follow.wait(0.5)


def sample_status():
    i = 0
    while not STOP.is_set():
        for app in sorted(ACTIVE):
            m = CONTROLLERS[i % len(CONTROLLERS)]
            i += 1
            try:
                st, js = api(m, "GET", f"/v3/apps/{app}/status")
            except Exception as e:  # noqa: BLE001
                st, js = 0, repr(e)[:100]
            if st == 200:
                record("samples", t=now(), app=app, machine=m, revision=js["revision"], desired=js["desired_pods"],
                       running=js["running_pods"], pending=js["pending_pods"])
        STOP.wait(0.5)


class DockerPs:
    """``docker ps`` of every machine, taken only while somebody waits for it."""

    def __init__(self):
        self.lock = threading.Condition()
        self.snap = None
        self.waiting = 0
        self.pool = cf.ThreadPoolExecutor(max_workers=len(MACHINES))
        threading.Thread(target=self.run, daemon=True).start()

    def one(self, m):
        r = subprocess.run(["docker", "exec", live.container(m), "docker", "ps", "--filter", "name=nca-c008-",
                            "--format", "{{.Names}}"], capture_output=True, text=True, timeout=60)
        return m, (r.stdout.split() if r.returncode == 0 else None)

    def run(self):
        while not STOP.is_set():
            with self.lock:
                while not self.waiting and not STOP.is_set():
                    self.lock.wait(0.5)
            start = now()
            try:
                per = dict(self.pool.map(self.one, MACHINES))
            except Exception as e:  # noqa: BLE001
                say("docker ps:", repr(e)[:150])
                continue
            with self.lock:
                self.snap = (start, now(), per)
                self.lock.notify_all()
            STOP.wait(0.5)

    def after(self, t):
        """The next snapshot that was started at or after ``t``."""
        with self.lock:
            self.waiting += 1
            try:
                while self.snap is None or self.snap[0] < t:
                    self.lock.notify_all()
                    if not self.lock.wait(90):
                        raise TimeoutError("no docker ps snapshot in 90 s")
                return self.snap
            finally:
                self.waiting -= 1


PS = DockerPs()


def look(app, machine, after):
    """One observation of the app: the API's pods and status, and the containers on every machine."""
    start, end, per = PS.after(after)
    pods = get(machine, f"/v3/apps/{app}/pods")["items"]
    status = get(machine, f"/v3/apps/{app}/status")
    prefix = f"nca-{app}-main-"
    names = {m: (None if v is None else sorted(n for n in v if n.startswith(prefix))) for m, v in per.items()}
    return dict(t=now(), ps_start=start, ps_end=end, machine=machine, desired=status["desired_pods"], revision=status["revision"],
                pods=sorted([p["slot"], p["state"], p["id"]] for p in pods), containers=names)


def settled(obs, r):
    slots = [p[0] for p in obs["pods"]]
    if obs["desired"] != r or slots != list(range(r)) or any(p[1] != "running" for p in obs["pods"]):
        return False
    if any(v is None for v in obs["containers"].values()):
        return False
    held = sorted(int(n.rsplit("-g", 1)[0].rsplit("-", 1)[1]) for v in obs["containers"].values() for n in v)
    return held == list(range(r))


def settle(seed, app, burst, r, t_last, rng, hold):
    """Wait until the app has r pods, from ``t_last`` (the last answer of the burst)."""
    first = None
    polls = 0
    while now() - t_last < GIVE_UP:
        obs = look(app, rng.choice(CONTROLLERS), t_last if polls == 0 else now())
        polls += 1
        if settled(obs, r):
            first = obs
            break
        time.sleep(0.5)
    row = dict(seed=seed, app=app, burst=burst, r=r, polls=polls, load=load(), t_last=t_last,
               seconds=None if first is None else round(first["t"] - t_last, 2), first=first or obs)
    if first is not None and hold:
        time.sleep(hold)
        later = look(app, rng.choice(CONTROLLERS), now())
        row["later"] = later
        row["later_ok"] = settled(later, r)
    record("settle", **row)
    return row


def read_history(seed, app, rng):
    m = rng.choice(CONTROLLERS)
    items = get(m, f"/v3/apps/{app}/history?limit=100")["items"]
    record("history", seed=seed, app=app, machine=m, t=now(), items=[[h["id"], h["spec"].get("scale")] for h in items])


# ------------------------------------------------------------------------------------------------ one seed
def client(seed, app, burst, k, machine, scale, offset, barrier):
    body = json.dumps(spec(app, scale)).encode()
    key = uuid.uuid4().hex
    c = conn(machine)
    row = dict(seed=seed, app=app, burst=burst, client=k, machine=machine, scale=scale, offset_ms=round(offset * 1000, 3))
    broken = None
    try:
        c.start("POST", "/v3/deploy", body, {"Idempotency-Key": key})
    except (OSError, http.client.HTTPException) as e:
        broken = e
    barrier.wait(timeout=60)
    st, js = 0, None
    if broken is None:
        try:
            time.sleep(offset)
            row["t_send"] = now()
            c.finish(body)
            st, js = c.answer()
        except (OSError, http.client.HTTPException) as e:
            broken = e
    if broken is not None or no_leader(st, js):
        if broken is not None:
            c.close()
        record("retries", t=now(), machine=machine, method="POST", path="/v3/deploy",
               why=repr(broken)[:200] if broken else f"503 {json.dumps(js)[:200]}", what=f"{app} burst {burst}")
        row["resent"] = True
        row.setdefault("t_send", now())
        st, js = api(machine, "POST", "/v3/deploy", spec(app, scale), {"Idempotency-Key": key}, what=app)
    row["t_answer"] = now()
    row["status"] = st
    if st == 200:
        row.update(revision=js["revision"], action=js["action"], kind=js["kind"], changes=len(js.get("changes") or []))
    else:
        row["error"] = js
    record("deploys", **row)
    return row


def run_seed(seed):
    rng = random.Random(seed)
    look_rng = random.Random(seed * 7919 + 1)  # observations draw from their own stream, so that the plan depends on the seed only
    app = f"c008-s{seed:02d}"
    initial = rng.randint(0, 10)
    plan = []
    for _ in range(A.bursts):
        values = [rng.randint(0, 10) for _ in range(3)]
        machines = rng.sample(CONTROLLERS, 3)
        offsets = [rng.uniform(0, 0.002) if rng.random() < 0.5 else 0.0 for _ in range(3)]
        u = rng.random()
        gap = 0.0 if u < 0.3 else rng.uniform(0, 0.3) if u < 0.7 else rng.uniform(0.3, 1.5)
        plan.append((values, machines, offsets, gap))

    st, js = deploy(rng.choice(CONTROLLERS), app, initial)
    record("deploys", seed=seed, app=app, burst=0, client=0, scale=initial, status=st, t_send=now(), t_answer=now(),
           **({"revision": js["revision"], "action": js["action"]} if st == 200 else {"error": js}))
    if st != 200:
        raise RuntimeError(f"{app}: creation answered {st} {str(js)[:200]}")
    ACTIVE.add(app)
    newest = (js["revision"], initial)  # the changed deploy with the largest revision so far
    pool = cf.ThreadPoolExecutor(max_workers=3)
    bad = 0
    t_last = now()
    for b, (values, machines, offsets, gap) in enumerate(plan, 1):
        barrier = threading.Barrier(3)
        rows = [f.result(timeout=200) for f in
                [pool.submit(client, seed, app, b, k, machines[k], values[k], offsets[k], barrier) for k in range(3)]]
        t_last = max(r["t_answer"] for r in rows)
        for r in rows:
            if r["status"] != 200:
                bad += 1
            elif r["action"] != "unchanged" and r["revision"] > newest[0]:
                newest = (r["revision"], r["scale"])
        m = look_rng.choice(CONTROLLERS)
        s = get(m, f"/v3/apps/{app}/status")
        record("reads", seed=seed, app=app, burst=b, machine=m, t=now(), revision=s["revision"], desired=s["desired_pods"],
               want_revision=newest[0], want_desired=newest[1])
        if b % 25 == 0 or b == A.bursts:
            read_history(seed, app, look_rng)
        if A.settle_each and b < A.bursts:
            row = settle(seed, app, b, newest[1], t_last, look_rng, 0)
            say(f"{app} burst {b}: r={row['r']} seconds={row['seconds']}")
        time.sleep(gap)
    pool.shutdown()
    row = settle(seed, app, A.bursts, newest[1], t_last, look_rng, 10 if A.settle_each else 5)
    say(f"{app}: {A.bursts} bursts done, not 200: {bad}, r={row['r']} settled after {row['seconds']} s, "
        f"later_ok={row.get('later_ok')}")
    return seed, app, newest[1]


def noop(seed, app, r):
    """After the wave has settled and nothing else deploys: one deploy of the current count."""
    rng = random.Random(seed * 31 + 5)
    ACTIVE.discard(app)
    time.sleep(2)
    m = rng.choice(CONTROLLERS)

    def state():
        return dict(revision=cluster_status(m)["revision"],
                    history=[[h["id"], h["spec"].get("scale")] for h in get(m, f"/v3/apps/{app}/history?limit=100")["items"]],
                    pods=sorted([p["slot"], p["id"]] for p in get(m, f"/v3/apps/{app}/pods")["items"]),
                    status={k: v for k, v in get(m, f"/v3/apps/{app}/status").items()
                            if k in ("revision", "generation", "desired_pods", "running_pods")})

    before = state()
    cursor = event_cursor(m)
    st, js = deploy(m, app, r)
    time.sleep(3)
    after = state()
    events = [[e["id"], e["type"]] for e in read_events(m, cursor) if e.get("app_id") == app]
    record("noop", seed=seed, app=app, machine=m, scale=r, status=st, answer=js, before=before, after=after, events=events)


def remove(app):
    st, js = api("m1", "DELETE", f"/v3/apps/{app}", headers={"Idempotency-Key": uuid.uuid4().hex}, what=app)
    record("removals", app=app, status=st, answer=js)


def leader():
    """The leader's machine, or None while the cluster is electing."""
    try:
        lid = cluster_status("m1").get("leader_id")
    except Exception as e:  # noqa: BLE001
        say("status:", repr(e)[:150])
        return None
    return None if lid is None else f"m{int(lid, 16)}"


def step(errors, fn, *args):
    try:
        return fn(*args)
    except Exception as e:  # noqa: BLE001
        errors.append(repr(e)[:300])
        say("STEP ERROR", repr(e)[:300])


def main():
    meta = dict(seeds=SEEDS, bursts=A.bursts, wave=A.wave, machines=MACHINES, controllers=CONTROLLERS, settle_each=A.settle_each,
                load_start=load(), leader_start=leader(), version=live.mx("m1", "nca", "--version").strip(),
                revision_start=cluster_status()["revision"], cursor_start=event_cursor())
    say("start", json.dumps(meta))
    stop_follow = threading.Event()
    seen = [meta["cursor_start"]]
    follower = threading.Thread(target=follow_events, args=(meta["cursor_start"], stop_follow, seen), daemon=True)
    follower.start()
    threading.Thread(target=sample_status, daemon=True).start()
    errors = []
    for i in range(0, len(SEEDS), A.wave):
        wave = SEEDS[i:i + A.wave]
        w = dict(seeds=wave, t_start=now(), load_start=load(), leader_start=leader())
        say("wave", wave, "load", load(), "leader", w["leader_start"])
        done = []
        with cf.ThreadPoolExecutor(max_workers=len(wave)) as ex:
            for f in [ex.submit(run_seed, s) for s in wave]:
                try:
                    done.append(f.result())
                except Exception as e:  # noqa: BLE001
                    errors.append(repr(e)[:300])
                    say("SEED ERROR", repr(e)[:300])
        for seed, app, r in done:
            step(errors, noop, seed, app, r)
        for seed, app, r in done:
            step(errors, remove, app)
        ACTIVE.clear()
        deadline = now() + 90
        while now() < deadline and any(PS.after(now())[2].values()):
            time.sleep(1)
        w.update(t_end=now(), load_end=load(), leader_end=leader())
        record("waves", **w)
        say("wave end", wave, "load", load(), "leader", w["leader_end"])
    time.sleep(5)
    meta.update(revision_end=cluster_status()["revision"], cursor_end=event_cursor(), leader_end=leader(),
                load_end=load(), seed_errors=errors, seconds=round(now()))
    STOP.set()
    stop_follow.set()
    follower.join(timeout=120)
    windows = {}
    for m in CONTROLLERS:
        es = [e for e in read_events(m, meta["cursor_start"]) if e["id"] <= meta["cursor_end"]]
        windows[m] = [[e["id"], e["type"], e.get("app_id"), e.get("machine_id"), e.get("data")] for e in es]
    meta["events_per_controller"] = {m: len(v) for m, v in windows.items()}
    meta["events_identical"] = all(v == windows[CONTROLLERS[0]] for v in windows.values())
    meta["events_followed"] = seen[0]
    for f in FILES.values():
        f.close()
    with open(OUT / "meta.json", "w") as f:
        json.dump(meta, f, indent=1, sort_keys=True)
    say("end", json.dumps({k: v for k, v in meta.items() if k not in ("seeds",)}))
    return 0 if not errors else 1


if __name__ == "__main__":
    os._exit(main())  # the observer threads are daemons; files are closed above
