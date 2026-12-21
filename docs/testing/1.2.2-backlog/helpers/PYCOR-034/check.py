#!/usr/bin/env python3
"""PYCOR-034: ``Deployment.status()`` and ``wait_ready()`` follow the committed generation (SDK 1.2.2, admin API v3).

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python3 check.py [--out DIR] [--tag t] [--only 1,2,3,3b,3c,4,5,6,7,8]

Runs on the WSL host against the live Docker cluster of ``~/nca123/bin/live`` (3 controllers m1, m2, m4 and a worker m3).
Every expectation is in ``EXPECTATIONS.md`` (written before the first run; the ids 1.1 ... 8.x below are its ids).
$NCA_SDK_SRC selects the SDK under test (the control sets it to a patched copy). The admin key is read in memory from the
work folder and never printed or written. Tiny images: the fixture's busybox; a start delay is ``sleep N`` before ``httpd``
and a crash loop is ``exit 1``. Exit status 1 when an expectation failed, 2 when there was a harness error.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import sys
import threading
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
ap = argparse.ArgumentParser()
ap.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "PYCOR-034" / "real"))
ap.add_argument("--tag", default="r")
ap.add_argument("--only", default="1,2,3,3b,3c,4,5,6,7,8")
ARGS = ap.parse_args()
OUT = Path(ARGS.out)
OUT.mkdir(parents=True, exist_ok=True)
ONLY = ARGS.only.split(",")
TAG = ARGS.tag

import live  # noqa: E402
import restore_lib as R  # noqa: E402
from endpoint import use_sdk  # noqa: E402

nca = use_sdk()
from nabedra_container_apps import (  # noqa: E402
    App, Cluster, DeploymentError, Job, Price, PriceSheet, Route, Secret, Webhook,
)

IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
KEY = live.api_key()
ENDPOINT = f"https://{live.ip_of('m2')}:{live.ADMIN_PORT}"
STATES = {"pending", "rolling_out", "ready", "failed", "superseded", "stopped"}
P = f"p34{TAG}"
T0 = time.monotonic()
LOGF = open(OUT / "run.log", "w", buffering=1)
RES: list[dict] = []
CASES: dict[str, dict] = {}
ERRORS: list[str] = []
LOCK = threading.Lock()


def now() -> float:
    return round(time.monotonic() - T0, 2)


def load() -> str:
    return open("/proc/loadavg").read().split()[0]


def say(text: str) -> None:
    line = f"[{now():8.2f}] {text}"
    print(line, flush=True)
    LOGF.write(line + "\n")


def E(case: str, eid: str, ok: bool, text: str, **data) -> bool:
    with LOCK:
        RES.append({"case": case, "id": eid, "ok": bool(ok), "text": text, "data": data})
    say(f"{'PASS' if ok else 'FAIL'} {eid}: {text}")
    return bool(ok)


def cid(app: str) -> str:
    return f"{P}-{app}"


A = Cluster(ENDPOINT, api_key=KEY, timeout="30s")   # the client under test
J = Cluster(ENDPOINT, api_key=KEY, timeout="30s")   # the judge: a second client, same controller as A
RAW = {m: R.Api(live.ip_of(m), KEY) for m in ("m1", "m2", "m4")}


# -- apps ------------------------------------------------------------------------------------------------------------
def good(app_id: str, ver: str, delay: int = 0, scale: int = 3, domain: str | None = None) -> App:
    cmd = f"sleep {delay}; mkdir -p /www; echo ok > /www/index.html; exec httpd -f -p 8080 -h /www"
    extra = {"routes": [Route(domain, https=False)]} if domain else {}
    return App(app_id, image=IMAGE, port=8080, health="/", command=["sh", "-c", cmd], reserved_cpu=0.05,
               reserved_memory="32Mi", stop_timeout="1s", scale=scale, env={"V": ver}, labels={"pycor034": P}, **extra)


def bad(app_id: str, ver: str, scale: int = 3, domain: str | None = None) -> App:
    extra = {"routes": [Route(domain, https=False)]} if domain else {}
    return App(app_id, image=IMAGE, port=8080, health="/", command=["sh", "-c", "echo crash; exit 1"], reserved_cpu=0.05,
               reserved_memory="32Mi", stop_timeout="1s", scale=scale, env={"V": ver}, labels={"pycor034": P}, **extra)


# -- the judge -------------------------------------------------------------------------------------------------------
def pods(app_id: str) -> list[dict]:
    return [{"id": p.id, "gen": p.generation, "state": str(p.state), "ready": bool(p.ready)} for p in J.apps.pods(app_id)]


def converged(app_id: str, gen: int, n: int) -> tuple[bool, list[dict]]:
    """n ready pods of generation ``gen`` and no ready pod of another generation."""
    ps = pods(app_id)
    mine = [p for p in ps if p["ready"] and p["gen"] == gen]
    other = [p for p in ps if p["ready"] and p["gen"] != gen]
    return len(mine) == n and not other, ps


def poll_until(fn, timeout: float, every: float = 1.0):
    end = time.monotonic() + timeout
    while True:
        v = fn()
        if v:
            return v
        if time.monotonic() > end:
            return None
        time.sleep(every)


def raw_state(dep_id: str) -> dict[str, str]:
    out = {}
    for m, api in RAW.items():
        try:
            out[m] = api.get(f"/v3/deployments/{dep_id}")["state"]
        except Exception as e:  # noqa: BLE001
            out[m] = f"error {type(e).__name__}"
    return out


# -- threads ---------------------------------------------------------------------------------------------------------
class Waiter(threading.Thread):
    """``dep.wait_ready(timeout)`` in a thread; the outcome with monotonic start and end times."""

    def __init__(self, dep, timeout="5m"):
        super().__init__(daemon=True)
        self.dep, self.timeout = dep, timeout
        self.status = self.exc = None
        self.t0 = self.t1 = None

    def run(self):
        self.t0 = time.monotonic()
        try:
            self.status = self.dep.wait_ready(timeout=self.timeout)
        except BaseException as e:  # noqa: BLE001
            self.exc = e
        self.t1 = time.monotonic()

    def summary(self) -> dict:
        e = self.exc
        if e is None:
            return {"returned": self.status.state if self.status else None, "after": round(self.t1 - self.t0, 2)}
        d = {"raised": type(e).__name__, "after": round(self.t1 - self.t0, 2), "message": str(getattr(e, "message", e))[:200]}
        if isinstance(e, DeploymentError):
            d.update(state=e.state, deployment_id=e.deployment_id, targets=sorted(t.id for t in e.targets))
        return d


class Monitor(threading.Thread):
    """``dep.status()`` every 0.5 s: every read is kept and checked against S1; a read of ``ready`` is checked by S2."""

    def __init__(self, case: str, dep, app_ids: list[str], pods_check: bool = True):
        super().__init__(daemon=True)
        self.case, self.dep, self.app_ids, self.pods_check = case, dep, sorted(app_ids), pods_check
        self.rows: list[tuple[float, str, str]] = []   # (monotonic, state, apps summary)
        self.s1: list[str] = []
        self.s2: list[str] = []
        self.errs: list[str] = []
        self.stop_ev = threading.Event()

    def run(self):
        while not self.stop_ev.is_set():
            try:
                s = self.dep.status()
                t = time.monotonic()
                self.rows.append((t, s.state, ";".join(f"{a.id} {a.state} {a.ready_pods}/{a.desired_pods} g{a.generation}" for a in s.apps)))
                if s.id != self.dep.id or s.revision != self.dep.revision or s.state not in STATES \
                        or sorted(a.id for a in s.apps) != self.app_ids:
                    self.s1.append(f"{round(t - T0, 2)}: id {s.id} revision {s.revision} state {s.state} apps {[a.id for a in s.apps]}")
                if s.state == "ready" and self.pods_check:
                    for a in s.apps:
                        ok, ps = converged(a.id, a.generation, a.desired_pods)
                        if not ok:
                            self.s2.append(f"{round(t - T0, 2)}: {a.id} g{a.generation} desired {a.desired_pods} pods {ps}")
            except Exception as e:  # noqa: BLE001
                self.errs.append(f"{round(time.monotonic() - T0, 2)}: {type(e).__name__}: {str(e)[:120]}")
            self.stop_ev.wait(0.5)

    def finish(self):
        self.stop_ev.set()
        self.join(30)

    def timeline(self, t0: float) -> list[list]:
        out: list[list] = []
        for t, st, ap in self.rows:
            if out and out[-1][2] == st and out[-1][3] == ap:
                out[-1][1] = round(t - t0, 1)
            else:
                out.append([round(t - t0, 1), round(t - t0, 1), st, ap])
        return out

    def states(self, since: float = 0.0, until: float = 1e18) -> list[str]:
        return [st for t, st, _ in self.rows if since <= t <= until]


class PodWatch(threading.Thread):
    """The judge's pod list of one app every 1 s."""

    def __init__(self, app_id: str):
        super().__init__(daemon=True)
        self.app_id, self.rows, self.stop_ev = app_id, [], threading.Event()

    def run(self):
        while not self.stop_ev.is_set():
            try:
                self.rows.append((time.monotonic(), pods(self.app_id)))
            except Exception as e:  # noqa: BLE001
                self.rows.append((time.monotonic(), [{"error": type(e).__name__}]))
            self.stop_ev.wait(1.0)

    def finish(self):
        self.stop_ev.set()
        self.join(30)


