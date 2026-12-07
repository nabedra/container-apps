#!/usr/bin/env python3
"""Run named assertion subsets from the tested source's Cargo artifact manifest."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import subprocess
import time


CASES = [
    ("PERF-005", "machine_suspicion_events", "leader_commits_real_swim_suspicion_without_early_loss", 90,
     "Production suspicion events on seeded cluster membership. The paired live timing populations are separate."),
    ("REC-012", "review_committed_dispatch", "committed_rollout_and_jobs_cross_a_leader_change", 180,
     "A six-replica rollout and one job complete after interrupted leader term with periodic passes parked. The larger matrix stays open."),
    ("REC-021", "cron_failure_replay", "ft031_fifty_seed_short_elections_with_clock_drift", 400,
     "Seeded cron leader recovery verifies occurrence deduplication through later elections. The exact between-record-and-start live fault points remain open."),
    ("REC-027", "t1_cluster_lifecycle", "cluster_lifecycle", 180,
     "A fresh daemon restores and accepts a write from an authentic snapshot in the real Raft/fake-host lifecycle. The full lost-workload matrix stays open."),
    ("RES-023", "resource_event_multiset", "cor104_matches_volume_route_job_and_capacity_events", 300,
     "A real Raft/fake-host provisioner admits a request and resolves its matching capacity shortage through the ordinary flow. The max-five repeated-evaluation matrix remains open."),
    ("SCA-016", "policy_materialization", "materializes_stable_default_deny_policy_at_fleet_size", 140,
     "Production policy materialization compares a seeded fleet-sized snapshot. The exact three-to-eight-to-three overlay and live table matrix remain open."),
]


def clock():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def artifacts(files):
    result = {}
    for path in files:
        for line in path.read_text().splitlines():
            artifact = json.loads(line)
            if artifact.get("reason") == "compiler-artifact" and artifact.get("executable"):
                result[artifact["target"]["name"]] = Path(artifact["executable"])
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifests", nargs="+", type=Path)
    parser.add_argument("--ids", nargs="*")
    parser.add_argument("--source", required=True)
    args = parser.parse_args()
    binaries = artifacts(args.manifests)
    testing = Path(__file__).resolve().parents[4]
    evidence = testing / "daemon/evidence/laptop-followup"
    assets = evidence / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    for record, target, test, cap, detail in CASES:
        if args.ids and record not in args.ids:
            continue
        binary = binaries.get(target)
        if binary is None:
            continue
        inventory = subprocess.check_output([binary, "--list"], text=True, timeout=8)
        if f"{test}: test" not in inventory.splitlines():
            continue
        stamp = clock()
        beginning = time.monotonic()
        sha = hashlib.file_digest(binary.open("rb"), "sha256").hexdigest()
        command = ["timeout", "-k", "15", str(cap), "taskset", "-c", "2,6,10,14", str(binary),
                   "--exact", test, "--nocapture", "--test-threads=1"]
        completed = subprocess.run(command, cwd="/tmp", stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, text=True, check=False)
        elapsed = time.monotonic() - beginning
        output = "\n".join(line for line in completed.stdout.splitlines()
                           if not re.search(r"Authorization|Bearer |private.key|admin_token|access_token", line, re.I))
        outcome = "partial_pass" if completed.returncode == 0 and "1 passed" in output else (
            "timed_out" if completed.returncode == 124 else "partial_fail")
        raw = assets / f"{record}-integration-{stamp.replace(':', '').replace('+', '-')}.txt"
        raw.write_text(f"started={stamp}\nsource={args.source}\nbinary_sha256={sha}\n"
                       f"command={json.dumps(command)}\n{output}\nreal_s={elapsed:.6f}\nexit={completed.returncode}\n")
        row = dict(id=record, attempt=test, local_outcome=outcome, started_utc=stamp,
                   elapsed_s=round(elapsed, 6), enforced_cap_s=cap, evidence=raw.relative_to(testing).as_posix(),
                   detail=detail, oracle="Exact named integration test reports one passing test",
                   method="Timed exact existing integration suite entry point", phase="candidate",
                   product_assertion="yes" if outcome == "partial_pass" else "no",
                   source_identity=args.source, retry_family=test, retry_ordinal=1)
        with (evidence / "perf-scale.jsonl").open("a", encoding="utf-8") as file:
            file.write(json.dumps(row) + "\n")
        print(record, outcome, f"{elapsed:.2f}s", flush=True)


if __name__ == "__main__":
    main()
