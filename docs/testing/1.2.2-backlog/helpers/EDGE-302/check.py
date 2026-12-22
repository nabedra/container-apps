#!/usr/bin/env python3
"""EDGE-302 on a live cluster: drain refuses machines that hold local persistent volumes and is undone when unsafe.

Expectations are in ``expectations.md``. Runs on the WSL host beside a cluster made by ``up.sh`` (SDK of this clone;
the admin key is read from ``$LIVE_WORK/key-main`` and never printed).

    check.py live3 OUT      the 3-machine part (cluster of ``up.sh 3``)
    check.py main OUT       cases a, c, e, d, bf and the seeds (cluster of ``up.sh 4``)

Environment: LIVE_PREFIX, LIVE_SUBNET_PREFIX, E302_CASES (main; default a,c,e,d,bf,seeds), E302_SEEDS (default
0..19, comma separated), E302_WATCH_S (live3; default 120).
"""
import http.client
import json
import os
import random
import sqlite3
import subprocess
import sys
import threading
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
PART, OUT = sys.argv[1], sys.argv[2]
os.makedirs(OUT, exist_ok=True)

import restore_lib as R  # noqa: E402
from nabedra_container_apps import App, Cluster, ContainerAppsError, Job, Volume  # noqa: E402

KEY = R.read_key("main")
IMG = f"{R.SUBNET}.29:5000/live/busybox:stable"
NAMES = ["m1", "m2", "m3"] if PART == "live3" else ["m1", "m2", "m3", "m4"]
CONTROLLERS = ["m1", "m2", "m3"] if PART == "live3" else ["m1", "m2", "m4"]
SDK = {m: Cluster(f"https://{R.ip(m)}:7400", api_key=KEY) for m in CONTROLLERS}
APIS = {m: R.Api(R.ip(m), KEY) for m in CONTROLLERS}
RESULTS, NOTES, RETRIES = [], {}, []
PROCS = []


def say(text):
    print(f"{time.strftime('%H:%M:%S', time.gmtime())} {text}", flush=True)


def load():
    return " ".join(open("/proc/loadavg").read().split()[:3])


def check(cid, ok, detail):
    RESULTS.append({"id": cid, "ok": bool(ok), "detail": detail, "t": time.time(), "load": load()})
    say(f"{'PASS' if ok else 'FAIL'} {cid}: {detail}")
    return bool(ok)


def note(key, value):
    NOTES[key] = value
    say(f"note {key}: {json.dumps(value, default=str)[:600]}")


# ───────────────────────────── the cluster side ─────────────────────────────

def raw(method, path, body=None, via="m1", timeout=30):
    """A raw /v3 call; a 503 without a leader is sent again for up to 30 s and counted."""
    end = time.time() + 30
    while True:
        st, out = APIS[via].call(method, path, body=body, timeout=timeout)
        if st == 503 and "leader" in json.dumps(out) and time.time() < end:
            RETRIES.append({"t": time.time(), "method": method, "path": path, "answer": str(out)[:120]})
            time.sleep(1)
            continue
        return st, out


def get(path, via="m1"):
    st, out = raw("GET", path, via=via)
    if st != 200:
        raise RuntimeError(f"GET {path} -> {st} {str(out)[:200]}")
    return out


def name_of(machine_row):
    return "m" + machine_row["address"].split(":")[0].rsplit(".", 1)[1][1:]


def machines(via="m1"):
    return {name_of(m): m for m in get("/v3/machines", via)["items"]}


def mid(name):
    return machines()[name]["id"]


def mstate(name):
    return machines().get(name, {}).get("state")


def pods(app):
    """The app's pods; a removed app (404) has none."""
    st, out = raw("GET", f"/v3/apps/{app}/pods")
    if st == 404:
        return []
    if st != 200:
        raise RuntimeError(f"pods of {app}: {st} {str(out)[:200]}")
    return out["items"]


def volumes():
    return get("/v3/volumes")["items"]


def containers(name):
    """Running workload containers of a machine's inner Docker: {nca.alloc label: container id}."""
    out = R.inner(name, "ps", "--no-trunc", "--format", '{{.ID}} {{.Label "nca.alloc"}}')
    got = {}
    for line in out.splitlines():
        f = line.split()
        if len(f) == 2:
            got[f[1]] = f[0]
    return got


def snapshot():
    return {m: containers(m) for m in NAMES}


def app_of(alloc):
    return alloc.split("/")[0]


def wait(predicate, timeout, every=1.0, what=""):
    end = time.time() + timeout
    last = None
    while time.time() < end:
        try:
            value = predicate()
            if value:
                return value
        except Exception as exc:  # noqa: BLE001
            last = repr(exc)[:200]
        time.sleep(every)
    if what:
        say(f"wait timed out: {what} {last or ''}")
    return None


def need(value, what):
    if not value:
        raise RuntimeError(f"setup: {what}")
    return value


def label(name, key, value="1"):
    SDK["m1"].machines.label(mid(name), {key: value})


def labelled(key, names):
    for name in names:
        label(name, key)


def last_event_id():
    return max((e["id"] for e in events_after(0)), default=0)


def events_after(cursor):
    items, cur = [], cursor
    while True:
        rc, out = R.nca("m1", "events", "--cursor", str(cur), "--limit", "1000")
        page = out.get("items") if rc == 0 and isinstance(out, dict) else None
        if page is None:
            raise RuntimeError(f"events: rc {rc} {str(out)[:200]}")
        if not page:
            return items
        items += page
        cur = max(e["id"] for e in page)


def sleeper(app_id, scale, key, volumes_=None):
    kw = dict(image=IMG, port=None, scale=scale, command=["sh", "-c", "sleep 3600"], reserved_cpu=0.02, reserved_memory="16Mi",
              stop_timeout="1s", requires={key: "1"} if key else {})
    if volumes_:
        kw["volumes"] = volumes_
    return App(app_id, **kw)


def server(app_id, scale, key, script, env=None):
    return App(app_id, image=IMG, port=8080, scale=scale, command=["sh", "-c", script], env=env or {}, reserved_cpu=0.02,
               reserved_memory="16Mi", stop_timeout="1s", requires={key: "1"} if key else {})


def slow_server(app_id, scale, key):
    return server(app_id, scale, key, "sleep 8; exec httpd -f -p 8080 -h /tmp")


def once_server(app_id, scale, key, cut):
    """Listens only if the container starts before `cut` (epoch s): every later copy never becomes ready."""
    return server(app_id, scale, key, 'if [ "$(date +%s)" -lt "$CUT" ]; then exec httpd -f -p 8080 -h /tmp; fi; exec sleep 3600',
                  env={"CUT": str(cut)})


def ready_on(app, count, names=None):
    """The app has `count` pods, all ready, on the named machines (None: anywhere)."""
    ps = pods(app)
    ids = None if names is None else {mid(n) for n in names}
    return ps if len(ps) == count and all(p["ready"] and (ids is None or p["machine_id"] in ids) for p in ps) else None


def remove_apps(*app_ids):
    for a in app_ids:
        try:
            SDK["m1"].apps.remove(a)
        except ContainerAppsError as exc:
            say(f"remove {a}: {type(exc).__name__} {str(exc)[:150]}")
    gone = wait(lambda: not any(app_of(x) in app_ids for m in NAMES for x in containers(m)), 90, 1, f"containers of {app_ids} gone")
    need(gone, f"containers of {app_ids} still there")


