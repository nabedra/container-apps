#!/usr/bin/env python3
"""Table of a COR-106 run: summarize.py RUN_DIR  (the folder with seeds/*.json.gz and results.json)."""
import glob
import gzip
import json
import os
import re
import sys

d = sys.argv[1]
rows = []
tot = dict(equal=0, of=0, dup=0, err=0, cli=0, watch=0, pages=0, req=0, bytes_eq=0, empty=0, events=0, seeds=0)
for p in sorted([q for q in glob.glob(os.path.join(d, "seeds", "*.json.gz")) if re.fullmatch(r"\d+\.json\.gz", os.path.basename(q))], key=lambda p: int(os.path.basename(p).split(".")[0])):
    s = json.load(gzip.open(p, "rt"))
    sm = s["summary"]
    cli = sum(r["equal"] for r in s["cli"])
    wat = sum(r["equal"] for r in s["watch"])
    n_types = len(s["oracle"]["types"])
    rows.append((s["seed"], s["B"], s["H"], s["N"], n_types, f'{sm["equal"]}/{sm["of"]}', sm["with_duplicate_or_at_or_below_cursor"],
                 sm["loop_or_error"], sm["bytes_equal_on_5_nodes"], sm["pages"], sum(s["requests"].values()), f"{cli}/5", f"{wat}/5",
                 s["read_seconds"], s["uptime_start"].split("load average:")[-1].strip().split(",")[0],
                 s["uptime_end"].split("load average:")[-1].strip().split(",")[0]))
    if s["seed"] != 0:
        tot["seeds"] += 1
        tot["equal"] += sm["equal"]
        tot["of"] += sm["of"]
        tot["dup"] += sm["with_duplicate_or_at_or_below_cursor"]
        tot["err"] += sm["loop_or_error"]
        tot["cli"] += cli
        tot["watch"] += wat
        tot["pages"] += sm["pages"]
        tot["req"] += sum(s["requests"].values())
        tot["bytes_eq"] += sm["bytes_equal_on_5_nodes"]
        tot["empty"] += sm["empty_expected"]
        tot["events"] += s["N"]
print("seed\tB\tH\tN\ttypes\tequal\twith_dup\tloop/err\tbytes_eq(of 50)\tpages\trequests\tCLI\twatch\tread_s\tload_start\tload_end")
for r in rows:
    print("\t".join(str(x) for x in r))
print("TOTAL (seeds != 0):", tot)
res = os.path.join(d, "results.json")
if os.path.exists(res):
    R = json.load(open(res))
    bad = [r for r in R if not r["ok"]]
    print(f"rows {len(R) - len(bad)} of {len(R)} pass")
    for r in bad[:40]:
        print("FAIL", r["seed"], r["name"], r["detail"][:300])
