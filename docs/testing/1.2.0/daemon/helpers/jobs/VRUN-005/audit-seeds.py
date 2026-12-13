#!/usr/bin/env python3
"""Reconcile the seeded Docker lifetimes with first-dispatch commit timestamps."""

import argparse
from collections import defaultdict
import json
from pathlib import Path
import re
import subprocess

from callbacks import poll, rows
from v3_fixture import FIXTURE, Http, VOTERS, WORK, emit, local


NODES = (*VOTERS, "m3")
OWNED = ("vrun4-", "vrun5-")


def audit(trace, committed):
    observed = trace["attempts"]
    first_dispatches = defaultdict(list)
    for row in observed:
        if row["attempt"] == 1:
            at = committed[row["run"]]
            assert at["event_seq"] == row["event"]
            assert at["family"] == row["family"]
            assert at["subject"] == row["subject"]
            first_dispatches[row["family"]].append((at["created_at"], row["event"]))
    expected = {"volume": 3, "provision": 2, "drain": 2}
    for family, first in first_dispatches.items():
        assert len(first) == expected[family]
        assert len({stamp for stamp, _ in first}) == len(first)
        event_order = [event for _, event in sorted(first)]
        assert event_order == sorted(event_order)
    assert set(first_dispatches) == set(expected)
    assert trace["skipped_attempts"] == 0
    failover = trace["failover"]
    assert failover["keys_distinct"] and failover["volume_unchanged"]
    assert failover["old_key_denial"]["since_election_ms"] <= 5000
    assert failover["old_key_denial"]["status"] in (401, 403)
    emit("first dispatches ordered by durable event", seed=trace["seed"], order={
        family: [event for _, event in sorted(first)] for family, first in first_dispatches.items()
    }, observed_docker_attempts=len(observed),
         stale_denial_ms=failover["old_key_denial"]["since_election_ms"])


def fixture_after():
    http = Http("m2")

    def active():
        machines = http.ok("GET", "machines")["items"]
        if len(machines) == 4 and all(machine["state"] == "active" for machine in machines):
            return machines

    machines = poll(active, 35)
    voters = {machine["id"] for machine in machines if machine["role"] == "controller"}
    assert voters == {"0000000000000001", "0000000000000002", "0000000000000004"}
    assert {machine["id"] for machine in machines if machine["role"] == "worker"} == {"0000000000000003"}
    for collection, identifier in (("apps", "id"), ("jobs", "id"), ("webhooks", "id"), ("volumes", "app_id")):
        assert not any((row.get(identifier) or "").startswith(OWNED)
                       for row in http.ok("GET", collection)["items"])
    assert all(not any(key.startswith(OWNED) for key in machine["labels"]) for machine in machines)
    candidate = (WORK / "candidate.sha256").read_text().split()[0]
    for node in NODES:
        assert local(node, "sha256sum", "/usr/local/bin/nca").stdout.decode().split()[0] == candidate
        local(node, "systemctl", "is-active", "--quiet", "nca")
        for path in ("/etc/systemd/system/nca.service.d/90-vrun-clock.conf",
                     "/usr/local/lib/vrun-clock.so", "/var/lib/nca/vrun-clock-ms"):
            local(node, "test", "!", "-e", path)
        local(node, "sh", "-ec",
              'for cert in /usr/local/share/ca-certificates/vrun4-*-sign.crt; do test ! -e "$cert"; done')
    inspected = subprocess.run(
        ["docker", "inspect", "-f", "{{.State.Running}}", f"{FIXTURE}-registry"],
        capture_output=True, check=True, timeout=30,
    )
    assert inspected.stdout.strip() == b"true"
    emit("fixture ready for handoff", candidate=candidate, voters=sorted(voters), machines=NODES,
         responder_workloads_remaining=0, clock_overrides_remaining=0, registry_running=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("traces", nargs="+", type=Path)
    args = parser.parse_args()
    records = [json.loads(line) for path in args.traces for line in path.read_text().splitlines()]
    traces = [entry for entry in records if entry["check"] == "seeded failover and family interleaving"]
    assert sorted(trace["seed"] for trace in traces) == list(range(11001, 11021))
    runs = {attempt["run"] for trace in traces for attempt in trace["attempts"] if attempt["attempt"] == 1}
    assert all(re.fullmatch(r"hr-[0-9a-f]{16}", run) for run in runs)
    quoted = ",".join(f"'{run}'" for run in sorted(runs))
    query = f"""SELECT id,event_seq,family,subject,created_at FROM run_trigger
                JOIN attempt_history USING(id) WHERE attempt=1 AND id IN ({quoted}) ORDER BY id"""
    snapshots = {node: rows(node, query) for node in VOTERS}
    assert snapshots["m1"] == snapshots["m2"] == snapshots["m4"]
    commits = {row["id"]: row for row in snapshots["m1"]}
    assert set(commits) == runs
    for trace in traces:
        audit(trace, commits)
    emit("seeded commit audit", seeds=len(traces), first_dispatches=len(commits),
         verified_voters=VOTERS, max_denial_ms=max(
             trace["failover"]["old_key_denial"]["since_election_ms"] for trace in traces
         ))
    fixture_after()


if __name__ == "__main__":
    main()