class Probe(threading.Thread):
    """GET / through the ingress of m1 and m2 in turn, every 0.5 s, with the Host of the route."""

    def __init__(self, host: str):
        super().__init__(daemon=True)
        self.host, self.rows, self.stop_ev = host, [], threading.Event()

    def one(self, m: str):
        c = http.client.HTTPConnection(live.ip_of(m), 80, timeout=5)
        try:
            c.request("GET", "/", headers={"Host": self.host, "Connection": "close"})
            r = c.getresponse()
            r.read()
            return r.status
        except Exception as e:  # noqa: BLE001
            return f"{type(e).__name__}"
        finally:
            c.close()

    def run(self):
        i = 0
        while not self.stop_ev.is_set():
            m = ("m1", "m2")[i % 2]
            i += 1
            t = time.monotonic()
            self.rows.append((t, m, self.one(m)))
            self.stop_ev.wait(0.5)

    def finish(self):
        self.stop_ev.set()
        self.join(30)


def case_start(name: str) -> dict:
    c = {"name": name, "uptime_start": open("/proc/loadavg").read().strip(), "t_start": now(), "timelines": {}, "notes": {}}
    CASES[name] = c
    say(f"=== case {name}  load {c['uptime_start']}")
    return c


def case_end(c: dict) -> None:
    c["uptime_end"] = open("/proc/loadavg").read().strip()
    c["t_end"] = now()
    say(f"=== end {c['name']}  load {c['uptime_end']}")


