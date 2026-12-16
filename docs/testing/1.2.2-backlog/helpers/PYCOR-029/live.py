"""PYCOR-029, the live part. Runs in the client container through `live client m2 python3 - < live.py` (NCA_ENDPOINT,
NCA_API_KEY and NCA_FIXTURE_IMAGE come from the fixture; the job image is the fixture's busybox ref with the name
pycor029-job:1, built by run.sh build and pushed to the same registry).

Prints one JSON line per observation. No key is printed; the job's own key is never visible here. Exit 0 when every expectation
holds (see EXPECTATIONS.txt, L1 and L2).
"""
import datetime
import json
import os
import sys
import threading
import time

from nabedra_container_apps import App, Cluster, Job, MachineScale
from nabedra_container_apps.errors import ContainerAppsError

FIELDS = ("id", "cursor", "type", "timestamp", "cluster_id", "app_id", "machine_id", "data", "job_id", "run_id")
failures = []


def emit(name, **data):
    print(json.dumps({"observation": name, **data}, default=str, sort_keys=True), flush=True)


def expect(name, condition, **data):
    emit(name, ok=bool(condition), **data)
    if not condition:
        failures.append(name)


def fields(event):
    return {n: (getattr(event, n).isoformat() if isinstance(getattr(event, n), datetime.datetime) else getattr(event, n)) for n in FIELDS}


