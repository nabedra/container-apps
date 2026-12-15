#!/usr/bin/env python3
"""COR-024: the reads part again, once, on the cluster the full run used (after its writes), with the same fixed list.

    python3 rerun.py RUN_DIR      # RUN_DIR holds fill.json of the full run; the answers go to RUN_DIR/rerun-reads/

Used only when the quiet check of the reads part of the full run failed. Runs ``check.reads`` unchanged: every GET route
with and without ``limit`` and every page, socket then TLS, with the cluster's revision, newest event and every app's
state read before and after.
"""
import gzip
import json
import sys
from pathlib import Path

run_dir = Path(sys.argv[1]).resolve()
sys.argv = [sys.argv[0], str(run_dir / "rerun-reads")]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import check  # noqa: E402
import routes  # noqa: E402

check.environment()
fill = json.loads((run_dir / "fill.json").read_text())
ids = routes.gather_ids(check.sock, fill)
router, cases, inv = check.inventory(ids)
snap = check.wait_settled(seconds=20)
check.say(f"settled at revision {snap['revision']}, newest event {snap['newest_event']}, leader {snap['leader']}")
check.reads(cases, inv)
groups = {}
for e in check.PAIRS:
    g = groups.setdefault(e["group"], [0, 0, 0, 0, 0])
    g[0] += 1
    g[1] += e["status"][0] == e["status"][1]
    g[2] += not e["body_diffs"]
    g[3] += not e["header_diffs"]
    g[4] += e["equal"]
check.say("group: pairs, same status, same body, same headers, all equal")
for k, v in groups.items():
    check.say(f"  {k}: {v}")
final = check.snapshot()
check.require("leader unchanged", final["leader"] == snap["leader"], f"{snap['leader']} -> {final['leader']}")
check.require("every read pair equal", all(e["equal"] for e in check.PAIRS), f"{sum(e['equal'] for e in check.PAIRS)} of {len(check.PAIRS)}")
(run_dir / "rerun-reads" / "pairs.json").write_text(json.dumps(check.PAIRS, indent=1))
with gzip.open(run_dir / "rerun-reads" / "answers.jsonl.gz", "wt") as f:
    for row in check.STORE:
        f.write(json.dumps(row) + "\n")
(run_dir / "rerun-reads" / "results.json").write_text(json.dumps({"checks": check.CHECKS, "info": check.INFO, "groups": groups}, indent=1, default=str))
sys.exit(0 if all(c["ok"] for c in check.CHECKS) else 1)
