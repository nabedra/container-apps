#!/usr/bin/env python3
"""Recompute the live VPOD-001 reservation and full-capacity results."""

from collections import Counter
import gzip
import json
from pathlib import Path
import sys


MIB = 1024**2


def only(rows, name):
    row, = [row for row in rows if row["event"] == name]
    return row


def exact_totals(rows, event, cpu, memory, generations):
    record = only(rows, event)
    assert (record["resources"]["allocated"]["cpu"], record["resources"]["allocated"]["memory"]) == (cpu, memory * MIB)
    allocated = [pod for pod in record["pods"] if pod["machine_id"] is not None]
    assert sum(round(pod["reserved_cpu"] * 1000) for pod in allocated) == round(cpu * 1000)
    assert sum(pod["reserved_memory"] for pod in allocated) == memory * MIB
    assert Counter((pod["generation"], pod["ready"]) for pod in allocated) == generations
    assert all(pod["max_cpu"] == 2 and pod["max_memory"] == 1024 * MIB for pod in allocated)
    return record


def replay(assets):
    rows = [json.loads(line) for line in (assets / "live-rollout.jsonl").read_text().splitlines()]
    with gzip.open(assets / "live-samples.jsonl.gz", "rt") as source:
        samples = [json.loads(line) for line in source]
    steady = exact_totals(rows, "steady exact totals", 1.5, 1536, {(1, True): 3})
    held = exact_totals(rows, "held exact totals", 2, 2048, {(1, True): 3, (2, False): 1})
    recovered = exact_totals(rows, "capacity recovery passed", 1.125, 1152, {(3, True): 3})
    assert len({container["host"] for container in steady["containers"]}) == 3

    saturated = [sample for sample in samples if sample["event"] == "saturated"]
    start = only(rows, "full-capacity hold started")
    passed = only(rows, "full-capacity hold passed")
    baseline = {container["container"] for container in start["containers"]}
    assert len(baseline) == 3 and passed["samples"] == len(saturated) and not passed["container_changes"]
    assert saturated[-1]["elapsed"] >= 720
    for sample in saturated:
        assert {container["container"] for container in sample["containers"]} == baseline
        assert Counter((pod["generation"], pod["ready"]) for pod in sample["pods"]) == {(2, True): 3, (3, False): 1}
        pending, = [pod for pod in sample["pods"] if not pod["ready"]]
        assert pending["machine_id"] is None and pending["state"] == "pending" and "no machine has room" in pending["message"]
        assert all((machine["available"]["cpu"], machine["available"]["memory"]) == (0, 0)
                   for machine in sample["resources"].values())

    recovery = [sample for sample in samples if sample["event"] == "resource rollout"]
    stages = {}
    least_ready = None
    for sample in recovery:
        counts = Counter()
        totals = Counter()
        slots = set()
        for allocation in sample["db"]["rows"]:
            generation = allocation["generation"]
            cpu, memory = {2: (500, 512), 3: (375, 384)}[generation]
            assert (allocation["cpu"], allocation["memory"]) == (cpu, memory * MIB)
            assert (allocation["max_cpu"], allocation["max_memory"]) == (2, 1024 * MIB)
            counts[generation] += 1
            totals["cpu_milli"] += allocation["cpu"]
            totals["memory_mib"] += allocation["memory"] // MIB
            if allocation["state"] == "active" and allocation["status"] == "ready" and allocation["reachable"]:
                slots.add(allocation["instance"])
        least_ready = min(least_ready if least_ready is not None else len(slots), len(slots))
        assert 3 <= sum(counts.values()) <= 4
        stages[(counts[2], counts[3])] = dict(totals)
    assert {(3, 1), (2, 2), (1, 3), (0, 3)}.issubset(stages)
    assert least_ready == 3 and recovered["elapsed"] <= 60
    print(json.dumps({
        "hold": {"seconds": saturated[-1]["elapsed"], "samples": len(saturated),
                 "max_sample_gap": max(b["elapsed"] - a["elapsed"] for a, b in zip(saturated, saturated[1:])),
                 "old_container_ids": sorted(baseline)},
        "recovery": {"seconds": recovered["elapsed"], "samples": len(recovery),
                     "minimum_ready_slots": least_ready, "observed_stages": [
                         {"old": old, "new": new, **totals} for (old, new), totals in sorted(stages.items(), reverse=True)]},
        "steady_allocation_indices": [container["index"] for container in steady["containers"]],
        "held_surge_allocation_index": next(container["index"] for container in held["containers"]
                                            if container["generation"] == 2),
    }, indent=2))


if __name__ == "__main__":
    replay(Path(sys.argv[1]))
