#!/usr/bin/env python3
"""Verify the public v3 SDK against an enrolled live.sh fixture."""
from __future__ import annotations

import json
import os
import sys
import time
import traceback
from dataclasses import asdict
from datetime import timedelta
from uuid import uuid4

from nabedra_container_apps import App, Cluster, Job
from nabedra_container_apps.errors import ConflictError, NotFoundError


def emit(check, **data):
    print(json.dumps({"check": check, **data}, default=str, sort_keys=True), flush=True)


def wait_for(predicate, seconds=30):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.5)
    raise AssertionError(f"condition did not hold within {seconds}s")


def read_cluster(cluster):
    status = cluster.status()
    assert status.machine_count == 4 and len(status.voter_ids) == 3 and status.quorum_available
    resources = cluster.resources()
    assert resources.capacity.cpu >= resources.allocatable.cpu > 0
    assert abs(resources.allocated.cpu + resources.available.cpu - resources.allocatable.cpu) < 1e-6
    emit("cluster and resource reads", status=asdict(status), resources=asdict(resources))


def lifecycle(cluster, app):
    try:
        cluster.apps.get(app.id)
    except NotFoundError:
        pass
    else:
        raise AssertionError("smoke requires a fresh app ID")
    start_rev = cluster.status().revision
    review = cluster.deploy(app, dry_run=True)
    assert cluster.status().revision == start_rev
    assert len(review.changes) == 1 and review.changes[0].resource_id == app.id
    commit = cluster.deploy(review)
    assert commit.revision == start_rev + 1 and commit.action == "created"
    assert commit.wait_ready(timeout="90s").state == "ready"
    assert cluster.apps.get(app.id) == app
    status = cluster.apps.status(app.id)
    pod, = cluster.apps.pods(app.id)
    assert pod.ready and status.max_runtime == "4m" and status.started_at
    assert status.expires_at == status.started_at + timedelta(minutes=4)
    assert (pod.reserved_cpu, pod.max_cpu, pod.reserved_memory, pod.max_memory) == (
        0.1, 0.2, 32 * 2**20, 64 * 2**20,
    )
    with cluster.apps.logs(app.id) as logs:
        lines = list(logs)
    assert any(line.message == "v3-app-started" for line in lines), lines
    emit("reviewed deploy and portless readiness", revision=commit.revision, deployment=commit.id,
         pins=review.resolved_images, slot=pod.slot, pod=pod.id, state=asdict(status))

    cluster.apps.set_max_runtime(app.id, "5m")
    extended = cluster.apps.status(app.id)
    assert extended.started_at == status.started_at
    assert extended.expires_at == status.started_at + timedelta(minutes=5)

    cluster.apps.set_max_runtime(app.id, None)
    cleared = cluster.apps.status(app.id)
    assert cleared.started_at == status.started_at
    assert cleared.max_runtime is None and cleared.expires_at is None
    repeat = cluster.deploy(app)
    assert repeat.action == "unchanged" and repeat.revision == commit.revision
    after_repeat = cluster.apps.status(app.id)
    assert after_repeat.started_at == status.started_at
    assert after_repeat.generation == status.generation and after_repeat.expires_at is None
    assert [item.id for item in cluster.apps.pods(app.id)] == [pod.id]
    assert cluster.apps.get(app.id).max_runtime == "4m"
    emit("runtime extension, explicit null, no-op redeploy", extended=asdict(extended),
         cleared=asdict(cleared), after_repeat=asdict(after_repeat))

    cluster.apps.set_max_runtime(app.id, "1s")

    def stopped():
        value = cluster.apps.status(app.id)
        return value if value.stopped and value.running_pods == 0 else None

    expired = wait_for(stopped)
    assert expired.reason == "max_runtime"
    try:
        cluster.apps.set_max_runtime(app.id, "10m")
    except ConflictError:
        pass
    else:
        raise AssertionError("runtime override accepted after expiry")
    cluster.apps.start(app.id)

    def new_activation():
        value = cluster.apps.status(app.id)
        return value if value.started_at and value.ready_pods == 1 else None

    restarted = wait_for(new_activation, 90)
    assert restarted.started_at > status.started_at
    assert restarted.max_runtime == "4m"
    assert restarted.expires_at == restarted.started_at + timedelta(minutes=4)
    emit("runtime expiry and explicit activation", expired=asdict(expired), restarted=asdict(restarted))


def job_declaration(cluster, job):
    assert cluster.jobs.get(job.id) == job
    assert [item for item in cluster.jobs.list() if item.id == job.id] == [job]
    emit("job declaration reads", job=job.id)


def manual_job(cluster, job):
    run = cluster.jobs.run(job.id)
    done = cluster.jobs.runs.wait(run.id, timeout="90s")
    assert done.state == "succeeded" and done.exit_code == 0, done
    assert run.id == done.id and done.attempt == len(done.attempts) == 1
    assert done.job_incarnation is not None, done
    assert done.image and "@sha256:" in done.image, done
    assert cluster.jobs.runs.get(run.id) == done
    assert [item.id for item in cluster.jobs.runs.list(job.id)] == [run.id]
    with cluster.jobs.runs.logs(run.id, attempt=1) as logs:
        assert any(line.message == "v3-job-done" for line in logs)
    emit("manual job, attempt, and logs", run=asdict(done))


def main():
    image = os.environ["NCA_FIXTURE_IMAGE"]
    prefix = f"smoke-{uuid4().hex[:8]}"
    app = App(
        f"{prefix}-app", image=image, port=None, max_runtime="4m",
        reserved_cpu=0.1, max_cpu=0.2, reserved_memory="32Mi", max_memory="64Mi",
        stop_timeout="1s",
        command=["sh", "-ec", "test -z \"${PORT+x}\"; echo v3-app-started; exec sleep 600"],
    )
    job = Job(f"{prefix}-job", image=image, command=["sh", "-ec", "echo v3-job-done"],
              reserved_cpu=0.1, reserved_memory="32Mi")

    failures = 0
    with Cluster.from_env() as cluster:
        checks = [(read_cluster, ()), (lifecycle, (app,))]
        try:
            assert cluster.deploy(job).action == "created"
            checks.extend([(job_declaration, (job,)), (manual_job, (job,))])
        except Exception:
            traceback.print_exc()
            failures += 1
        for check, args in checks:
            try:
                check(cluster, *args)
            except Exception:
                traceback.print_exc()
                failures += 1
        for collection, name in [(cluster.apps, app.id), (cluster.jobs, job.id)]:
            try:
                collection.remove(name)
            except NotFoundError:
                pass
            except Exception:
                traceback.print_exc()
                failures += 1
    return bool(failures)


if __name__ == "__main__":
    sys.exit(main())