def ready_app(app: App):
    dep = A.deploy(app)
    st = dep.wait_ready(timeout="5m")
    return dep, st


def drop(*app_ids: str) -> None:
    for a in app_ids:
        try:
            A.apps.remove(a)
        except Exception:  # noqa: BLE001
            pass


def shape(c: str, label: str, m: Monitor) -> None:
    E(c, f"{c}.S1", not m.s1, f"S1 {label}: {len(m.rows)} reads, id, revision, state and apps of every read as the deployment names them", faults=m.s1[:5])
    E(c, f"{c}.S2", not m.s2, f"S2 {label}: every `ready` read is confirmed by the judge's pod list right after it", faults=m.s2[:5],
      ready_reads=sum(1 for r in m.rows if r[1] == "ready"))
    if m.errs:
        say(f"note {label}: {len(m.errs)} monitor reads raised: {m.errs[:3]}")


def x_check(c: str, dep, expected: str, wait: float = 3.0) -> None:
    time.sleep(wait)
    st = raw_state(dep.id)
    E(c, f"{c}.X", all(v == expected for v in st.values()), f"X: {dep.id} reads `{expected}` through m1, m2 and m4", reads=st)


# -- cases -----------------------------------------------------------------------------------------------------------
def case1():
    c = case_start("1")
    by = good(cid("by"), "1", delay=0, scale=1)
    ready_app(by)
    app = good(cid("c1"), "1", delay=20)
    d = A.deploy(app)
    tr = time.monotonic()
    mon = Monitor("1", d, [app.id])
    mon.start()
    st = d.wait_ready(timeout="5m")
    el = time.monotonic() - tr
    ok, ps = converged(app.id, st.apps[0].generation, 3) if st.apps else (False, [])
    time.sleep(2)
    mon.finish()
    a = st.apps[0] if st.apps else None
    E("1", "1.1", st.state == "ready", f"wait_ready returned state `{st.state}` after {el:.1f} s (load {load()})")
    E("1", "1.2", a is not None and a.ready_pods == a.desired_pods == 3, f"returned entry ready_pods {a and a.ready_pods}, desired_pods {a and a.desired_pods}")
    E("1", "1.3", el >= 20.0, f"returned {el:.1f} s after the deploy receipt (start delay 20 s)")
    E("1", "1.4", ok, f"judge at return: {sum(p['ready'] for p in ps)} ready pods of {len(ps)} listed, generation of the entry {a and a.generation}", pods=ps)
    first_ready = [round(t - tr, 1) for t, s, _ in mon.rows if s == "ready"][:1]
    E("1", "1.5", not first_ready or first_ready[0] >= 20.0, f"first monitor read `ready` at {first_ready} s after the receipt; {len(mon.rows)} reads")
    shape("1", "d1", mon)
    x_check("1", d, "ready", 1.0)
    c["timelines"]["d1"] = mon.timeline(tr)
    c["notes"]["by"] = by.id
    drop(app.id, by.id)
    case_end(c)


