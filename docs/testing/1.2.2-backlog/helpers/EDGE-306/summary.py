#!/usr/bin/env python3
"""EDGE-306: counts of one run, from its records.json. Usage: summary.py RUN_DIR"""
import collections
import json
import sys
from pathlib import Path

recs = json.loads((Path(sys.argv[1]) / "records.json").read_text())
print("invocations", len(recs), "meeting the expectation", sum(1 for r in recs if r.get("ok")))
for exp in ("reject", "accept"):
    rs = [r for r in recs if r.get("expect") == exp]
    print(f"\n{exp}: {len(rs)} invocations, rows {sorted({r['row'] for r in rs})}")
    by = collections.Counter((r["layer"], r["answer"].get("kind"), r["answer"].get("stage", ""), r["answer"].get("status"), r["answer"].get("code")) for r in rs)
    for k, v in sorted(by.items(), key=str):
        print("  answer", k, v)
    if exp == "reject":
        print("  revision unchanged:", sum(1 for r in rs if r["revision_before"] == r["revision_after"]))
        print("  every watched version unchanged:", sum(1 for r in rs if r["versions_before"] == r["versions_after"]))
        print("  apps and jobs list unchanged:", sum(1 for r in rs if r.get("apps_list_unchanged")))
        print("  API state keys changed (none):", sum(1 for r in rs if r.get("api_changed") == []))
        print("  stored tables changed (none):", sum(1 for r in rs if r.get("stored_changed") == {}))
        print("  idempotency rows added, total over invocations:", sum(sum(r["idempotency_rows_added"].values()) for r in rs if r.get("idempotency_rows_added")))
    else:
        print("  revision +1:", sum(1 for r in rs if r["revision_after"] == r["revision_before"] + 1))
        print("  every declared id at version == revision:", sum(1 for r in rs if r.get("ok")))
print("\nsettled dump before:", sum(1 for r in recs if r.get("settled_before")), " three controllers equal before:", sum(1 for r in recs if r.get("controllers_equal_before")))
for r in recs:
    if not r.get("ok"):
        print("not met:", r["row"], r["layer"], r["mode"], "; ".join(r.get("problems", []))[:200])
