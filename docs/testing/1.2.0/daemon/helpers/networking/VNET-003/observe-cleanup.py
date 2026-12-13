#!/usr/bin/env python3
"""Verify deployed revision retention and removal controls during a live run's cleanup."""

import gzip
import json
from pathlib import Path
import sys
import time

from nabedra_container_apps import Cluster
from nabedra_container_apps.errors import NotFoundError

from live import INGRESS, SUBNET, WORK, correct, emit, fetch


def main(output, prefix, deployment, revision):
    domain = f"{prefix}.invalid"
    app = f"{prefix}-api"
    end = time.monotonic() + 420
    with (
        Cluster(f"https://{SUBNET}.12:7400", api_key=(WORK / "api_key").read_text().strip()) as cluster,
        gzip.open(Path(output) / "retention-control.jsonl.gz", "wt") as trace,
    ):
        active = 0
        retired_since = None
        states = set()
        while time.monotonic() < end:
            sample = {"time_ns": time.time_ns()}
            status = cluster._transport.request("GET", f"/v3/deployments/{deployment}")
            state = status["state"]
            if state not in states:
                emit("deployment state observed", state=state, message=status.get("message"))
                states.add(state)
            try:
                declaration = cluster.apps.get(app)
                latest, = cluster.apps.history(app, limit=1)
                assert latest.id == revision
                assert declaration.env["FIXTURE_RELEASE"] == "bad"
                sample["retained_revision"] = latest.id
                active += 1
            except NotFoundError:
                sample["retained_revision"] = None
                retired_since = time.monotonic()
            sample["state"] = state
            sample["requests"] = [fetch(host, domain, "/api") for host in INGRESS]
            trace.write(json.dumps(sample, separators=(",", ":")) + "\n")
            trace.flush()
            if retired_since is not None:
                break
            time.sleep(.2)
        stages = (Path(output) / "stages.jsonl").read_text().splitlines()
        retired_failure = any(
            row.get("event") == "unready release state" and row.get("state") == "failed"
            for line in stages if line.startswith("{") and (row := json.loads(line))
        )
        assert active > 0 and ("failed" in states or retired_failure) and retired_since is not None, (
            active, states, retired_since,
        )

        control = []
        deadline = time.monotonic() + 20
        for host in INGRESS:
            while time.monotonic() < deadline:
                request = fetch(host, domain, "/api")
                if not correct(request, "api"):
                    break
                time.sleep(.2)
            else:
                raise AssertionError(f"deleted backend still serves through {host}")
            control.extend(fetch(host, domain, "/api") for _ in range(20))
        assert all(not correct(request, "api") for request in control)
        for request in control:
            trace.write(json.dumps({"control": request}, separators=(",", ":")) + "\n")
        emit("cleanup negative control observed", revision=revision, retained_reads=active,
             requests=len(control), api_failures=len(control))


if __name__ == "__main__":
    main(*sys.argv[1:4], int(sys.argv[4]))
