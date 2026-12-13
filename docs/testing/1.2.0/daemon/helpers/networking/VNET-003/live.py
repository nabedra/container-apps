#!/usr/bin/env python3
"""Verify two-ingress routing, rolling availability and health gates on the local fixture."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import gzip
import http.client
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from uuid import uuid4

from nabedra_container_apps import App, Cluster, Route


FIXTURE = os.getenv("LIVE_PREFIX", "nca-v3check")
SUBNET = os.getenv("LIVE_SUBNET_PREFIX", "172.31.238")
WORK = Path(os.getenv("LIVE_WORK", f"/tmp/{FIXTURE}"))
HOSTS = ("m1", "m2", "m3")
INGRESS = ("m1", "m2")
IMAGE = f"{SUBNET}.29:5000/live/python:3.11"
BACKEND = Path(__file__).with_name("backend.py").read_text()


def emit(event, **details):
    print(json.dumps({"event": event, "time_ns": time.time_ns(), **details}), flush=True)


def machine(host, *words):
    return subprocess.run(
        ["docker", "exec", f"{FIXTURE}-{host}", *words],
        capture_output=True, check=True, text=True, timeout=30,
    ).stdout


def wait(predicate, description, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.35)
    raise AssertionError(f"timed out waiting for {description}")


def fetch(host, domain, path, scheduled=None):
    start = time.time_ns()
    connection = http.client.HTTPConnection(f"{SUBNET}.{10+int(host[1:])}", 80, timeout=2)
    try:
        connection.request("GET", path, headers={"Host": domain, "Connection": "close"})
        response = connection.getresponse()
        status = response.status
        encoded = response.read(2048)
        try:
            body = json.loads(encoded)
        except ValueError:
            body = {}
        error = None
    except (OSError, http.client.HTTPException) as exception:
        status, body, error = 0, {}, type(exception).__name__
    finally:
        connection.close()
    return {"ingress": host, "path": path, "scheduled_ns": scheduled, "start_ns": start,
            "end_ns": time.time_ns(), "status": status, "response": body, "error": error}


def correct(row, role, releases=None):
    data = row["response"]
    return (row["status"] == 200 and data.get("path") == row["path"] and data.get("role") == role
            and (releases is None or data.get("release") in releases))


@contextmanager
def stream(domain, path, rate, sink, phase):
    stopped = threading.Event()
    rows = []

    def run(host):
        requests = []
        with ThreadPoolExecutor(max_workers=24) as pool:
            start = time.monotonic()
            clock = time.time_ns()
            number = 0
            while not stopped.wait(max(0, start + number / rate - time.monotonic())):
                scheduled = clock + round(number * 1e9 / rate)
                requests.append(pool.submit(fetch, host, domain, path, scheduled))
                number += 1
            rows.extend(request.result() for request in requests)

    senders = [threading.Thread(target=run, args=(host,)) for host in INGRESS]
    for sender in senders:
        sender.start()
    try:
        yield rows
    finally:
        stopped.set()
        for sender in senders:
            sender.join(timeout=10)
            assert not sender.is_alive()
        sink(phase, rows)


def positive(rows, releases, phase):
    failures = [row for row in rows if not correct(row, "api", releases)]
    emit("positive sample", phase=phase, requests=len(rows), errors=len(failures), ingresses={
        host: {"requests": sum(row["ingress"] == host for row in rows),
               "releases": sorted({row["response"].get("release") for row in rows
                                   if row["ingress"] == host and correct(row, "api", releases)}),
               "max_start_delay_ms": round(max((row["start_ns"]-row["scheduled_ns"])/1e6 for row in rows
                                               if row["ingress"] == host), 3)}
        for host in INGRESS
    })
    assert not failures, failures[:5]


def runtime(app, pod):
    host = f"m{int(pod.machine_id)}"
    instance, slot, allocated = pod.id.split(":")
    assert instance == app
    rows = machine(host, "docker", "ps", "--filter", f"label=nca.alloc={app}/main/{slot}",
                   "--filter", f"label=nca.allocated_at={allocated}", "--format", "{{.ID}}")
    if not rows.strip():
        return None
    cid, = rows.splitlines()
    data, = json.loads(machine(host, "docker", "inspect", cid))
    return {"host": host, "container": cid, "backend": data["Config"]["Hostname"],
            "started": data["State"]["StartedAt"], "slot": pod.slot, "id": pod.id}


def run(cluster, prefix, sink):
    domain = f"{prefix}.invalid"

    def declaration(role, release, count):
        path = "/" if role == "root" else "/api"
        return App(f"{prefix}-{role}", image=IMAGE, health="/health", scale=count,
                   command=["python3", "/backend.py"], files={"/backend.py": BACKEND},
                   routes=[Route(domain, path=path, https=False)], requires={prefix: "yes"},
                   env={"FIXTURE_ROLE": role, "FIXTURE_RELEASE": release}, stop_timeout="1s",
                   reserved_cpu=0.15, reserved_memory="32Mi")

    root = declaration("root", "0", 1)
    api = declaration("api", "0", 3)
    initial = cluster.deploy(root, api)
    initial.wait_ready(timeout="120s")
    for host in INGRESS:
        wait(lambda: correct(fetch(host, domain, "/api"), "api", {"0"}), f"{host} ingress")
    paths = {"/": "root", "/about": "root", "/api": "api", "/api/v1/items": "api", "/apix": "root"}
    matrix = [fetch(host, domain, path) for host in INGRESS for path in paths for _ in range(20)]
    sink("path-matrix", matrix)
    assert len(matrix) == 200 and all(correct(row, paths[row["path"]], {"0"}) for row in matrix)
    third = [fetch("m3", domain, "/api") for _ in range(20)]
    sink("non-ingress", third)
    assert all(row["status"] == 0 and row["error"] == "ConnectionRefusedError" for row in third), third
    emit("path matrix", successful=len(matrix), non_ingress_refused=len(third))

    for release in (1, 2, 3):
        warm, next_release = str(release - 1), str(release)
        phase = f"surge-{release}"
        with stream(domain, "/api/v1/items", 50, sink, phase) as traffic:
            time.sleep(2)
            change = cluster.deploy(declaration("api", next_release, 3))
            emit("surge committed", phase=phase, revision=change.revision, deployment=change.id)
            confirmed = change.wait_ready(timeout="125s")
            emit("surge ready", phase=phase, state=confirmed.state,
                 pods=[pod.id for pod in cluster.apps.pods(api.id)])
            for host in INGRESS:
                wait(lambda: correct(fetch(host, domain, "/api"), "api", {next_release}),
                     f"{next_release} on {host} ingress")
            time.sleep(3)
        positive(traffic, {warm, next_release}, phase)
        for host in INGRESS:
            assert {row["response"]["release"] for row in traffic if row["ingress"] == host} == {warm, next_release}

    selected = next(pod for pod in cluster.apps.pods(api.id) if pod.ready)
    before = runtime(api.id, selected)
    assert before
    with stream(domain, "/api", 10, sink, "probes") as traffic:
        time.sleep(2)
        machine(before["host"], "docker", "exec", before["container"], "touch", "/tmp/deny-ready")
        failed_at = time.time_ns()
        wait(lambda: any(p.id == selected.id and not p.ready for p in cluster.apps.pods(api.id)),
             "one replica withdrawn for readiness")
        emit("readiness withdrawn", failed_at=failed_at, before=before)
        quiet_at = failed_at + int(20e9)
        time.sleep(max(0, (quiet_at - time.time_ns()) / 1e9) + 4)
        assert runtime(api.id, selected) == before
        machine(before["host"], "docker", "exec", before["container"], "touch", "/tmp/deny-live")
        live_at = time.time_ns()

        def healthy_replacement():
            for pod in cluster.apps.pods(api.id):
                if pod.slot == selected.slot and pod.ready:
                    observed = runtime(api.id, pod)
                    if observed is not None and observed != before:
                        return observed
            return None

        after = wait(healthy_replacement, "healthy replacement after liveness failure", 95)
        emit("liveness replacement", failed_at=live_at, before=before, after=after)
        time.sleep(4)
    positive(traffic, {"3"}, "probes")
    assert any(row["response"]["backend"] == before["backend"] and row["start_ns"] < failed_at for row in traffic)
    quiet = [row for row in traffic if quiet_at <= row["start_ns"] < live_at]
    assert len(quiet) >= 70 and all(row["response"]["backend"] != before["backend"] for row in quiet)
    emit("readiness quiet window", requests=len(quiet), affected_slot=selected.slot)

    healthy = {pod.id for pod in cluster.apps.pods(api.id) if pod.ready}
    with stream(domain, "/api", 5, sink, "bad-release") as traffic:
        time.sleep(2)
        started = time.monotonic()
        bad = cluster.deploy(declaration("api", "bad", 3))
        emit("unready release committed", revision=bad.revision, deployment=bad.id,
             previous_pods=sorted(healthy))
        states = []
        precondition = set()
        failure = None
        while time.monotonic() - started < 630:
            status = bad.status()
            if not states or status.state != states[-1]:
                states.append(status.state)
                emit("unready release state", state=status.state, message=status.message,
                     elapsed_s=round(time.monotonic() - started, 3))
            assert status.state != "ready", status
            pods = cluster.apps.pods(api.id)
            old = {pod.id for pod in pods if pod.ready}
            assert old == healthy, (old, healthy)
            precondition.update(pod.id for pod in pods if pod.id not in healthy and pod.addresses)
            if status.state == "failed":
                failure = status
                break
            time.sleep(1)
        assert failure is not None and precondition, (states, precondition)
        assert cluster.apps.get(api.id).env["FIXTURE_RELEASE"] == "bad"
        history = cluster.apps.history(api.id, limit=1)
        assert len(history) == 1 and history[0].id == bad.revision, history
        emit("unready release retained", revision=bad.revision, old_healthy=sorted(healthy),
             failed_pods=sorted(precondition), elapsed_s=round(time.monotonic() - started, 3))
        time.sleep(3)
    positive(traffic, {"3"}, "bad-release")

    cluster.apps.stop(api.id)
    wait(lambda: cluster.apps.status(api.id).ready_pods == 0, "all API backends withdrawn")
    for host in INGRESS:
        wait(lambda: not correct(fetch(host, domain, "/api"), "api"), f"control on {host}")
    control = [fetch(host, domain, "/api") for host in INGRESS for _ in range(20)]
    sink("no-healthy-backend", control)
    assert all(not correct(row, "api") for row in control)
    emit("negative control", requests=len(control), api_failures=len(control))


def main(output):
    prefix = f"vnet-route-{uuid4().hex[:6]}"
    emit("fixture", prefix=prefix, hosts=HOSTS,
         binary_sha256=(WORK / "candidate.sha256").read_text().split()[0])
    with (
        Cluster(f"https://{SUBNET}.12:7400", api_key=(WORK / "api_key").read_text().strip()) as cluster,
        gzip.open(Path(output) / "requests.jsonl.gz", "wt") as file,
    ):
        def sink(phase, rows):
            for row in rows:
                file.write(json.dumps({"phase": phase, **row}, separators=(",", ":")) + "\n")
            file.flush()

        try:
            for host in HOSTS:
                machine("m2", "nca", "machine", "label", f"{int(host[1:]):016d}", f"{prefix}=yes")
            run(cluster, prefix, sink)
        finally:
            for app in cluster.apps.list():
                if app.id.startswith(f"{prefix}-"):
                    cluster.apps.remove(app.id)
            for host in HOSTS:
                machine("m2", "nca", "machine", "label", f"{int(host[1:]):016d}", f"{prefix}-")


if __name__ == "__main__":
    main(sys.argv[1])