def dispose_volumes(app_ids):
    """Remove the retained volumes of removed apps and wait until their rows are gone."""
    def left():
        return [v for v in volumes() if v["app_id"] in app_ids]
    end = time.time() + 120
    while left() and time.time() < end:
        for v in left():
            if v["state"] == "retained":
                try:
                    SDK["m1"].volumes.remove(v.get("volume_id") or v.get("id"))
                except ContainerAppsError as exc:
                    say(f"volume remove: {str(exc)[:150]}")
        time.sleep(2)
    need(not left(), f"volume rows of {app_ids} still there: {left()}")


def rejoin(name, role="worker"):
    """Remove a drained machine and join it again. Returns the seconds it took."""
    t0 = time.time()
    peer = next(c for c in CONTROLLERS if c != name)
    machine = mid(name)

    def removed():
        SDK[peer].machines.remove(machine)
        return True
    need(wait(removed, 90, 3, f"remove {name}"), f"{name} not removed")
    need(wait(lambda: name not in machines(peer), 60, 2, f"{name} gone"), f"{name} still listed")
    need(wait(lambda: R.join(name, peer, role)[0] == 0, 120, 4, f"join {name}"), f"{name} did not join again")
    need(wait(lambda: mstate(name) == "active" and len(machines()) == len(NAMES), 90, 1), f"{name} not active")
    return round(time.time() - t0, 1)


class Every(threading.Thread):
    """Call `fn` every `period` seconds until stopped; keep (time, value or error)."""

    def __init__(self, fn, period):
        super().__init__(daemon=True)
        self.fn, self.period, self.rows, self.done = fn, period, [], threading.Event()
        self.start()

    def run(self):
        while not self.done.is_set():
            t = time.time()
            try:
                self.rows.append((t, self.fn(), None))
            except Exception as exc:  # noqa: BLE001
                self.rows.append((t, None, repr(exc)[:120]))
            self.done.wait(max(0.0, self.period - (time.time() - t)))

    def stop(self):
        self.done.set()
        self.join(20)
        return self.rows

    def values(self):
        return [(t, v) for t, v, e in self.rows if e is None]


