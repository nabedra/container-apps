#!/usr/bin/env python3
"""Observe scoped recovery and repeated writes on a running disposable fleet."""

import argparse
from collections import Counter
import json
from pathlib import Path
import subprocess
import time
import uuid

from concurrency_live import emit
from coordination_live import replicas
from workload_live import Workloads, wait


def command(f, node, *args, timeout=30):
    return subprocess.run(["docker", "exec", f"{f.prefix}-m{node}", *args],
                          timeout=timeout, capture_output=True, text=True)


def docker_rows(f):
    rows = f.runtime()
    for row in rows:
        started, policy, allocation = f.cli(
            row["node"], "docker", "inspect", "--format",
            '{{.State.StartedAt}} {{.HostConfig.RestartPolicy.Name}} {{index .Config.Labels "nca.allocated_at"}}',
            row["container"],
        ).split()
        row.update(started=started, policy=policy, allocated_at=allocation)
    return sorted(rows, key=lambda row: (row["node"], row["key"], row["container"]))


def control(f):
    node = 2
    f.apply(f.model(f.image, 6, command=["sh", "-ec", "sleep 800"]))
    original_allocations = f.ready(6, seconds=53)
    original_docker = docker_rows(f)
    assert len(original_docker) == 6 and sum(row["node"] == node for row in original_docker) >= 2
    assert all(row["policy"] == "no" for row in original_docker), original_docker
    original_status = json.loads(f.cli(node, "nca", "--json", "status"))
    cluster = original_status["cluster"]["id"]
    marker = f"{f.name}-replay"
    path = f"/v1/apps/{marker}"
    payload = {"name": marker, "env": {"FIXTURE_MARKER": "normal-retry"}}
    key = uuid.uuid4().hex
    first = f.request(1, "POST", "/v1/apps", payload, idempotency_key=key).require(200)
    original_version = f.request(1, "GET", path).headers["etag"]

    def allocation_shape(rows):
        return sorted((row["id"], row["generation"], row["machine_id"]) for row in rows)

    def running():
        reply = command(f, node, "nca", "--json", "status", timeout=3)
        return json.loads(reply.stdout) if reply.returncode == 0 else None

    observations = []
    try:
        f.cli(node, "nca", "--json", "stop")
        state = command(f, node, "systemctl", "is-active", "nca").stdout.strip()
        stopped = command(f, node, "nca", "--json", "status")
        emit(stage="stopped", unit=state, status_exit=stopped.returncode,
             status_stdout=stopped.stdout.strip(), status_stderr=stopped.stderr.strip())
        time.sleep(20)
        observations.append({"stage": "after_stop", "docker": docker_rows(f)})
        for action in ("start", "restart"):
            began = time.monotonic()
            reply = command(f, node, "nca", "--json", action, timeout=29)
            reply.check_returncode()
            status = wait(running, lambda row: row and row.get("daemon") == "running"
                          and (row.get("cluster") or {}).get("id") == cluster,
                          max(0, 30 - (time.monotonic() - began)))
            observations.append({"stage": action, "elapsed_s": time.monotonic() - began,
                                 "status": status, "docker": docker_rows(f)})
        survived = all(row["docker"] == original_docker for row in observations)
        allocations_unchanged = allocation_shape(f.instances()) == allocation_shape(original_allocations)
        reports_stopped = "not running" in (stopped.stderr + stopped.stdout)
        correct = survived and allocations_unchanged and state == "inactive" and reports_stopped
        emit(row="COR-003", result="observed" if correct else "counterexample",
             before=original_docker, observations=observations,
             cluster_id=cluster, exact_status_stop_message=reports_stopped,
             inactive=state == "inactive", allocations_unchanged=allocations_unchanged)
        replay = f.request(3, "POST", "/v1/apps", payload, idempotency_key=key).require(200)
        after = f.request(2, "GET", path)
        after.require(200)
        emit(row="IDM-006", result="observed", response_unchanged=first == replay,
             app_version_unchanged=original_version == after.headers["etag"],
             ingress=(1, 3), read_ingress=2)

        selected = next(row for row in original_docker if row["node"] == node)
        command(f, node, "docker", "stop", "-t", "1", selected["container"]).check_returncode()
        stopped_at = time.monotonic()
        resumed = wait(lambda: docker_rows(f),
                       lambda rows: any(row["key"] == selected["key"] and row["started"] != selected["started"]
                                        for row in rows), 35)
        found = [row for row in resumed if row["key"] == selected["key"]]
        shape_unchanged = allocation_shape(f.instances()) == allocation_shape(original_allocations)
        same = (len(found) == 1 and found[0]["node"] == node and
                found[0]["allocated_at"] == selected["allocated_at"] and shape_unchanged)
        emit(row="COR-068", result="observed" if same else "counterexample", elapsed_s=time.monotonic() - stopped_at,
             original=selected, current=found,
             allocation_shape_unchanged=shape_unchanged)
    finally:
        if command(f, node, "systemctl", "is-active", "nca").stdout.strip() != "active":
            command(f, node, "systemctl", "start", "nca")
        f.request(1, "DELETE", path)


def batch_scan(f):
    sql = ("SELECT idx, (SELECT CASE WHEN json_extract(value,'$.type')='batch' THEN value "
           "ELSE json_object('type',json_extract(value,'$.type')) END "
           "FROM json_tree(CAST(entry AS TEXT)) WHERE key='command' AND type='object' LIMIT 1) "
           "FROM log ORDER BY idx DESC LIMIT 3000")
    stored = f.cli(1, "sqlite3", "-readonly", "/var/lib/nca/raft.db", sql).splitlines()
    sizes = Counter()
    invalid = []
    seen_commands = 0
    for line in stored:
        index, _, body = line.partition("|")
        if not body:
            continue
        data = json.loads(body)
        seen_commands += 1
        if data.get("type") != "batch":
            continue
        commands = data["commands"]
        instances = [json.dumps(cmd["instance"], sort_keys=True) for cmd in commands
                     if cmd.get("type") == "allocate"]
        sizes[len(commands)] += 1
        if (len(commands) > 64 or len(set(instances)) != len(instances)
                or any(cmd.get("type") == "batch" for cmd in commands)):
            invalid.append(int(index))
    emit(row="COO-008", result="counterexample" if invalid else "observed" if sizes else "setup_incomplete",
         retained_rows=len(stored), commands_seen=seen_commands, batch_sizes=sizes, invalid_indices=invalid)
    emit(row="COO-007", phase="same_position_recheck")
    replicas(f)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prefix", required=True)
    parser.add_argument("--hosts", nargs=3, required=True)
    parser.add_argument("--ca", type=Path, required=True)
    parser.add_argument("--admin-file", type=Path, required=True)
    parser.add_argument("--image", required=True)
    args = parser.parse_args()
    args.row = "restoration"
    args.alt_image = args.image
    f = Workloads(args)
    started = time.monotonic()
    emit(fleet=args.prefix, app=f.name)
    try:
        for stage in (batch_scan, control):
            phase = time.monotonic()
            try:
                stage(f)
            except Exception as error:
                emit(stage=stage.__name__, result="incomplete", error=repr(error))
            finally:
                emit(stage=stage.__name__, elapsed_s=time.monotonic() - phase)
    finally:
        f.request(1, "DELETE", f"/v1/apps/{f.name}")
        emit(total_elapsed_s=time.monotonic() - started)


if __name__ == "__main__":
    main()