def case2():
    c = case_start("2")
    app_id, dom = cid("c2"), f"{cid('c2')}.test"
    d1, _ = ready_app(good(app_id, "1", domain=dom))
    v1_ids = sorted(p["id"] for p in pods(app_id) if p["ready"])
    ok0 = poll_until(lambda: Probe(dom).one("m1") == 200 and Probe(dom).one("m2") == 200, 90, 2)
    say(f"v1 ready: {len(v1_ids)} pods; ingress answers 200 on m1 and m2: {bool(ok0)}")
    c["notes"]["v1_pods"] = v1_ids
    pw, probe = PodWatch(app_id), Probe(dom)
    pw.start()
    probe.start()
    time.sleep(2)
    d2 = A.deploy(bad(app_id, "2", domain=dom))
    tr = time.monotonic()
    w = Waiter(d2)
    mon = Monitor("2", d2, [app_id])
    mon.start()
    w.start()
    w.join(330)
    te = w.t1 or time.monotonic()
    s = w.summary()
    say(f"v2 wait: {s}  load {load()}")
    E("2", "2.1", w.exc is not None and isinstance(w.exc, DeploymentError) and w.exc.state == "failed" and w.exc.deployment_id == d2.id,
      f"wait_ready of v2 ended: {s} (ready after {round(te - tr, 1)} s)", outcome=s)
    time.sleep(max(0.0, 22 - (time.monotonic() - te)))
    t_end = time.monotonic()
    mon.finish()
    pw.finish()
    probe.finish()
    states = mon.states()
    after = [st for t, st, _ in mon.rows if t >= te]
    span = (mon.rows[-1][0] - te) if mon.rows else 0
    first_failed = next((t for t, st, _ in mon.rows if st == "failed"), None)
    after_failed = [st for t, st, _ in mon.rows if first_failed is not None and t >= first_failed]
    E("2", "2.2", "ready" not in states and bool(after_failed) and all(x == "failed" for x in after_failed) and len(after) >= 10 and span >= 20,
      f"{len(states)} reads of v2, `ready` in {states.count('ready')}; after the first `failed` {len(after_failed)} reads, all `failed`: "
      f"{all(x == 'failed' for x in after_failed)}; {len(after)} reads over {span:.1f} s after the error")
    win = [(t, ps) for t, ps in pw.rows if t >= tr]
    bad_reads = [(round(t - T0, 1), [(p.get("id"), p.get("state")) for p in ps]) for t, ps in win
                 if not all(any(p.get("id") == i and p.get("ready") for p in ps) for i in v1_ids)]
    E("2", "2.3", len(v1_ids) == 3 and not bad_reads and len(win) >= 20,
      f"{len(win)} judge reads from the v2 deploy to 22 s after the error: the 3 v1 pods ready in {len(win) - len(bad_reads)}", bad=bad_reads[:3])
    pr = [(t, m, st) for t, m, st in probe.rows if t >= tr]
    notok = [(round(t - T0, 1), m, st) for t, m, st in pr if st != 200]
    E("2", "2.4", len(pr) >= 30 and not notok, f"{len(pr)} probes through the ingress (m1, m2) in that window, {len(pr) - len(notok)} answered 200", bad=notok[:5])
    shape("2", "d2", mon)
    say("v1 deployment read after v2 failed: " + str(d1.status().state))
    x_check("2", d2, "failed", 0.0)
    c["timelines"]["d2"] = mon.timeline(tr)
    c["notes"]["v2_failed_after_s"] = round(te - tr, 1)
    drop(app_id)
    case_end(c)


