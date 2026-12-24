#!/usr/bin/env python3
"""Counts for the IDM-004 note, from ``cases.jsonl.gz``, ``cases.tsv`` and ``seeds.jsonl`` of a run folder.

    python3 summarize.py DIR
"""

import collections
import gzip
import json
import sys
from pathlib import Path

d = Path(sys.argv[1])
cases = [json.loads(l) for l in gzip.open(d / "cases.jsonl.gz", "rt")]
seeds = [json.loads(l) for l in open(d / "seeds.jsonl")]
import io
rows = [l.rstrip("\n").split("\t") for l in (gzip.open(d / "cases.tsv.gz", "rt") if (d / "cases.tsv.gz").exists() else open(d / "cases.tsv"))][1:]
print("cases", len(cases), "seeds", len(seeds), "expectations", len(rows), "failed expectations", sum(1 for r in rows if r[3] == "0"))
by = collections.OrderedDict()
for c in cases:
    name = c["case"].split(".", 1)[1]
    b = by.setdefault(name, dict(n=0, first_ok=0, reps=0, same_status=0, same_json=0, same_bytes=0, quick=0, rev_first=0, rev_rep=0, ev_first=0, ev_rep=0))
    b["n"] += 1
    b.setdefault("label_ok", 0)
    b["first_ok"] += 200 <= c["first_status"] < 300
    for r in c["reps"]:
        b["reps"] += 1
        b["same_status"] += r["same_status"]
        b["same_json"] += r["same_json"]
        b["same_bytes"] += r["same_bytes"]
        b["quick"] += r["quick_equal"]
    b["rev_first"] += c["revision"][1] - c["revision"][0]
    b["rev_rep"] += c["revision"][2] - c["revision"][1]
    b["ev_first"] += c["events"][1] - c["events"][0]
    b["ev_rep"] += c["events"][2] - c["events"][1]
print("%-26s %4s %9s %11s %9s %10s %9s %8s %8s %8s %8s" % ("call", "n", "first 2xx", "reps", "status=", "json=", "bytes=", "d.rev1", "d.rev2", "d.ev1", "d.ev2"))
for k, b in by.items():
    print("%-26s %4d %9d %11d %9d %10d %9d %8d %8d %8d %8d" % (k, b["n"], b["first_ok"], b["reps"], b["same_status"], b["same_json"], b["same_bytes"],
                                                            b["rev_first"], b["rev_rep"], b["ev_first"], b["ev_rep"]))
x = [c for c in cases if "L2." in c["case"]]
if x:
    print("L2 (label after a later label): cases", len(x), "repeats", sum(len(c["reps"]) for c in x), "repeats with the first label", sum(1 for c in x for r in c["reps"] if r["label"] and r["label"].startswith("one-")))
m = [c for c in cases if "M1." in c["case"]]
for c in m:
    print("M1 (machine removal): first", c["first_status"], c["first_body"], "repeats", [(r["status"], r["removed"], r["same_bytes"]) for r in c["reps"]], "revision", c["revision"], "events", c["events"])
first = collections.Counter(c["ctls"][0] for c in cases)
rep = collections.Counter(m for c in cases for m in c["ctls"][1:])
print("first request through", dict(first), "repeats through", dict(rep))
print("leader at start of seed", dict(collections.Counter(s["leader_start"] for s in seeds)), "changed within a seed:", sum(1 for s in seeds if s["leader_start"] != s["leader_end"]))
seeds = [x for x in seeds]
loads = [float(s["load_start"]) for s in seeds]
print("host load at the start of a seed: min %.2f max %.2f" % (min(loads), max(loads)), "seconds per seed min %.0f max %.0f" % (min(s["seconds"] for s in seeds), max(s["seconds"] for s in seeds)))
runs = [c for c in cases if c["case"].endswith("crons.runs.trigger")]
print("run cases", len(runs), "starts after first", collections.Counter(c["starts_first"] for c in runs), "after repeats", collections.Counter(c["starts_after"] for c in runs),
      "runs in list", collections.Counter(c["runs"] for c in runs), "distinct run ids", len({c["run_id"] for c in runs}))
for nm in ("apps.restart", "apps.rollback"):
    cs = [c for c in cases if c["case"].endswith(nm)]
    print(nm, "cases", len(cs), "container starts after first", collections.Counter(c["starts_first"] for c in cs), "after repeats", collections.Counter(c["starts_after"] for c in cs),
          "generation 0->1->2", collections.Counter((c["gen0"], c["gen1"], c["gen2"]) for c in cs))
fails = collections.Counter((r[1].split(".", 1)[1] if "." in r[1] else r[1], r[2].split(" ")[0]) for r in rows if r[3] == "0")
print("failed expectations by call and kind", dict(fails))
