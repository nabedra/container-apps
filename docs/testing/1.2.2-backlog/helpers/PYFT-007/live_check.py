#!/usr/bin/env python3
"""PYFT-007, live part: the three waits of the Python SDK against a cluster of 3 controllers and 3 workers (``cluster.py``).

The three waits (every public method of the 1.2.2 SDK was inspected for a ``timeout`` parameter): ``Deployment.wait_ready``, ``jobs.runs.wait``
(the record's ``crons.runs.wait``) and ``machines.drain``. Reading of the record (README.md of the backlog): the package's ``TimeoutError``
is ``WaitTimeoutError`` for a run wait and a drain wait, and ``DeploymentError`` with ``state == "timeout"`` for a deployment wait.

Conditions that never hold: an app whose process listens on no port (``sleep``; the deployment never becomes ready), a run that sleeps 600 s,
and the drain of a worker whose pod ignores SIGTERM. A drain lasts until the machine's pods are gone; a pod that ignores SIGTERM is killed
only after its ``stop_timeout`` (API v3: "The separate ``stop_timeout`` starts at the termination signal"; the drain read has
``termination_remaining_ms``, the longest active stop grace). With ``stop_timeout="150s"`` the drain cannot end within the 20 s of the
timeout (nor within the 51 s of the bound); it ends only through the timeout.

EXPECTATIONS (written before the run; one full run and one control; nothing changed after)
  P1. For each wait and each form ``timeout="20s"`` and ``timeout=20``, 5 runs:
      a. exact class: ``type(exc) is WaitTimeoutError`` (run, drain) or ``type(exc) is DeploymentError`` with ``.state == "timeout"``
         (deployment), not a subclass, not another error;
      b. raised after at least 20.0 s and before 51.0 s, measured from just before the call;
      c. the message names what is not done: the deployment id and its rollout state (the ``state`` that ``Deployment.status()`` reports right
         after, ``pending`` or ``rolling_out``); the run id and its state (``runs.get`` right after, ``running`` or ``pending``); the machine
         id and a word of its status (``active`` or ``draining``, ``machines.get`` right after, or the drain state ``running``);
      d. drain only: at the moment the exception is raised ``machines.get(X).state`` is ``active``, and the daemon's drain read says
         ``failed`` with ``reason`` ``timeout``; and a pod placed on X by the selector ``requires={"own": X's name}`` is ``ready`` on X within
         60 s (the machine accepts pods).
  P2. A condition made true at about 10 s: the cause is applied at a chosen instant after the wait began. A deployment becomes ready 9.0 s
      after (the process starts listening; the daemon reports ``ready`` about 1 s later). A run ends 7.5 s after with ``jobs.runs.cancel``
      (the container has ``stop_timeout`` 2 s; the run is reported ``cancelled`` about 2.4 s later). A drain of a worker whose only load is a
      run attempt ends 6.7 s after with the same cancel (the drain completes about 3.3 s later; a drain of a machine with a pod cannot
      end before about 12 s, because the old pod is retired only about 10 s after its replacement is ready). The offsets come from the
      rehearsal of the harness, which also showed that a container that exits by itself is reported 0.4 s to 5.5 s later, so the harness
      does not rely on that. An independent observer (raw requests every 0.2 s to another controller) records the instant the daemon
      first reports the condition, ``T``. For each wait (deployment, run and drain: 3 cases each; the drained worker m6 is removed and joined
      again between two drain cases):
      a. the wait returns normally (a ``ready`` status, a ``cancelled`` run, ``None``) and never before ``T`` (minus 0.3 s of observer granularity);
      b. it returns no more than 5.0 s after ``T``;
      c. when ``T`` is between 9.0 and 13.0 s after the wait began (the condition was made true at about 10 s, and a poll of 1 s or 2 s still fits
         under 15 s), the wait returns after at least 10.0 s and at most 15.0 s. A case whose ``T`` is outside 9 to 13 s is reported as such
         (the cause missed its instant) and is not a verdict on the SDK.
  P3. With the endpoint paused (``docker pause`` of controller m4, which the three clients are attached to, 5 s into three waits with
      ``timeout="20s"`` that run at the same time, unpaused after all three have ended): each wait raises the same exact class as in P1 (a) before
      51.0 s; what is raised is reported. After the unpause the drained machine is ``active`` again.
  Control. An SDK copy that ignores timeout (timeout_seconds always None and machines.drain sending and using no deadline)
      runs one P1 case of each wait (timeout="20s", same conditions, same checks). Expected before the run: each of the three fails
      the P1 checks (exact class and the window 20 s to 51 s), because the wait is still running when the 120 s watchdog ends it. The
      run is expected to exit 1.
  Time bounds are judged against the wall clock of this process; the load average is recorded at the start and the end.

Usage: ``python3 live_check.py OUT_DIR [--parts P1,P2,P3] [--n 5] [--control]``. ``NCA_SDK_SRC`` names the SDK tree to test. Needs the cluster
of ``cluster.py`` (``LIVE_PREFIX``, ``LIVE_SUBNET_PREFIX``, ``LIVE_WORK`` set). The admin key is read from ``$LIVE_WORK`` and never printed.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
sys.path.insert(0, HERE)
from endpoint import use_sdk  # noqa: E402

nca = use_sdk()
import cluster as C  # noqa: E402
import gate as G  # noqa: E402
import restore_lib as R  # noqa: E402

IMG = f"{R.REGISTRY}/live/busybox:stable"
LOCK = threading.Lock()
FAILS: list[str] = []
ROWS: list[dict] = []
OUT = "."
WATCHDOG = 120.0
SMALL = dict(reserved_cpu=0.05, reserved_memory="16Mi")


def say(text: str) -> None:
    with LOCK:
        print(f"{time.strftime('%H:%M:%S')} {text}", flush=True)


def check(name: str, cond: bool, detail: str = "") -> bool:
    say(("PASS " if cond else "FAIL ") + name + (f": {detail}" if detail else ""))
    if not cond:
        with LOCK:
            FAILS.append(name)
    return cond


def row(**kw) -> None:
    with LOCK:
        ROWS.append(kw)


class Ctx:
    def __init__(self) -> None:
        self.key = R.read_key("src")
        self.api = R.Api(R.ip("m1"), self.key)
        self.ids = C.machine_ids(self.api)
        self.byid = {v: k for k, v in self.ids.items()}
        self.gate = G.Gate()

    def client(self, name="m2"):
        return C.sdk_cluster(nca, name, self.key)

    def pods_of(self, cl, app_id):
        return [(self.byid.get(p.machine_id), p.state, p.ready) for p in cl.apps.pods(app_id)]


def guarded(fn, limit: float = WATCHDOG):
    """Run ``fn`` in a thread. Returns (status, value, seconds): 'done' with its result, 'raised' with the exception, or 'watchdog' when it
    is still running after ``limit`` seconds (the thread is left behind; the process ends with os._exit)."""
    box: dict = {}

    def target():
        try:
            box["v"] = fn()
            box["s"] = "done"
        except BaseException as exc:  # noqa: BLE001 - what is raised is the observation
            box["v"] = exc
            box["s"] = "raised"

    started = time.monotonic()
    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(limit)
    took = time.monotonic() - started
    if thread.is_alive():
        return "watchdog", None, took
    return box["s"], box["v"], took


def describe(exc) -> str:
    cause = getattr(exc, "__cause__", None)
    text = f"{type(exc).__module__}.{type(exc).__name__}"
    if exc is not None and hasattr(exc, "message"):
        text += f" code={getattr(exc, 'code', None)!r} state={getattr(exc, 'state', None)!r} message={exc.message!r}"
    else:
        text += f" {exc!r}"
    if cause is not None:
        text += f" cause={type(cause).__name__}: {str(cause)[:120]!r}"
    return text


# ---- workloads --------------------------------------------------------------------------------------------------------

def never_ready_app(app_id: str):
    return nca.App(app_id, image=IMG, command=["sh", "-c", "sleep 100000"], requires={"ctl": "y"}, stop_timeout="2s", **SMALL)


def sleeping_job(job_id: str):
    return nca.Job(job_id, image=IMG, command=["sh", "-c", "sleep 600"], requires={"ctl": "y"}, stop_timeout="2s", **SMALL)


GATE_LOOP = 'until wget -q -T 2 -O /dev/null "$GATE"; do sleep 0.2; done'


def gated_app(ctx: Ctx, app_id: str):
    """Listens on 8080 only once the gate named ``app_id`` is open."""
    return nca.App(app_id, image=IMG, command=["sh", "-c", GATE_LOOP + "; exec httpd -f -p 8080 -h /tmp"],
                   env={"GATE": ctx.gate.url(app_id)}, requires={"ctl": "y"}, stop_timeout="2s", **SMALL)


def ignoring_app(app_id: str):
    """Serves on 8080 and ignores SIGTERM: its container is killed only 150 s after the signal."""
    return nca.App(app_id, image=IMG, command=["sh", "-c", 'trap "" TERM; httpd -f -p 8080 -h /tmp & while true; do sleep 1; done'],
                   requires={"pool": "d"}, stop_timeout="150s", **SMALL)


def pin_app(app_id: str, machine_name: str):
    return nca.App(app_id, image=IMG, command=["sh", "-c", "httpd -f -p 8080 -h /tmp"], requires={"own": machine_name},
                   stop_timeout="2s", **SMALL)


def wait_state(cl, run_id, wanted=("running",), limit=60.0):
    end = time.monotonic() + limit
    while time.monotonic() < end:
        state = cl.jobs.runs.get(run_id).state
        if state in wanted:
            return state
        time.sleep(0.3)
    raise RuntimeError(f"run {run_id} did not reach {wanted}")


def finish_run(cl, run_id):
    try:
        cl.jobs.runs.cancel(run_id)
        end = time.monotonic() + 30
        while time.monotonic() < end and cl.jobs.runs.get(run_id).state in ("pending", "running"):
            time.sleep(0.3)
    except Exception as exc:  # noqa: BLE001 - cleanup only
        say(f"cleanup of run {run_id}: {type(exc).__name__}")


# ---- P1: the three waits on a condition that never holds ----------------------------------------------------------------

def timeout_dep(ctx: Ctx, cl, form, label: str, n: int, tag: str) -> None:
    app_id = f"pf7-dep-{tag}-{n}"
    name = f"P1 wait_ready timeout={label!r} #{n}"
    deployment = cl.deploy(never_ready_app(app_id))
    status, value, took = guarded(lambda: deployment.wait_ready(timeout=form))
    state = cl.apps.status(app_id).state if status != "watchdog" else None
    after = deployment.status().state if status != "watchdog" else None
    if status == "raised":
        exc = value
        cls_ok = type(exc) is nca.DeploymentError and exc.state == "timeout"
        message = exc.message
        targets = [(t.id if hasattr(t, "id") else None, t.state) for t in exc.targets]
        msg_ok = deployment.id in message and after in message
    else:
        cls_ok, message, targets, msg_ok, exc = False, None, None, False, None
    check(name + " exact class", cls_ok, describe(exc) if exc is not None else f"{status}: {value!r}")
    check(name + " window 20 <= t < 51", status == "raised" and 20.0 <= took < 51.0, f"{took:.2f} s")
    check(name + " message names the deployment and its state", msg_ok,
          f"message {message!r}; deployment state read right after: {after!r}; app state {state!r}; targets {targets}")
    row(case="P1", wait="wait_ready", form=label, n=n, status=status, cls=type(value).__name__ if status == "raised" else None,
        dep_state=getattr(value, "state", None), seconds=round(took, 3), message=message, state_after=after, targets=targets)
    cl.apps.remove(app_id)


def timeout_run(ctx: Ctx, cl, job_id: str, form, label: str, n: int) -> None:
    name = f"P1 runs.wait timeout={label!r} #{n}"
    run = cl.jobs.run(job_id)
    status, value, took = guarded(lambda: cl.jobs.runs.wait(run.id, timeout=form))
    state = cl.jobs.runs.get(run.id).state if status != "watchdog" else None
    if status == "raised":
        exc = value
        cls_ok = type(exc) is nca.WaitTimeoutError
        message = exc.message
        msg_ok = run.id in message and state in message
    else:
        cls_ok, message, msg_ok, exc = False, None, False, None
    check(name + " exact class", cls_ok, describe(exc) if exc is not None else f"{status}: {value!r}")
    check(name + " window 20 <= t < 51", status == "raised" and 20.0 <= took < 51.0, f"{took:.2f} s")
    check(name + " message names the run and its state", msg_ok, f"message {message!r}; run state read right after: {state!r}")
    row(case="P1", wait="runs.wait", form=label, n=n, status=status, cls=type(value).__name__ if status == "raised" else None,
        seconds=round(took, 3), message=message, state_after=state)
    finish_run(cl, run.id)


def timeout_drain(ctx: Ctx, cl, form, label: str, n: int, tag: str) -> None:
    app_id = f"pf7-drn-{tag}-{n}"
    name = f"P1 drain timeout={label!r} #{n}"
    cl.deploy(ignoring_app(app_id)).wait_ready(timeout="90s")
    pods = [p for p in cl.apps.pods(app_id) if p.ready]
    machine = pods[0].machine_id
    machine_name = ctx.byid[machine]
    status, value, took = guarded(lambda: cl.machines.drain(machine, timeout=form))
    got = cl.machines.get(machine)
    drain = cl.machines.drain_status(machine)
    if status == "raised":
        exc = value
        cls_ok = type(exc) is nca.WaitTimeoutError
        message = exc.message
        msg_ok = machine in message and any(word in message for word in ("active", "draining", "running"))
    else:
        cls_ok, message, msg_ok, exc = False, None, False, None
    check(name + " exact class", cls_ok, describe(exc) if exc is not None else f"{status}: {value!r}")
    check(name + " window 20 <= t < 51", status == "raised" and 20.0 <= took < 51.0, f"{took:.2f} s")
    check(name + " message names the machine and its status", msg_ok, f"message {message!r}; machine {machine_name} state read right after: {got.state!r}")
    check(name + " machine active again, drain failed with reason timeout",
          got.state == "active" and drain.get("state") == "failed" and drain.get("reason") == "timeout",
          f"machine state {got.state!r}, drain read {{state: {drain.get('state')!r}, reason: {drain.get('reason')!r}, message: {drain.get('message')!r}}}")
    # the machine accepts pods: a pod placed on it by the selector
    pin_id = f"pf7-pin-{tag}-{n}"
    started = time.monotonic()
    placed = None
    try:
        deployment = cl.deploy(pin_app(pin_id, machine_name))
        deployment.wait_ready(timeout="60s")
        placed = ctx.pods_of(cl, pin_id)
    except Exception as exc2:  # noqa: BLE001
        placed = f"{type(exc2).__name__}: {exc2}"
    pin_ok = isinstance(placed, list) and placed and all(p[0] == machine_name and p[2] for p in placed)
    check(name + " a pod placed on it by selector is ready there", pin_ok, f"{placed} after {time.monotonic() - started:.1f} s")
    row(case="P1", wait="drain", form=label, n=n, status=status, cls=type(value).__name__ if status == "raised" else None,
        seconds=round(took, 3), message=message, machine=machine_name, machine_state=got.state, drain_state=drain.get("state"),
        drain_reason=drain.get("reason"), pin=placed if isinstance(placed, list) else str(placed))
    for app in (pin_id, app_id):
        try:
            cl.apps.remove(app)
        except Exception as exc3:  # noqa: BLE001 - cleanup only
            say(f"cleanup of {app}: {type(exc3).__name__}")


def part_p1(ctx: Ctx, count: int) -> None:
    forms = [("20s", "20s"), ("20", 20)]

    def dep_thread():
        cl = ctx.client()
        for label, form in forms:
            for n in range(1, count + 1):
                timeout_dep(ctx, cl, form, label, n, "s" if label == "20s" else "i")

    def run_thread():
        cl = ctx.client("m1")
        cl.deploy(sleeping_job("pf7-sleep"))
        for label, form in forms:
            for n in range(1, count + 1):
                timeout_run(ctx, cl, "pf7-sleep", form, label, n)
        cl.jobs.remove("pf7-sleep")

    def drain_thread():
        cl = ctx.client("m2")
        for label, form in forms:
            for n in range(1, count + 1):
                timeout_drain(ctx, cl, form, label, n, "s" if label == "20s" else "i")

    threads = [threading.Thread(target=fn, name=fn.__name__) for fn in (dep_thread, run_thread, drain_thread)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


# ---- P2: a condition made true at about 10 s --------------------------------------------------------------------------------

class Observer(threading.Thread):
    """Raw GETs every 0.2 s on another controller; ``t_true`` is the wall-clock time at which ``done(body)`` first held."""

    def __init__(self, api, path, done):
        super().__init__(daemon=True)
        self.api, self.path, self.done, self.t_true, self.last, self.stop = api, path, done, None, None, threading.Event()

    def run(self):
        while not self.stop.is_set():
            try:
                before = time.time()
                status, body = self.api.call("GET", self.path)
                if status == 200 and isinstance(body, dict):
                    self.last = body
                    if self.done(body):
                        self.t_true = time.time()
                        return
            except Exception:  # noqa: BLE001 - keep observing
                pass
            time.sleep(0.2)


def opener(ctx: Ctx, name: str, when_wall: float) -> threading.Thread:
    def go():
        time.sleep(max(0.0, when_wall - time.time()))
        ctx.gate.open(name)

    thread = threading.Thread(target=go, daemon=True)
    thread.start()
    return thread


def judge_true10(label: str, wait: str, t_w: float, el: float, obs: Observer, ok_return: bool, extra: str) -> None:
    check(label + " returned normally", ok_return, extra)
    if obs.t_true is None:
        check(label + " observer saw the condition", False, f"never; returned at {el:.2f} s; last read {obs.last}")
        return
    T = obs.t_true - t_w
    check(label + " never before the condition (T - 0.3 s)", el >= T - 0.3, f"returned at {el:.2f} s, the daemon reported the condition at {T:.2f} s")
    check(label + " within 5 s of the condition", el - T <= 5.0, f"{el - T:.2f} s after it")
    applicable = 9.0 <= T <= 13.0
    if applicable:
        check(label + " between 10 s and 15 s (condition at %.2f s)" % T, 10.0 <= el <= 15.0, f"returned at {el:.2f} s")
    else:
        check(label + " the cause made the condition true at about 10 s (9 to 13 s)", False,
              f"the daemon reported it at {T:.2f} s; returned at {el:.2f} s: the cause missed its instant, no verdict on the SDK")
    row(case="P2", wait=wait, label=label, condition_at=round(T, 3), returned_at=round(el, 3), lag=round(el - T, 3))


def true10_dep(ctx: Ctx, cl, n: int) -> None:
    app_id = f"pf7-up-dep-{n}"
    label = f"P2 wait_ready #{n}"
    deployment = cl.deploy(gated_app(ctx, app_id))
    obs = Observer(R.Api(R.ip("m1"), ctx.key), f"/v3/deployments/{deployment.id}", lambda b: b.get("state") == "ready")
    obs.start()
    t_w = time.time()
    opener(ctx, app_id, t_w + 9.0)
    started = time.monotonic()
    status, value, took = guarded(lambda: deployment.wait_ready(timeout="60s"))
    el = time.monotonic() - started
    time.sleep(0.5)
    obs.stop.set()
    judge_true10(label, "wait_ready", t_w, el, obs, status == "done" and value.state == "ready",
                 f"{status}: {getattr(value, 'state', None) if status == 'done' else describe(value)}")
    cl.apps.remove(app_id)


def canceller(ctx: Ctx, run_id: str, when_wall: float) -> threading.Thread:
    def go():
        other = ctx.client("m1")
        time.sleep(max(0.0, when_wall - time.time()))
        other.jobs.runs.cancel(run_id)
        other.close()

    thread = threading.Thread(target=go, daemon=True)
    thread.start()
    return thread


def true10_run(ctx: Ctx, cl, n: int) -> None:
    label = f"P2 runs.wait #{n}"
    run = cl.jobs.run("pf7-up-run")
    wait_state(cl, run.id, ("running",))
    terminal = ("succeeded", "failed", "cancelled", "skipped")
    obs = Observer(R.Api(R.ip("m1"), ctx.key), f"/v3/runs/{run.id}", lambda b: b.get("state") in terminal)
    obs.start()
    t_w = time.time()
    canceller(ctx, run.id, t_w + 7.5)
    started = time.monotonic()
    status, value, took = guarded(lambda: cl.jobs.runs.wait(run.id, timeout="60s"))
    el = time.monotonic() - started
    time.sleep(0.5)
    obs.stop.set()
    judge_true10(label, "runs.wait", t_w, el, obs, status == "done" and value.state == "cancelled",
                 f"{status}: {getattr(value, 'state', None) if status == 'done' else describe(value)}")


def recycle(ctx: Ctx, name: str, pool: str) -> None:
    """Removes the drained worker and joins it again (a new machine ID): the way a completed drain is undone for the next case."""
    old = ctx.ids[name]
    ctx.api.call("DELETE", f"/v3/machines/{old}")
    R.wait_until("daemon stopped", lambda: R.mx(name, "test", "-S", "/run/nca/nca.sock")[0] != 0, 30, every=1)
    R.wait_until("daemon back", lambda: R.mx(name, "test", "-S", "/run/nca/nca.sock")[0] == 0, 90, every=2)
    rc, body, took = R.join(name, "m1", role="worker", labels={"pool": pool, "own": name})
    if rc:
        raise RuntimeError(f"rejoin of {name}: {str(body)[:150]}")
    R.wait_until("active", lambda: all(m["state"] == "active" for m in ctx.api.items("/v3/machines")), 60, every=2)
    ctx.ids = C.machine_ids(ctx.api)
    ctx.byid = {v: k for k, v in ctx.ids.items()}
    say(f"{name} removed and joined again: machine {old} -> {ctx.ids[name]} in {took:.1f} s (join)")


def true10_drain(ctx: Ctx, cl, n: int) -> None:
    label = f"P2 drain #{n}"
    machine = ctx.ids["m6"]
    run = cl.jobs.run("pf7-up-drn")
    wait_state(cl, run.id, ("running",))
    placed = [(ctx.byid.get(p.machine_id), p.state) for p in cl.machines.pods(machine)]
    obs = Observer(R.Api(R.ip("m1"), ctx.key), f"/v3/machines/{machine}/drain", lambda b: b.get("state") == "completed")
    obs.start()
    t_w = time.time()
    canceller(ctx, run.id, t_w + 6.7)
    started = time.monotonic()
    status, value, took = guarded(lambda: cl.machines.drain(machine, timeout="60s"))
    el = time.monotonic() - started
    time.sleep(0.5)
    obs.stop.set()
    judge_true10(label, "drain", t_w, el, obs, status == "done" and value is None,
                 f"{status}: {describe(value) if status == 'raised' else value!r}; the run attempt was on {placed}")
    after = cl.machines.get(machine)
    say(f"{label}: machine m6 is {after.state} after the drain; drain read {cl.machines.drain_status(machine)}")


def part_p2(ctx: Ctx) -> None:
    def dep_thread():
        cl = ctx.client()
        for n in (1, 2, 3):
            true10_dep(ctx, cl, n)

    def run_thread():
        cl = ctx.client("m1")
        cl.deploy(sleeping_job("pf7-up-run"))
        for n in (1, 2, 3):
            true10_run(ctx, cl, n)
        cl.jobs.remove("pf7-up-run")

    def drain_thread():
        cl = ctx.client("m2")
        cl.deploy(nca.Job("pf7-up-drn", image=IMG, command=["sh", "-c", "sleep 600"], requires={"own": "m6"}, stop_timeout="2s", **SMALL))
        for n in (1, 2, 3):
            true10_drain(ctx, cl, n)
            if n < 3:
                recycle(ctx, "m6", "spare")
        cl.jobs.remove("pf7-up-drn")

    threads = [threading.Thread(target=fn, name=fn.__name__) for fn in (dep_thread, run_thread, drain_thread)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


# ---- P3: the endpoint in use is paused ------------------------------------------------------------------------------------

def part_p3(ctx: Ctx) -> None:
    status_leader = ctx.api.get("/v3/cluster/status")
    leader = status_leader.get("leader_id")
    target = "m4"
    if leader == ctx.ids[target]:
        say(f"P3 not run: controller {target} is the leader")
        check("P3 the paused controller is not the leader", False, f"leader {leader}")
        return
    say(f"P3: leader is machine {leader} ({ctx.byid.get(leader)}); the endpoint of the three clients and the pause target is {target}")
    main = ctx.client("m2")
    dep_id, job_id, drn_id = "pf7-pz-dep", "pf7-pz-job", "pf7-pz-drn"
    main.deploy(never_ready_app(dep_id))
    main.deploy(sleeping_job(job_id))
    run = main.jobs.run(job_id)
    main.deploy(ignoring_app(drn_id)).wait_ready(timeout="90s")
    machine = [p for p in main.apps.pods(drn_id) if p.ready][0].machine_id
    machine_name = ctx.byid[machine]
    clients = [ctx.client(target) for _ in range(3)]  # handshakes done before the pause
    # the same deployment, reached through the endpoint that is paused: an unchanged redeploy waits for the generation that is current
    deployment = clients[0].deploy(never_ready_app(dep_id))
    container = R.ctr(target)
    results: dict = {}
    go = threading.Barrier(4)

    def waiter(kind, fn):
        go.wait()
        results[kind] = guarded(fn)

    threads = [
        threading.Thread(target=waiter, args=("wait_ready", lambda: deployment.wait_ready(timeout="20s"))),
        threading.Thread(target=waiter, args=("runs.wait", lambda: clients[1].jobs.runs.wait(run.id, timeout="20s"))),
        threading.Thread(target=waiter, args=("drain", lambda: clients[2].machines.drain(machine, timeout="20s"))),
    ]
    for thread in threads:
        thread.start()
    go.wait()
    t0 = time.monotonic()
    time.sleep(5.0)
    paused_at = time.monotonic() - t0
    subprocess.run(["docker", "pause", container], check=True, capture_output=True)
    say(f"P3: docker pause {container} at +{paused_at:.1f} s")
    try:
        for thread in threads:
            thread.join(WATCHDOG)
    finally:
        subprocess.run(["docker", "unpause", container], capture_output=True)
        say(f"P3: docker unpause {container} at +{time.monotonic() - t0:.1f} s")
    for kind in ("wait_ready", "runs.wait", "drain"):
        status, value, took = results.get(kind, ("missing", None, 0.0))
        if kind == "wait_ready":
            cls_ok = status == "raised" and type(value) is nca.DeploymentError and value.state == "timeout"
        else:
            cls_ok = status == "raised" and type(value) is nca.WaitTimeoutError
        check(f"P3 {kind} paused: exact class as in P1", cls_ok, describe(value) if status == "raised" else f"{status}: {value!r}")
        check(f"P3 {kind} paused: raised before 51 s", status == "raised" and took < 51.0, f"{took:.2f} s since the call (20 s timeout; the pause came at +{paused_at:.1f} s)")
        row(case="P3", wait=kind, status=status, cls=type(value).__name__ if status == "raised" else None, seconds=round(took, 3),
            described=describe(value) if status == "raised" else None)
    ok = R.wait_until("controller back", lambda: ctx.api.get("/v3/machines") and all(m["state"] == "active" for m in ctx.api.items("/v3/machines")), 120, every=3, log=say)
    state = main.machines.get(machine).state
    check("P3 after the unpause the drained machine is active again", state == "active", f"{machine_name}: {state}; all machines active: {bool(ok)}")
    for app in (dep_id, drn_id):
        main.apps.remove(app)
    finish_run(main, run.id)
    main.jobs.remove(job_id)


# ---- control: an SDK that ignores timeout ----------------------------------------------------------------------------------

def part_control(ctx: Ctx) -> None:
    """The same P1 case (``timeout="20s"``, one run) of each wait, on the SDK copy that ignores ``timeout``: each is expected to FAIL the P1
    checks because the wait is still running when the 120 s watchdog ends it."""
    def dep_thread():
        timeout_dep(ctx, ctx.client(), "20s", "20s", 1, "ctl")

    def run_thread():
        cl = ctx.client("m1")
        cl.deploy(sleeping_job("pf7-sleep"))
        timeout_run(ctx, cl, "pf7-sleep", "20s", "20s", 1)
        cl.jobs.remove("pf7-sleep")

    def drain_thread():
        timeout_drain(ctx, ctx.client("m2"), "20s", "20s", 1, "ctl")

    threads = [threading.Thread(target=fn, name=fn.__name__) for fn in (dep_thread, run_thread, drain_thread)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


def main() -> int:
    global OUT
    parser = argparse.ArgumentParser()
    parser.add_argument("out")
    parser.add_argument("--parts", default="P1,P2,P3")
    parser.add_argument("--n", type=int, default=5)
    parser.add_argument("--control", action="store_true")
    args = parser.parse_args()
    OUT = args.out
    os.makedirs(OUT, exist_ok=True)
    say(f"sdk {nca.__file__} python {sys.version.split()[0]} load {open('/proc/loadavg').read().split()[0]}")
    ctx = Ctx()
    say(f"machines {ctx.ids}")
    started = time.time()
    try:
        if args.control:
            part_control(ctx)
        else:
            for part, fn in (("P1", lambda: part_p1(ctx, args.n)), ("P2", lambda: part_p2(ctx)), ("P3", lambda: part_p3(ctx))):
                if part in args.parts.split(","):
                    say(f"== {part}")
                    fn()
    except Exception:  # noqa: BLE001
        say("EXCEPTION " + traceback.format_exc())
        FAILS.append("exception")
    say(f"load at the end {open('/proc/loadavg').read().split()[0]}; {time.time() - started:.0f} s")
    with open(os.path.join(OUT, "rows.jsonl"), "w") as handle:
        for item in ROWS:
            handle.write(json.dumps(item, default=str) + "\n")
    say(f"{'FAIL' if FAILS else 'PASS'}: {len(FAILS)} failures")
    sys.stdout.flush()
    os._exit(1 if FAILS else 0)  # a watchdog case leaves a thread in a wait


if __name__ == "__main__":
    main()