def replace_case(label: str, kind: str):
    c = case_start(label)
    app_id = cid(f"c{label}")
    d1, _ = ready_app(good(app_id, "1"))
    d2 = A.deploy(good(app_id, "2", delay=30))
    tr2 = time.monotonic()
    w2 = Waiter(d2)
    m2 = Monitor(label, d2, [app_id])
    m2.start()
    w2.start()
    if kind == "deploy":
        d3 = A.deploy(good(app_id, "3", delay=5))
        floor = 5.0
    elif kind == "rollback":
        d3 = A.apps.rollback(app_id, d1.revision)
        floor = 0.0
    else:
        d3 = A.apps.restart(app_id)
        floor = 30.0
    tr3 = time.monotonic()
    say(f"replacement by {kind} received {tr3 - tr2:.2f} s after v2's receipt: {d3.id} action {d3.action} revision {d3.revision}")
    m3 = Monitor(label, d3, [app_id])
    m3.start()
    st3 = d3.wait_ready(timeout="5m")
    t3 = time.monotonic()
    ok3, ps = converged(app_id, st3.apps[0].generation, 3) if st3.apps else (False, [])
    w2.join(60)
    s2 = w2.summary()
    E(label, f"{label}.1", isinstance(w2.exc, DeploymentError) and w2.exc.state == "superseded" and w2.exc.deployment_id == d2.id
      and w2.t1 is not None and w2.t1 < t3, f"wait_ready of v2 ended: {s2}; the replacement was ready {round(t3 - tr3, 1)} s after its receipt, v2's wait ended "
      f"{round((w2.t1 or t3) - tr3, 1)} s after it", outcome=s2)
    a = st3.apps[0] if st3.apps else None
    E(label, f"{label}.2", st3.state == "ready" and a is not None and a.ready_pods == a.desired_pods == 3 and (t3 - tr3) >= floor and ok3,
      f"replacement {d3.id} returned `{st3.state}` after {t3 - tr3:.1f} s (floor {floor} s), entry {a and (a.ready_pods, a.desired_pods, a.generation)}; "
      f"judge {sum(p['ready'] for p in ps)} ready of {len(ps)}", pods=ps)
    time.sleep(max(0.0, 11 - (time.monotonic() - t3)))
    m2.finish()
    m3.finish()
    after = [st for t, st, _ in m2.rows if t >= t3]
    span = (m2.rows[-1][0] - t3) if m2.rows else 0
    E(label, f"{label}.3", "ready" not in m2.states() and len(after) >= 10 and span >= 10 and all(x == "superseded" for x in after),
      f"v2 status: {len(m2.rows)} reads, `ready` in {m2.states().count('ready')}; {len(after)} reads over {span:.1f} s after the replacement was ready, "
      f"all `superseded`: {all(x == 'superseded' for x in after)}")
    gen2 = int(re.search(r" g(\d+)$", m2.rows[0][2]).group(1)) if m2.rows else -1
    gen3 = a.generation if a is not None else -1
    E(label, f"{label}.4", gen3 > gen2 >= 0, f"generation of v2's entry {gen2}, of the replacement's {gen3}")
    shape(label, "d2", m2)
    shape(label, "d3", m3)
    x_check(label, d2, "superseded", 0.0)
    c["timelines"]["d2"] = m2.timeline(tr2)
    c["timelines"]["d3"] = m3.timeline(tr2)
    drop(app_id)
    case_end(c)


