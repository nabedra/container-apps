#!/usr/bin/env python3
"""PYCOR-018 on a live cluster: runtime operations never overwrite declarations (3 controllers and a worker).

Runs on the WSL host against a cluster made by ``up.sh`` (controllers m1, m2, m4, worker m3).

    PYTHONPATH=<sdk src> python3 live_check.py OUT_DIR [--groups X,Y,Z] [--runs 10] [--workers 5]

The SDK under test is the one on PYTHONPATH (printed in the summary). The admin key is read by live.py and never
printed. Exit status 1 when a required check fails.

Clients. ``A`` talks to m1, ``B`` to m2, a third reader ``C`` to m4. A fresh trio is made for every run.

Apps. busybox from the fixture registry, ``port=None`` (process readiness: ready after 10 continuous healthy
seconds), ``reserved_cpu=0.05``, ``max_cpu=0.1``, ``reserved_memory=16Mi``, ``max_memory=32Mi``, command a one-second
sleep loop, env ``MARK`` = a marker string. Ids ``pcx-NN``, ``pcy-NN``, ``pcz-NN`` (NN = 01..10). Pods are the
containers ``nca-<app>-main-<n>-g<generation>`` of the machines' inner Docker.

Docker watch (all groups, the whole time). Per machine a sweep of ``docker ps -a`` about every 0.7 s, and a
``docker events`` stream (container create and start). "No pod started" in a window means: no container of the app in
state running, created or restarting in any sweep of any of the 4 machines, and no create or start event of a
container of the app, between the window's start and end. Every window is at least 15 s (20 s for X and Y, 60 s for Z).

Group X, the record's first chain, 10 runs (one app each):
  X1  ``cluster.deploy`` of app env ``MARK=a``, ``scale=2``; ready within 240 s with 2 ready pods.
  X2  Client A reads the app (``A.apps.get``) and holds that App.
  X3  Client B deploys env ``MARK=b`` (action ``updated``); ready within 240 s. Then B's declaration ``D_b`` is
      ``B.apps.get(id).to_dict()`` and the app status has revision ``R_b`` and generation ``G_b``.
  X4  A calls ``apps.stop(id)``. Within 120 s: ``stopped`` true, ``running_pods`` 0, no container of the app running.
  X5  Required after the stop: on each of A, B and C, ``apps.get(id).env == {"MARK": "b"}`` and
      ``apps.get(id).to_dict() == D_b`` (the stop changed no declaration); ``AppStatus.revision == R_b``;
      ``AppStatus.stopped`` true.
  X6  Identical redeploy: B deploys the same declaration (``MARK=b``): action ``unchanged``. For 20 s (poll every 1 s,
      A, B and C each time): ``stopped`` true, ``running_pods`` 0, ``ready_pods`` 0, ``AppStatus.revision == R_b``,
      ``apps.pods`` empty on C; no pod started (Docker watch).
  X7  A calls ``apps.start(id)``. Within 180 s: ``stopped`` false, state ``ready``, ``ready_pods == 2``,
      ``desired_pods == 2``; ``apps.get(id).to_dict() == D_b`` on A, B and C; ``AppStatus.revision == R_b``.
  X8  Restart: G0 and R0 are generation and revision read just before. ``A.apps.restart(id)`` returns a
      Deployment with action ``restarted`` and ``app_id == id``; the status read right after has
      generation ``G0 + 1`` and revision ``R0``; the deployment is ready within 240 s; then generation is still
      ``G0 + 1``, revision ``R0``, ``ready_pods == 2``, and ``apps.get(id).to_dict() == D_b``. The container names
      of the running pods are recorded in the facts, not checked. Each window below needs at least 10 poll rounds of
      the three clients (X6, Y2: 30 polls; Z3: 15 rounds, 45 polls) and, per machine, at least 8 Docker sweeps (X, Y)
      or 15 (Z) inside the window.

Group Y, a changed redeploy of a stopped app, 10 runs:
  Y1  Deploy env ``MARK=a``, ``scale=2``; ready. A reads the app, then A stops it: stopped within 120 s as in X4.
  Y2  B deploys env ``MARK=c`` and ``scale=3`` (action ``updated``, committed at once; no wait for readiness: the
      deployment of a stopped app is never ready). For 20 s on A, B and C: ``stopped`` true, ``running_pods`` 0,
      ``ready_pods`` 0, ``desired_pods == 3`` (the declared count is kept while stopped), ``AppStatus.revision``
      greater than before and constant; ``apps.pods`` empty on C; no pod started.
  Y3  ``apps.get(id).env == {"MARK": "c"}`` on A, B and C. A calls ``apps.start``: within 180 s ``stopped`` false,
      state ``ready``, ``ready_pods == 3``, ``desired_pods == 3``, env still ``MARK=c``.

Group Z, an autoscaled app held at 3 pods by a pushed metric, 10 runs:
  Z1  ``Autoscale(min=1, max=5, rules=[Metric.custom("load", target=1, aggregation="total", source="external",
      max_age="60s")], scale_up_cooldown="5s", scale_down_cooldown="5m")``. Deploy; ready within 240 s (1 pod).
  Z2  From the deploy on, a thread pushes ``load`` = 3 every 5 s through ``apps.metrics_push`` (a sample is never
      older than 5 s plus the call, far below ``max_age``). Within 300 s: ``desired_pods == 3`` and
      ``ready_pods == 3`` and state ``ready`` (the autoscaler runs every 15 s).
  Z3  P0 = the pod ids of ``apps.pods``, R0 = revision, G0 = generation, from the status at that moment. B deploys the
      identical declaration: action ``unchanged``. For 60 s (poll every 2 s, A, B and C each time): ``desired_pods``
      3 and ``ready_pods`` 3, revision R0, generation G0, the pod ids on C exactly P0; the pushes never failed and
      the longest gap between two successful pushes stays below 30 s; no container of the app was created or
      started, and in every 2 s bin the 4 machines together hold exactly 3 running containers of the app.

A step that does not reach its state within its wait, or raises, fails its run at that step; the run stops there.
Every run removes its app at the end (not a checked step).
"""

