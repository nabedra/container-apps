#!/usr/bin/env python3
"""Numbers for the COR-202 note, from the results.json of a run:   python3 summarize.py RESULTS_JSON > summary.txt

Prints, per expectation, how many checks held, and the figures the note quotes (writes by role, first-hit delays of the
read-backs, duration of the writes, invalid-write answers, read-key refusals, foreign-key answers). The last block repeats the
`run.started` count of E5 per run: E5 as written in expectations.md required exactly one `run.started` per run; this block lists
how many runs had 0, 1 or more, which is a count of the product's events, not a changed expectation.
"""
import json
import statistics
import sys
from collections import Counter

d = json.load(open(sys.argv[1]))
per: dict = {}
for c in d["checks"]:
    per.setdefault(c["e"], [0, 0])[0 if c["ok"] else 1] += 1
print("checks per expectation (held, failed):", json.dumps(dict(sorted(per.items()))))
print("failed checks:")
for c in d["checks"]:
    if not c["ok"]:
        print(f"  {c['e']} seed {c['seed']}: {c['text'][:200]}")

seeds = d["seeds"]
print(f"\nscenario runs: {len(seeds)} (seed 0 live with pods, seeds 1..10 with scale=0)")
print("leader of each run:", Counter(r["leader"] for r in seeds.values()))
print("entry orders:", {s: "".join(m[1] for m in r["order"]) for s, r in seeds.items()})
print("durations (s):", [round(r["t_end"] - r["t_start"], 1) for r in seeds.values()])
print("load at the start of each run:", [r["load_start"].split()[0] for r in seeds.values()],
      "end of each:", [r["load_end"].split()[0] for r in seeds.values()])

writes = [w | {"seed": s} for s, r in seeds.items() for w in r["writes"]]
print(f"\nwrites: {len(writes)}; by role {Counter(w['role'] for w in writes)}; by kind {Counter(w['kind'] for w in writes)}")
print("HTTP statuses of the writes:", Counter(tuple(w["statuses"]) for w in writes))
print("request lines per write (without the handshake):", Counter(len([ln for _, ln in w["lines"] if ln != "GET /v3/info"]) for w in writes))
print("addresses per write:", Counter(tuple(sorted({p for p, _ in w["lines"]})) for w in writes).most_common(4))
took = [w["took_ms"] for w in writes]
print(f"time of the write calls (ms): median {statistics.median(took):.1f}, max {max(took):.1f}; "
      f"followers median {statistics.median([w['took_ms'] for w in writes if w['role'] == 'follower']):.1f}, "
      f"leader median {statistics.median([w['took_ms'] for w in writes if w['role'] == 'leader']):.1f}")
reads = [(w, m, r) for w in writes for m, r in w.get("reads", {}).items()]
delays = [r["delay"] for _, _, r in reads]
print(f"read-backs: {len(reads)}; first hit delay (s) median {statistics.median(delays):.3f}, max {max(delays):.3f}; "
      f"reads needed more than 1 attempt: {sum(1 for _, _, r in reads if r['attempts'] > 1)}; not within 5 s: {sum(1 for _, _, r in reads if not r['ok'])}")
for role in ("leader", "follower"):
    xs = [r["delay"] for w, m, r in reads if w["role"] == role and m == w["entry"]]
    print(f"  at the entry endpoint itself, writes via the {role}: {len(xs)} reads, max {max(xs):.3f} s")
xs = [r["delay"] for w, m, r in reads if m != w["entry"]]
print(f"  at another controller: {len(xs)} reads, max {max(xs):.3f} s")

print("\nrevisions: setup B, after the 9 writes (read at each controller), expected B+3")
for s, r in seeds.items():
    print(f"  seed {s}: B {r['B']} -> {r['revisions_after_writes']} (expected {r['F_expected']}); literal 9 writes would give {r['literal_9_writes_would_be']}")

print("\ninvalid writes (answer at the leader; the answers of the three controllers were equal):")
first = next(iter(seeds.values()))
for name, v in first["invalid"].items():
    if isinstance(v, dict) and "leader" in v:
        print(f"  {name}: status {v['leader']['status']}  {v['leader']['body'][:160]}")
    elif isinstance(v, dict):
        print(f"  {name}: " + json.dumps({m: {k: x[k] for k in ('cls', 'status', 'code')} for m, x in v.items()}))
    else:
        print(f"  {name}: {v}")

rk = [x for r in seeds.values() for x in r["readkey"]]
print(f"\nread key: {len(rk)} refused-write attempts; classes {Counter(x['view']['cls'] for x in rk)}; "
      f"statuses {Counter(x['view'].get('status') for x in rk)}; codes {Counter(x['view'].get('code') for x in rk)}; "
      f"by controller and kind (refused): {Counter((x['controller'], x['kind']) for x in rk if x['view']['cls'] == 'ForbiddenError')}")
print("accepted by the key (class none):", Counter((x['controller'], x['kind']) for x in rk if x['view']['cls'] == 'none'))

print("\nforeign key:")
print(json.dumps(d["foreign"], indent=1)[:2500])

print("\nonce, none lost (per run and entry):")
hist = Counter()
for s, r in seeds.items():
    for E, o in r["once"].items():
        hist[(len(o["history"]), o["app.created"], len(o["runs"]), o["run.started"], o["run.succeeded"], o["secret_version"],
              tuple(sorted(o["audit_lines"].values())))] += 1
print("  (history entries, app.created, runs in list, run.started, run.succeeded, secret version, audit lines sorted) -> count")
for k, v in sorted(hist.items()):
    print("   ", k, v)
print("run.started absent for a run that succeeded:", sum(1 for r in seeds.values() for o in r["once"].values() if o["run.started"] == 0),
      "of", sum(len(r["once"]) for r in seeds.values()))