def case4():
    c = case_start("4")
    app_id = cid("c4")
    app = good(app_id, "1", delay=30)
    d = A.deploy(app)
    tr = time.monotonic()
    w = Waiter(d)
    mon = Monitor("4", d, [app_id])
    mon.start()
    w.start()
    time.sleep(5)
    ts = time.monotonic()
    A.apps.stop(app_id)
    tstop = time.monotonic()
    w.join(120)
    s = w.summary()
    E("4", "4.1", isinstance(w.exc, DeploymentError) and w.exc.state == "stopped" and w.exc.deployment_id == d.id and w.t1 is not None and w.t1 >= ts,
      f"wait_ready ended {round((w.t1 or tstop) - tstop, 1)} s after the stop call: {s}", outcome=s)
    t_after = time.monotonic()
    time.sleep(11)
    cur = d.status()
    after = [st for t, st, _ in mon.rows if t >= (w.t1 or t_after)]
    span = (mon.rows[-1][0] - (w.t1 or t_after)) if mon.rows else 0
    E("4", "4.2", cur.state == "stopped" and "ready" not in mon.states() and len(after) >= 10 and span >= 10 and all(x == "stopped" for x in after),
      f"status() `{cur.state}`; {len(after)} reads over {span:.1f} s after the error, all `stopped`: {all(x == 'stopped' for x in after)}; `ready` in {mon.states().count('ready')}")
    st = J.apps.status(app_id)
    E("4", "4.3", st.state == "stopped" and st.ready_pods == 0, f"apps.status: state `{st.state}`, ready_pods {st.ready_pods}")
    n_before = len(mon.rows)
    A.apps.start(app_id)
    tstart = time.monotonic()
    gen = J.apps.status(app_id).generation
    got = poll_until(lambda: converged(app_id, J.apps.status(app_id).generation, 3)[0], 150, 1)
    tconv = time.monotonic()
    time.sleep(10)
    mon.finish()
    later = [st for t, st, _ in mon.rows if t >= tstart]
    E("4", "4.4", bool(got) and "ready" not in later and len(later) >= 10,
      f"after apps.start the judge listed 3 ready pods {round(tconv - tstart, 1)} s later (generation {gen}); {len(later)} reads of the earlier deployment from the start to 10 s after, "
      f"states {sorted(set(later))}; `ready` in {later.count('ready')}")
    shape("4", "d", mon)
    x_check("4", d, d.status().state, 0.0)
    c["timelines"]["d"] = mon.timeline(tr)
    drop(app_id)
    case_end(c)


def case5():
    c = case_start("5")
    g, b, u, h = cid("c5g"), cid("c5b"), cid("c5u"), cid("c5h")
    du = A.deploy(bad(u, "1", scale=1))
    try:
        du.wait_ready(timeout="5m")
        E("5", "5.0", False, "setup: the crash-looping app u did not fail")
    except DeploymentError as e:
        E("5", "5.0", e.state == "failed", f"setup: the crash-looping app u failed: state {e.state}")
    spec_g = lambda: good(g, "1", delay=5, scale=2)  # noqa: E731
    db = A.deploy(spec_g(), bad(b, "1", scale=2))
    tr = time.monotonic()
    mon = Monitor("5", db, [g, b], pods_check=False)
    mon.start()
    w = Waiter(db)
    w.start()
    w.join(330)
    s = w.summary()
    msg = str(getattr(w.exc, "message", w.exc)) if w.exc else ""
    E("5", "5.1", isinstance(w.exc, DeploymentError) and w.exc.state == "failed" and b in msg and g not in msg
      and sorted(t.id for t in w.exc.targets) == sorted([g, b]) and w.exc.deployment_id == db.id,
      f"batch {db.id} (kind {db.kind}, action {db.action}) wait_ready ended after {s.get('after')} s: {s}", outcome=s)
    time.sleep(6)
    mon.finish()
    E("5", "5.1b", "ready" not in mon.states() and len(mon.rows) >= 10, f"{len(mon.rows)} reads of the batch, `ready` in {mon.states().count('ready')}, states {sorted(set(mon.states()))}")
    shape("5", "batch", mon)
    c["timelines"]["batch"] = mon.timeline(tr)
    # a batch of the good app h alone, while b and u crash-loop
    dh = A.deploy(good(h, "1", delay=5, scale=2))
    trh = time.monotonic()
    mh = Monitor("5", dh, [h])
    mh.start()
    sth = dh.wait_ready(timeout="5m")
    elh = time.monotonic() - trh
    ahe = sth.apps[0] if sth.apps else None
    bystanders = {}
    for x in (b, u):
        ps = pods(x)
        bystanders[x] = {"ready_pods": sum(p["ready"] for p in ps), "pod_states": sorted({p["state"] for p in ps}), "app_state": J.apps.status(x).state}
    still = all(v["ready_pods"] == 0 and (v["app_state"] == "failed" or "failed" in v["pod_states"]) for v in bystanders.values())
    time.sleep(2)
    mh.finish()
    E("5", "5.2", sth.state == "ready" and [a.id for a in sth.apps] == [h] and ahe.ready_pods == ahe.desired_pods == 2 and elh >= 5.0 and still,
      f"h alone returned `{sth.state}` after {elh:.1f} s, entries {[a.id for a in sth.apps]}, {ahe and (ahe.ready_pods, ahe.desired_pods)}; bystanders {bystanders}",
      bystanders=bystanders)
    shape("5", "h", mh)
    c["timelines"]["h"] = mh.timeline(trh)
    # g again, alone and unchanged
    dg = A.deploy(spec_g())
    trg = time.monotonic()
    mg = Monitor("5", dg, [g])
    mg.start()
    stg = dg.wait_ready(timeout="5m")
    bystanders2 = {x: sum(p["ready"] for p in pods(x)) for x in (b, u)}
    time.sleep(2)
    mg.finish()
    E("5", "5.3", dg.action == "unchanged" and stg.state == "ready" and [a.id for a in stg.apps] == [g] and all(v == 0 for v in bystanders2.values()),
      f"g alone: action `{dg.action}`, returned `{stg.state}`, entries {[a.id for a in stg.apps]}, ready pods of b and u {bystanders2}")
    shape("5", "g", mg)
    x_check("5", db, "failed", 0.0)
    c["timelines"]["g"] = mg.timeline(trg)
    drop(g, b, u, h)
    case_end(c)


