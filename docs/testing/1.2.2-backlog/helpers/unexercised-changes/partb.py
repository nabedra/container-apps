#!/usr/bin/env python3
"""Part B, the SDK and daemon half: what PR #354 and PR #366 changed that no record exercised on a live cluster.

Run once against the cluster of cluster.sh, with the SDK of the clone, python3 (3.14):
    NCA_ENDPOINT=... NCA_API_KEY=... NCA_FIXTURE_IMAGE=... PYTHONPATH=sdk/python/src python3 partb.py --out DIR

Expectations, written before the run (from the two pull requests; every line is a pass condition):
 B2  For each of the 19 public calls that take a server-issued ID (run, machine, token, volume, request, pod, adopted
     volume), with "." and with ".." as that ID: `ValidationError` raised by the SDK, 0 connect events and 0 bytes sent
     (an audit hook on `socket.*` and a count of every `send`/`sendall`/`write` of an SSL socket and a socket). With "..."
     and with ".x" (still valid IDs) the call does go out: at least 1 send, and the cluster answers.
 B3  `jobs.remove(job, if_version=stale)` raises `ConflictError` whose message says `stale job version for <job>` and does not
     contain the word "cron"; the job is still there; the same call with the current version removes it. For contrast
     `apps.remove(app, if_version=stale)` says `stale app version for <app>`.
 B4  `machine_scale.remove(if_version=stale)` raises `ConflictError` and the MachineScale is still there;
     `machine_scale.remove(if_version=current)` removes it (`get` then raises `NotFoundError`).
 B5  `apps.remove(api)` while app `web` connects to it over tcp and over udp: `ConflictError` whose message is exactly
     `app "<api>" is still referenced by app "<web>"` (the app named once, no `connection`, no `grant:`); while only job
     `report` connects to it: `... is still referenced by job "<report>"`.
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import ssl
import sys
import threading
import time

import nabedra_container_apps as nca
from nabedra_container_apps import App, Cluster, Job, MachineScale
from nabedra_container_apps import errors as E

ENDPOINT = os.environ["NCA_ENDPOINT"]
KEY = os.environ["NCA_API_KEY"]
IMAGE = os.environ["NCA_FIXTURE_IMAGE"]
TAG = os.urandom(3).hex()
API, WEB, REP, JOB = (f"chk{TAG}-{n}" for n in ("api", "web", "report", "job"))
SMALL = {"reserved_cpu": 0.05, "reserved_memory": "32Mi"}

RESULTS: list[dict] = []
LOCK = threading.Lock()
EVENTS: list[str] = []   # socket.* audit events
SENDS = [0]              # calls of send, sendall, write on a socket or an SSL socket


def audit(event: str, args: tuple) -> None:
    if event.startswith("socket.") and event in ("socket.connect", "socket.getaddrinfo", "socket.__new__", "socket.bind", "socket.sendto"):
        with LOCK:
            EVENTS.append(event)


def count_sends() -> None:
    for cls in (ssl.SSLSocket, socket.socket):
        for name in ("send", "sendall", "write", "sendto"):
            original = getattr(cls, name, None)
            if original is None or not callable(original):
                continue

            def make(original=original):
                def wrapper(self, *a, **k):
                    if self.family in (socket.AF_INET, socket.AF_INET6):
                        with LOCK:
                            SENDS[0] += 1
                    return original(self, *a, **k)
                return wrapper
            setattr(cls, name, make())


def window(function, *args, **kwargs):
    """Calls function; returns (what it raised or None, result, connect/lookup events, sends) of the window."""
    with LOCK:
        e0, s0 = len(EVENTS), SENDS[0]
    error = result = None
    try:
        result = function(*args, **kwargs)
    except BaseException as caught:  # noqa: BLE001
        error = caught
    with LOCK:
        events, sends = len(EVENTS) - e0, SENDS[0] - s0
    return error, result, events, sends


def say(line: str) -> None:
    print(line, flush=True)


def record(check: str, what: str, expected: str, observed: str, ok: bool) -> None:
    RESULTS.append({"check": check, "what": what, "expected": expected, "observed": observed, "ok": ok})
    say(f"{'OK  ' if ok else 'FAIL'} {check}: {what} | expected: {expected} | observed: {observed}")


def short(error: BaseException | None) -> str:
    if error is None:
        return "no error"
    return f"{type(error).__name__}: {str(error)[:300]}".replace(KEY, "<key>")


def until(function, seconds: float, what: str, every: float = 1.0):
    end = time.monotonic() + seconds
    while True:
        value = function()
        if value:
            return value
        if time.monotonic() >= end:
            raise AssertionError(f"timed out waiting for {what}")
        time.sleep(every)


def b2(c: Cluster) -> None:
    c.status()  # a connection is open and idle: a refused call must still send nothing on it
    volume = nca.Volume("data", type="local", size="1Gi") if hasattr(nca, "Volume") else None
    calls = [
        ("jobs.runs.get", lambda i: c.jobs.runs.get(i)),
        ("jobs.runs.cancel", lambda i: c.jobs.runs.cancel(i)),
        ("jobs.runs.wait", lambda i: c.jobs.runs.wait(i, timeout="1s")),
        ("jobs.runs.logs", lambda i: c.jobs.runs.logs(i)),
        ("machines.get", lambda i: c.machines.get(i)),
        ("machines.drain_status", lambda i: c.machines.drain_status(i)),
        ("machines.metrics", lambda i: c.machines.metrics(i)),
        ("machines.pods", lambda i: c.machines.pods(i)),
        ("machines.label", lambda i: c.machines.label(i, {"a": "b"})),
        ("machines.drain", lambda i: c.machines.drain(i, timeout="1s")),
        ("machines.remove", lambda i: c.machines.remove(i)),
        ("tokens.revoke", lambda i: c.tokens.revoke(i)),
        ("volumes.get", lambda i: c.volumes.get(i)),
        ("volumes.remove", lambda i: c.volumes.remove(i)),
        ("volumes.done", lambda i: c.volumes.done(i)),
        ("volumes.failed", lambda i: c.volumes.failed(i, "x")),
        ("apps.logs(pod_id=)", lambda i: c.apps.logs("nonexistent-app", pod_id=i)),
        ("apps.metrics_push(pod_id=)", lambda i: c.apps.metrics_push("nonexistent-app", "m", 1.0, pod_id=i)),
        ("deploy(adopt=)", lambda i: c.deploy(App("chk-adopt", image=IMAGE, **SMALL), dry_run=True, adopt=[i])),
    ]
    bad = []
    for name, call in calls:
        for bad_id in (".", ".."):
            error, _result, events, sends = window(call, bad_id)
            ok = type(error) is E.ValidationError and events == 0 and sends == 0
            if not ok:
                bad.append(f"{name}({bad_id!r}): {short(error)}, events {events}, sends {sends}")
            say(f"  {'ok' if ok else 'BAD'} {name}({bad_id!r}) -> {short(error)[:150]} events={events} sends={sends}")
    record("B2", f"{len(calls)} calls, ids '.' and '..' ({len(calls) * 2} calls)", "ValidationError, 0 connect events, 0 sends in each",
           "all as expected" if not bad else "; ".join(bad)[:900], not bad)
    wrong = []
    went_out = 0
    for name, call in calls:
        for good in ("...", ".x"):
            error, _result, events, sends = window(call, good)
            if type(error) is E.ValidationError and sends == 0:
                wrong.append(f"{name}({good!r}) refused by the SDK: {short(error)}")
            else:
                went_out += 1
                say(f"  out {name}({good!r}) -> {short(error)[:150]} sends={sends}")
    record("B2b", f"the same {len(calls)} calls with '...' and '.x' (valid IDs)", "not refused by the SDK: at least 1 send, an answer of the cluster",
           f"{went_out} of {len(calls) * 2} went out" + ("" if not wrong else "; refused: " + "; ".join(wrong)[:700]), not wrong)
    error, _r, _e, _s = window(c.deploy, App("chk-adopt", image=IMAGE, **SMALL), dry_run=True, adopt=["."])
    say(f"  adopt path: {short(error)}")


def message_of(error: BaseException) -> str:
    return str(error)


def b3(c: Cluster) -> None:
    c.deploy(Job(JOB, image=IMAGE, command=["true"], **SMALL)).wait_ready(timeout="3m")
    current = until(lambda: c.jobs.get(JOB).version, 60, "the job")
    error, _r, _e, _s = window(c.jobs.remove, JOB, if_version=current + 1000)
    text = message_of(error) if error else ""
    still = JOB in [j.id for j in c.jobs.list()]
    record("B3", f"jobs.remove({JOB!r}, if_version={current + 1000}) (current {current})", f"ConflictError, 'stale job version for {JOB}', no 'cron'; job still there",
           f"{short(error)}; job still listed: {still}",
           isinstance(error, E.ConflictError) and f"stale job version for {JOB}" in text and "cron" not in text.lower() and still)
    error2, _r, _e, _s = window(c.jobs.remove, JOB, if_version=current)
    gone = JOB not in [j.id for j in c.jobs.list()]
    record("B3b", f"jobs.remove({JOB!r}, if_version={current}) (the current version)", "no error, the job is gone", f"{short(error2)}; job gone: {gone}", error2 is None and gone)


def b5(c: Cluster) -> None:
    api = App(API, image=IMAGE, port=8080, command=["httpd", "-f", "-p", "8080", "-h", "/tmp"], **SMALL)
    web = App(WEB, image=IMAGE, port=None, command=["sh", "-c", "sleep 3600"], connects_to=[API, f"{API}/udp"], **SMALL)
    c.deploy(api, web).wait_ready(timeout="3m")
    version = c.apps.get(API).version
    error, _r, _e, _s = window(c.apps.remove, API, if_version=version + 1000)
    text = message_of(error) if error else ""
    record("B3c", f"apps.remove({API!r}, if_version={version + 1000}) (current {version}), for contrast", f"ConflictError, 'stale app version for {API}'", short(error),
           isinstance(error, E.ConflictError) and f"stale app version for {API}" in text)
    error, _r, _e, _s = window(c.apps.remove, API)
    text = message_of(error) if error else ""
    want = f'app "{API}" is still referenced by app "{WEB}"'
    record("B5", f"apps.remove({API!r}) while app {WEB!r} connects to it over tcp and udp", f"ConflictError containing exactly: {want}; no 'connection', no 'grant:', {WEB} named once",
           short(error),
           isinstance(error, E.ConflictError) and want in text and "connection" not in text and "grant:" not in text and text.count(f'"{WEB}"') == 1)
    c.apps.remove(WEB)
    until(lambda: WEB not in [a.id for a in c.apps.list()], 60, "web removed")
    rep = Job(REP, image=IMAGE, command=["true"], connects_to=[API], **SMALL)
    c.deploy(rep).wait_ready(timeout="3m")
    error, _r, _e, _s = window(c.apps.remove, API)
    text = message_of(error) if error else ""
    want = f'app "{API}" is still referenced by job "{REP}"'
    record("B5b", f"apps.remove({API!r}) while job {REP!r} connects to it", f"ConflictError containing exactly: {want}; no 'connection', no 'grant:'", short(error),
           isinstance(error, E.ConflictError) and want in text and "connection" not in text and "grant:" not in text)


def b4(c: Cluster) -> None:
    c.deploy(MachineScale(min=0, max=4))
    scale = until(lambda: _scale(c), 60, "the machine scale")
    version = scale.version
    error, _r, _e, _s = window(c.machine_scale.remove, if_version=version + 1000)
    still = _scale(c) is not None
    record("B4", f"machine_scale.remove(if_version={version + 1000}) (current {version})", "ConflictError; the MachineScale is still there", f"{short(error)}; still there: {still}",
           isinstance(error, E.ConflictError) and still)
    error2, _r, _e, _s = window(c.machine_scale.remove, if_version=version)
    gone = _scale(c) is None
    record("B4b", f"machine_scale.remove(if_version={version}) (the current version)", "no error, get() raises NotFoundError", f"{short(error2)}; gone: {gone}", error2 is None and gone)


def _scale(c: Cluster):
    try:
        return c.machine_scale.get()
    except E.NotFoundError:
        return None


def cleanup(c: Cluster) -> None:
    for call in (lambda: c.apps.remove(WEB), lambda: c.jobs.remove(REP), lambda: c.jobs.remove(JOB), lambda: c.apps.remove(API), c.machine_scale.remove):
        try:
            call()
        except Exception as error:  # noqa: BLE001
            say(f"cleanup: {short(error)}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    sys.addaudithook(audit)
    count_sends()
    say(f"python {sys.version.split()[0]}  package {os.path.realpath(nca.__file__)}  version {nca.__version__}  tag {TAG}  load {open('/proc/loadavg').read().split()[:3]}")
    with Cluster(ENDPOINT, api_key=KEY, timeout="30s") as c:
        before = {"apps": len(c.apps.list()), "jobs": len(c.jobs.list()), "revision": c.status().revision}
        try:
            for step in (b2, b3, b5, b4):
                try:
                    step(c)
                except BaseException as error:  # noqa: BLE001
                    record(step.__name__.upper(), "the step itself", "completes", f"harness stopped: {short(error)}", False)
        finally:
            cleanup(c)
        after = {"apps": len(c.apps.list()), "jobs": len(c.jobs.list()), "scale": _scale(c) is not None}
        say(f"cluster before {before}, after {after}")
    json.dump({"tag": TAG, "results": RESULTS, "before": before, "after": after}, open(os.path.join(args.out, "partb.json"), "w"), indent=1)
    failed = [r for r in RESULTS if not r["ok"]]
    say(f"SUMMARY {len(RESULTS) - len(failed)} of {len(RESULTS)} as expected")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
