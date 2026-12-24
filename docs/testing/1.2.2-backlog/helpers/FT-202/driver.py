#!/usr/bin/env python3
"""FT-202 driver. Runs in the fixture's client container (SDK, no Docker).

Deploys every app at v1, then each app's v2, polls each app once a second (deployment status and
`apps.pods`), sends one request a second through each app's route, waits for each deployment with
`wait_ready`, then redeploys a working version and, on `p-b`, runs `apps.rollback` after one more
failing deploy. Writes one JSON object per line to stdout; `analyze.py` judges it.
"""

import argparse
import dataclasses
import hashlib
import http.client
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from nabedra_container_apps import App, Cluster, DeploymentError, Route, UnavailableError

OUT = threading.Lock()
STOP = threading.Event()


def emit(kind, **fields):
    line = json.dumps({"k": kind, "t": round(time.time(), 3), **fields}, separators=(",", ":"), default=str)
    with OUT:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


def api(what, call):
    """A 503 that names no leader means an election: send again for up to 30 s, and count it."""
    start = time.time()
    while True:
        try:
            return call()
        except UnavailableError as error:
            if "leader" in str(error) and time.time() - start < 30:
                emit("retry", what=what, error=str(error))
                time.sleep(1)
                continue
            raise


class Case:
    def __init__(self, name, v2, **v2_extra):
        self.name = name
        self.domain = f"{name}.ft202.test"
        self.v2 = v2
        self.v2_extra = v2_extra
        self.dep = None

    def app(self, image, **extra):
        fields = dict(
            image=image, scale=3, reserved_cpu=0.02, max_cpu=0.5, reserved_memory="16Mi", max_memory="64Mi",
            health="/cgi-bin/health", routes=[Route(self.domain, https=False)],
        )
        fields.update(extra)
        return App(self.name, **fields)


def poll(case):
    client = Cluster.from_env()
    last = None
    start = time.time()
    tick = 0
    while not STOP.is_set():
        dep = case.dep
        try:
            mine = dataclasses.replace(dep, _transport=client._transport)
            status = api("status", mine.status)
            pods = api("pods", lambda: client.apps.pods(case.name))
            app = status.apps[0] if status.apps else None
            row = [
                dep.id, status.state, status.message,
                [app.desired_pods, app.ready_pods, app.running_pods, app.pending_pods] if app else None,
                sorted([p.id, p.generation, p.ready, p.state, str(p.machine_id or "")[-2:], p.message,
                        round(p.created_at.timestamp(), 3) if p.machine_id else None] for p in pods),
            ]
            if row == last:
                emit("p", a=case.name, same=1)
            else:
                emit("p", a=case.name, dep=row[0], state=row[1], message=row[2], counts=row[3], pods=row[4])
                last = row
        except Exception as error:  # reported and counted by the analysis
            emit("error", a=case.name, where="poll", error=f"{type(error).__name__}: {error}")
        tick += 1
        delay = start + tick - time.time()
        if delay > 0:
            STOP.wait(delay)
        else:
            tick = int(time.time() - start)


def one_request(case, address):
    sent = time.time()
    try:
        connection = http.client.HTTPConnection(address, 80, timeout=10)
        connection.request("GET", "/", headers={"Host": case.domain, "Connection": "close"})
        answer = connection.getresponse()
        body = answer.read(200).decode(errors="replace").strip()[:40]
        code = answer.status
        connection.close()
    except Exception as error:
        code, body = 0, type(error).__name__
    emit("r", a=case.name, s=round(sent, 3), code=code, b=body, m=address.rsplit(".", 1)[1])


def requests(case, ingress):
    pool = ThreadPoolExecutor(max_workers=12)
    start = time.time()
    tick = 0
    while not STOP.is_set():
        pool.submit(one_request, case, ingress[tick % len(ingress)])
        tick += 1
        STOP.wait(max(0.0, start + tick - time.time()))
    pool.shutdown(wait=True)


def wait(case, dep, phase, limit, done=None, result=None):
    def run():
        client = Cluster.from_env()
        mine = dataclasses.replace(dep, _transport=client._transport)
        try:
            status = mine.wait_ready(timeout=limit)
            emit("wait", a=case.name, phase=phase, dep=dep.id, raised=None, state=status.state)
            outcome = status.state
        except DeploymentError as error:
            emit("wait", a=case.name, phase=phase, dep=dep.id, raised="DeploymentError", state=error.state, error=str(error))
            outcome = error.state
        except Exception as error:
            emit("wait", a=case.name, phase=phase, dep=dep.id, raised=type(error).__name__, state=None, error=str(error))
            outcome = None
        if result is not None:
            result.append(outcome)

    thread = threading.Thread(target=run, daemon=True, name=f"wait-{case.name}-{phase}")
    thread.start()
    return thread


def deploy(client, case, image, phase, **extra):
    sent = time.time()
    dep = api("deploy", lambda: client.deploy(case.app(image, **extra)))
    emit("deploy", a=case.name, phase=phase, sent=round(sent, 3), returned=round(time.time(), 3), dep=dep.id,
         revision=dep.revision, action=dep.action, image=image)
    case.dep = dep
    return dep, sent


