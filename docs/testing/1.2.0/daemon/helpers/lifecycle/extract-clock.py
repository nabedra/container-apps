#!/usr/bin/env python3
"""Extract fixture traces and expected control assertions from Cargo output."""

import argparse
import json
from pathlib import Path


CASES = {
    "activation_clock_preserved": "VLIFE-001",
    "activation_override_order_and_races": "VLIFE-002",
}
CONTROL_ASSERTIONS = ("first execution:", "old deadline stopped extended activation")


def extract(log, controls):
    source = log.read_text(encoding="utf-8")
    if controls:
        assert '"stage":"negative controls passed"' in source
    else:
        assert "test result: ok. 2 passed; 0 failed" in source
    case = None
    control = {}
    records = {case_id: [] for case_id in CASES.values()}
    for line in source.splitlines():
        started = next((name for name in CASES if line.startswith(f"test {name} ...")), None)
        if started:
            case = CASES[started]
        if not case:
            continue
        if controls and any(assertion in line for assertion in CONTROL_ASSERTIONS):
            control = {"stage": "assertion rejected the mutation", "message": line.strip()}
            records[case].append(control)
        elif controls and control and line.lstrip().startswith(("left:", "right:")):
            key, value = line.strip().split(":", 1)
            control[key] = value.strip()
        if "{" not in line:
            continue
        try:
            entry = json.loads(line[line.index("{"):])
        except json.JSONDecodeError:
            continue
        if isinstance(entry, dict) and "stage" in entry:
            records[case].append(entry)
    if controls:
        assert all(any(e["stage"] == "assertion rejected the mutation" for e in events)
                   for events in records.values())
    else:
        seeds = [e["data"]["seed"] for e in records["VLIFE-002"] if e["stage"] == "seed passed"]
        assert seeds == list(range(20)), f"incomplete seed campaign: {seeds}"
    return records


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", type=Path)
    parser.add_argument("--controls", action="store_true")
    args = parser.parse_args()
    assets = Path(__file__).resolve().parents[2] / "evidence" / "lifecycle" / "assets"
    stem = "clock-controls" if args.controls else "clock-baseline"
    for case, records in extract(args.log, args.controls).items():
        directory = assets / case
        directory.mkdir(parents=True, exist_ok=True)
        data = "".join(json.dumps(record, sort_keys=True) + "\n" for record in records)
        assert not any(token in data for token in ("nca_v1", "ncaj_", "nca_tok_"))
        (directory / f"{stem}.jsonl").write_text(data, encoding="utf-8")
        print(f"{case} {stem}: {len(records)} records")


if __name__ == "__main__":
    main()
