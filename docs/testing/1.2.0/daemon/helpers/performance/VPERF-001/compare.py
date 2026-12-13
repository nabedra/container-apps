"""Verify ten arms independently and compare medians of their nearest-rank p95s."""

import argparse
import json
import math
import statistics
from pathlib import Path


MINIMUMS = {
    **{f"admin_{op}_{role}": 100 for role in ("leader", "follower") for op in ("status", "app", "write")},
    "sdk_deploy_10": 20,
    "cached_start": 20,
    "rollout_6": 5,
    "dns_a": 100,
    "manual_run_start": 20,
    "schedule_fire_20": 20,
}


def nearest_rank(values, percentile):
    return sorted(values)[math.ceil(percentile * len(values)) - 1]


def compare(baseline, candidate):
    prior = statistics.median(baseline)
    current = statistics.median(candidate)
    return {"baseline_p95_median_ns": prior, "candidate_p95_median_ns": current,
            "ratio": current / prior if prior > 0 else None,
            "passed": prior > 0 and current * 10 <= prior * 11}


def measured(rows, metric):
    return [row for row in rows if row["kind"] == "sample" and row["series"] == metric and not row["warmup"]]


def read_arm(directory, pair, version):
    name = f"pair-{pair}-{version}"
    path = directory / (name + ".ndjson")
    if not path.is_file():
        return {"name": name, "errors": ["missing arm"], "series": {}}
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    errors = [row for row in rows if row["kind"] == "stage_error" or
              (row["kind"] == "sample" and "error" in row)]
    end = rows[-1]
    if end["kind"] != "orchestration_end" or end["exit_code"] != 0:
        errors.append("orchestration did not finish with exit zero")
    if sum(row["kind"] == "fixture" for row in rows) != 1:
        errors.append("missing or duplicate fixture record")
    series = {}
    for metric, minimum in MINIMUMS.items():
        matching = measured(rows, metric)
        successes = [row for row in matching if "error" not in row]
        count = len(successes)
        if count < minimum:
            errors.append(f"{metric} had {count} successful measured samples, requires {minimum}")
        if len({row["sample"] for row in matching}) != len(matching):
            errors.append(f"{metric} repeated sample identifiers")
        series[metric] = {"samples": len(matching), "successes": count,
                          "p95_ns": nearest_rank([row["elapsed_ns"] for row in successes], .95) if count else None,
                          "complete": count >= minimum and count == len(matching)}
    return {"name": name, "errors": errors, "series": series}


def report(directory):
    arms = {version: [read_arm(directory, pair, version) for pair in range(1, 6)]
            for version in ("1.1", "1.2")}
    comparisons = {}
    for metric in MINIMUMS:
        series = {version: [arm["series"].get(metric, {}) for arm in selected]
                  for version, selected in arms.items()}
        if all(row.get("complete") for metrics in series.values() for row in metrics):
            values = {version: [row["p95_ns"] for row in metrics] for version, metrics in series.items()}
            comparisons[metric] = {"baseline_run_p95_ns": values["1.1"], "candidate_run_p95_ns": values["1.2"],
                                    **compare(values["1.1"], values["1.2"])}

    # Clone an unchanged observed series, inject +25% in one copy, and exercise the same comparator.
    metric = "admin_status_leader"
    values = comparisons.get(metric, {}).get("baseline_run_p95_ns")
    control = None
    if values:
        slower = []
        for pair in range(1, 6):
            rows = [json.loads(line) for line in (directory / f"pair-{pair}-1.1.ndjson").read_text().splitlines()]
            slower.append(nearest_rank([row["elapsed_ns"] * 1.25 for row in measured(rows, metric)], .95))
        control = {"series": metric, "unchanged": compare(values, values),
                   "injected": compare(values, slower)}
        control["passed"] = control["unchanged"]["passed"] and not control["injected"]["passed"]

    complete = not any(arm["errors"] for selected in arms.values() for arm in selected)
    complete &= len(comparisons) == len(MINIMUMS) and control is not None
    passed = complete and control["passed"] and all(row["passed"] for row in comparisons.values())
    return {"passed": passed, "complete": complete, "threshold": 1.10,
            "arms": arms, "comparisons": comparisons, "control": control}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    result = report(args.directory)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