class Sampler(Every):
    """A GET on one kept-alive connection, every `period` seconds."""

    def __init__(self, path, period=0.1, via="m1", pick=lambda body: body):
        api = APIS[via]
        self.conn = None

        def fetch():
            if self.conn is None:
                self.conn = http.client.HTTPSConnection(api.host, 7400, context=api.ctx, timeout=10)
            try:
                self.conn.request("GET", path, headers={"Authorization": f"Bearer {api.key}", "X-NCA-API-Version": "3"})
                r = self.conn.getresponse()
                body = r.read()
            except Exception:
                self.conn = None
                raise
            if r.status != 200:
                raise RuntimeError(f"status {r.status}")
            return pick(json.loads(body))
        super().__init__(fetch, period)

    def max_gap(self):
        ts = [t for t, _ in self.values()]
        return max((b - a for a, b in zip(ts, ts[1:])), default=0.0)

    def gaps(self, t0, t1):
        """Intervals between successive readings taken in [t0, t1]: median, 99th percentile, longest, how many over 0.2 s."""
        ts = [t for t, _ in self.values() if t0 <= t <= t1]
        g = sorted(b - a for a, b in zip(ts, ts[1:]))
        if not g:
            return None
        return {"median": round(g[len(g) // 2], 3), "p99": round(g[int(len(g) * 0.99)], 3), "max": round(g[-1], 3),
                "over_0.2s": sum(1 for x in g if x > 0.2), "n": len(g)}


def state_watch():
    return Sampler("/v3/machines", 0.1, pick=lambda b: {name_of(m): m["state"] for m in b["items"]})


def ready_watch(app):
    return Sampler(f"/v3/apps/{app}/status", 0.1, pick=lambda b: (b["ready_pods"], b["desired_pods"]))


def timed_drain(target, timeout="default"):
    """`machines.drain` of the SDK on a controller other than the target: what it did and when."""
    via = next(c for c in CONTROLLERS if c != target)
    machine = mid(target)
    t0 = time.time()
    raised = message = None
    try:
        if timeout == "default":
            SDK[via].machines.drain(machine)
        else:
            SDK[via].machines.drain(machine, timeout=timeout)
    except ContainerAppsError as exc:
        raised, message = type(exc).__name__, str(exc)
    t1 = time.time()
    out = {"target": target, "machine_id": machine, "via": via, "timeout": timeout, "t_call": t0, "t_end": t1,
           "took": round(t1 - t0, 3), "raised": raised, "message": message, "load": load()}
    say(f"drain {target} via {via} timeout {timeout}: {raised or 'returned'} after {out['took']} s: {message}")
    return out


def cli_leave(name):
    t0 = time.time()
    rc, out, err = R.mx(name, "nca", "machine", "leave", timeout=300)
    t1 = time.time()
    res = {"t_call": t0, "took": round(t1 - t0, 3), "rc": rc, "stdout": out.decode(errors="replace").strip()[:600],
           "stderr": err.decode(errors="replace").strip()[:600], "load": load()}
    say(f"nca machine leave on {name}: exit {rc} after {res['took']} s: {res['stderr'] or res['stdout']}")
    return res


def names_volume(text, app, volume):
    return bool(text) and app in text and f'"{volume}' in text


def dies_of(part, name, ids):
    """`die` events of the given container ids in the Docker event stream of a machine."""
    return [e for e in docker_events(name) if e.get("Action") == "die" and e.get("id", e.get("Actor", {}).get("ID")) in ids]


def docker_events(name):
    path = os.path.join(OUT, f"docker-events-{name}.jsonl")
    out = []
    with open(path) as f:
        for line in f:
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    return out


def watch_docker():
    """One `docker events` stream of every machine's inner Docker into OUT."""
    since = str(int(time.time()) - 1)
    for name in NAMES:
        f = open(os.path.join(OUT, f"docker-events-{name}.jsonl"), "w")
        cmd = ["docker", "exec", R.ctr(name), "docker", "events", "--since", since, "--format", "{{json .}}",
               "--filter", "type=container"]
        for a in ("create", "start", "die", "stop", "kill", "destroy"):
            cmd += ["--filter", f"event={a}"]
        PROCS.append(subprocess.Popen(cmd, stdout=f, stderr=subprocess.DEVNULL))


def event_line(e):
    d = e.get("data") or {}
    return {"id": e["id"], "type": e["type"], "timestamp": e.get("timestamp"), "app_id": e.get("app_id"),
            "machine_id": e.get("machine_id") or d.get("machine_id"), "pod_id": d.get("pod_id"), "volume_id": d.get("volume_id")}


# ───────────────────────────── the volume handler (case d) ─────────────────────────────

class Handler(threading.Thread):
    """A script with an infrastructure key that answers the open volume rows: loop devices of the machine containers."""

    def __init__(self, infra):
        super().__init__(daemon=True)
        self.infra, self.done_ev = infra, threading.Event()
        self.answered, self.log, self.errors, self.device, self.created = set(), [], [], {}, set()
        self.n = 0

    def attach(self, vid, m):
        img = f"/var/lib/nca/e302-{vid}.img"
        if (vid, m) in self.device:
            return self.device[(vid, m)][1]
        rc, out, err = R.mx(m, "sh", "-ec", f"test -f {img} || truncate -s 64M {img}; losetup --find --show {img}")
        node = out.decode().strip()
        if rc or not node.startswith("/dev/loop"):
            raise RuntimeError(f"loop device on {m}: rc {rc} {err[:120]} {node}")
        self.device[(vid, m)] = (img, node)
        self.created.add((m, img))
        return node

    def reply(self, request_id, **kw):
        last = None
        for _ in range(3):
            try:
                self.n += 1
                return self.infra[CONTROLLERS[self.n % 3]].volumes.done(request_id, **kw)
            except Exception as exc:  # noqa: BLE001
                last = exc
        raise last

    def answer(self, row):
        m = next((n for n, v in machines().items() if v["id"] == row.machine_id), None) if row.machine_id else None
        entry = {"t_seen": time.time(), "volume": row.id, "app_id": row.app_id, "op": row.state, "request_id": row.request_id,
                 "machine": m, "zone": row.zone}
        if row.state in ("creating", "attaching"):
            node = self.attach(row.id, m)
            entry["device"] = node
            self.reply(row.request_id, external_id=f"e302-{row.id}", device=node)
        elif row.state == "detaching":
            held = [(k, v) for k, v in self.device.items() if k[0] == row.id and (m is None or k[1] == m)]
            for (vid, mm), (img, node) in held:
                rc, out, _ = R.mx(mm, "grep", "-c", f"^{node} ", "/proc/mounts")
                entry.update(device=node, mounted_at_request=int(out.decode().strip() or 0), checked_on=mm)
                R.mx(mm, "losetup", "-d", node)
                self.device.pop((vid, mm))
            self.reply(row.request_id)
        elif row.state == "deleting":
            for (vid, mm), (img, node) in list(self.device.items()):
                if vid == row.id:
                    R.mx(mm, "losetup", "-d", node)
                    self.device.pop((vid, mm))
            for mm, img in [c for c in self.created if c[1].endswith(f"e302-{row.id}.img")]:
                R.mx(mm, "rm", "-f", img)
                self.created.discard((mm, img))
            self.reply(row.request_id)
        entry["t_done"] = time.time()
        self.log.append(entry)

    def run(self):
        while not self.done_ev.is_set():
            try:
                self.n += 1
                for row in self.infra[CONTROLLERS[self.n % 3]].volumes.list():
                    if row.state in ("creating", "attaching", "detaching", "deleting") and row.request_id and row.request_id not in self.answered:
                        self.answered.add(row.request_id)
                        try:
                            self.answer(row)
                        except Exception:  # noqa: BLE001 - not answered: asked again in the next round
                            self.answered.discard(row.request_id)
                            raise
            except Exception as exc:  # noqa: BLE001
                self.errors.append({"t": time.time(), "error": repr(exc)[:200]})
            self.done_ev.wait(0.3)

    def close(self):
        self.done_ev.set()
        self.join(20)
        for (vid, mm), (img, node) in list(self.device.items()):
            R.mx(mm, "losetup", "-d", node)
        for mm, img in list(self.created):
            R.mx(mm, "rm", "-f", img)


# ───────────────────────────── (a) ─────────────────────────────

def case_a():
    A = "m2"
    label(A, "e302a")
    SDK["m1"].deploy(sleeper("a-db", 1, "e302a", {"/data": Volume("data", type="local", size="64Mi", retain=True)}),
                     sleeper("a-web", 2, "e302a"))
    need(wait(lambda: ready_on("a-db", 1, [A]) and ready_on("a-web", 2, [A]), 180, 1, "a ready"), "a-db and a-web not ready on A")
    labelled("e302a", [m for m in NAMES if m != A])  # room elsewhere: the refusal is not for lack of it
    before = snapshot()
    note("a.containers_before", before)
    states = state_watch()
    listed = Every(lambda: [p["state"] for p in pods("a-db") + pods("a-web")], 0.5)
    time.sleep(1)
    cursor = last_event_id()
    d = timed_drain(A, "60s")
    check("a2", d["raised"] == "ConflictError" and d["took"] <= 5.0, f"drain(A) {d['raised']} after {d['took']} s (load {d['load']})")
    check("a3", names_volume(d["message"], "a-db", "data"), f"message: {d['message']}")
    time.sleep(15)
    a_seen = [v.get(A) for t, v in states.values() if t >= d["t_call"]]
    check("a4", a_seen and set(a_seen) == {"active"}, f"A in {len(a_seen)} readings from the call to 15 s after it: {sorted(set(map(str, a_seen)))}")
    after = snapshot()
    note("a.containers_after", after)
    dies = [e for m in NAMES for e in dies_of("main", m, {i for v in before.values() for i in v.values()})]
    check("a5", after == before and not dies, f"containers equal {after == before}, die events of them {len(dies)}; on A {len(before[A])}")
    note("a.events_of_the_drain", [event_line(e) for e in events_after(cursor)])

    SDK["m1"].apps.remove("a-db")
    retained = wait(lambda: not pods("a-db") and not any(app_of(x) == "a-db" for x in containers(A))
                    and [v for v in volumes() if v["app_id"] == "a-db" and v["state"] == "retained"], 90, 1, "retained")
    note("a.volume_after_removal", retained)
    check("a6", bool(retained) and retained[0].get("machine_id") == mid(A) and not any(app_of(x) == "a-db" for x in containers(A)),
          f"volume rows of a-db after removal: {[(v.get('name'), v['state'], v.get('machine_id')) for v in retained or []]}; A is {mid(A)}")
    t_again = time.time()
    d2 = timed_drain(A, "60s")
    time.sleep(10)
    a_seen = [v.get(A) for t, v in states.values() if t >= t_again]
    check("a7", d2["raised"] == "ConflictError" and d2["took"] <= 5.0 and names_volume(d2["message"], "a-db", "data")
          and set(a_seen) == {"active"}, f"drain(A) again: {d2['raised']} after {d2['took']} s; A readings {sorted(set(map(str, a_seen)))}; message: {d2['message']}")
    leave = cli_leave(A)
    time.sleep(5)
    check("a8", leave["rc"] != 0 and leave["took"] <= 5.0 and names_volume(leave["stderr"] + leave["stdout"], "a-db", "data")
          and mstate(A) == "active", f"leave exit {leave['rc']} after {leave['took']} s; A now {mstate(A)}; {leave['stderr'] or leave['stdout']}")
    seen = listed.stop()
    pending = [r for r in seen if r[2] is None and "pending" in r[1]]
    check("a9", not pending and len(seen) > 10, f"pending pods in {len(pending)} of {len(seen)} readings")
    states.stop()
    note("a.drains", [d, d2, leave])
    remove_apps("a-web", "a-db")
    dispose_volumes(["a-db"])


# ───────────────────────────── (c) ─────────────────────────────

def case_c():
    C = "m4"
    label(C, "e302cp")
    label(C, "e302cf")
    SDK["m1"].deploy(sleeper("c-pin", 2, "e302cp"), sleeper("c-free", 2, "e302cf"))
    need(wait(lambda: ready_on("c-pin", 2, [C]) and ready_on("c-free", 2, [C]), 180, 1, "c ready"), "c pods not ready on C")
    labelled("e302cf", [m for m in NAMES if m != C])
    before = containers(C)
    note("c.containers_before", before)
    states = state_watch()
    time.sleep(1)
    cursor = last_event_id()
    d = timed_drain(C, "30s")
    check("c1", d["raised"] is not None, f"drain(C, 30s): {d['raised']} after {d['took']} s: {d['message']}")
    first_active = wait(lambda: mstate(C) == "active" and time.time(), 10, 0.1)
    time.sleep(6)
    rows = [(t, v.get(C)) for t, v in states.values() if t >= d["t_call"]]
    not_active_after = [s for t, s in rows if t >= d["t_end"] + 5.0 and s != "active"]
    check("c2", first_active and first_active - d["t_end"] <= 5.0 and not not_active_after,
          f"C active {round((first_active or 0) - d['t_end'], 3)} s after the raise; states seen from the call on: {sorted({s for _, s in rows})}")
    SDK["m1"].deploy(sleeper("c-new", 1, "e302cp"))
    t_new = time.time()
    ok = wait(lambda: ready_on("c-new", 1, [C]), 60, 0.5)
    check("c3", ok, f"a new pod with C's label ready on C after {round(time.time() - t_new, 1)} s: {bool(ok)}")
    after = containers(C)
    note("c.containers_after", after)
    dies = dies_of("main", C, set(before.values()))
    check("c4", all(after.get(k) == v for k, v in before.items()) and not dies and len(before) == 4,
          f"{len(before)} containers before, all with the same id after: {all(after.get(k) == v for k, v in before.items())}; die events {len(dies)}")
    note("c.drain", d)
    note("c.events", [event_line(e) for e in events_after(cursor)])
    states.stop()
    remove_apps("c-pin", "c-free", "c-new")


# ───────────────────────────── (e) ─────────────────────────────

def case_e():
    E = "m1"
    label(E, "e302e")
    cut = int(time.time()) + 45
    SDK["m2"].deploy(once_server("e-never", 1, "e302e", cut))
    need(wait(lambda: ready_on("e-never", 1, [E]), 40, 1, "e ready"), "e-never not ready on E before the cut-off")
    labelled("e302e", [m for m in NAMES if m != E])
    time.sleep(max(0.0, cut + 2 - time.time()))
    need(ready_on("e-never", 1, [E]), "e-never not ready on E after the cut-off")
    before = containers(E)
    original = {k: v for k, v in before.items() if app_of(k) == "e-never"}
    note("e.containers_before", before)
    states = state_watch()
    ready = ready_watch("e-never")
    time.sleep(1)
    cursor = last_event_id()
    copies = Every(lambda: [(p["machine_id"], p["state"], p["ready"]) for p in pods("e-never")], 1.0)
    d = timed_drain(E, "30s")
    ready_rows = [v for t, v in ready.values() if d["t_call"] <= t <= d["t_end"]]
    first_active = wait(lambda: mstate(E) == "active" and time.time(), 10, 0.1)
    time.sleep(6)
    status = get(f"/v3/machines/{d['machine_id']}/drain")
    note("e.drain_status", status)
    check("e1", d["raised"] == "WaitTimeoutError" and 30.0 <= d["took"] <= 35.0, f"{d['raised']} after {d['took']} s: {d['message']} (load {d['load']})")
    rows = [(t, v.get(E)) for t, v in states.values() if t >= d["t_call"]]
    not_active_after = [s for t, s in rows if t >= d["t_end"] + 5.0 and s != "active"]
    deadline = (status.get("deadline") or 0) / 1000
    check("e2", first_active and first_active - d["t_end"] <= 5.0 and not not_active_after and mstate(E) == "active"
          and first_active - deadline <= 5.0,
          f"E active {round((first_active or 0) - d['t_end'], 3)} s after the raise ({round((first_active or 0) - deadline, 3)} s after the deadline); "
          f"now {mstate(E)}; states from the call on {sorted({str(s) for _, s in rows})}")
    after = containers(E)
    note("e.containers_after", after)
    dies = dies_of("main", E, set(original.values()))
    check("e3", original and all(after.get(k) == v for k, v in original.items()) and not dies,
          f"original {list(original.values())[0][:12] if original else None} still running with the same id: {all(after.get(k) == v for k, v in original.items())}; die events {len(dies)}")
    label(E, "e302ex")
    SDK["m2"].deploy(sleeper("e-new", 1, "e302ex"))
    ok = wait(lambda: ready_on("e-new", 1, [E]), 60, 0.5)
    check("e4", ok, f"a new pod with a label only E has ready on E: {bool(ok)}")
    check("e5", ready_rows and min(r for r, _ in ready_rows) >= 1 and all(d_ == 1 for _, d_ in ready_rows),
          f"{len(ready_rows)} samples of (ready, desired) during the drain, intervals s {ready.gaps(d['t_call'], d['t_end'])}, min ready {min((r for r, _ in ready_rows), default=None)}")
    one = wait(lambda: len([1 for m in NAMES for x in containers(m) if app_of(x) == "e-never"]) == 1, 60, 1)
    left = {m: [x for x in containers(m) if app_of(x) == "e-never"] for m in NAMES}
    check("e6", one and len(left[E]) == 1, f"containers of e-never per machine after the drain: {left}")
    copies.stop()
    note("e.copies_seen", sorted({json.dumps(v) for _, v in copies.values()})[:12])
    note("e.events", [event_line(e) for e in events_after(cursor)])
    note("e.drain", d)
    states.stop()
    ready.stop()
    remove_apps("e-never", "e-new")


# ───────────────────────────── (d) ─────────────────────────────

def case_d():
    D, near = "m3", "m1"
    zones = {n: m.get("zone") for n, m in machines().items()}
    note("d.zones", zones)
    token = SDK["m1"].tokens.create(scope="infrastructure", expires_in="1h")
    handler = Handler({m: Cluster(f"https://{R.ip(m)}:7400", api_key=token.value) for m in CONTROLLERS})
    handler.start()
    SDK["m1"].deploy(Job("e302-vh", image=IMG, on=[f"volume.{o}" for o in ("create", "resize", "detach", "attach", "delete")],
                         infrastructure=True, command=["sh", "-c", "sleep 1"], reserved_cpu=0.02, reserved_memory="16Mi",
                         stop_timeout="1s", timeout="30s"))
    mounts = None
    try:
        label(D, "e302d")
        SDK["m1"].deploy(sleeper("d-disk", 1, "e302d", {"/data": Volume("d", type="persistent", size="64Mi", retain=False)}))
        need(wait(lambda: ready_on("d-disk", 1, [D]), 180, 1, "d ready"), "d-disk not ready on D")
        labelled("e302d", [m for m in NAMES if m != D])  # room elsewhere, in D's zone (m1) and outside it (m2, m4)
        vol = [v for v in volumes() if v["app_id"] == "d-disk"][0]
        note("d.volume_before", vol)
        node = next(h["device"] for h in handler.log if h["op"] in ("creating", "attaching") and h["machine"] == D)
        rc, out, _ = R.mx(D, "grep", f"^{node} ", "/proc/mounts")
        need(rc == 0, f"{node} is not mounted on D before the drain")
        note("d.mount_before", out.decode().strip())
        before = containers(D)
        old = {k: v for k, v in before.items() if app_of(k) == "d-disk"}
        note("d.containers_before", snapshot())
        path = os.path.join(OUT, "mount-watch-m3.txt")
        script = (f"last=x; while :; do s=$(grep -c '^{node} ' /proc/mounts); if [ \"$s\" != \"$last\" ]; then "
                  "echo \"$(date +%s.%N) $s\"; last=$s; fi; sleep 0.02; done")
        mounts = subprocess.Popen(["docker", "exec", R.ctr(D), "sh", "-c", script], stdout=open(path, "w"), stderr=subprocess.DEVNULL)
        PROCS.append(mounts)
        time.sleep(1)
        cursor = last_event_id()
        d = timed_drain(D, "180s")
        left = get(f"/v3/machines/{d['machine_id']}/pods")["items"]
        check("d1", d["raised"] is None and mstate(D) == "draining" and not left,
              f"drain(D) {d['raised'] or 'returned'} after {d['took']} s; D {mstate(D)}; pods left {len(left)}")
        # the drain ends when D is empty and the disk detached; the new pod may still be starting
        now = wait(lambda: ready_on("d-disk", 1, [near]), 90, 0.5)
        t_ready = time.time()
        time.sleep(1)
        ev = [event_line(e) for e in events_after(cursor)]
        note("d.events", ev)
        stopped = [e for e in ev if e["type"] == "pod.stopped" and e["app_id"] == "d-disk"]
        detach = [e for e in ev if e["type"] == "volume.detach" and e["app_id"] == "d-disk"]
        started = [e for e in ev if e["type"] == "pod.started" and e["app_id"] == "d-disk"]
        check("d2", len(stopped) == 1 and len(detach) >= 1 and len(started) == 1 and stopped[0]["id"] < detach[0]["id"] < started[0]["id"],
              "event ids: pod.stopped %s, volume.detach %s, pod.started %s; times (ms) %s, %s, %s" % (
                  [e["id"] for e in stopped], [e["id"] for e in detach], [e["id"] for e in started],
                  [e["timestamp"] for e in stopped], [e["timestamp"] for e in detach], [e["timestamp"] for e in started]))
        rows = [line.split() for line in open(path).read().splitlines()]
        t_unmount = next((float(t) for t, s in rows if s == "0" and float(t) >= d["t_call"]), None)
        die = dies_of("main", D, set(old.values()))
        t_die = die[0]["timeNano"] / 1e9 if die else None
        det = [h for h in handler.log if h["op"] == "detaching" and h["app_id"] == "d-disk"]
        starts = [e for e in docker_events(near) if e.get("Action") == "start"
                  and e.get("Actor", {}).get("Attributes", {}).get("nca.alloc", "").startswith("d-disk/")]
        t_start = starts[0]["timeNano"] / 1e9 if starts else None
        rel = lambda t: None if t is None else round(t - d["t_call"], 3)  # noqa: E731
        times = {"die": rel(t_die), "unmounted": rel(t_unmount), "detach_seen_by_handler": rel(det[0]["t_seen"]) if det else None,
                 "replacement_start": rel(t_start), "mounted_at_detach_request": det[0].get("mounted_at_request") if det else None}
        note("d.host_times_s_after_call", times)
        check("d3", None not in times.values() and times["die"] < times["unmounted"] < times["detach_seen_by_handler"]
              < times["replacement_start"] and times["mounted_at_detach_request"] == 0, f"seconds after the call: {times}")
        times["ready_seen"] = rel(t_ready) if now else None
        vol2 =[v for v in volumes() if v["app_id"] == "d-disk"]
        note("d.volume_after", vol2)
        check("d4", now and vol2 and vol2[0]["zone"] == zones[D] == zones[near] and vol2[0]["machine_id"] == mid(near),
              f"replacement ready on {near}: {bool(now)}; volume zone {vol2[0]['zone'] if vol2 else None}, D zone {zones[D]}, {near} zone {zones[near]}")
        note("d.containers_after", snapshot())
        note("d.drain", d)
    finally:
        if mounts:
            mounts.kill()
        try:
            SDK["m1"].apps.remove("d-disk")
            wait(lambda: not [v for v in volumes() if v["app_id"] == "d-disk"], 120, 2, "volume of d-disk deleted")
        finally:
            note("d.handler", handler.log)
            note("d.handler_errors", handler.errors[-5:])
            handler.close()
            # a job cannot be removed while a run is pending or running
            wait(lambda: not [r for r in get("/v3/runs?job_id=e302-vh")["items"] if r["state"] in ("pending", "running")], 90, 2)
            SDK["m1"].jobs.remove("e302-vh")
            SDK["m1"].tokens.revoke(token.id)
    note("d.rejoin_s", rejoin(D))


# ───────────────────────────── (b) and (f) ─────────────────────────────

def stored_tables(name):
    """The tables of machines, drain episodes and pod allocations in one controller's own stored state (`nca cluster
    backup` on that machine). The backup holds the vault key: it stays in LIVE_WORK (0600) and is deleted here."""
    remote = f"/root/e302-{name}.db"
    R.mx(name, "rm", "-f", remote)
    rc, out = R.nca(name, "cluster", "backup", "--out", remote)
    if rc:
        raise RuntimeError(f"backup on {name}: {str(out)[:200]}")
    local = os.path.join(R.WORK, f"e302-{name}.db")
    R.run(["docker", "cp", f"{R.ctr(name)}:{remote}", local])
    R.mx(name, "rm", "-f", remote)
    os.chmod(local, 0o600)
    try:
        con = sqlite3.connect(local)
        names = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        picked = [t for t in names if t in ("machine", "drain_episode") or t.startswith("alloc")]
        got = {t: sorted(repr(tuple(row)) for row in con.execute(f'SELECT * FROM "{t}"')) for t in picked}
        columns = {t: [c[1] for c in con.execute(f'PRAGMA table_info("{t}")')] for t in picked}
        con.close()
        return got, columns, names
    finally:
        os.remove(local)


def api_dump(apps, target_id):
    return {
        "machines": {n: {k: v for k, v in m.items() if k != "last_seen"} for n, m in machines().items()},
        # without the two live measurements of a pod, which move on their own
        "pods": {a: sorted(json.dumps({k: v for k, v in p.items() if k not in ("cpu_usage", "memory_usage")}, sort_keys=True)
                           for p in pods(a)) for a in apps},
        "containers": snapshot(),
        "drain": get(f"/v3/machines/{target_id}/drain"),
        "revision": get("/v3/cluster/status")["revision"],
    }


def case_bf():
    B = "m3"
    others = [m for m in NAMES if m != B]
    for key in ("e302b1", "e302b2", "e302b3"):
        label(B, key)
    labelled("e302bo", others)
    SDK["m1"].deploy(slow_server("b-slow", 2, "e302b1"), slow_server("b-one", 1, "e302b2"), sleeper("b-proc", 1, "e302b3"),
                     sleeper("b-off", 2, "e302bo"))
    apps = {"b-slow": 2, "b-one": 1, "b-proc": 1, "b-off": 2}
    need(wait(lambda: all(ready_on(a, n, [B] if a != "b-off" else others) for a, n in apps.items()), 240, 1, "b ready"), "b apps not ready")
    for key in ("e302b1", "e302b2", "e302b3"):
        labelled(key, others)
    time.sleep(12)  # past the healthy hold of the first pods
    on_b = {p["id"]: p["app_id"] for a in ("b-slow", "b-one", "b-proc") for p in pods(a)}
    before = snapshot()
    note("b.containers_before", before)
    states = state_watch()
    watches = {a: ready_watch(a) for a in apps}
    time.sleep(1)
    cursor = last_event_id()
    B_id = mid(B)
    box = {}
    thread = threading.Thread(target=lambda: box.update(timed_drain(B)))
    thread.start()
    running = need(wait(lambda: (lambda s: s if s["state"] == "running" else None)(get(f"/v3/machines/{B_id}/drain")), 10, 0.1), "drain not running")
    note("f.drain_running", running)
    SDK["m1"].deploy(sleeper("b-new", 3, None))  # fits anywhere: B must take none of it

    calls = []

    def repeat(tag, via):
        t0 = time.time()
        st, out = raw("POST", f"/v3/machines/{B_id}:drain", body={"timeout": 600000}, via=via)
        calls.append({"tag": tag, "via": via, "t_send": t0, "t_answer": time.time(), "status": st,
                      "state": out.get("state") if isinstance(out, dict) else str(out)[:120],
                      "deadline": out.get("deadline") if isinstance(out, dict) else None})

    for i in range(3):
        repeat(f"seq{i}", CONTROLLERS[i])
    gate = threading.Barrier(5)

    def gated(i):
        gate.wait()
        repeat(f"par{i}", CONTROLLERS[i % 3])

    ts = [threading.Thread(target=gated, args=(i,)) for i in range(5)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    still = get(f"/v3/machines/{B_id}/drain")
    note("f.calls_while_running", calls)
    par = [c for c in calls if c["tag"].startswith("par")]
    overlap = max(c["t_send"] for c in par) < min(c["t_answer"] for c in par)
    check("f1", len(calls) == 8 and overlap and all(c["status"] == 202 and c["state"] == "running" and c["deadline"] == running["deadline"] for c in calls)
          and still["state"] == "running",
          f"8 raw drains: statuses {sorted({c['status'] for c in calls})}, states {sorted({str(c['state']) for c in calls})}, "
          f"deadlines {sorted({c['deadline'] for c in calls})} (first {running['deadline']}); the 5 overlap: {overlap} "
          f"(last sent {max(c['t_send'] for c in par):.3f}, first answer {min(c['t_answer'] for c in par):.3f}); drain still {still['state']} after them")
    thread.join(700)
    d = box
    note("b.drain", d)
    samples = {a: [v for t, v in w.values() if d["t_call"] <= t <= d["t_end"]] for a, w in watches.items()}
    gaps = {a: w.gaps(d["t_call"], d["t_end"]) for a, w in watches.items()}
    check("b1", d["raised"] is None and d["took"] <= 120.0, f"drain(B) {d['raised'] or 'returned'} after {d['took']} s (load {d['load']})")
    moved = wait(lambda: all(ready_on(a, apps[a], others) for a in ("b-slow", "b-one", "b-proc")), 10, 0.5)
    left = get(f"/v3/machines/{B_id}/pods")["items"]
    check("b2", moved and not left, f"pods of b-slow, b-one, b-proc ready elsewhere: {bool(moved)}; pods left on B {len(left)}")
    below = {a: sum(1 for r, want in s if r < want) for a, s in samples.items()}
    low = {a: min((r for r, _ in s), default=None) for a, s in samples.items()}
    check("b3", all(samples.values()) and not any(below.values()),
          f"samples {({a: len(s) for a, s in samples.items()})}, intervals s {gaps}, minimum ready {low}, desired {apps}, samples below desired {below}")
    note("b.ready_samples", {a: [[round(t - d["t_call"], 3), r, w_] for t, (r, w_) in w.values()] for a, w in watches.items()})
    new_ok = wait(lambda: ready_on("b-new", 3, others), 60, 0.5)
    ev = [event_line(e) for e in events_after(cursor)]
    on_b_sched = [e for e in ev if e["type"] == "pod.scheduled" and e["machine_id"] == B_id]
    created_on_b = [e for e in docker_events(B) if e.get("Action") == "create" and e.get("timeNano", 0) / 1e9 >= d["t_call"]
                    and "nca.alloc" in e.get("Actor", {}).get("Attributes", {})]
    check("b4", not on_b_sched and not created_on_b, f"pod.scheduled events naming B since the call: {len(on_b_sched)}; workload containers created on B: {len(created_on_b)}")
    SDK["m1"].deploy(sleeper("b-after", 4, None))
    after_ok = wait(lambda: ready_on("b-after", 4, others), 90, 1)
    label(B, "e302bn")
    SDK["m1"].deploy(sleeper("b-only", 1, "e302bn"))  # after the drain: only B has its label
    time.sleep(20)
    only = [(p["state"], p["machine_id"]) for p in pods("b-only")]
    check("b5", new_ok and after_ok and all(m != B_id for _, m in only) and mstate(B) == "draining",
          f"b-new (3 pods, deployed during the drain) ready elsewhere: {bool(new_ok)}; b-after (4 pods, after it) ready elsewhere: "
          f"{bool(after_ok)}; b-only (label only B has, after it) after 20 s: {only}; B {mstate(B)}")
    remove_apps("b-only")
    ev = [event_line(e) for e in events_after(cursor)]
    mine = [e for e in ev if e["app_id"] in ("b-slow", "b-one", "b-proc")]
    sched = [e for e in mine if e["type"] == "pod.scheduled"]
    stops = [e for e in mine if e["type"] == "pod.stopped"]
    drained = [e for e in ev if e["type"] == "machine.drained" and e["machine_id"] == B_id]
    per_app = {a: sum(1 for e in sched if e["app_id"] == a) for a in ("b-slow", "b-one", "b-proc")}
    check("f2", per_app == {"b-slow": 2, "b-one": 1, "b-proc": 1} and len(stops) == len(on_b) == 4
          and {e["pod_id"] for e in stops} == set(on_b) and len(drained) == 1 and mstate(B) == "draining",
          f"pod.scheduled per app {per_app}; pod.stopped {len(stops)} of {len(on_b)} old pods; machine.drained {len(drained)}; B {mstate(B)}")
    note("b.events", ev)
    for w in watches.values():
        w.stop()

    # the drained machine: repeats change nothing
    time.sleep(12)
    all_apps = ["b-slow", "b-one", "b-proc", "b-off", "b-new", "b-after"]
    dump0 = api_dump(all_apps, B_id)
    store0 = {c: stored_tables(c) for c in CONTROLLERS}
    cursor_done = last_event_id()
    done_calls = []
    t0 = time.time()

    def again(tag):
        r = timed_drain(B)
        r["tag"] = tag
        done_calls.append(r)

    for i in range(3):
        again(f"seq{i}")
    gate2 = threading.Barrier(5)

    def gated2(i):
        gate2.wait()
        again(f"par{i}")

    ts = [threading.Thread(target=gated2, args=(i,)) for i in range(5)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    par = [c for c in done_calls if c["tag"].startswith("par")]
    overlap = max(c["t_call"] for c in par) < min(c["t_end"] for c in par)
    check("f3", len(done_calls) == 8 and overlap and all(c["raised"] is None and c["took"] <= 10 for c in done_calls),
          f"3 + 5 SDK drains on the drained B: raised {sorted({str(c['raised']) for c in done_calls})}, longest {max(c['took'] for c in done_calls)} s, the 5 overlap: {overlap}; all 8 in {time.time() - t0:.1f} s")
    time.sleep(12)
    dump1 = api_dump(all_apps, B_id)
    store1 = {c: stored_tables(c) for c in CONTROLLERS}
    added = [event_line(e) for e in events_after(cursor_done)]
    differ = [k for k in dump0 if dump0[k] != dump1[k]]
    stored_differ = {c: [t for t in store0[c][0] if store0[c][0][t] != store1[c][0][t]] for c in CONTROLLERS}
    check("f4", not differ and not added and not any(stored_differ.values()),
          f"API parts that differ {differ}; events added {[e['type'] for e in added]}; stored tables compared {sorted(store0['m1'][0])} "
          f"({({c: sum(len(v) for v in store0[c][0].values()) for c in CONTROLLERS})} rows), differing per controller {stored_differ}")
    if differ:
        note("f.dump_before", {k: dump0[k] for k in differ})
        note("f.dump_after", {k: dump1[k] for k in differ})
    if any(stored_differ.values()):
        note("f.stored_diff", {c: {t: {"columns": store0[c][1][t], "gone": sorted(set(store0[c][0][t]) - set(store1[c][0][t])),
                                       "new": sorted(set(store1[c][0][t]) - set(store0[c][0][t]))} for t in ts_} for c, ts_ in stored_differ.items()})
    note("f.calls_after_completion", done_calls)
    note("b.containers_after", dump1["containers"])
    states.stop()
    remove_apps(*all_apps)
    note("bf.rejoin_s", rejoin(B))


# ───────────────────────────── seeds ─────────────────────────────

KINDS = ["unsafe", "timeout", "midway", "volume", "success"]


def run_seed(seed):
    rng = random.Random(f"edge302-{seed}")
    kind = KINDS[seed % 5]
    target = "m3" if kind == "success" else rng.choice(NAMES)
    k = 1 if kind == "unsafe" else rng.randint(2, 4)
    spare = rng.sample([m for m in NAMES if m != target], k - 1)
    napps = rng.randint(1, 3)
    scales = [rng.randint(1, 2) for _ in range(napps)]
    key = f"e302s{seed}"
    tag = f"s{seed}"
    cut = int(time.time()) + 45
    apps = []
    for i, n in enumerate(scales):
        app_id = f"{tag}-{i}"
        if kind in ("timeout", "midway"):
            apps.append((app_id, n, once_server(app_id, n, key, cut)))
        elif kind == "volume" and i == 0:
            apps.append((app_id, 1, sleeper(app_id, 1, key, {"/data": Volume("data", type="local", size="16Mi", retain=False)})))
        else:
            apps.append((app_id, n, sleeper(app_id, n, key)))
    timeout = {"timeout": rng.randint(10, 20), "midway": 40}.get(kind, 60)
    cut_after = rng.uniform(2, 6)
    rec = {"seed": seed, "kind": kind, "target": target, "machines": k, "eligible": [target] + spare,
           "pods": {a: n for a, n, _ in apps}, "timeout_s": timeout, "load_start": load()}
    label(target, key)
    SDK["m1"].deploy(*[a for _, _, a in apps])
    need(wait(lambda: all(ready_on(a, n, [target]) for a, n, _ in apps), 40, 1, f"seed {seed} ready"), f"seed {seed}: pods not ready on {target}")
    labelled(key, spare)
    if kind in ("timeout", "midway"):
        time.sleep(max(0.0, cut + 2 - time.time()))
        need(all(ready_on(a, n, [target]) for a, n, _ in apps), f"seed {seed}: pods not ready after the cut-off")
    before = {x: c for x, c in containers(target).items() if app_of(x) in rec["pods"]}
    rec["containers_before"] = before
    states = state_watch()
    time.sleep(0.5)
    cursor = last_event_id()
    changer = None
    if kind == "midway":
        def take_away():
            time.sleep(cut_after)
            for m in spare:
                label(m, key, None)
            rec["labels_taken_s"] = round(cut_after, 2)
        changer = threading.Thread(target=take_away)
        changer.start()
    d = timed_drain(target, f"{timeout}s")
    if changer:
        changer.join()
    rec["drain"] = d
    want = {"unsafe": ("ConflictError",), "volume": ("ConflictError",), "timeout": ("WaitTimeoutError",),
            "midway": ("ConflictError", "WaitTimeoutError"), "success": (None,)}[kind]
    rec["s2"] = d["raised"] in want
    if d["raised"] is not None:
        first_active = wait(lambda: mstate(target) == "active" and time.time(), 10, 0.1)
        rec["active_after_raise_s"] = None if not first_active else round(first_active - d["t_end"], 3)
        time.sleep(6)
        final = {n: m["state"] for n, m in machines().items()}
        rows = [v.get(target) for t, v in states.values() if t >= d["t_end"] + 5.0]
        rec["s1"] = bool(first_active) and first_active - d["t_end"] <= 5.0 and "draining" not in final.values() and set(rows) <= {"active"}
        now = containers(target)
        dies = dies_of("main", target, set(before.values()))
        rec["s3"] = all(now.get(x) == c for x, c in before.items()) and not dies
    else:
        time.sleep(2)
        final = {n: m["state"] for n, m in machines().items()}
        rec["s1"] = None
        rec["s3"] = None
    rec["states_after"] = final
    rec["states_seen_on_target"] = sorted({str(v.get(target)) for _, v in states.values()})
    states.stop()
    rec["events"] = [event_line(e) for e in events_after(cursor)]
    remove_apps(*[a for a, _, _ in apps])
    if kind == "volume":
        wait(lambda: not [v for v in volumes() if v["app_id"] in rec["pods"]], 60, 1)
    for m in NAMES:
        if key in machines()[m]["labels"]:
            label(m, key, None)
    if d["raised"] is None and target == "m3":
        rec["rejoin_s"] = rejoin(target)
    elif mstate(target) != "active":
        rec["left_not_active"] = mstate(target)
        if target == "m3":
            rec["rejoin_s"] = rejoin(target)
        else:
            raise RuntimeError(f"seed {seed}: {target} left {mstate(target)}; the seeds stop here")
    rec["load_end"] = load()
    return rec


def case_seeds():
    seeds = [int(s) for s in os.environ.get("E302_SEEDS", ",".join(map(str, range(20)))).split(",")]
    recs = []
    for seed in seeds:
        try:
            rec = run_seed(seed)
        except Exception:  # noqa: BLE001
            say(f"seed {seed}: harness error: {traceback.format_exc()[-600:]}")
            recs.append({"seed": seed, "harness_error": traceback.format_exc()[-600:]})
            json.dump(recs, open(os.path.join(OUT, "seeds.json"), "w"), indent=1, default=str)
            continue
        recs.append(rec)
        json.dump(recs, open(os.path.join(OUT, "seeds.json"), "w"), indent=1, default=str)
        say(f"seed {seed} {rec['kind']} target {rec['target']} machines {rec['machines']} pods {rec['pods']}: {rec['drain']['raised'] or 'returned'} "
            f"after {rec['drain']['took']} s; active {rec.get('active_after_raise_s')} s after; states after {rec['states_after']}; "
            f"s1 {rec['s1']} s2 {rec['s2']} s3 {rec['s3']}; load {rec['load_end']}")
    good = [r for r in recs if "drain" in r]
    failed = [r for r in good if r["drain"]["raised"] is not None]
    check("s1", len(good) == len(seeds) and all(r["s1"] for r in failed),
          f"{len(good)} of {len(seeds)} seeds ran; {len(failed)} failed calls, machine active and none draining after in {sum(1 for r in failed if r['s1'])}")
    check("s2", len(good) == len(seeds) and all(r["s2"] for r in good),
          f"ended as the kind says in {sum(1 for r in good if r['s2'])} of {len(good)}: " +
          ", ".join(f"{k} {sum(1 for r in good if r['kind'] == k and r['s2'])}/{sum(1 for r in good if r['kind'] == k)}" for k in KINDS))
    check("s3", len(good) == len(seeds) and all(r["s3"] for r in failed),
          f"containers on the machine unchanged after a failed call in {sum(1 for r in failed if r['s3'])} of {len(failed)}")


# ───────────────────────────── the 3-machine part ─────────────────────────────

def case_live3():
    M = "m2"
    watch_s = float(os.environ.get("E302_WATCH_S", "120"))
    label(M, "e302l")
    SDK["m1"].deploy(sleeper("l-db", 1, "e302l", {"/data": Volume("data", type="local", size="64Mi")}), sleeper("l-web", 2, "e302l"))
    need(wait(lambda: ready_on("l-db", 1, [M]) and ready_on("l-web", 2, [M]), 180, 1, "l ready"), "pods not ready on m2")
    labelled("e302l", [m for m in NAMES if m != M])
    db = next(c for a, c in containers(M).items() if app_of(a) == "l-db")
    R.inner(M, "exec", db, "sh", "-c", "head -c 1048576 /dev/urandom > /data/payload && sync")
    sha = R.inner(M, "exec", db, "sha256sum", "/data/payload").split()[0]
    before = containers(M)
    note("live.sha256_of_the_file", sha)
    note("live.containers_before", snapshot())
    note("live.volume", [v for v in volumes() if v["app_id"] == "l-db"])
    states = state_watch()
    time.sleep(1)
    cursor = last_event_id()
    d = timed_drain(M)
    check("l1", d["raised"] == "ConflictError" and d["took"] < 5.0 and names_volume(d["message"], "l-db", "data"),
          f"drain(m2) {d['raised']} after {d['took']} s (load {d['load']}): {d['message']}")
    leave = cli_leave(M)
    check("l2", leave["rc"] != 0 and leave["took"] < 5.0 and names_volume(leave["stderr"] + leave["stdout"], "l-db", "data"),
          f"nca machine leave exit {leave['rc']} after {leave['took']} s (load {leave['load']}): {leave['stderr'] or leave['stdout']}")
    samples = []
    t0 = time.time()
    n = 0
    while time.time() - t0 < watch_s:
        t = time.time()
        row = {"t": round(t - t0, 2)}
        try:
            row["containers"] = containers(M)
            row["pods"] = [[p["app_id"], p["id"], p["state"], p["machine_id"]] for a in ("l-db", "l-web") for p in pods(a)]
            listing = machines()
            row["m2"] = listing.get(M, {}).get("state")
            if n % 5 == 0:
                row["sha256"] = R.inner(M, "exec", db, "sha256sum", "/data/payload").split()[0]
        except Exception as exc:  # noqa: BLE001
            row["error"] = repr(exc)[:200]
        samples.append(row)
        n += 1
        time.sleep(max(0.0, 1.0 - (time.time() - t)))
    row = {"t": round(time.time() - t0, 2), "containers": containers(M), "sha256": R.inner(M, "exec", db, "sha256sum", "/data/payload").split()[0],
           "pods": [[p["app_id"], p["id"], p["state"], p["machine_id"]] for a in ("l-db", "l-web") for p in pods(a)], "m2": mstate(M)}
    samples.append(row)
    json.dump(samples, open(os.path.join(OUT, "watch.json"), "w"), indent=1)
    errors = [s for s in samples if "error" in s]
    seen_states = [v.get(M) for t, v in states.values() if t >= d["t_call"]]
    check("l3", not errors and {s["m2"] for s in samples} == {"active"} and set(seen_states) == {"active"},
          f"m2 in {len(samples)} readings over {samples[-1]['t']} s: {sorted({str(s.get('m2')) for s in samples})}; and in {len(seen_states)} readings at 100 ms from the drain on: {sorted(set(map(str, seen_states)))}; read errors {len(errors)}")
    dies = dies_of("live", M, set(before.values()))
    check("l4", len(before) == 3 and all(s.get("containers") == before for s in samples) and not dies and samples[-1]["t"] >= watch_s,
          f"{len(before)} containers on m2, equal in {sum(1 for s in samples if s.get('containers') == before)} of {len(samples)} readings over {samples[-1]['t']} s; die events {len(dies)}")
    shas = [s["sha256"] for s in samples if "sha256" in s]
    check("l5", shas and set(shas) == {sha}, f"{len(shas)} readings of the file's SHA-256, all equal to {sha}: {set(shas) == {sha}}")
    pend = [s for s in samples if any(p[2] == "pending" for p in s.get("pods", []))]
    check("l6", not pend and all(len(s.get("pods", [])) == 3 for s in samples),
          f"pending pods in {len(pend)} of {len(samples)} readings; pods listed {sorted({len(s.get('pods', [])) for s in samples})}")
    note("live.containers_after", snapshot())
    note("live.calls", [d, leave])
    note("live.events_since_the_drain", [event_line(e) for e in events_after(cursor)])
    note("live.machines_after", {n_: {"id": m["id"], "state": m["state"]} for n_, m in machines().items()})
    states.stop()


# ───────────────────────────── run ─────────────────────────────

def main():
    say(f"part {PART}; commit {subprocess.run(['git', '-C', HERE, 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()}; load {load()}")
    watch_docker()
    cases = [("live", case_live3)] if PART == "live3" else []
    if PART == "main":
        all_cases = {"a": case_a, "c": case_c, "e": case_e, "d": case_d, "bf": case_bf, "seeds": case_seeds}
        cases = [(c, all_cases[c]) for c in os.environ.get("E302_CASES", "a,c,e,d,bf,seeds").split(",")]
    broken = []
    for name, fn in cases:
        say(f"── case {name}: load {load()}")
        t0 = time.time()
        try:
            fn()
        except Exception:  # noqa: BLE001
            broken.append(name)
            say(f"case {name}: stopped by an error: {traceback.format_exc()[-1500:]}")
        say(f"── case {name} took {time.time() - t0:.0f} s; load {load()}")
    try:
        json.dump([event_line(e) for e in events_after(0)], open(os.path.join(OUT, "events.json"), "w"))
    except Exception as exc:  # noqa: BLE001
        say(f"event log not read: {exc!r}"[:200])
    for p in PROCS:
        p.kill()
    bad = [r["id"] for r in RESULTS if not r["ok"]]
    json.dump({"part": PART, "results": RESULTS, "failed": bad, "broken_cases": broken, "leader_retries": RETRIES, "notes": NOTES},
              open(os.path.join(OUT, "results.json"), "w"), indent=1, default=str)
    say(f"{len(RESULTS) - len(bad)} of {len(RESULTS)} checks pass; failed {bad}; cases stopped by an error {broken}; "
        f"503 no-leader retries {len(RETRIES)}; load {load()}")
    sys.exit(1 if bad or broken else 0)


main()