def wait_for(predicate, seconds, step=1.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        value = predicate()
        if value:
            return value
        time.sleep(step)
    return predicate()


def terminal(run):
    return run.state in ("succeeded", "failed", "cancelled", "skipped")


def printed(cluster, run):
    """The PYCOR029 line of the run's first attempt, read through the API; the raw log is also scanned for key shapes."""
    with cluster.jobs.runs.logs(run.id, attempt=1) as logs:
        lines = [line.message for line in logs]
    shaped = [l for l in lines if "nca_v1." in l or "nca_tok_" in l or "ncaj_" in l]
    rows = [json.loads(l[len("PYCOR029 "):]) for l in lines if l.startswith("PYCOR029 ")]
    return rows, len(lines), len(shaped)


def main():
    image = os.environ["NCA_FIXTURE_IMAGE"].replace("busybox:stable", "pycor029-job:1")
    base = dict(image=image, command=["python", "/job.py"], reserved_cpu=0.1, reserved_memory="64Mi", timeout="2m")
    seen = {}
    lock = threading.Lock()
    emit("start", load=open("/proc/loadavg").read().strip() if os.path.exists("/proc/loadavg") else None, image=image)

    with Cluster.from_env() as cluster:
        cluster_id = cluster.status().id
        watch = cluster.watch(events=["app.created", "app.deleted", "capacity.needed"])

        def collect():
            for event in watch:
                with lock:
                    seen[event.id] = event

        threading.Thread(target=collect, daemon=True).start()
        time.sleep(1.0)

        # ---------------------------------------------------------------- L1: an ordinary event job
        ordinary = Job("pycor029-ord", on=["app.created", "app.deleted"], **base)
        dep = cluster.deploy(ordinary)
        emit("L1 deploy ordinary event job", action=dep.action, revision=dep.revision, on=list(ordinary.on))
        cluster.deploy(App("pycor029-app", image=os.environ["NCA_FIXTURE_IMAGE"], port=None, command=["sleep", "3600"], reserved_cpu=0.1, reserved_memory="32Mi"))
        wait_for(lambda: (lambda r: len(r) >= 1 and all(terminal(x) for x in r))(cluster.jobs.runs.list("pycor029-ord")), 240)
        cluster.apps.remove("pycor029-app")
        runs = wait_for(lambda: (lambda r: r if len(r) >= 2 and all(terminal(x) for x in r) else None)(cluster.jobs.runs.list("pycor029-ord")), 240)
        runs = runs or cluster.jobs.runs.list("pycor029-ord")
        emit("L1 runs found through jobs.runs.list", runs=[{"id": r.id, "trigger": r.trigger, "event_id": r.event_id, "state": r.state,
                                                            "attempt": r.attempt, "exit_code": r.exit_code} for r in runs])
        expect("L1: 2 runs, one per caused event, both succeeded with exit code 0",
               len(runs) == 2 and all(r.state == "succeeded" and r.exit_code == 0 for r in runs) and len({r.event_id for r in runs}) == 2)
        wait_for(lambda: all(r.event_id in seen for r in runs), 20)
        for run in runs:
            rows, n_lines, shaped = printed(cluster, run)
            watched = seen.get(run.event_id)
            expect(f"L1 run {run.id}: one PYCOR029 line, no key-shaped log line", len(rows) == 1 and shaped == 0, log_lines=n_lines, key_shaped=shaped)
            if len(rows) != 1 or watched is None:
                expect(f"L1 run {run.id}: watched event of id {run.event_id} found", watched is not None)
                continue
            row, want = rows[0], fields(watched)
            differing = [f for f in FIELDS if row["event"][f] != want[f]]
            expect(f"L1 run {run.id}: printed Event.from_env() equals the watched event {run.event_id} on all 10 fields, type {watched.type}",
                   not differing, differing=differing, printed={k: row["event"][k] for k in differing}, watched={k: want[k] for k in differing})
            emit(f"L1 run {run.id}: event fields", event_type=watched.type, app_id=watched.app_id, job_id=watched.job_id, run_id=watched.run_id,
                 wire_keys=row["event_wire_keys"], data_keys=sorted(watched.data))
            names = row["nca_env_names"]
            expect(f"L1 run {run.id}: pod has NCA_EVENT and no NCA_ENDPOINT, no NCA_API_KEY (names only)",
                   "NCA_EVENT" in names and "NCA_ENDPOINT" not in names and "NCA_API_KEY" not in names, names=names)
            err = row["cluster_from_env"]
            expect(f"L1 run {run.id}: Cluster.from_env() raises ValidationError naming NCA_ENDPOINT", err.get("error") == "ValidationError" and err.get("path") == "NCA_ENDPOINT", result=err)

        # ---------------------------------------------------------------- L2: an infrastructure responder for capacity.needed
        infra = Job("pycor029-infra", on=["capacity.needed"], infrastructure=True, **base)
        dep = cluster.deploy(infra, MachineScale(min=2, max=5))
        emit("L2 deploy responder and machine scale", action=dep.action, revision=dep.revision, on=list(infra.on), machine_scale={"min": 2, "max": 5},
             workers_before=sum(1 for m in cluster.machines.list() if m.role == "worker"))
        runs = wait_for(lambda: (lambda r: r if len(r) >= 1 and all(terminal(x) for x in r) else None)(cluster.jobs.runs.list("pycor029-infra")), 300)
        runs = runs or cluster.jobs.runs.list("pycor029-infra")
        emit("L2 runs found through jobs.runs.list", runs=[{"id": r.id, "trigger": r.trigger, "event_id": r.event_id, "state": r.state,
                                                            "attempt": r.attempt, "attempts": len(r.attempts), "exit_code": r.exit_code, "message": r.message} for r in runs])
        expect("L2: at least 1 run, every run succeeded with exit code 0", len(runs) >= 1 and all(r.state == "succeeded" and r.exit_code == 0 for r in runs))
        wait_for(lambda: all(r.event_id in seen for r in runs), 20)
        for run in runs:
            rows, n_lines, shaped = printed(cluster, run)
            watched = seen.get(run.event_id)
            expect(f"L2 run {run.id}: one PYCOR029 line, no key-shaped log line", len(rows) == 1 and shaped == 0, log_lines=n_lines, key_shaped=shaped)
            if len(rows) != 1 or watched is None:
                expect(f"L2 run {run.id}: watched event of id {run.event_id} found", watched is not None)
                continue
            row, want = rows[0], fields(watched)
            differing = [f for f in FIELDS if row["event"][f] != want[f]]
            expect(f"L2 run {run.id}: printed Event.from_env() equals the watched event {run.event_id} on all 10 fields, type {watched.type}",
                   not differing and watched.type == "capacity.needed", differing=differing, printed={k: row["event"][k] for k in differing}, watched={k: want[k] for k in differing})
            emit(f"L2 run {run.id}: event", data=watched.data, wire_keys=row["event_wire_keys"])
            names = row["nca_env_names"]
            expect(f"L2 run {run.id}: pod has NCA_EVENT, NCA_ENDPOINT and NCA_API_KEY (names only)",
                   all(n in names for n in ("NCA_EVENT", "NCA_ENDPOINT", "NCA_API_KEY")), names=names)
            expect(f"L2 run {run.id}: the printed cluster id equals the cluster's", row.get("status_id") == {"ok": cluster_id}, printed=row.get("status_id"), cluster=cluster_id)
            expect(f"L2 run {run.id}: the job's key works for reads of status, machines, resources",
                   row.get("machines", {}).get("ok") == len(cluster.machines.list()) and row.get("resources") == {"ok": "ClusterResources"}, machines=row.get("machines"), resources=row.get("resources"))
            expect(f"L2 run {run.id}: the key is refused (403 forbidden) outside its scope: apps.list, secrets.list",
                   all(row.get(k, {}).get("error") == "ForbiddenError" and row[k].get("status") == 403 for k in ("refused_apps_list", "refused_secrets_list")),
                   apps=row.get("refused_apps_list"), secrets=row.get("refused_secrets_list"))
            expect(f"L2 run {run.id}: Cluster.from_env() and Cluster(endpoint, api_key=key) agree on endpoint and cluster id",
                   row.get("twin", {}).get("endpoint_equal") is True and row["twin"].get("status_id") == {"ok": cluster_id}, twin=row.get("twin"), endpoint=row["cluster_from_env"].get("endpoint"))

        # ---------------------------------------------------------------- tidy up what this part made
        for step, call in (("remove responder", lambda: cluster.jobs.remove("pycor029-infra")), ("remove machine scale", cluster.machine_scale.remove),
                           ("remove ordinary job", lambda: cluster.jobs.remove("pycor029-ord"))):
            try:
                call()
                emit(step, done=True)
            except ContainerAppsError as error:
                emit(step, done=False, error=type(error).__name__, status=error.status, message=str(error)[:200])
        watch.close()
    emit("result", failures=failures, load=open("/proc/loadavg").read().strip() if os.path.exists("/proc/loadavg") else None)
    return 1 if failures else 0


sys.exit(main())
