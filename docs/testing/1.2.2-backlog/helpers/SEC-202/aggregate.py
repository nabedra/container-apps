#!/usr/bin/env python3
"""SEC-202: the observed matrix (route, method, scope, status) from the per-call file of a run.

Usage: aggregate.py cells.tsv.gz > matrix-observed.md

One row per request row of the matrix; one column per credential; each cell is the statuses seen over all seeds ("403 x20").
The columns read, infrastructure, deploy and admin come from the refused and permitted phases of the matrix (admin from the
admin phase); the join tokens (value and inner bearer) and no key from the refused phase; "workers" holds every status seen
from both workers over all nine credentials. Standard library only."""
import collections
import csv
import gzip
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import matrix202 as M  # noqa: E402

COLS = ["read", "infrastructure", "deploy", "admin", "join-as-worker", "join-as-controller", "join-as-worker/inner",
        "join-as-controller/inner", "none"]


def cell(counter) -> str:
    return ", ".join(f"{s} x{n}" for s, n in sorted(counter.items())) if counter else "-"


def main(path: str) -> None:
    rows = collections.OrderedDict()
    seen = collections.defaultdict(lambda: collections.defaultdict(collections.Counter))
    workers = collections.defaultdict(collections.Counter)
    bad = collections.Counter()
    with gzip.open(path, "rt") as f:
        for r in csv.DictReader(f, delimiter="\t"):
            ph, key = r["phase"], r["key"]
            if ph == "worker":
                workers[r["row"]][r["status"]] += 1
                continue
            if ph == "refuse" or ph.startswith("permit-"):
                rid = r["row"]
                rows.setdefault(rid, (r["method"], r["route"]))
                seen[rid][key][r["status"]] += 1
                if r["verdict"] != "ok" or r["dump"].startswith("DIFF"):
                    bad[(rid, key)] += 1
    print("| Row | Method and route | " + " | ".join(COLS) + " | workers (9 credentials, 2 workers) |")
    print("|---|---|" + "---|" * (len(COLS) + 1))
    order = {r.id: i for i, r in enumerate(M.ROWS)}
    for rid, (method, route) in sorted(rows.items(), key=lambda kv: order.get(kv[0], 999)):
        cells = [cell(seen[rid][c]) for c in COLS]
        print(f"| `{rid}` | `{route}` | " + " | ".join(cells) + f" | {cell(workers[rid])} |")
    print()
    print(f"{len(rows)} rows. Cells whose verdict was FAIL or whose dump differed: {sum(bad.values())}"
          + (f" ({dict(bad)})" if bad else ""))


if __name__ == "__main__":
    main(sys.argv[1])