import argparse
import concurrent.futures
import gzip
import json
import os
import subprocess
import sys
import threading
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

import nabedra_container_apps as nca  # noqa: E402
from nabedra_container_apps import App, Autoscale, Cluster, Metric  # noqa: E402

MACHINES = ["m1", "m2", "m3", "m4"]
IMG = f"{live.SUBNET}.29:5000/live/busybox:stable"
SLEEP = ["sh", "-c", 'trap "exit 0" TERM; while :; do sleep 1 & wait $!; done']
KEY = live.api_key()
T0 = time.time()
LOCK = threading.Lock()


def loadavg():
    return open("/proc/loadavg").read().split()[0]


def uptime():
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


def say(text):
    with LOCK:
        print(f"[{time.time() - T0:7.1f}s load {loadavg()}] {text}", flush=True)


# ── the Docker watch ─────────────────────────────────────────────────────────────────────────


class Watch:
    """Sweeps of ``docker ps -a`` on every machine and the container create/start events."""

    PREFIX = "nca-pc"

    def __init__(self):
        self.sweeps = []   # (t_start, t_end, machine, {name: state}) for names with PREFIX
        self.events = []   # (t, machine, action, name)
        self.stop = threading.Event()
        self.threads = []
        self.procs = []

    def start(self):
        for m in MACHINES:
            t = threading.Thread(target=self._sweep, args=(m,), daemon=True)
            t.start()
            self.threads.append(t)
            p = subprocess.Popen(
                ["docker", "exec", "-i", live.container(m), "timeout", "7200", "docker", "events", "--since",
                 str(int(time.time()) - 1), "--filter", "type=container", "--format",
                 "{{.TimeNano}} {{.Action}} {{.Actor.Attributes.name}}"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            self.procs.append(p)
            t = threading.Thread(target=self._events, args=(m, p), daemon=True)
            t.start()
            self.threads.append(t)

    def _sweep(self, m):
        while not self.stop.is_set():
            t0 = time.time()
            out = live.mx(m, "docker", "ps", "-a", "--format", "{{.Names}} {{.State}}", check=False, timeout=60)
            t1 = time.time()
            names = {}
            for line in out.splitlines():
                parts = line.split()
                if len(parts) == 2 and parts[0].startswith(self.PREFIX):
                    names[parts[0]] = parts[1]
            with LOCK:
                self.sweeps.append((t0, t1, m, names))
            self.stop.wait(0.4)

    def _events(self, m, p):
        for line in p.stdout:
            parts = line.split()
            if len(parts) == 3 and parts[2].startswith(self.PREFIX) and parts[1] in ("create", "start"):
                with LOCK:
                    self.events.append((int(parts[0]) / 1e9, m, parts[1], parts[2]))

    def close(self):
        self.stop.set()
        for p in self.procs:
            p.terminate()
        for m in MACHINES:
            live.mx(m, "pkill", "-f", "docker events", check=False, timeout=30)
        for t in self.threads:
            t.join(timeout=5)

    def report(self, app, t0, t1):
        """What the watch saw of ``app``'s containers between t0 and t1."""
        prefix = f"nca-{app}-main-"
        with LOCK:
            sweeps = [s for s in self.sweeps if t0 <= s[0] and s[1] <= t1]
            events = [e for e in self.events if t0 <= e[0] <= t1 and e[3].startswith(prefix)]
        per_machine = {m: sum(1 for s in sweeps if s[2] == m) for m in MACHINES}
        started = []
        for t_a, t_b, m, names in sweeps:
            for name, state in names.items():
                if name.startswith(prefix) and state in ("running", "created", "restarting"):
                    started.append((round(t_a - t0, 1), m, name, state))
        return {"sweeps": per_machine, "live_container_sightings": started[:10], "n_live_sightings": len(started),
                "events": [(round(e[0] - t0, 2), e[1], e[2], e[3]) for e in events][:10], "n_events": len(events)}

    def running_now(self, app, since=None):
        """Running containers of ``app`` according to the latest sweep of each machine (None until all swept)."""
        prefix = f"nca-{app}-main-"
        latest = {}
        with LOCK:
            for s in reversed(self.sweeps):
                if s[2] not in latest and (since is None or s[0] >= since):
                    latest[s[2]] = s
                if len(latest) == len(MACHINES):
                    break
        if len(latest) < len(MACHINES):
            return None
        return sorted(n for s in latest.values() for n, st in s[3].items() if n.startswith(prefix) and st == "running")

    def bins(self, app, t0, t1, width=2.0):
        """Per ``width`` bin: the number of running containers of ``app`` (sum over machines of the latest sweep
        that started at or before the bin's end)."""
        prefix = f"nca-{app}-main-"
        with LOCK:
            sweeps = [s for s in self.sweeps if s[0] <= t1]
        out = []
        t = t0 + width
        while t <= t1 + 1e-6:
            n, covered = 0, 0
            for m in MACHINES:
                mine = [s for s in sweeps if s[2] == m and s[1] <= t]
                if mine:
                    covered += 1
                    last = max(mine, key=lambda s: s[0])
                    n += sum(1 for nm, st in last[3].items() if nm.startswith(prefix) and st == "running")
            out.append(n if covered == len(MACHINES) else None)
            t += width
        return out


WATCH = Watch()


# ── helpers ──────────────────────────────────────────────────────────────────────────────────


class Run:
    def __init__(self, group, i):
        self.group, self.i = group, i
        self.app = f"pc{group.lower()}-{i:02d}"
        self.checks = []
        self.facts = {}
        self.t_start = time.time()
        self.A = Cluster(f"https://{live.ip_of('m1')}:7400", api_key=KEY, timeout="30s")
        self.B = Cluster(f"https://{live.ip_of('m2')}:7400", api_key=KEY, timeout="30s")
        self.C = Cluster(f"https://{live.ip_of('m4')}:7400", api_key=KEY, timeout="30s")

    def check(self, name, ok, **data):
        self.checks.append({"run": self.app, "check": name, "ok": bool(ok), **data})
        if not ok:
            say(f"FAIL {self.app} {name} {json.dumps(data, default=str)[:300]}")

    def trio(self):
        return (("A", self.A), ("B", self.B), ("C", self.C))

    def close(self):
        for _, c in self.trio():
            try:
                c.close()
            except Exception:
                pass


class StepFailed(Exception):
    pass


def wait_for(r, name, fn, timeout, every=1.0):
    """Polls ``fn`` until it returns something truthy; records the check ``name`` with the time it took."""
    t0, last = time.time(), None
    while time.time() - t0 < timeout:
        try:
            last = fn()
            if last:
                r.check(name, True, seconds=round(time.time() - t0, 1))
                return last
        except Exception as e:  # the cluster may still be settling
            last = f"{type(e).__name__}: {str(e)[:160]}"
        time.sleep(every)
    r.check(name, False, seconds=round(time.time() - t0, 1), last=str(last)[:300])
    raise StepFailed(name)


def make_app(app_id, mark, scale=2, **kw):
    return App(app_id, image=IMG, port=None, scale=scale, reserved_cpu=0.05, max_cpu=0.1,
               reserved_memory="16Mi", max_memory="32Mi", command=SLEEP, env={"MARK": mark}, **kw)


def st_line(s):
    return {"stopped": s.stopped, "state": s.state, "revision": s.revision, "generation": s.generation,
            "desired": s.desired_pods, "ready": s.ready_pods, "running": s.running_pods}


def deploy_ready(r, spec, name):
    dep = r.B.deploy(spec)
    r.check(f"{name}: deploy action", dep.action in ("created", "updated"), action=dep.action)
    wait_for(r, f"{name}: ready", lambda: dep.wait_ready(timeout="230s").state == "ready", 240, every=1)
    return dep


def declarations(r):
    return {n: c.apps.get(r.app) for n, c in r.trio()}


def stop_and_wait(r, name):
    r.A.apps.stop(r.app)
    wait_for(r, f"{name}: stopped, no pod running",
             lambda: (lambda s: s.stopped and s.running_pods == 0 and WATCH.running_now(r.app, since=time.time() - 3)
                      == [])(r.C.apps.status(r.app)), 120)


def window(r, label, seconds, expect, every=1.0):
    """Polls A, B and C for ``seconds``; ``expect(client_name, status)`` returns the list of broken expectations."""
    w0 = time.time()
    polls, broken = 0, []
    first = None
    while time.time() - w0 < seconds:
        for n, c in r.trio():
            s = c.apps.status(r.app)
            first = first or st_line(s)
            polls += 1
            for b in expect(n, s):
                broken.append(f"{n}@{time.time() - w0:.0f}s {b}")
        pods = r.C.apps.pods(r.app)
        for b in expect("pods", pods):
            broken.append(f"pods@{time.time() - w0:.0f}s {b}")
        time.sleep(every)
    w1 = time.time()
    return w0, w1, polls, broken, first


# ── group X ──────────────────────────────────────────────────────────────────────────────────


def run_x(r):
    app = r.app
    deploy_ready(r, make_app(app, "a"), "X1")
    wait_for(r, "X1: 2 ready pods", lambda: r.C.apps.status(app).ready_pods == 2, 60)
    spec_a = r.A.apps.get(app)  # X2: client A reads the app and keeps it
    r.check("X2: A read env MARK=a", spec_a.env == {"MARK": "a"}, env=spec_a.env)
    dep_b = deploy_ready(r, make_app(app, "b"), "X3")
    d_b = r.B.apps.get(app).to_dict()
    s_b = r.C.apps.status(app)
    r_b, g_b = s_b.revision, s_b.generation
    r.facts.update(R_b=r_b, G_b=g_b, deploy_b_revision=dep_b.revision, history=[h.id for h in r.C.apps.history(app)])
    stop_and_wait(r, "X4")  # A stops while holding spec_a, which has MARK=a
    after = declarations(r)
    r.check("X5: env is B's on A, B and C", all(a.env == {"MARK": "b"} for a in after.values()),
            env={n: a.env for n, a in after.items()})
    r.check("X5: whole declaration equals D_b on A, B and C", all(a.to_dict() == d_b for a in after.values()))
    s = {n: c.apps.status(app) for n, c in r.trio()}
    r.check("X5: revision unchanged by stop and stopped true", all(x.revision == r_b and x.stopped for x in s.values()),
            status={n: st_line(x) for n, x in s.items()}, R_b=r_b)
    r.facts["history_after_stop"] = [h.id for h in r.C.apps.history(app)]

    dep_same = r.B.deploy(make_app(app, "b"))  # X6
    r.check("X6: identical redeploy is `unchanged`", dep_same.action == "unchanged", action=dep_same.action,
            revision=dep_same.revision)

    def expect_stopped(n, s):
        if n == "pods":
            return [f"{len(s)} pods listed"] if s else []
        out = []
        if not s.stopped:
            out.append("stopped is false")
        if s.running_pods or s.ready_pods:
            out.append(f"running {s.running_pods} ready {s.ready_pods}")
        if s.revision != r_b:
            out.append(f"revision {s.revision} != {r_b}")
        return out

    w0, w1, polls, broken, first = window(r, "X6", 20, expect_stopped)
    rep = WATCH.report(app, w0, w1)
    r.check("X6: stopped, no pod, same revision for 20 s", not broken and polls >= 30, polls=polls,
            broken=broken[:5], seconds=round(w1 - w0, 1))
    r.check("X6: Docker watch saw no pod of the app (>= 15 s, all 4 machines)",
            rep["n_live_sightings"] == 0 and rep["n_events"] == 0 and w1 - w0 >= 15
            and all(v >= 8 for v in rep["sweeps"].values()), **rep)

    r.A.apps.start(app)  # X7
    wait_for(r, "X7: start makes it ready",
             lambda: (lambda s: (not s.stopped) and s.state == "ready" and s.ready_pods == 2 and s.desired_pods == 2)(
                 r.C.apps.status(app)), 180)
    after = declarations(r)
    r.check("X7: declaration is D_b on A, B and C", all(a.to_dict() == d_b for a in after.values()),
            env={n: a.env for n, a in after.items()})
    s7 = r.C.apps.status(app)
    r.check("X7: revision still R_b", s7.revision == r_b, revision=s7.revision, R_b=r_b)

    s0 = r.C.apps.status(app)  # X8
    g0, r0 = s0.generation, s0.revision
    dep = r.A.apps.restart(app)
    s1 = r.A.apps.status(app)
    r.check("X8: restart returns action `restarted` for the app",
            dep.action == "restarted" and dep.app_id == app, action=dep.action, app_id=dep.app_id,
            dep_revision=dep.revision)
    r.check("X8: generation +1 and same revision right after", s1.generation == g0 + 1 and s1.revision == r0,
            before={"generation": g0, "revision": r0}, after={"generation": s1.generation, "revision": s1.revision})
    wait_for(r, "X8: restart deployment ready", lambda: dep.wait_ready(timeout="230s").state == "ready", 240)
    wait_for(r, "X8: 2 ready pods", lambda: r.C.apps.status(app).ready_pods == 2, 60)
    s2 = r.C.apps.status(app)
    decl = r.C.apps.get(app).to_dict()
    r.check("X8: after the rollout generation is G0+1, revision R0, declaration D_b",
            s2.generation == g0 + 1 and s2.revision == r0 and decl == d_b,
            generation=s2.generation, G0=g0, revision=s2.revision, R0=r0)
    time.sleep(3)
    r.facts["restart_container_names_recorded_not_checked"] = WATCH.running_now(app)


# ── group Y ──────────────────────────────────────────────────────────────────────────────────


def run_y(r):
    app = r.app
    deploy_ready(r, make_app(app, "a"), "Y1")
    wait_for(r, "Y1: 2 ready pods", lambda: r.C.apps.status(app).ready_pods == 2, 60)
    r.A.apps.get(app)
    stop_and_wait(r, "Y1")
    rev0 = r.C.apps.status(app).revision
    dep = r.B.deploy(make_app(app, "c", scale=3))  # Y2
    r.check("Y2: changed redeploy of the stopped app is `updated`", dep.action == "updated", action=dep.action)
    new_rev = r.C.apps.status(app).revision
    r.check("Y2: the revision grew", new_rev > rev0, before=rev0, after=new_rev)

    def expect_stopped(n, s):
        if n == "pods":
            return [f"{len(s)} pods listed"] if s else []
        out = []
        if not s.stopped:
            out.append("stopped is false")
        if s.running_pods or s.ready_pods:
            out.append(f"running {s.running_pods} ready {s.ready_pods}")
        if s.desired_pods != 3:
            out.append(f"desired {s.desired_pods} != 3")
        if s.revision != new_rev:
            out.append(f"revision {s.revision} != {new_rev}")
        return out

    w0, w1, polls, broken, first = window(r, "Y2", 20, expect_stopped)
    rep = WATCH.report(app, w0, w1)
    r.check("Y2: stays stopped, no pod, desired 3, revision constant for 20 s", not broken and polls >= 30,
            polls=polls, broken=broken[:5], first=first, seconds=round(w1 - w0, 1))
    r.check("Y2: Docker watch saw no pod of the app (>= 15 s, all 4 machines)",
            rep["n_live_sightings"] == 0 and rep["n_events"] == 0 and w1 - w0 >= 15
            and all(v >= 8 for v in rep["sweeps"].values()), **rep)
    after = declarations(r)
    r.check("Y3: env is MARK=c on A, B and C", all(a.env == {"MARK": "c"} for a in after.values()),
            env={n: a.env for n, a in after.items()})
    r.A.apps.start(app)
    wait_for(r, "Y3: start makes it ready with 3 pods",
             lambda: (lambda s: (not s.stopped) and s.state == "ready" and s.ready_pods == 3 and s.desired_pods == 3)(
                 r.C.apps.status(app)), 180)
    r.check("Y3: env still MARK=c after start", r.C.apps.get(app).env == {"MARK": "c"})


# ── group Z ──────────────────────────────────────────────────────────────────────────────────


def auto_app(app):
    return make_app(app, "z", scale=Autoscale(
        min=1, max=5, rules=[Metric.custom("load", target=1, aggregation="total", source="external", max_age="60s")],
        scale_up_cooldown="5s", scale_down_cooldown="5m"))


def run_z(r):
    app = r.app
    stop = threading.Event()
    pushes = {"ok": 0, "failed": [], "times": []}
    pusher_client = Cluster(f"https://{live.ip_of('m1')}:7400", api_key=KEY, timeout="30s")

    def pusher():
        while not stop.is_set():
            try:
                pusher_client.apps.metrics_push(app, "load", 3)
                pushes["ok"] += 1
                pushes["times"].append(time.time())
            except Exception as e:
                pushes["failed"].append(f"{type(e).__name__}: {str(e)[:120]}")
            stop.wait(5)

    try:
        dep = r.B.deploy(auto_app(app))
        r.check("Z1: deploy action", dep.action == "created", action=dep.action)
        th = threading.Thread(target=pusher, daemon=True)
        th.start()
        wait_for(r, "Z1: ready", lambda: dep.wait_ready(timeout="230s").state == "ready", 240)
        wait_for(r, "Z2: held at 3 pods by the pushed metric",
                 lambda: (lambda s: s.desired_pods == 3 and s.ready_pods == 3 and s.state == "ready")(
                     r.C.apps.status(app)), 300, every=2)
        s0 = r.C.apps.status(app)
        p0 = sorted(p.id for p in r.C.apps.pods(app))
        r0, g0 = s0.revision, s0.generation
        r.facts.update(R0=r0, G0=g0, P0=p0, status_before=st_line(s0))
        decl0 = r.C.apps.get(app).to_dict()
        w_start = time.time()
        dep2 = r.B.deploy(auto_app(app))
        r.check("Z3: identical redeploy is `unchanged`", dep2.action == "unchanged", action=dep2.action)

        def expect(n, s):
            if n == "pods":
                ids = sorted(p.id for p in s)
                return [] if ids == p0 else [f"pod ids {ids} != {p0}"]
            out = []
            if s.desired_pods != 3 or s.ready_pods != 3:
                out.append(f"desired {s.desired_pods} ready {s.ready_pods}")
            if s.revision != r0:
                out.append(f"revision {s.revision} != {r0}")
            if s.generation != g0:
                out.append(f"generation {s.generation} != {g0}")
            if s.state != "ready":
                out.append(f"state {s.state}")
            return out

        w0, w1, polls, broken, first = window(r, "Z3", 60, expect, every=2.0)
        rep = WATCH.report(app, w_start, w1)
        bins = WATCH.bins(app, w_start, w1)
        r.check("Z3: 3 pods, same pods, same revision and generation for 60 s", not broken and polls >= 45,
                polls=polls, broken=broken[:5], seconds=round(w1 - w0, 1), R0=r0, G0=g0)
        r.check("Z3: the declaration is unchanged", r.C.apps.get(app).to_dict() == decl0)
        r.check("Z3: no container of the app created or started, exactly 3 running in every 2 s bin",
                rep["n_events"] == 0 and bins and all(b == 3 for b in bins)
                and all(v >= 15 for v in rep["sweeps"].values()),
                bins=bins, **rep)
        times = pushes["times"]
        gaps = [b - a for a, b in zip(times, times[1:])]
        r.check("Z3: pushes kept coming (none failed, longest gap < 30 s)",
                not pushes["failed"] and gaps and max(gaps) < 30, pushes_ok=pushes["ok"], failed=pushes["failed"][:3],
                longest_gap=round(max(gaps), 1) if gaps else None)
    finally:
        stop.set()
        try:
            pusher_client.close()
        except Exception:
            pass


# ── driver ───────────────────────────────────────────────────────────────────────────────────

BODIES = {"X": run_x, "Y": run_y, "Z": run_z}


def one(group, i):
    r = Run(group, i)
    say(f"{r.app} start")
    try:
        BODIES[group](r)
    except StepFailed as e:
        r.check("run stopped at a failed wait", False, step=str(e))
    except Exception as e:
        r.check("run raised", False, error=f"{type(e).__name__}: {str(e)[:300]}", tb=traceback.format_exc()[-600:])
    finally:
        try:
            r.A.apps.remove(r.app)
        except Exception as e:
            r.facts["remove"] = f"{type(e).__name__}: {str(e)[:100]}"
    ok = all(c["ok"] for c in r.checks)
    say(f"{r.app} done ok={ok} checks={len(r.checks)} ({time.time() - r.t_start:.0f}s)")
    r.close()
    return r


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--groups", default="X,Y,Z")
    ap.add_argument("--runs", type=int, default=10)
    ap.add_argument("--workers", type=int, default=5)
    args = ap.parse_args()
    out = os.path.abspath(args.out)
    os.makedirs(out, exist_ok=True)
    summary = {"sdk": nca.__file__, "start": time.strftime("%Y-%m-%d %H:%M:%S"), "uptime_start": uptime(),
               "machines": [(m.get("id"), m.get("role"), m.get("state")) for m in live.cli("m1", "machines")["items"]],
               "groups": {}}
    say(f"sdk {nca.__file__}; {summary['uptime_start']}")
    WATCH.start()
    time.sleep(3)
    results = {}
    for group in args.groups.split(","):
        g0 = time.time()
        u0 = uptime()
        with concurrent.futures.ThreadPoolExecutor(args.workers) as pool:
            runs = list(pool.map(lambda i: one(group, i), range(1, args.runs + 1)))
        results[group] = runs
        names = []
        for r in runs:
            for c in r.checks:
                if c["check"] not in names:
                    names.append(c["check"])
        table = {}
        for n in names:
            rows = [c for r in runs for c in r.checks if c["check"] == n]
            table[n] = f"{sum(c['ok'] for c in rows)}/{len(rows)}"
        summary["groups"][group] = {"seconds": round(time.time() - g0), "uptime_start": u0, "uptime_end": uptime(),
                                    "runs_all_ok": sum(all(c["ok"] for c in r.checks) for r in runs),
                                    "runs": len(runs), "table": table}
        say(f"group {group}: {summary['groups'][group]['runs_all_ok']}/{len(runs)} runs all ok")
    time.sleep(2)
    summary["uptime_end"] = uptime()
    WATCH.close()
    with open(os.path.join(out, "summary.json"), "w") as f:
        json.dump(summary, f, indent=1, default=str)
    with open(os.path.join(out, "checks.jsonl"), "w") as f:
        for runs in results.values():
            for r in runs:
                for c in r.checks:
                    f.write(json.dumps(c, default=str) + "\n")
    with open(os.path.join(out, "facts.json"), "w") as f:
        json.dump({r.app: r.facts for runs in results.values() for r in runs}, f, indent=1, default=str)
    with gzip.open(os.path.join(out, "docker-watch.jsonl.gz"), "wt") as f:
        for s in WATCH.sweeps:
            if s[3]:
                f.write(json.dumps({"t0": round(s[0] - T0, 2), "t1": round(s[1] - T0, 2), "m": s[2], "c": s[3]}) + "\n")
        for e in WATCH.events:
            f.write(json.dumps({"event": e[2], "t": round(e[0] - T0, 2), "m": e[1], "name": e[3]}) + "\n")
    print(json.dumps(summary, indent=1, default=str))
    failed = [c for runs in results.values() for r in runs for c in r.checks if not c["ok"]]
    print(f"failed checks: {len(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
