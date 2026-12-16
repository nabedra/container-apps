#!/usr/bin/env python3
"""PYFT-007, scripted part: what the three waits of the Python SDK do on an endpoint that answers as scripted.

The three waits of the 1.2.2 SDK (found by inspecting the signature of every public method for ``timeout``): ``Deployment.wait_ready``,
``jobs.runs.wait`` (the record's ``crons.runs.wait``) and ``machines.drain``. No other public method takes a ``timeout`` or ``wait``
argument (``Cluster(timeout=)`` is the timeout of one request, not a wait). Reading: README.md of the backlog, "How a 1.1 record is read":
``TimeoutError`` is ``WaitTimeoutError`` for a run or a drain wait and ``DeploymentError`` with ``state == "timeout"`` for a deployment
wait; ``crons.runs`` is ``jobs.runs``.

EXPECTATIONS (written before the first run, not changed after)
  A. An answer that waiting cannot change ends the wait at once, not at the deadline. For each of the 3 waits, with ``timeout="60s"``, each
     of the 4 answers ``401 unauthenticated`` -> ``AuthenticationError``, ``403 forbidden`` -> ``ForbiddenError``, ``404 not_found`` ->
     ``NotFoundError``, ``400 invalid`` -> ``ValidationError`` (exact class, ``code`` equal to the wire code), at the first poll and
     again at a later poll (after 2 polls that answered "not done"; for the drain also as the answer of the ``:drain`` request itself) raises
     within 8 s of the call (a drain polls every 2 s, so its later poll is at 4 s), and the number of requests the endpoint saw does not grow
     afterwards (checked 2.5 s after the raise).
  B. A terminal deployment outcome ends ``wait_ready`` at once: states ``failed``, ``superseded``, ``stopped`` raise exactly
     ``DeploymentError`` with ``.state`` equal to the state and the deployment id in the message, at the first poll and after 2 polls, within
     8 s; state ``ready`` returns the status. A run in state ``succeeded``, ``failed``, ``cancelled`` or ``skipped`` returns the run (no
     exception) within 8 s. A drain ``completed`` returns; ``failed`` with reason ``timeout`` raises exactly ``WaitTimeoutError`` and with reason
     ``unsafe`` or ``cancelled`` exactly ``ConflictError``, within 8 s.
  C. A ``timeout`` given as ``"20s"``, ``20``, ``20.0`` or ``timedelta(seconds=20)`` is honoured alike: on an endpoint where the condition
     never holds, ``wait_ready`` and ``runs.wait`` raise exactly ``DeploymentError`` (``state == "timeout"``) or ``WaitTimeoutError``
     after at least 20 s and before 51 s, 4 of 4 forms each, and the message names what is not done: the deployment id and its rollout state
     (``rolling_out``), or the run id and its state (``running``). ``drain`` sends ``{"timeout": 20000}`` for all 4 forms; when the daemon
     reports ``failed`` with reason ``timeout`` at 20 s the drain raises exactly ``WaitTimeoutError`` after at least 20 s and before 51 s;
     when the daemon never reports (an endpoint that answers ``running`` for ever) it raises exactly ``WaitTimeoutError`` after at least
     20 s and before 51 s (the SDK's own bound is the timeout plus 30 s), 4 of 4 forms each. The drain's message holds the machine id and
     one word of its status (``active``, ``draining`` or ``running``).
  D. ``timeout=None`` waits longer than 60 s without raising: on an endpoint that answers "not done" for 65 s and then "done", each of the 3
     waits returns normally after at least 65 s and before 72 s (no exception).
  E. (second attempt, written before the run) The message of a ``wait_ready`` that times out, as the fixed SDK documents it, with
     ``timeout="5s"``: exactly ``DeploymentError`` with ``state == "timeout"``, raised after at least 5 s and before 35 s (the timeout plus
     30 s), and the message equal to
       ``deployment d-1 was not ready within 5s; its last state is rolling_out: pulling image`` when the last status read said
       ``rolling_out`` with the message ``pulling image``;
       ``deployment d-1 was not ready within 5s; its last state is pending`` when it said ``pending`` with no message;
       ``deployment d-1 was not ready within 5s; its state could not be read`` when no status read ever got an answer (the endpoint
       answers ``503 unavailable`` to every one).
     C's message check (the deployment id and ``rolling_out``) is unchanged.

Run: ``python3 scripted.py OUT_DIR [--parts A,B,C,D,E]``. ``NCA_SDK_SRC`` names the SDK tree to test (default: this clone's). Exit 0 when every
expectation holds. Standard library only; no cluster.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
from endpoint import Endpoint, error, ok, use_sdk  # noqa: E402

nca = use_sdk()
errors = nca.errors if hasattr(nca, "errors") else __import__("nabedra_container_apps.errors", fromlist=["x"])

LOCK = threading.Lock()
FAILS: list[str] = []
LINES: list[str] = []


def say(text: str) -> None:
    with LOCK:
        LINES.append(text)
        print(text, flush=True)


def check(name: str, cond: bool, detail: str = "") -> bool:
    say(("PASS " if cond else "FAIL ") + name + (f": {detail}" if detail else ""))
    if not cond:
        with LOCK:
            FAILS.append(name)
    return cond


MACHINE = "0000000000000003"
DEPLOYMENT = {"id": "d-1", "kind": "app", "resource_id": "web", "app_id": "web", "revision": 4, "action": "created", "changes": []}


def dep_status(state, message=None):
    return {"deployment_id": "d-1", "revision": 4, "state": state, "apps": [], "message": message}


def run_wire(state, rid="run-1"):
    done = state in ("succeeded", "failed", "cancelled", "skipped")
    return {"id": rid, "job_id": "job", "trigger": "manual", "job_incarnation": 1, "image": "busybox", "event_id": None,
            "scheduled_at": None, "attempts": [], "reason": None, "revision": 3, "attempt": 1, "state": state,
            "created_at": 1700000000000, "started_at": 1700000001000 if state != "pending" else None,
            "finished_at": 1700000009000 if done else None, "exit_code": 0 if state == "succeeded" else None,
            "message": None, "usage": None}


def drain_wire(state, reason=None, message=None):
    return {"machine_id": MACHINE, "state": state, "deadline": 1700000600000, "message": message, "reason": reason}


WAITS = ("wait_ready", "runs.wait", "drain")
CODES = {"unauthenticated": (401, "AuthenticationError"), "forbidden": (403, "ForbiddenError"),
         "not_found": (404, "NotFoundError"), "invalid": (400, "ValidationError")}


def new_endpoint() -> Endpoint:
    ep = Endpoint(names=["cluster.example.com"])
    ep.start()
    ep.on("POST", "/v3/deploy", ok(DEPLOYMENT))
    return ep


def call(cluster, which: str, timeout, rid: str = "run-1"):
    """Run the wait; returns (result, exception, seconds)."""
    started = time.monotonic()
    try:
        if which == "wait_ready":
            deployment = cluster.deploy(nca.App("web", image="busybox"))
            started = time.monotonic()
            result = deployment.wait_ready(timeout=timeout)
        elif which == "runs.wait":
            result = cluster.jobs.runs.wait(rid, timeout=timeout)
        else:
            result = cluster.machines.drain(MACHINE, timeout=timeout)
        return result, None, time.monotonic() - started
    except BaseException as exc:  # noqa: BLE001 - the check judges what is raised
        return None, exc, time.monotonic() - started


def script(ep: Endpoint, which: str, answers: list, post=None) -> None:
    """The poll answers of one wait; ``answers`` are scripted replies, the last repeats."""
    if which == "wait_ready":
        ep.on("GET", "/v3/deployments/d-1", *answers)
    elif which == "runs.wait":
        ep.on("GET", "/v3/runs/run-1", *answers)
    else:
        ep.on("POST", f"/v3/machines/{MACHINE}:drain", *(post or [ok(drain_wire("running"), status=202)]))
        ep.on("GET", f"/v3/machines/{MACHINE}/drain", *answers)


def pending_answer(which: str, n_extra=0):
    if which == "wait_ready":
        return ok(dep_status("rolling_out"))
    if which == "runs.wait":
        return ok(run_wire("running"))
    return ok(drain_wire("running"))


def polls(ep: Endpoint, which: str) -> int:
    if which == "wait_ready":
        return sum(1 for r in ep.log if r.path == "/v3/deployments/d-1")
    if which == "runs.wait":
        return sum(1 for r in ep.log if r.path == "/v3/runs/run-1")
    return sum(1 for r in ep.log if r.path.startswith(f"/v3/machines/{MACHINE}"))


# ---- A and B -----------------------------------------------------------------------------------------------------

def part_ab() -> None:
    cases = []
    for which in WAITS:
        for code, (status, cls) in CODES.items():
            for when in ("first", "later"):
                cases.append(("A", which, code, when))
            if which == "drain":
                cases.append(("A", which, code, "request"))
        for state in ("failed", "superseded", "stopped"):
            if which == "wait_ready":
                for when in ("first", "later"):
                    cases.append(("B", which, state, when))
        if which == "wait_ready":
            cases.append(("B", which, "ready", "first"))
            cases.append(("B", which, "ready", "later"))
        if which == "runs.wait":
            for state in ("succeeded", "failed", "cancelled", "skipped"):
                for when in ("first", "later"):
                    cases.append(("B", which, state, when))
        if which == "drain":
            for what in ("completed", "failed-timeout", "failed-unsafe", "failed-cancelled"):
                for when in ("first", "later"):
                    cases.append(("B", which, what, when))

    def one(case):
        part, which, what, when = case
        ep = new_endpoint()
        try:
            pend = pending_answer(which)
            lead = [] if when in ("first", "request") else [pend, pend]
            post = None
            if part == "A":
                status, cls = CODES[what]
                final = error(status, what, f"scripted {what}")
                if when == "request":
                    post = [final]
                    answers = [pend]
                else:
                    answers = lead + [final]
            else:
                if which == "wait_ready":
                    final = ok(dep_status(what, "scripted outcome" if what != "ready" else None))
                elif which == "runs.wait":
                    final = ok(run_wire(what))
                else:
                    final = {"completed": ok(drain_wire("completed")),
                             "failed-timeout": ok(drain_wire("failed", "timeout", "timed out")),
                             "failed-unsafe": ok(drain_wire("failed", "unsafe", "evacuation is unsafe")),
                             "failed-cancelled": ok(drain_wire("failed", "cancelled", "cancelled"))}[what]
                answers = lead + [final]
            script(ep, which, answers, post)
            with nca.Cluster(ep.url, api_key=ep.api_key) as cluster:
                result, exc, took = call(cluster, which, "60s")
            n_after = polls(ep, which)
            time.sleep(2.5)
            n_late = polls(ep, which)
            return case, result, exc, took, n_after, n_late
        finally:
            ep.stop()

    with ThreadPoolExecutor(max_workers=24) as pool:
        results = list(pool.map(one, cases))
    for case, result, exc, took, n_after, n_late in results:
        part, which, what, when = case
        name = f"{part} {which} {what} ({when})"
        quick = took < 8.0
        grew = n_late != n_after
        if part == "A":
            status, cls = CODES[what]
            ok_class = exc is not None and type(exc).__name__ == cls and getattr(exc, "code", None) == what
            check(name, ok_class and quick and not grew,
                  f"raised {type(exc).__name__ if exc else 'nothing'} code={getattr(exc, 'code', None)} after {took:.2f} s, requests {n_after} then {n_late}")
        elif which == "wait_ready":
            if what == "ready":
                check(name, exc is None and getattr(result, "state", None) == "ready" and quick,
                      f"returned state={getattr(result, 'state', None)} after {took:.2f} s, raised {type(exc).__name__ if exc else None}")
            else:
                good = (exc is not None and type(exc) is nca.DeploymentError and exc.state == what
                        and "d-1" in exc.message and quick and not grew)
                check(name, good, f"raised {type(exc).__name__ if exc else None} state={getattr(exc, 'state', None)} "
                                  f"message={getattr(exc, 'message', None)!r} after {took:.2f} s, requests {n_after} then {n_late}")
        elif which == "runs.wait":
            good = exc is None and getattr(result, "state", None) == what and quick
            check(name, good, f"returned state={getattr(result, 'state', None)} after {took:.2f} s, raised {type(exc).__name__ if exc else None}")
        else:
            if what == "completed":
                good = exc is None and quick
            elif what == "failed-timeout":
                good = exc is not None and type(exc) is nca.WaitTimeoutError and quick
            else:
                good = exc is not None and type(exc) is nca.ConflictError and quick
            check(name, good, f"raised {type(exc).__name__ if exc else None} {getattr(exc, 'message', None)!r} after {took:.2f} s")


# ---- C -----------------------------------------------------------------------------------------------------------

FORMS = [("20s", "20s"), ("20", 20), ("20.0", 20.0), ("timedelta", datetime.timedelta(seconds=20))]


def part_c() -> None:
    cases = [(which, label, value, mode) for which in ("wait_ready", "runs.wait") for label, value in FORMS for mode in ("silent",)]
    cases += [("drain", label, value, mode) for label, value in FORMS for mode in ("daemon-reports", "daemon-silent")]

    def one(case):
        which, label, value, mode = case
        ep = new_endpoint()
        try:
            if which == "drain" and mode == "daemon-reports":
                t0 = time.time()
                # the daemon enforces the deadline it was sent: running until 20 s after the :drain request, then failed/timeout
                def get(request):
                    start = next((r.at for r in ep.log if r.method == "POST" and r.path.endswith(":drain")), t0)
                    if request.at - start >= 20.0:
                        return ok(drain_wire("failed", "timeout", "timed out"))
                    return ok(drain_wire("running"))
                script(ep, which, [get])
            else:
                script(ep, which, [pending_answer(which)])
            with nca.Cluster(ep.url, api_key=ep.api_key) as cluster:
                result, exc, took = call(cluster, which, value)
            sent = [json.loads(r.body) for r in ep.log if r.method == "POST" and r.path.endswith(":drain")]
            return case, result, exc, took, sent
        finally:
            ep.stop()

    with ThreadPoolExecutor(max_workers=24) as pool:
        results = list(pool.map(one, cases))
    for case, result, exc, took, sent in results:
        which, label, value, mode = case
        name = f"C {which} {mode} timeout={label}"
        window = 20.0 <= took < 51.0
        message = getattr(exc, "message", "") or ""
        if which == "wait_ready":
            cls_ok = type(exc) is nca.DeploymentError and exc.state == "timeout"
            msg_ok = "d-1" in message and "rolling_out" in message
        elif which == "runs.wait":
            cls_ok = type(exc) is nca.WaitTimeoutError
            msg_ok = "run-1" in message and "running" in message
        else:
            cls_ok = type(exc) is nca.WaitTimeoutError and sent == [{"timeout": 20000}]
            msg_ok = MACHINE in message and any(word in message for word in ("active", "draining", "running"))
        check(name + " class and window", cls_ok and window,
              f"raised {type(exc).__name__ if exc else None} state={getattr(exc, 'state', None)} after {took:.2f} s, sent {sent}")
        check(name + " message", msg_ok, f"{message!r}")


# ---- D -----------------------------------------------------------------------------------------------------------

def part_d() -> None:
    def one(which):
        ep = new_endpoint()
        try:
            first = {}

            def answer(request):
                first.setdefault("t", request.at)
                late = request.at - first["t"] >= 65.0
                if which == "wait_ready":
                    return ok(dep_status("ready" if late else "rolling_out"))
                if which == "runs.wait":
                    return ok(run_wire("succeeded" if late else "running"))
                return ok(drain_wire("completed" if late else "running"))
            script(ep, which, [answer])
            with nca.Cluster(ep.url, api_key=ep.api_key) as cluster:
                result, exc, took = call(cluster, which, None)
            return which, result, exc, took, polls(ep, which)
        finally:
            ep.stop()

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(one, WAITS))
    for which, result, exc, took, n in results:
        check(f"D {which} timeout=None", exc is None and 65.0 <= took < 72.0,
              f"returned {type(result).__name__} after {took:.2f} s, raised {type(exc).__name__ if exc else None}, {n} requests")


# ---- E -----------------------------------------------------------------------------------------------------------

def part_e() -> None:
    cases = [
        ("rolling_out with a message", [ok(dep_status("rolling_out", "pulling image"))],
         "deployment d-1 was not ready within 5s; its last state is rolling_out: pulling image"),
        ("pending without a message", [ok(dep_status("pending"))], "deployment d-1 was not ready within 5s; its last state is pending"),
        ("no status answer ever", [error(503, "unavailable", "scripted")], "deployment d-1 was not ready within 5s; its state could not be read"),
    ]

    def one(case):
        label, answers, want = case
        ep = new_endpoint()
        try:
            script(ep, "wait_ready", answers)
            with nca.Cluster(ep.url, api_key=ep.api_key) as cluster:
                result, exc, took = call(cluster, "wait_ready", "5s")
            return case, result, exc, took
        finally:
            ep.stop()

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(one, cases))
    for (label, answers, want), result, exc, took in results:
        message = getattr(exc, "message", None)
        cls_ok = type(exc) is nca.DeploymentError and exc.state == "timeout"
        check(f"E {label}: exact class and window 5 <= t < 35", cls_ok and 5.0 <= took < 35.0,
              f"raised {type(exc).__name__ if exc else None} state={getattr(exc, 'state', None)} after {took:.2f} s")
        check(f"E {label}: message", message == want, f"{message!r}; expected {want!r}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("out")
    parser.add_argument("--parts", default="A,B,C,D,E")
    args = parser.parse_args()
    os.makedirs(args.out, exist_ok=True)
    say(f"sdk {nca.__file__} python {sys.version.split()[0]} load {open('/proc/loadavg').read().split()[0]}")
    parts = set(args.parts.split(","))
    started = time.time()
    threads = []
    if parts & {"A", "B"}:
        part_ab()
    # C and D together: they are timed and independent
    for name, fn in (("C", part_c), ("D", part_d), ("E", part_e)):
        if name in parts:
            thread = threading.Thread(target=fn)
            thread.start()
            threads.append(thread)
    for thread in threads:
        thread.join()
    say(f"load at the end {open('/proc/loadavg').read().split()[0]}; {time.time() - started:.0f} s")
    with open(os.path.join(args.out, "scripted.log"), "w") as handle:
        handle.write("\n".join(sorted(LINES, key=lambda s: (s[:4] != "FAIL", s))) + "\n")
    say(f"{'FAIL' if FAILS else 'PASS'}: {len(FAILS)} failures of {sum(1 for s in LINES if s[:4] in ('PASS', 'FAIL'))} checks")
    return 1 if FAILS else 0


if __name__ == "__main__":
    raise SystemExit(main())
