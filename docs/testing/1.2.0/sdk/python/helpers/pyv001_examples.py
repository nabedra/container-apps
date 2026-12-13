#!/usr/bin/env python3
"""Exercise the quick-start deployment, reviewed job and runtime examples locally."""

import argparse
import json
import os
from pathlib import Path

from nabedra_container_apps import App, Cluster, Job, NotFoundError, Route


def emit(example, **details):
    print(json.dumps({"example": example, **details}, sort_keys=True), flush=True)


def run(cluster, image):
    web_id, report_id, worker_id = "pyv001-web", "pyv001-report", "pyv001-worker"
    server = [
        "sh", "-ec",
        'mkdir -p /tmp/site; echo fixture > /tmp/site/index.html; exec httpd -f -p "$PORT" -h /tmp/site',
    ]
    web = App(web_id, image=image, command=server, port=80,
              routes=[Route("web.pyv001.test", https="internal")])
    report = Job(report_id, image=image, command=["echo", "finished"])
    worker = App(worker_id, image=image, command=["sleep", "300"], port=None, scale=3,
                 reserved_cpu=0.5, max_cpu=2, reserved_memory="512Mi", max_memory="1Gi",
                 max_runtime="2h", stop_timeout="5m")
    try:
        initial = cluster.deploy(web)
        initial.wait_ready(timeout="75s")
        pod, = cluster.apps.pods(web_id)
        assert pod.state == "ready" and pod.reserved_cpu == pod.max_cpu == 0.25
        emit("root quick start", pod_state=pod.state, slot=pod.slot,
             reserved_cpu=pod.reserved_cpu, max_cpu=pod.max_cpu)

        preview = cluster.deploy(web, report, dry_run=True)
        assert report_id in {change.resource_id for change in preview.changes}
        deployment = cluster.deploy(preview)
        deployment.wait_ready(timeout="75s")
        run = cluster.jobs.run(report_id)
        result = cluster.jobs.runs.wait(run.id, timeout="60s")
        log_lines = [entry.message for entry in cluster.jobs.runs.logs(run.id)]
        assert result.state == "succeeded" and any("finished" in line for line in log_lines)
        emit("SDK reviewed deploy and manual job", state=result.state, log_lines=log_lines)

        cluster.deploy(worker).wait_ready(timeout="75s")
        cluster.apps.set_max_runtime(worker_id, "3h")
        active = cluster.apps.status(worker_id)
        assert active.expires_at and active.started_at
        assert (active.expires_at - active.started_at).total_seconds() == 3 * 3600
        cluster.apps.set_max_runtime(worker_id, None)
        cleared = cluster.apps.status(worker_id)
        assert cleared.started_at == active.started_at and cleared.expires_at is None
        emit("SDK runtime override", started_at=active.started_at.isoformat(),
             expires_at=active.expires_at.isoformat(), cleared=True)
    finally:
        for action, identity in ((cluster.jobs.remove, report_id), (cluster.apps.remove, worker_id),
                                 (cluster.apps.remove, web_id)):
            try:
                action(identity)
            except NotFoundError:
                continue


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--key-file", required=True, type=Path)
    parser.add_argument("--image", required=True)
    args = parser.parse_args()
    os.environ["NCA_ENDPOINT"] = args.endpoint
    os.environ["NCA_API_KEY"] = args.key_file.read_text().strip()
    with Cluster.from_env() as cluster:
        run(cluster, args.image)


if __name__ == "__main__":
    main()
