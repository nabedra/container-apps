#!/usr/bin/env python3
"""Run and retain isolated data-directory checks against the production state core."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import time


CASES = {
    "REC-003": "Repeated ordinary join registration returned one identity and used the token once before completing enrollment. Process-crash and live matrices remain open.",
    "REC-006": "Reopened one persistent state machine after a 64-command committed batch and verified the applied index and all event ordinals. Abrupt mid-transaction injection and three-voter comparisons remain open.",
    "REC-010": "A committed never-joined record was ineligible, could be force-removed, released its block, and refused the same install identity on return. The seeded and live cases remain open.",
    "REC-011": "State apply refused placement while the machine was cordoned and accepted it after eligibility returned. In-flight leader replacement and the readiness matrix remain open.",
    "REC-017": "Production cache reopened empty, healthy, and legacy inline views, rejected a persisted view with a missing endpoint row, and kept disk metadata available until a full replacement restored exact equality. Live voter fetch and seeded fault variants remain open.",
    "RES-002": "Measured three production SQLite snapshot sizes as allocations grew. This small state-file witness leaves Raft-log compaction, 200,000 alternating writes and the negative control open.",
    "RES-005": "Three persistent state machines replayed all 1,000 keys before the leader-stamped 24-hour boundary and accepted different bodies after expiry. Live housekeeping and the independent drifted-clock control remain open.",
    "RES-006": "Four committed allocations released their reservations and six subsequent allocations fit. Other release paths and the required fault matrix remain open.",
    "RES-008": "Four 0.5-core allocations exhausted a 2-core app quota with machine room; the two excess proposals were rejected. The stale-leader/concurrent-scale variants remain open.",
    "RES-010": "Production apply reserved 3, 2 and 250 millicores for the specified fractional workloads, used exactly the last millicore once and agreed with the scheduler that the second request cannot fit. Live CLI/SDK and both altered builds remain open.",
    "RES-016": "A stale release acknowledgment was ignored and the replacement allocation survived. This apply-layer check leaves simultaneous physical runtime reservations and live rejoin open.",
    "RES-017": "Thirty sequential machine replacements reused a block while every contemporaneous committed allocation kept a unique IP. Concurrent joins and the live reused-block witness remain open.",
    "RES-022": "Production capacity state refused termination before drain and with an allocation still present, then admitted a drained, empty machine. Voter/minimum and live provisioner campaigns remain open.",
    "RES-023": "Production apply admitted only two of ten capacity requests at three existing machines and a five-machine limit. Join fulfillment, leader changes and the mutant control remain open.",
    "SCA-006": "Production SQLite snapshots captured 1,250, 2,500 and 5,000 allocations and satisfied the measured size ratio. Long-delay retention and post-churn stability matrices remain open.",
    "SCA-009": "At 10 and 100 committed apps, 20 actual one-pod state-core scales per size preserved total resources and each requested replica count. The exact live 1,000-app and other mutation arms remain open.",
    "SCA-011": "Both production passes executed on four fixture sizes. All requested scheduler placements were emitted; the elapsed values are mixed-host-load diagnostics and the capacity/five-size matrix remains open.",
    "SCA-014": "A production per-machine view retained reachable endpoints without adding 100 unrelated allocations, and its serialized size stayed within 2%. Exact fleet-scale churn, incremental update and mutant suites remain open.",
    "SCA-017": "Three production state reads returned exact bounded pages from 2,000 committed events. Watch transport and the measured 200,000-event backlog memory fixture remain open.",
}


def sha(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--ids", nargs="*")
    parser.add_argument("--source", required=True)
    args = parser.parse_args()
    testing = Path(__file__).resolve().parents[4]
    evidence = testing / "daemon/evidence/laptop-followup"
    assets = evidence / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    digest = sha(args.binary)
    for record, detail in CASES.items():
        if args.ids and record not in args.ids:
            continue
        cap = 80 if record in {"SCA-006", "RES-005", "RES-002"} else 30
        utc = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        begin = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="nca-followup-state.") as scratch:
            result = subprocess.run(["timeout", "-k", "10", str(cap), "taskset", "-c", "6",
                                     str(args.binary), record, scratch],
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=False)
        elapsed = time.monotonic() - begin
        path = assets / f"{record}-state-{utc.replace(':', '').replace('+', '-')}.txt"
        path.write_text(f"started={utc}\nsource={args.source}\nbinary_sha256={digest}\n"
                        f"rubric={record}\n{result.stdout}\nreal_s={elapsed:.6f}\nexit={result.returncode}\n")
        outcome = "partial_pass" if result.returncode == 0 else (
            "timed_out" if result.returncode == 124 else "partial_observed")
        row = dict(id=record, attempt="direct production state checks", local_outcome=outcome,
                   started_utc=utc, elapsed_s=round(elapsed,6), enforced_cap_s=cap,
                   evidence=path.relative_to(testing).as_posix(), detail=(detail if outcome=="partial_pass" else
                    "Directed state probe stopped before establishing its complete scoped assertion. See the trace."),
                   oracle="The named state-check program exits zero after its per-case assertions",
                   method="Fresh temp SQLite data directory with state-core calls", phase="candidate",
                   product_assertion="yes" if outcome=="partial_pass" else "no", source_identity=args.source)
        with (evidence / "perf-scale.jsonl").open("a", encoding="utf-8") as file:
            file.write(json.dumps(row)+"\n")
        print(record,outcome,f"{elapsed:.2f}s",flush=True)


if __name__ == "__main__":
    main()
