#!/usr/bin/env python3
"""Counts of one or more seeds.jsonl[.gz] of run.py: tally.py FILE...
Prints the seeds, the calls and their exit codes per case, the checks that were false, and where the repeats of the leave fell
relative to the daemon's restart into the left state (by the leaving machine's own clock)."""
import collections
import gzip
import json
import sys

rows = []
for path in sys.argv[1:]:
    with (gzip.open if path.endswith(".gz") else open)(path, "rt") as f:
        rows += [json.loads(line) for line in f]
done = [r for r in rows if "cases" in r and len(r["cases"]) == 3]
print(f"seeds {len(rows)} ({min(r['seed'] for r in rows)}..{max(r['seed'] for r in rows)}), with three cases {len(done)}, with an error {[r['seed'] for r in rows if 'error' in r]}")
for kind in ("label", "leave", "drain"):
    cs = [(r["seed"], c) for r in rows for c in r.get("cases", []) if c["kind"] == kind]
    calls = [x for _, c in cs for x in c["calls"]]
    false = collections.defaultdict(list)
    n = collections.Counter()
    for seed, c in cs:
        for k in c["checks"]:
            name = k["check"].split(" (sent")[0]
            n[name] += 1
            if not k["ok"]:
                false[name].append(seed)
    print(f"{kind}: cases {len(cs)}, calls {len(calls)}, exit codes {dict(collections.Counter(x['rc'] for x in calls))}, "
          f"target a voter {sum(c['target_was_voter'] for _, c in cs)}, standbys at start {dict(collections.Counter(len(c['standbys0']) for _, c in cs))}, "
          f"checks judged {sum(n.values())}, false {sum(map(len, false.values()))}")
    for name, seeds in false.items():
        print(f"  FALSE in {len(seeds)} of {n[name]}: {name[:130]} seeds {seeds}")
rep = [(r["seed"], x, c["restart"]) for r in rows for c in r.get("cases", []) if c["kind"] == "leave" for x in c["restart"]["repeats"]]
print(f"leave repeats {len(rep)}: exit 0 {sum(x['rc'] == 0 for _, x, _ in rep)}; where they were started {dict(collections.Counter(x['where'] for _, x, _ in rep))}")
aimed = [(s, x, rs) for s, x, rs in rep if x["aimed"]]
print(f"aimed repeats {len(aimed)}: inside the restart {sum(x['where'] == 'inside' for _, x, _ in aimed)}, exit 0 {sum(x['rc'] == 0 for _, x, _ in aimed)}")
for s, x, rs in aimed:
    print(f"  seed {s:2} aim {rs['aim']:9} sent {x['sent_after_first']} s after the first, {x['sent_after_previous']} s after the second, "
          f"{x['sent_after_down']} s after socket down (down for {rs['seconds']} s): {x['where']}, rc {x['rc']}")
others = [(s, x) for s, x, _ in rep if not x["aimed"] and x["where"] != "before, ended before it"]
print(f"other repeats that met the restart: {[(s, x['call'], x['where'], x['rc']) for s, x in others if x['where'] == 'inside']} inside; "
      f"{sum(x['where'].startswith('before, under') for _, x in others)} under way across it")
gaps = [x["sent_after_previous"] for _, x, _ in rep if not x["aimed"]]
if gaps:
    print(f"not aimed: sent {min(gaps)} to {max(gaps)} s after the previous call")
secs = sorted(c["restart"]["seconds"] for r in rows for c in r.get("cases", []) if c["kind"] == "leave" and c["restart"]["seconds"])
if secs:
    print(f"restart: socket not listening {secs[0]} to {secs[-1]} s")