def case6():
    c = case_start("6")
    app_id = cid("c6")
    mk = lambda: good(app_id, "1", delay=20, scale=3)  # noqa: E731
    d1 = A.deploy(mk())
    tr1 = time.monotonic()
    time.sleep(1.0)
    d2 = A.deploy(mk())
    tr2 = time.monotonic()
    g_before = J.apps.status(app_id).generation
    w1, w2 = Waiter(d1), Waiter(d2)
    m2 = Monitor("6", d2, [app_id])
    m2.start()
    w1.start()
    w2.start()
    E("6", "6.1", d2.action == "unchanged" and d2.revision == d1.revision and d1.action == "created",
      f"first: action `{d1.action}` revision {d1.revision}; second: action `{d2.action}` revision {d2.revision}, receipt {tr2 - tr1:.2f} s after the first")
    w2.join(330)
    w1.join(30)
    el = (w2.t1 or time.monotonic()) - tr1
    st = w2.status
    a = st.apps[0] if st and st.apps else None
    ok, ps = converged(app_id, a.generation, 3) if a else (False, [])
    g_after = J.apps.status(app_id).generation
    E("6", "6.2", st is not None and a is not None and st.state == "ready" and a.ready_pods == a.desired_pods == 3 and el >= 20.0 and a.generation == g_before == g_after and ok,
      f"second wait_ready returned `{st and st.state}` {el:.1f} s after the first receipt; entry {a and (a.ready_pods, a.desired_pods, a.generation)}, generation before {g_before}, after {g_after}; "
      f"judge {sum(p['ready'] for p in ps)} ready of {len(ps)}", pods=ps)
    first_ready = [round(t - tr1, 1) for t, s, _ in m2.rows if s == "ready"][:1]
    E("6", "6.2b", not first_ready or first_ready[0] >= 20.0, f"first read of the second deployment `ready` at {first_ready} s after the first receipt; states seen {sorted(set(m2.states()))}")
    E("6", "6.3", w1.status is not None and w1.status.state == "ready", f"the first deployment's wait_ready: {w1.summary()}")
    m2.finish()
    d3 = A.deploy(mk())
    t3 = time.monotonic()
    st3 = d3.wait_ready(timeout="5m")
    E("6", "6.4", d3.action == "unchanged" and st3.state == "ready", f"third identical deploy after convergence: action `{d3.action}`, wait_ready `{st3.state}` after {time.monotonic() - t3:.1f} s")
    shape("6", "d2", m2)
    x_check("6", d2, "ready", 1.0)
    c["timelines"]["d2"] = m2.timeline(tr1)
    drop(app_id)
    case_end(c)


