#!/usr/bin/env python3
"""COO-006: per-node result tables from OUT_DIR/results.json and OUT_DIR/requests.jsonl.gz. Prints them and writes
OUT_DIR/summary.txt. Usage: summarize.py OUT_DIR"""

import collections
import gzip
import json
import os
import sys

out = sys.argv[1]
res = json.load(open(os.path.join(out, "results.json")))
recs = [json.loads(line) for line in gzip.open(os.path.join(out, "requests.jsonl.gz"), "rt")]
lines = []
P = lines.append
P(f"seeds {res['seeds']} live-pass {res['live']}; topology voters {res['topology']['voters']} standbys {res['topology']['standbys']} "
  f"workers {res['topology']['workers']}; load average at start {res['load_start']} at end {res['load_end']}")
P("")
P("Standbys: requests answered like the leader (same status; same error code for a failing request; same body for it)")
P(f"{'node':5s} {'kind':14s} {'built to':9s} {'requests':>8s} {'same status':>11s} {'same code':>9s} {'same error':>10s} {'no-error':>8s}")
tab = collections.OrderedDict()
for r in recs:
    if "standby" not in r:
        continue
    key = (r["node"], r["name"], "succeed" if r["built_to_succeed"] else "fail")
    t = tab.setdefault(key, collections.Counter())
    s, l = r["standby"], r["leader_twin"]
    t["n"] += 1
    t["status"] += s["status"] == l["status"]
    t["code"] += s["code"] == l["code"]
    t["err"] += s["error"] == l["error"] if not r["built_to_succeed"] else 0
    t["noerr"] += s["code"] is None
for key in sorted(tab, key=lambda k: (k[0], int(next(r["kind"] for r in recs if r.get("name") == k[1])), k[2])):
    t = tab[key]
    P(f"{key[0]:5s} {key[1]:14s} {key[2]:9s} {t['n']:8d} {t['status']:11d} {t['code']:9d} "
      f"{(t['err'] if key[2] == 'fail' else '-'):>10} {(t['noerr'] if key[2] == 'succeed' else '-'):>8}")
P("")
tot = collections.defaultdict(collections.Counter)
for r in recs:
    if "standby" in r:
        t = tot[r["node"]]
        t["n"] += 1
        t["succeed"] += r["built_to_succeed"]
        t["fail"] += not r["built_to_succeed"]
        t["same_status"] += r["standby"]["status"] == r["leader_twin"]["status"]
        t["same_code"] += r["standby"]["code"] == r["leader_twin"]["code"]
P(f"{'standby':8s} {'writes':>7s} {'succeed':>8s} {'fail':>5s} {'same status as leader':>22s} {'same code as leader':>20s}")
for n, t in sorted(tot.items()):
    P(f"{n:8s} {t['n']:7d} {t['succeed']:8d} {t['fail']:5d} {t['same_status']:22d} {t['same_code']:20d}")
P("")
P(f"{'worker':7s} {'requests':>9s} {'with key':>9s} {'no key':>7s} {'403 forbidden':>14s}")
w = collections.defaultdict(collections.Counter)
for r in recs:
    if "answer" in r:
        t = w[r["node"]]
        t["n"] += 1
        t["key"] += r["with_key"]
        t["nokey"] += not r["with_key"]
        t["403"] += r["answer"]["status"] == 403 and r["answer"]["code"] == "forbidden"
for n, t in sorted(w.items()):
    P(f"{n:7s} {t['n']:9d} {t['key']:9d} {t['nokey']:7d} {t['403']:14d}")
P("")
P("Per seed: standby writes, worker requests, overlapping requests (a over b, b over a), revision at start -> end, seconds, load average (start -> end)")
for s in res["per_seed"]:
    P(f"seed {s['seed']:3d}: {s['standby_requests']:4d} {s['worker_requests']:4d} overlap {s['overlap'][0]:3d}/{s['overlap'][1]:3d} "
      f"revision {s['r_start']}->{s['r_end']} {s['seconds']:6.1f} s load {s['load_start']}->{s['load_end']} leader {s['leader']} order {s['order']}")
P("")
P(f"checks: {sum(res['checks'].values())}; failed: {res['failure_total']}")
for k, v in sorted(res["checks"].items()):
    P(f"  {k:52s} {v:6d}   failed {res['failed'].get(k, 0)}")
if res["failures"]:
    P("first failures:")
    for f in res["failures"][:15]:
        P(f"  seed {f['seed']} {f['check']}: {f['detail']}")
txt = "\n".join(lines)
open(os.path.join(out, "summary.txt"), "w").write(txt + "\n")
print(txt)
