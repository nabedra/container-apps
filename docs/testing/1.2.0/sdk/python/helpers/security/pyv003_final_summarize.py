#!/usr/bin/env python3
"""Print the strict-scan events of a pyv003_final.py trace (counts only, no credential text)."""

import json
import sys

EVENTS = ("strict scanner", "strict counted set", "information only (strict forms)",
          "frozen forms only (unchanged definitions)", "write-body echo composition",
          "residual readable text (in process)", "strict negative controls")

for path in sys.argv[1:]:
    rows = [json.loads(line) for line in open(path, encoding="utf-8") if line.startswith("{")]
    print(path)
    for row in rows:
        if row["event"] in EVENTS:
            body = {key: value for key, value in row.items() if key not in ("event", "t")}
            print(f"  {row['event']}: {json.dumps(body, sort_keys=True)}")
        elif row["event"] == "check" and row["name"].startswith(("strict", "residual")):
            print(f"  check {'ok' if row['ok'] else 'FAILED'}: {row['name']}")
        elif row["event"] == "summary":
            print(f"  checks {row['checks']}, passed {row['passed']}, failed {row['failed']}")
