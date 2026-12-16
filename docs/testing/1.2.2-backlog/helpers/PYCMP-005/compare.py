#!/usr/bin/env python3
"""PYCMP-005: applies the pass rule of EXPECTATIONS.txt (X4) to the four e2e-<version>.json files.

    python3 compare.py OUTDIR
Exit 0 only when, on every version, plan == passed, every public call was invoked, nothing failed or did not run, and the
four versions agree on the passed ids, on the token of each check and on the set of calls that returned at least once.
"""

import json
import sys
from pathlib import Path

out = Path(sys.argv[1])
versions = ["3.11", "3.12", "3.13", "3.14"]
data = {v: json.loads((out / f"e2e-{v}.json").read_text()) for v in versions if (out / f"e2e-{v}.json").exists()}
problems = []
for v in versions:
    if v not in data:
        problems.append(f"{v}: no result file")
        continue
    d = data[v]
    line = (f"{v} ({d['python']}): plan {d['plan']}, passed {d['passed']}, failed {sorted(d['failed'])}, not run {d['not_run']}, "
            f"calls invoked {d['calls_invoked']}/{d['calls_total']}, never {d['calls_never']}, only raised {d['calls_only_raised']}")
    print(line)
    if d["passed"] != d["plan"] or d["failed"] or d["not_run"]:
        problems.append(f"{v}: not every check passed")
    if d["calls_never"] or d["calls_invoked"] != d["calls_total"]:
        problems.append(f"{v}: calls never invoked {d['calls_never']}")
base = versions[0]
if base in data:
    for v in versions[1:]:
        if v not in data:
            continue
        for what in ("ids_passed", "tokens", "ok_calls", "calls_only_raised", "touched"):
            if data[v][what] != data[base][what]:
                problems.append(f"{v} differs from {base} in {what}")
print("tokens of every check (identical on every version):")
if base in data:
    for cid, token in sorted(data[base]["tokens"].items()):
        print(f"  {cid}: {token}")
print("pass rule:", "HOLDS" if not problems else "BROKEN")
for p in problems:
    print("  -", p)
sys.exit(1 if problems else 0)