def case7():
    c = case_start("7")
    sec = cid("hooksecret")
    A.secrets.set(sec, "wh-" + os.urandom(8).hex())
    items = [
        ("job", Job(cid("job"), image=IMAGE, command=["true"], schedule="0 3 * * *", reserved_cpu=0.05, reserved_memory="16Mi", stop_timeout="1s")),
        ("webhook", Webhook(cid("hook"), url="https://hook.example.test/x", events=["app.degraded"], secret=Secret(sec))),
        ("prices", PriceSheet(rules=[Price(cpu_core_hour="0.04", memory_gib_hour="0.005")])),
    ]
    for label, res in items:
        d = A.deploy(res)
        t = time.monotonic()
        mon = Monitor("7", d, [], pods_check=False)
        mon.start()
        st = d.wait_ready(timeout="5m")
        el = time.monotonic() - t
        time.sleep(1.5)
        mon.finish()
        E("7", f"7.{label}", st.state == "ready" and st.apps == [] and d.app_id is None,
          f"{label}: kind `{d.kind}`, action `{d.action}`, wait_ready `{st.state}` after {el:.1f} s, entries {len(st.apps)}, status reads {sorted(set(mon.states()))}")
        shape("7", label, mon)
    for fn in (lambda: A.jobs.remove(cid("job")), lambda: A.webhooks.remove(cid("hook")), lambda: A.prices.remove(), lambda: A.secrets.remove(sec)):
        try:
            fn()
        except Exception:  # noqa: BLE001
            pass
    case_end(c)


def case8():
    c = case_start("8")
    app_id = cid("c8")
    d = A.deploy(good(app_id, "1", delay=30, scale=1))
    t = time.monotonic()
    err = None
    try:
        d.wait_ready(timeout="3s")
    except Exception as e:  # noqa: BLE001
        err = e
    el = time.monotonic() - t
    E("8", "8.1", isinstance(err, DeploymentError) and err.state == "timeout" and err.deployment_id == d.id and 3.0 <= el <= 10.0,
      f"wait_ready(timeout=3s) raised {type(err).__name__} state `{getattr(err, 'state', None)}` after {el:.2f} s (load {load()})")
    st = d.wait_ready(timeout="5m")
    E("8", "8.2", st.state == "ready", f"a later wait_ready returned `{st.state}` {time.monotonic() - t:.1f} s after the deploy: the rollout was not stopped by the timeout")
    drop(app_id)
    case_end(c)


# -- main ------------------------------------------------------------------------------------------------------------
def main() -> int:
    say(f"PYCOR-034 run {TAG}; sdk {os.environ.get('NCA_SDK_SRC') or 'repository'}; load {open('/proc/loadavg').read().strip()}")
    cs = A.status()
    say(f"cluster: leader {cs.leader_id}, voters {len(cs.voter_ids)}, machines {cs.machine_count}, revision {cs.revision}; client and judge on m2")
    table = {"1": case1, "2": case2, "3": lambda: replace_case("3", "deploy"), "3b": lambda: replace_case("3b", "rollback"),
             "3c": lambda: replace_case("3c", "restart"), "4": case4, "5": case5, "6": case6, "7": case7, "8": case8}
    for name in ONLY:
        try:
            table[name]()
        except BaseException as e:  # noqa: BLE001
            ERRORS.append(f"case {name}: {type(e).__name__}: {e}")
            say(f"ERROR case {name}: {type(e).__name__}: {e}\n{traceback.format_exc()}")
            drop(*(a.id for a in A.apps.list() if a.id.startswith(P + "-")))
    fails = [r for r in RES if not r["ok"]]
    say(f"summary: {len(RES)} expectations, {len(RES) - len(fails)} PASS, {len(fails)} FAIL, {len(ERRORS)} harness errors; load {open('/proc/loadavg').read().strip()}")
    for r in fails:
        say(f"  FAIL {r['id']}: {r['text']}")
    (OUT / "results.json").write_text(json.dumps({"tag": TAG, "results": RES, "cases": CASES, "errors": ERRORS}, indent=1, default=str))
    return 2 if ERRORS else (1 if fails else 0)


if __name__ == "__main__":
    code = main()
    try:
        left = [a.id for a in A.apps.list() if a.id.startswith(P + "-")]
        drop(*left)
    finally:
        A.close()
        J.close()
    sys.exit(code)
