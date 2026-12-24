#!/usr/bin/env python3
"""Tables for the note of IDM-202 from ``cases.tsv`` and ``runs.jsonl.gz`` of one campaign directory.

    python3 summarize.py ../../evidence/assets/IDM-202 [> summary.txt]
"""
import collections
import gzip
import json
import statistics
import sys
from pathlib import Path

d = Path(sys.argv[1])
rows = [l.rstrip("\n").split("\t", 5) for l in open(d / "cases.tsv")][1:]
runs = [json.loads(l) for l in gzip.open(d / "runs.jsonl.gz", "rt")]
print(f"runs {len(runs)}, expectation rows {len(rows)}, failed {sum(r[4] == '0' for r in rows)}")
print("\nper expectation (held of rows):")
by = collections.OrderedDict()
for r in rows:
    by.setdefault(r[3], [0, 0])
    by[r[3]][1] += 1
    by[r[3]][0] += r[4] == "1"
for n, (a, b) in by.items():
    print(f"  {a:4d} of {b:4d}  {n[:150]}")
print("\nper kind and entry (rows held of rows):")
for kind in dict.fromkeys(r["kind"] for r in runs):
    cells = []
    for ent in ("m1", "m2", "m4"):
        rs = [r for r in rows if r[1] == kind and r[2] == ent]
        cells.append(f"{ent} {sum(r[4] == '1' for r in rs)}/{len(rs)}")
    print(f"  {kind:16s} " + "  ".join(cells))
print("\nentry controller role (leader of each run):", dict(collections.Counter((r["entry"], r["role"]) for r in runs)))
print("leader values seen:", sorted({r["leader"] for r in runs}))
print("client per-attempt timeout (s), runs per value:", dict(sorted(collections.Counter(r["client_timeout"] for r in runs).items())))
print("\neffects settled seen, per kind (entries m1,m2,m4 order of CONTROLLERS):")
for kind in dict.fromkeys(r["kind"] for r in runs):
    print(f"  {kind:16s}", dict(collections.Counter(str(r.get("effects_settled")) for r in runs if r["kind"] == kind)),
          "at commit:", dict(collections.Counter(r.get("effects_commit") for r in runs if r["kind"] == kind)))
print("\nrequests with the key per run:", dict(collections.Counter(len(r["requests_with_key"]) for r in runs)))
print("retry body JSON-equal to the original apart from request_id:", sum(bool(r.get("same_json")) for r in runs), "of", len(runs),
      "; byte-identical:", sum(bool(r.get("same_bytes")) for r in runs))
commit = [r["t_commit_seen"] - r["t_first_in"] for r in runs if r.get("t_commit_seen")]
answer = [[e for e in r["requests_with_key"] if e["role"] == "first"][0]["t_daemon_answer"] - r["t_first_in"] for r in runs if r["requests_with_key"]]
gap = [[e for e in r["requests_with_key"] if e["role"] == "retry"][0]["t_forward"] - r["t_commit_seen"] for r in runs
       if r.get("t_commit_seen") and any(e["role"] == "retry" for e in r["requests_with_key"])]
fmt = lambda xs: f"min {min(xs):.3f} median {statistics.median(xs):.3f} max {max(xs):.3f} (n {len(xs)})"
print("\nseconds from the first request's arrival to the daemon's answer:", fmt(answer))
print("seconds from the first request's arrival to the commit seen in the state:", fmt(commit))
print("seconds from the commit seen to the retry forwarded:", fmt(gap))
print("retries forwarded before the commit was seen:", sum(g < 0 for g in gap))
print("restart runs, Docker create events of the app:",
      dict(collections.Counter(sum(a[1] == "create" for a in r.get("docker_actions", [])) for r in runs if r["kind"] == "restart")))
