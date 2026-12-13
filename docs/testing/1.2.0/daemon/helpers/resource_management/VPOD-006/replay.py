#!/usr/bin/env python3
"""Recompute the acceptance measurements from the compressed observation traces."""

import argparse
from collections import Counter, defaultdict
import gzip
import json
from pathlib import Path


ROOT_CAUSES = {"stop", "scale", "rollout", "restart", "remove", "drain"}
NS = 1_000_000_000


def load(path):
    with gzip.open(path, "rt", encoding="utf-8") as file:
        return [json.loads(line) for line in file]


def measure(records):
    by_app = defaultdict(list)
    for row in records:
        if "app" in row:
            by_app[row["app"]].append(row)
    events = [row["docker"] for row in records if row["event"] == "docker"]
    workload = [row["workload"] for row in records if row["event"] == "workload"]
    fixture = next(row for row in records if row["event"] == "fixture")
    offset = fixture["anchor"]["offset_ns"]
    end = next(row["anchor"] for row in records if row["event"] == "clock final")
    assert abs(end["offset_ns"] - offset) < 20_000_000, (fixture, end)
    for name, app in by_app.items():
        result = next((row for row in app if row["event"] == "result"), None)
        if result is None:
            continue
        target = next(row for row in app if row["event"] == "target")
        runtime = target["runtime"]
        selected = [row for row in events if row["container"] == runtime["container"]]
        backend = [row for row in workload if row["backend"] == runtime["backend"]]
        term, = [row["at_ns"] for row in backend if row["event"] == "sigterm"]
        died, = [row for row in selected if row["action"] == "die"]
        kills = [row for row in selected if row["action"] == "kill" and row["signal"] in ("9", "SIGKILL")]
        samples = [row for row in app if row["event"] == "reservation"]
        traffic = [row["traffic"] for row in app if row["event"] == "traffic"]
        old = [row for row in traffic if row["backend"] == runtime["backend"]]
        before = {row["ingress"] for row in old if row["send_ns"] < term}
        during = [row for row in traffic if term <= row["send_ns"] <= died["at_ns"]]
        late = [row for row in old if row["send_ns"] >= term or row["received_ns"] >= term]
        withdraw_ms = {row["old_claim"]["withdrawn_ms"] for row in samples
                       if row["old_claim"] and row["old_claim"]["withdrawn_ms"]}
        withdrawn, = withdraw_ms
        withdrawal_s = (term - (withdrawn * 1_000_000 - offset)) / NS
        assert before == {"m1", "m2"} and during and not late and withdrawal_s > 0, (name, before, late)
        assert all(row["old_claim"] for row in samples if row["end_ns"] < died["at_ns"]), name
        assert all(row["old_claim"] is None or
                   all(row["old_claim"][key] == target["target"][key]
                       for key in ("instance", "generation", "allocated_at", "cpu_milli", "memory_bytes", "ip"))
                   for row in samples), name
        released = min(row["end_ns"] for row in samples if row["old_claim"] is None)
        confirmed_s = (released - term) / NS
        died_s = (died["at_ns"] - term) / NS
        marker_s = None
        kill_s = None
        if result["mode"] == "cleanup":
            marker, = [row["at_ns"] for row in backend if row["event"] == "cleanup"]
            marker_s = (marker - term) / NS
            assert died["exit_code"] == "0" and not kills and 45 <= marker_s <= died_s <= 50, name
            if result["variant"] != "ownership":
                assert 45 <= confirmed_s <= 50, name
        else:
            killed, = kills
            kill_s = (killed["at_ns"] - term) / NS
            assert died["exit_code"] == "137", name
            if result["variant"] == "wrong-clock":
                assert 0 < kill_s < 10 and abs(withdrawal_s + kill_s - 10) < 1, name
            else:
                timeout = result["timeout_s"]
                assert timeout <= kill_s <= timeout + 2, (name, kill_s)
        if result["variant"] in {"delay", "wrong-clock"}:
            assert withdrawal_s >= 5, name

        yield {"app": name, "phase": fixture["phase"], "cause": result["cause"],
               "mode": result["mode"], "timeout_s": result["timeout_s"], "host": result["host"],
               "variant": result["variant"], "target_backend": runtime["backend"], "requests": len(traffic),
               "new_requests_to_old_pod_after_sigterm": len(late), "requests_during_stop": len(during),
               "sigterm_ns": term, "withdrawal_to_sigterm_s": round(withdrawal_s, 6),
               "cleanup_marker_s": round(marker_s, 6) if marker_s is not None else None,
               "die_s": round(died_s, 6), "release_s": round(confirmed_s, 6),
               "sigkill_s": round(kill_s, 6) if kill_s is not None else None,
               "reservation_samples": len(samples)}


