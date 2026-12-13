"""Replay rejected allocations with the terminating charge omitted from admission."""

import json
import sys
from decimal import Decimal
from pathlib import Path


def trace_rows(path):
    with path.open(encoding="utf-8") as source:
        for line in source:
            start = line.find('{"at_ms":')
            if start != -1:
                yield json.loads(line[start:], parse_float=Decimal)


def total(rows):
    sums = [0, 0, 0]
    for row in rows:
        sums = [left + right for left, right in zip(sums, row["reserved"], strict=True)]
    return sums


def check_fit(rows, capacity):
    reserved = total(rows)
    if any(used > limit for used, limit in zip(reserved, capacity, strict=True)):
        raise AssertionError(f"reserved {reserved} exceeds allocatable {capacity}")
    return reserved


def run(path):
    requests = {}
    completed = set()
    controlled = set()
    for row in trace_rows(path):
        data = row["data"]
        if row["stage"] == "deploy":
            spec = data["spec"]
            if spec["id"].startswith("wait-"):
                assert data["error"] is None
                requests[spec["id"]] = [
                    int(spec["reserved_cpu"] * 1000),
                    spec["reserved_memory"],
                    spec["volumes"]["/data"]["size"],
                ]
        if row["stage"] == "seed complete":
            completed.add(data["seed"])
        if row["stage"] != "commit" or not data["action"]:
            continue
        action = data["action"]
        command = action["command"]
        if command["type"] != "allocate" or "G05_NoOverCapacity" not in (action["error"] or ""):
            continue
        app = command["instance"].split("/", 1)[0]
        if app not in requests:
            continue

        machine = command["machine"]
        snapshot = next(item for item in data["sums"] if item["machine"] == machine)
        capacity = snapshot["allocatable"]
        reservations = [item for item in data["allocations"] if item["machine"] == machine]
        assert any(item["state"] == "stopping" for item in reservations)
        assert all(item["instance"] != command["instance"] for item in reservations)
        baseline = check_fit(reservations, capacity)
        assert baseline == snapshot["reserved"]

        admitted = {"instance": command["instance"], "state": "active", "reserved": requests[app]}
        incomplete = [item for item in reservations if item["state"] != "stopping"]
        admitted_total = check_fit([*incomplete, admitted], capacity)
        try:
            check_fit([*reservations, admitted], capacity)
        except AssertionError as violation:
            assert data["seed"] not in controlled
            controlled.add(data["seed"])
            print(json.dumps({
                "seed": data["seed"], "commit": data["index"], "machine": machine,
                "rejected_in_baseline": command["instance"], "baseline_reserved": baseline,
                "allocatable": capacity, "admission_total_without_terminating": admitted_total,
                "full_total_after_admission": total([*reservations, admitted]),
                "checker_rejection": str(violation),
            }))
        else:
            raise AssertionError(f"missing overrun after omitting the stopping allocation at {data['index']}")

    assert completed and controlled == completed, (completed, controlled)
    print(json.dumps({"completed_seeds": len(completed), "control_violations": len(controlled)}))


if __name__ == "__main__":
    run(Path(sys.argv[1]))
