"""Verify the migrated v3 endpoint using the original API key, then make one new app and run."""
from dataclasses import asdict
import json
import os

from nabedra_container_apps import App, Cluster, Job


def emit(step, **values):
    print(json.dumps({"step": step, **values}, sort_keys=True, default=str), flush=True)


legacy_ids = set(os.environ["VMIG_LEGACY_IDS"].split(","))
legacy_head = int(os.environ["VMIG_EVENT_HEAD"])


def verify_no_replay(runs, new_run=None):
    observed = {run.id: run for run in runs}
    assert legacy_ids <= set(observed), "legacy history is incomplete"
    if new_run:
        assert new_run in observed
    fresh_events = []
    for run_id, run in observed.items():
        if run_id not in legacy_ids and run_id != new_run:
            assert run.event_id is not None and run.event_id > legacy_head, run
            fresh_events.append(run.event_id)
    return fresh_events


with Cluster.from_env() as cluster:
    status = cluster.status()
    assert status.machine_count == 4 and len(status.voter_ids) == 3 and status.quorum_available
    app = cluster.apps.get("local")
    local = cluster.apps.status("local")
    stopped = cluster.apps.status("stopped")
    assert app.max_runtime is None and local.max_runtime is None and local.ready_pods == 1
    assert stopped.stopped and stopped.running_pods == 0
    assert app.volumes["/data"].type == "local"
    assert list(app.connects_to) == ["stopped"] and list(cluster.apps.get("stopped").connects_to) == ["local"]
    emit("original key and migrated apps", status=asdict(status), local=asdict(local), stopped=asdict(stopped))
    runs = cluster.jobs.runs.list()
    fresh_events = verify_no_replay(runs)
    emit("existing run inventory via v3", runs=[(r.id, r.job_id, r.state) for r in runs],
         legacy_event_head=legacy_head, fresh_events=fresh_events)

    image = os.environ["NCA_FIXTURE_IMAGE"]
    app = App("upgrade-canary", image=image, port=None, reserved_cpu=0.02, reserved_memory="16Mi",
              command=["sh", "-ec", "exec sleep 300"])
    job = Job("upgrade-job", image=image, reserved_cpu=0.02, reserved_memory="16Mi",
              command=["sh", "-ec", "echo migrated-job-ok"])
    deployment = cluster.deploy(cluster.deploy(app, job, dry_run=True))
    assert deployment.action == "created"
    assert deployment.wait_ready(timeout="90s").state == "ready"
    pod, = cluster.apps.pods("upgrade-canary")
    assert pod.ready and "@sha256:" in pod.image
    emit("new canary ready", deployment=deployment.id, pod=pod.id, pin=pod.image)
    triggered = cluster.jobs.run(job.id)
    run = cluster.jobs.runs.wait(triggered.id, timeout="90s")
    assert run.state == "succeeded" and run.exit_code == 0 and run.attempt == 1
    with cluster.jobs.runs.logs(run.id, attempt=1) as lines:
        assert any(line.message == "migrated-job-ok" for line in lines)
    fresh_events = verify_no_replay(cluster.jobs.runs.list(), run.id)
    emit("new job ran once, no legacy trigger replay", run=asdict(run), fresh_events=fresh_events)