def drain_checks(records, measures):
    polls = [row for row in records if row["event"] == "drain sample"]
    assert polls and polls[-1]["state"] == "completed" and polls[-1]["remaining"] == 0
    windows = [(row["sigterm_ns"], row["sigterm_ns"] + row["die_s"] * NS, row["timeout_s"] * 1000)
               for row in measures]
    compared = []
    for sample in polls:
        at = sample["at_ns"]
        if any(abs(at - boundary) < 150_000_000 for term, exited, _ in windows for boundary in (term, exited)):
            continue
        active = [max(0, duration - (at - term) / 1e6)
                  for term, exited, duration in windows if term <= at < exited]
        if not active:
            continue
        compared.append(abs(sample["remaining"] - max(active)))
    starts = [row["at_ns"] - row["span_ns"] / 2 for row in polls]
    dispatch_error = max(abs((at - starts[0]) / 1e6 - index * 1000) for index, at in enumerate(starts))
    cadence = [(right["at_ns"] - left["at_ns"]) / 1e6 for left, right in zip(polls, polls[1:])]
    assert len(compared) >= 40 and max(compared) <= 2000, compared
    assert dispatch_error <= 250, dispatch_error
    return {"compared_polls": len(compared), "total_polls": len(polls), "max_error_ms": max(compared),
            "max_dispatch_error_ms": dispatch_error,
            "min_sample_spacing_ms": min(cadence), "max_sample_spacing_ms": max(cadence)}


def ownership_checks(records, run):
    baseline = next(row for row in records if row["event"] == "ownership baseline")
    replacement = next(row for row in records if row["event"] == "replacement ownership")
    held = [row for row in records if row["event"] == "reservation" and row["old_claim"]]
    after_exit = [row for row in held if row["start_ns"] > run["sigterm_ns"] + run["die_s"] * NS]
    suspend = next(row["monotonic_ns"] for row in records if row["event"] == "withhold exit confirmation")
    resumed = next(row["monotonic_ns"] for row in records if row["event"] == "resume exit confirmation")
    replacement_id = replacement["actual"]["container"]
    new_start, = [row["docker"]["at_ns"] for row in records if row["event"] == "docker"
                  and row["docker"]["container"] == replacement_id and row["docker"]["action"] == "start"]
    assert new_start > resumed and len(after_exit) >= 3 and resumed - suspend > 6 * NS
    assert replacement["replacement_owner"] == replacement["original_owner"]
    for row in held:
        assert row["owner"] == [replacement["original_owner"]] and len(row["claims"]) == 1
        assert all(abs(row["machine_allocated"][key] - value) < 1e-8 for key, value in baseline["expected"].items())
    assert not replacement["overlapping_lifetimes"] and replacement["lock_conflicts"] == 0
    return {"hold_s": (resumed - suspend) / NS, "held_after_exit_samples": len(after_exit),
            "held_samples": len(held), "expected_held": baseline["expected"],
            "volume": replacement["original_owner"]["volume_id"],
            "overlapping_owner_count": replacement["lock_conflicts"]}


def collect(source, destination):
    """Keep the live observations and strip absolute paths from harness exceptions."""
    for phase in ("matrix", "scale", "drain", "delay", "ownership"):
        path = source / f"vpod006-{phase}.jsonl.gz"
        if phase == "scale" and not path.exists():
            continue
        rows = load(path)
        with gzip.open(destination / f"{phase}.jsonl.gz", "wt", encoding="utf-8") as file:
            for row in rows:
                traceback = row.pop("traceback", None)
                if traceback:
                    row["error"] = traceback.strip().splitlines()[-1]
                print(json.dumps(row, sort_keys=True, separators=(",", ":")), file=file)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("assets", type=Path)
    parser.add_argument("--collect", type=Path, help="copy traces from this fixture work directory")
    args = parser.parse_args()
    if args.collect:
        collect(args.collect, args.assets)
    traces = {path.stem.split(".")[0]: load(path) for path in args.assets.glob("*.jsonl.gz")}
    runs = {phase: list(measure(records)) for phase, records in traces.items()}
    matrix = [run for run in runs["matrix"] if run["cause"] != "scale" or "scale" not in runs]
    matrix += [*runs.get("scale", []), *runs["drain"]]
    groups = Counter((run["cause"], run["mode"], run["timeout_s"]) for run in matrix)
    wanted = Counter((cause, mode, timeout) for cause in ROOT_CAUSES
                     for mode, timeout in (("cleanup", 300), ("ignore", 10)))
    wanted[("stop", "ignore", 30)] = 1
    assert groups == wanted, (wanted, groups)
    assert {row["variant"] for row in runs["delay"]} == {"delay", "wrong-clock"}
    exclusive, = runs["ownership"]
    output = {"matrix": sorted(matrix, key=lambda row: (row["cause"], row["timeout_s"])),
              "delay": runs["delay"], "ownership_run": exclusive,
              "ownership": ownership_checks(traces["ownership"], exclusive),
              "drain_diagnostics": drain_checks(traces["drain"], runs["drain"])}
    print(json.dumps(output, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
