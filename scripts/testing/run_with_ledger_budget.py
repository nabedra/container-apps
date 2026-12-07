#!/usr/bin/env python3
"""Run one local review driver under the planned wall-clock budget in the ledger."""

import argparse
import csv
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
import time


LEDGER = Path(__file__).resolve().parents[2] / "docs/testing/EXECUTION-LEDGER.csv"


def planned_budget(record):
    with LEDGER.open(encoding="utf-8-sig", newline="") as ledger:
        for row in csv.DictReader(ledger):
            if row["record_id"] == record:
                return int(row["planned_full_cap_s"])
    raise ValueError(f"unknown rubric record {record}")


def signal_group(process, signum):
    try:
        os.killpg(process.pid, signum)
    except ProcessLookupError:
        pass


def interrupt_driver(_signum, _frame):
    raise KeyboardInterrupt


def run(command, budget, grace):
    started_utc = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    started = time.monotonic()
    deadline = started + budget
    process = subprocess.Popen(command, start_new_session=True)
    outcome = "exited"
    try:
        process.wait(timeout=max(0, deadline - grace - time.monotonic()))
    except subprocess.TimeoutExpired:
        outcome = "timed_out"
    except KeyboardInterrupt:
        outcome = "interrupted"

    try:
        if outcome != "exited":
            signal_group(process, signal.SIGTERM)
            process.wait(timeout=min(grace, max(0, deadline - time.monotonic())))
    except (subprocess.TimeoutExpired, KeyboardInterrupt):
        pass
    finally:
        signal_group(process, signal.SIGKILL)
    try:
        process.wait(timeout=0.25)
    except subprocess.TimeoutExpired:
        pass
    return {
        "started_utc": started_utc,
        "outcome": outcome,
        "driver_exit": process.returncode,
        "elapsed_s": round(time.monotonic() - started, 6),
        "enforced_cap_s": budget,
        "termination_grace_s": grace,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cap-s", type=float, help="override for a scoped or launcher self-check attempt")
    parser.add_argument("record", help="rubric ID, for example PERF-018")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="driver and arguments after --")
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("a driver command is required")
    if os.name != "posix":
        parser.error("run this launcher inside WSL or Linux")
    signal.signal(signal.SIGTERM, interrupt_driver)
    try:
        planned = planned_budget(args.record)
        enforced = planned if args.cap_s is None else args.cap_s
        if not math.isfinite(enforced) or not 0 < enforced <= planned:
            parser.error(f"cap must be positive and within the {planned}-second record budget")
        result = run(command, enforced, min(15, enforced / 10))
    except (OSError, ValueError) as error:
        parser.error(str(error))
    result.update(record=args.record, planned_full_cap_s=planned)
    print(json.dumps(result), file=sys.stderr, flush=True)
    if result["outcome"] == "timed_out":
        return 124
    if result["outcome"] == "interrupted":
        return 130
    exit_code = result["driver_exit"]
    return 128 - exit_code if exit_code < 0 else exit_code


if __name__ == "__main__":
    raise SystemExit(main())
