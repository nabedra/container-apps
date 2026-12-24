#!/usr/bin/env python3
"""The 1.2.0 VNET-003 driver on the 1.2.6 AWS check fixture."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import gzip
import json
from pathlib import Path
import sys
import threading
import time
import traceback
from uuid import uuid4

from nabedra_container_apps import App, Cluster, Route


LEGACY_DRIVER = Path(__file__).resolve().parents[4] / "1.2.0/daemon/helpers/networking/VNET-003"
sys.path.insert(0, str(LEGACY_DRIVER))
from live import BACKEND, HOSTS, IMAGE, INGRESS, SUBNET, WORK, emit, fetch as legacy_fetch, machine


ROLLOUT_DEADLINE_S = 600
DEADLINE_ALLOWANCE_S = 30
CRITERIA = {
    1: "200 path requests and no third listener",
    2: "three continuous scale-three rollouts at 50 requests/s per ingress",
    3: "readiness withdrawal without restart and then liveness replacement",
    4: "bad rollout fails by the deadline, keeps old service and retains its revision",
    5: "per-backend request traces",
    6: "removing all healthy API backends causes request failures",
}


class ObservedFailure(Exception):
    pass


def require(condition, detail):
    if not condition:
        raise ObservedFailure(detail)


def begin(criterion):
    emit("criterion", number=criterion)


def passed(criterion):
    emit("result", number=criterion, outcome="PASS")


def wait(predicate, description, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.35)
    raise TimeoutError(f"timed out waiting for {description}")


def fetch(host, domain, path, scheduled=None):
    row = legacy_fetch(host, domain, path, scheduled)
    if not isinstance(row["response"], dict):
        row["response"] = {}
    return row


def correct(row, role, releases=None):
    data = row["response"]
    return (row["status"] == 200 and data.get("path") == row["path"] and data.get("role") == role
            and bool(data.get("backend")) and (releases is None or data.get("release") in releases))


@contextmanager
def stream(domain, path, rate, sink, phase):
    stopped = threading.Event()
    started = {host: threading.Event() for host in INGRESS}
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
                started[host].set()
                number += 1
            rows.extend(request.result() for request in requests)

    with ThreadPoolExecutor(max_workers=len(INGRESS)) as senders:
        futures = [senders.submit(run, host) for host in INGRESS]
        try:
            if not all(started[host].wait(5) for host in INGRESS):
                raise TimeoutError("both request senders did not start")
            yield rows
        finally:
            stopped.set()
            for future in futures:
                future.result()
            sink(phase, rows)


def positive(rows, releases, phase, rate=None):
    counts = Counter((row["ingress"], row["response"].get("release"),
                      row["response"].get("backend")) for row in rows
                     if correct(row, "api", releases))
    failures = [row for row in rows if not correct(row, "api", releases)]
    delays = {
        host: max(((row["start_ns"] - row["scheduled_ns"]) / 1e6
                   for row in rows if row["ingress"] == host), default=-1)
        for host in INGRESS
    }
    emit("positive sample", phase=phase, requests=len(rows), errors=len(failures),
         max_start_delay_ms={host: round(delay, 3) for host, delay in delays.items()},
         backend_replies=[(host, release, backend, count)
                          for (host, release, backend), count in sorted(counts.items())])
    require(not failures, f"{phase}: {len(failures)} of {len(rows)} requests failed")
    for host in INGRESS:
        samples = [row for row in rows if row["ingress"] == host]
        if not samples or (rate and delays[host] >= 1000 / rate):
            raise TimeoutError(f"{phase}: {host} did not sustain the scheduled request rate")
        require({row["response"].get("release") for row in samples} == releases,
                f"{phase}: {host} did not serve every expected release")


def runtime(app, pod):
    host = f"m{int(pod.machine_id)}"
    instance, slot, allocated = pod.id.split(":")
    assert instance == app
    rows = machine(host, "docker", "ps", "--filter", f"label=nca.alloc={app}/main/{slot}",
                   "--filter", f"label=nca.allocated_at={allocated}", "--format", "{{.ID}}")
    if not rows.strip():
        return None
    cid, = rows.splitlines()
    identity = machine(host, "docker", "inspect", "--format",
                       "{{.Config.Hostname}} {{.State.StartedAt}} {{.RestartCount}}", cid)
    backend, started, restarts = identity.split()
    return {"host": host, "container": cid, "backend": backend, "started": started,
            "restarts": int(restarts), "slot": pod.slot, "id": pod.id}


def api_containers(app):
    """Running workload containers, including any no longer listed by the API."""
    return {f"{host}/{line.split()[0]}"
            for host in HOSTS
            for line in machine(host, "docker", "ps",
                                "--filter", "label=nca.alloc",
                                "--format", '{{.ID}} {{.Label "nca.alloc"}}').splitlines()
            if line.split()[1].startswith(f"{app}/")}


def inject_marker(pod, marker):
    # Timestamp immediately after the marker is created, on the same host clock as fetch().
    return int(machine(pod["host"], "docker", "exec", pod["container"], "sh", "-ec",
                       'touch "$1"; date +%s%N', "inject", marker))


def probe_failed(pod, probe):
    # The backend prints JSON only for probes. Return a timestamp and status, never raw logs.
    raw = machine(pod["host"], "docker", "logs", "--tail", "100", pod["container"])
    for line in reversed(raw.splitlines()):
        if line.startswith('{"probe":'):
            data = json.loads(line)
            if data["probe"] == f"/health?probe={probe}" and data["status"] == 503:
                return {"backend": data["backend"], "status": data["status"],
                        "backend_ns": data["backend_ns"]}
    return None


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
    begin(1)
    paths = {"/": "root", "/about": "root", "/api": "api", "/api/v1/items": "api", "/apix": "root"}
    matrix = [fetch(host, domain, path) for host in INGRESS for path in paths for _ in range(20)]
    sink("path-matrix", matrix)
    successes = sum(correct(row, paths[row["path"]], {"0"}) for row in matrix)
    require(len(matrix) == successes == 200, f"path matrix: {successes} of 200 correct")
    unrelated = [fetch(host, f"other-{domain}", "/api") for host in INGRESS]
    sink("unmatched-domain", unrelated)
    require(all(row["status"] >= 400 and not row["response"].get("backend") for row in unrelated),
            "an unconfigured domain did not get an HTTP routing error from both ingresses")
    third = [fetch("m3", domain, "/api") for _ in range(20)]
    sink("non-ingress", third)
    refused = sum(row["status"] == 0 and row["error"] == "ConnectionRefusedError" for row in third)
    listener = bool(machine("m3", "ss", "-Hln", "sport", "=", ":80").strip())
    emit("path matrix", successful=successes, non_ingress_refused=refused, third_listener=listener)
    require(refused == 20 and not listener,
            f"third machine: {refused} of 20 connections refused, port 80 listener={listener}")
    passed(1)

    begin(2)

    for release in (1, 2, 3):
        warm, next_release = str(release - 1), str(release)
        phase = f"surge-{release}"
        previous_containers = api_containers(api.id)
        previous = {pod.generation for pod in cluster.apps.pods(api.id) if pod.ready}
        if len(previous_containers) != 3 or len(previous) != 1:
            raise TimeoutError(f"{phase}: expected three live API containers before deploy")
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
            # Deployment readiness alone might precede retirement of the old backends.
            def retired():
                running = api_containers(api.id)
                ready = [pod for pod in cluster.apps.pods(api.id) if pod.ready]
                generations = {pod.generation for pod in ready}
                return (len(running) == len(ready) == 3 and not (running & previous_containers)
                        and len(generations) == 1 and not (generations & previous))

            wait(retired, "three ready replacements and retirement of the previous containers")
            emit("surge retired", phase=phase)
            time.sleep(3)
        positive(traffic, {warm, next_release}, phase, rate=50)
    passed(2)

    begin(3)

    selected = next(pod for pod in cluster.apps.pods(api.id) if pod.ready)
    before = runtime(api.id, selected)
    if before is None:
        raise TimeoutError("selected ready API pod had no running container")
    with stream(domain, "/api", 10, sink, "probes") as traffic:
        time.sleep(2)
        failed_at = inject_marker(before, "/tmp/deny-ready")
        quiet_at = failed_at + int(20e9)
        time.sleep(max(0, (quiet_at - time.time_ns()) / 1e9) + 4)
        ready_failure = probe_failed(before, "ready")
        if not ready_failure or ready_failure["backend_ns"] < failed_at:
            raise TimeoutError("no readiness probe returned 503 after installing the fault")
        withdrawn = any(p.id == selected.id and not p.ready for p in cluster.apps.pods(api.id))
        emit("readiness sample", failed_at=failed_at, before=before, probe=ready_failure,
             withdrawn=withdrawn)
        require(withdrawn, "the selected replica still reports ready after the readiness window")
        require(runtime(api.id, selected) == before, "the readiness fault restarted the container")
        live_at = inject_marker(before, "/tmp/deny-live")
        live_failure = wait(lambda: probe_failed(before, "live"), "an HTTP 503 liveness probe", 30)
        require(live_failure["backend_ns"] >= live_at, "liveness failure preceded fault injection")

        def healthy_replacement():
            for pod in cluster.apps.pods(api.id):
                if pod.slot == selected.slot and pod.ready:
                    observed = runtime(api.id, pod)
                    if observed is not None and observed["started"] != before["started"]:
                        return observed
            return None

        after = wait(healthy_replacement, "healthy replacement after liveness failure", 95)
        emit("liveness replacement", failed_at=live_at, before=before, after=after,
             probe=live_failure)
        time.sleep(4)
    positive(traffic, {"3"}, "probes")
    require(any(row["response"]["backend"] == before["backend"] and row["start_ns"] < failed_at
                for row in traffic), "did not see the selected backend before the readiness fault")
    quiet = [row for row in traffic if quiet_at <= row["start_ns"] < live_at]
    quiet_counts = Counter(row["ingress"] for row in quiet)
    late = [row for row in quiet if row["response"]["backend"] == before["backend"]]
    emit("readiness quiet window", requests=dict(quiet_counts), late=len(late),
         start_ns=quiet_at, end_ns=live_at, affected_slot=selected.slot)
    if any(quiet_counts[host] < 35 for host in INGRESS):
        raise TimeoutError("too few requests to either ingress in the readiness quiet window")
    require(not late, f"{len(late)} new requests went to the withdrawn backend after 20 s")
    passed(3)

    begin(4)
    healthy = {pod.id: runtime(api.id, pod) for pod in cluster.apps.pods(api.id) if pod.ready}
    if len(healthy) != 3 or not all(healthy.values()):
        raise TimeoutError("the bad release needs three running healthy predecessors")
    with stream(domain, "/api", 5, sink, "bad-release") as traffic:
        time.sleep(2)
        started = time.monotonic()
        bad = cluster.deploy(declaration("api", "bad", 3))
        emit("unready release committed", revision=bad.revision, deployment=bad.id,
             previous_pods=sorted(healthy))
        state = None
        placed = {}
        probe = None
        while True:
            status = bad.status()
            observed = time.time_ns() / 1e9
            pods = cluster.apps.pods(api.id)
            new = [pod for pod in pods if pod.id not in healthy]
            placed.update((pod.id, pod.created_at.timestamp()) for pod in new)
            elapsed = observed - min(placed.values()) if placed else None
            if status.state != state:
                state = status.state
                emit("unready release state", state=state,
                     placement_elapsed_s=elapsed, deploy_elapsed_s=time.monotonic() - started)
            require(state not in {"ready", "superseded", "stopped"},
                    f"always-unready rollout became {state}")
            require({pod.id for pod in pods if pod.ready} == set(healthy),
                    "the ready fleet changed during the always-unready rollout")
            if probe is None:
                for pod in new:
                    if pod.addresses and (container := runtime(api.id, pod)):
                        probe = probe_failed(container, "ready")
                        if probe:
                            emit("bad readiness probe", pod=pod.id, **probe)
                            break
            if elapsed is None:
                if state == "failed" or time.monotonic() - started >= 180:
                    raise TimeoutError("did not observe placement of the always-unready revision")
            else:
                require(elapsed <= ROLLOUT_DEADLINE_S + DEADLINE_ALLOWANCE_S,
                        f"bad rollout missed placement deadline plus 30 s at {elapsed:.3f} s")
                if state == "failed":
                    break
            time.sleep(1)
        if probe is None:
            raise TimeoutError("no HTTP 503 readiness probe captured for the bad revision")
        require(cluster.apps.get(api.id).env.get("FIXTURE_RELEASE") == "bad",
                "bad declaration was replaced")
        history = cluster.apps.history(api.id, limit=1)
        require(len(history) == 1 and history[0].id == bad.revision,
                "bad revision is no longer the latest history entry")
        require({pod.id: runtime(api.id, pod) for pod in cluster.apps.pods(api.id) if pod.ready} == healthy,
                "old healthy runtime changed during the always-unready rollout")
        emit("unready release retained", revision=bad.revision, old_healthy=sorted(healthy),
             failed_pods=sorted(placed), placement_elapsed_s=round(elapsed, 3),
             deploy_elapsed_s=round(time.monotonic() - started, 3))
        time.sleep(3)
    positive(traffic, {"3"}, "bad-release")
    passed(4)

    begin(6)
    require(all(correct(fetch(host, domain, "/api"), "api", {"3"}) for host in INGRESS),
            "old API service stopped before control injection")
    cluster.apps.stop(api.id)
    emit("control stop requested")
    wait(lambda: cluster.apps.status(api.id).ready_pods == 0 and not api_containers(api.id),
         "all API containers stopped", timeout=90)
    emit("control backends removed", running=0)
    control = [fetch(host, domain, "/api") for host in INGRESS for _ in range(20)]
    sink("no-healthy-backend", control)
    failures = Counter(row["ingress"] for row in control if not 200 <= row["status"] < 300)
    emit("negative control", requests=len(control), api_failures=dict(failures))
    require(failures == {host: 20 for host in INGRESS},
            "an API request succeeded after all API containers were removed")
    require(all(correct(fetch(host, domain, "/"), "root", {"0"}) for host in INGRESS),
            "the independent root route did not confirm both ingresses stayed available")
    passed(6)


def main(output):
    prefix = f"vnet-route-{uuid4().hex[:6]}"
    emit("fixture", prefix=prefix, hosts=HOSTS,
         binary_sha256=(WORK / "candidate.sha256").read_text().split()[0])
    with (
        Cluster(f"https://{SUBNET}.12:7400", api_key=(WORK / "api_key").read_text().strip(), timeout="10s") as cluster,
        gzip.open(Path(output) / "requests.jsonl.gz", "wt") as file,
    ):
        def sink(phase, rows):
            for row in rows:
                file.write(json.dumps({"phase": phase, **row}, separators=(",", ":")) + "\n")
            file.flush()

        for host in HOSTS:
            machine("m2", "nca", "machine", "label", f"{int(host[1:]):016d}", f"{prefix}=yes")
        run(cluster, prefix, sink)


def observe(output):
    try:
        main(output)
    except ObservedFailure as error:
        emit("observation failed", detail=str(error))
        return 1
    except Exception as error:
        frame = traceback.extract_tb(error.__traceback__)[-1]
        detail = str(error) if type(error) is TimeoutError else type(error).__name__
        emit("observation incomplete", location=f"{Path(frame.filename).name}:{frame.lineno}",
             detail=detail)
        return 1
    return 0


def summarize(output, code):
    stages = []
    results = {}
    current = None
    with (output / "stages.jsonl").open() as file:
        for line in file:
            try:
                event = json.loads(line)
            except ValueError:
                print("CHECK stage trace could not be read completely")
                code = 1
                break
            stages.append(event)
            if event["event"] == "criterion":
                current = event["number"]
            elif event["event"] == "result":
                results[event["number"]] = event["outcome"]
            elif event["event"] == "observation failed":
                results[current] = "FAIL"

    # Evidence is checked from the closed gzip stream, separate from the live check.
    trace = output / "requests.jsonl.gz"
    phases = Counter()
    complete = True
    if trace.exists():
        try:
            with gzip.open(trace, "rt") as file:
                for line in file:
                    event = json.loads(line)
                    phases[event["phase"], event["ingress"]] += 1
                    if event["status"] == 200 and not event["response"].get("backend"):
                        complete = False
        except (OSError, EOFError, ValueError):
            complete = False
    expected = {"path-matrix", "unmatched-domain", "surge-1", "surge-2", "surge-3",
                "probes", "bad-release", "no-healthy-backend"}
    if complete and all(phases[phase, host] for phase in expected for host in INGRESS):
        results[5] = "PASS"
    for event in stages:
        if event["event"] not in {"criterion", "result"}:
            print(json.dumps(event))
    for number, name in CRITERIA.items():
        print(f"RESULT {results.get(number, 'NOT OBSERVED')} ({number}) {name}")
    return int(code != 0 or any(results.get(number) != "PASS" for number in CRITERIA))


if __name__ == "__main__":
    if len(sys.argv) == 2:
        raise SystemExit(observe(Path(sys.argv[1])))
    raise SystemExit(summarize(Path(sys.argv[1]), int(sys.argv[2])))