def snapshot(client, case, when):
    history = api("history", lambda: client.apps.history(case.name))
    app = api("get", lambda: client.apps.get(case.name))
    status = api("app status", lambda: client.apps.status(case.name))
    emit("snapshot", a=case.name, when=when, image=str(app.image), state=status.state, generation=status.generation,
         revision=status.revision, history=[[r.id, r.spec.get("image")] for r in history])
    return history


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--registry", required=True)
    parser.add_argument("--ingress", required=True, help="addresses of the ingress machines, comma separated")
    parser.add_argument("--only", default="p-a,p-b,p-c,p-d,p-e,l-a,l-b,l-c,crash,room")
    parser.add_argument("--period", type=float, default=720)
    parser.add_argument("--fix", type=int, default=1)
    args = parser.parse_args()

    repo = f"{args.registry}/live/ft202"
    missing = f"{repo}@sha256:{hashlib.sha256(b'ft202 has no manifest').hexdigest()}"
    good = f"{repo}:good"
    cases = {
        c.name: c
        for c in [
            Case("p-a", f"{repo}:never"), Case("p-b", f"{repo}:exit1"), Case("p-c", missing),
            Case("p-d", f"{repo}:at-d"), Case("p-e", f"{repo}:at-e"), Case("l-a", missing),
            Case("l-b", f"{repo}:exit1"), Case("l-c", f"{repo}:never"), Case("crash", f"{repo}:flap"),
            Case("room", good, reserved_cpu=1.9, max_cpu=1.9),
        ]
    }
    cases = [cases[name] for name in args.only.split(",")]
    ingress = args.ingress.split(",")
    client = Cluster.from_env()
    emit("start", only=[c.name for c in cases], period=args.period, missing=missing, good=good, repo=repo)
    emit("machines", machines=[repr(m.resources) for m in api("machines", client.machines.list)])

    # v1: one batch, every app behind its route.
    base = api("deploy v1", lambda: client.deploy(*[c.app(f"{repo}:v1") for c in cases]))
    base.wait_ready(timeout="5m")
    for case in cases:
        case.dep = client.deploy(case.app(f"{repo}:v1"))  # unchanged: a receipt per app
        emit("deploy", a=case.name, phase="v1", sent=round(time.time(), 3), dep=case.dep.id,
             revision=case.dep.revision, action=case.dep.action, image=f"{repo}:v1")
    deadline = time.time() + 120
    waiting = list(cases)
    while waiting and time.time() < deadline:
        for case in list(waiting):
            try:
                connection = http.client.HTTPConnection(ingress[0], 80, timeout=5)
                connection.request("GET", "/", headers={"Host": case.domain})
                answer = connection.getresponse()
                if answer.status == 200 and answer.read().decode().strip() == "v1":
                    waiting.remove(case)
            except OSError:
                pass
        time.sleep(1)
    emit("routes", unanswered=[c.name for c in waiting])

    threads = []
    for case in cases:
        for target, extra in ((poll, ()), (requests, (ingress,))):
            thread = threading.Thread(target=target, args=(case, *extra), daemon=True)
            thread.start()
            threads.append(thread)
    time.sleep(30)
    for case in cases:
        snapshot(client, case, "before")

    # v2: one deploy per app.
    sends = {}
    v2_waits = {}
    for case in cases:
        try:
            dep, sent = deploy(client, case, case.v2, "v2", **case.v2_extra)
        except Exception as error:
            emit("error", a=case.name, where="deploy v2", error=f"{type(error).__name__}: {error}")
            continue
        sends[case.name] = sent
        v2_waits[case.name] = wait(case, dep, "v2", "40m")

    end = max(sends.values()) + args.period
    time.sleep(max(0.0, end - time.time()))
    for case in cases:
        snapshot(client, case, "period_end")

    fixes = []
    if args.fix:
        fixed = {}
        for case in cases:
            if case.name == "p-d":
                continue
            dep, _ = deploy(client, case, good, "fix")
            fixed[case.name] = wait(case, dep, "fix", "5m")
        for name, thread in fixed.items():
            thread.join(310)
        for case in cases:
            if case.name != "p-d":
                snapshot(client, case, "fixed")

        # The specification's other way out of a failure: apps.rollback after one more failed deploy.
        for case in cases:
            if case.name != "p-b":
                continue
            history = snapshot(client, case, "before_second_failure")
            keep = history[0].id
            dep, _ = deploy(client, case, f"{repo}:exit1", "again")
            outcome = []
            wait(case, dep, "again", "12m", result=outcome).join(730)
            snapshot(client, case, "failed_again")
            sent = time.time()
            back = api("rollback", lambda: client.apps.rollback(case.name, keep))
            emit("deploy", a=case.name, phase="rollback", sent=round(sent, 3), returned=round(time.time(), 3),
                 dep=back.id, revision=back.revision, action=back.action, to=keep)
            case.dep = back
            wait(case, back, "rollback", "5m").join(310)
            snapshot(client, case, "rolled_back")
        fixes = list(fixed)

    if "p-d" in v2_waits:
        v2_waits["p-d"].join(2400)
    time.sleep(20)
    for case in cases:
        snapshot(client, case, "end")
    STOP.set()
    for thread in threads:
        thread.join(30)
    emit("end", fixed=fixes)


if __name__ == "__main__":
    main()
