#!/usr/bin/env python3
"""SEC-028: the tables of the note, made from the output directory of a run (aggregate.tsv, seeds.json, run.log).

    python3 summarize.py OUT_DIR > summary.txt
"""
import collections
import json
import statistics
import sys
from pathlib import Path

out = Path(sys.argv[1])
agg = collections.defaultdict(lambda: {"n": 0, "ok": 0, "status": collections.Counter(), "unclean": 0})
for line in (out / "aggregate.tsv").read_text().splitlines()[1:]:
    ph, kind, var, role, n, ok, st, unclean = line.split("\t")
    a = agg[(ph, kind, var, role)]
    a["n"] += int(n)
    a["ok"] += int(ok)
    a["unclean"] += int(unclean)
    for k, v in json.loads(st).items():
        a["status"][k] += v
data = json.loads((out / "seeds.json").read_text())
seeds = data["seeds"]
names = {"K1": "none", "K2": "empty", "K3": "Bearer x", "K4": "unknown id", "K5": "wrong secret", "K6": "expired 1 s earlier", "K7": "revoked",
         "X1": "wrong secret, other cluster id", "X2": "valid key in query", "X3": "valid key in cookie", "X4": "valid key, scheme Token"}


def fmt(st):
    return ", ".join(f"{k} x{v}" for k, v in sorted(st.items()))


print(f"seeds: {sorted(int(s) for s in seeds)}")
print("\n## Block phase: calls, answered as expected, statuses (both header variants together)\n")
print("| Kind | Credential | voters m1 m2 m3 | members m6 m7 | standbys m4 m5 |")
print("|---|---|---|---|---|")
tot = collections.Counter()
for kind in names:
    cells = []
    for role in ("voter", "member", "standby"):
        a = {"n": 0, "ok": 0, "status": collections.Counter()}
        for var in ("without", "with"):
            b = agg.get(("block", kind, var, role))
            if b:
                a["n"] += b["n"]
                a["ok"] += b["ok"]
                a["status"].update(b["status"])
        cells.append(f"{a['ok']} of {a['n']} ({fmt(a['status'])})")
    print(f"| {kind} | {names[kind]} | " + " | ".join(cells) + " |")
for role in ("voter", "member", "standby"):
    for kind in ("K1", "K2", "K3", "K4", "K5", "K6", "K7"):
        for var in ("without", "with"):
            b = agg.get(("block", kind, var, role))
            if b:
                tot[(role, "n")] += b["n"]
                tot[(role, "ok")] += b["ok"]
print()
print("Kinds K1 to K7, the 5 machines of the record: " +
      f"{tot[('voter', 'ok')] + tot[('member', 'ok')]} of {tot[('voter', 'n')] + tot[('member', 'n')]} answered 401 unauthenticated with the error envelope only")
print("\n## The two variants, K1 to K7, 5 machines\n")
for var in ("without", "with"):
    n = sum(agg[("block", k, var, r)]["n"] for k in ("K1", "K2", "K3", "K4", "K5", "K6", "K7") for r in ("voter", "member") if ("block", k, var, r) in agg)
    ok = sum(agg[("block", k, var, r)]["ok"] for k in ("K1", "K2", "K3", "K4", "K5", "K6", "K7") for r in ("voter", "member") if ("block", k, var, r) in agg)
    print(f"- {var} client-set headers: {ok} of {n}")
print("\n## Cells not answered as expected\n")
bad = {k: v for k, v in agg.items() if k[0] == "block" and v["ok"] != v["n"]}
for k, v in sorted(bad.items()):
    print(f"- {k[1]} {k[2]} {k[3]}: {v['n'] - v['ok']} of {v['n']} not as expected ({fmt(v['status'])})")
if not bad:
    print("- none")
print("\n## Socket-only routes and peer relay endpoint (supplementary)\n")
for ph in ("socket", "peer", "join-no-version-header"):
    for kind in ("K1", "K2", "K3", "K4", "K5", "K6", "K7"):
        for role in ("voter", "standby", "member"):
            st = collections.Counter()
            n = ok = 0
            for var in ("-", "with", "without"):
                b = agg.get((ph, kind, var, role))
                if b:
                    n += b["n"]
                    ok += b["ok"]
                    st.update(b["status"])
            if n:
                print(f"- {ph} {kind} {role}: {n} calls ({fmt(st)})")
print("\n## Per seed\n")
print("| Seed | seconds | order of the blocks | K6 calls after the expiry (s) | blocks with identical dump | stored state | lanes overlap (s, min to max) | timeline 8 s | 12 s |")
print("|---|---|---|---|---|---|---|---|---|")
for s in sorted(seeds, key=int):
    sr = seeds[s]
    blocks = sr["blocks"]
    k6 = next(b for b in blocks if b["kind"] == "K6")["after_expiry"]
    same = sum(1 for b in blocks if b["same"])
    ov = [b["overlap"] for b in blocks]
    tl = sr["timeline"]
    t8 = f"{sum(1 for m in tl['cells']['8'].values() if m['status'] == 200)} of 7 are 200, sent {min(m['t_sent'] for m in tl['cells']['8'].values())} to {max(m['t_sent'] for m in tl['cells']['8'].values())}" if "cells" in tl else "-"
    t12 = f"{sum(1 for m in tl['cells']['12'].values() if m['status'] == 401)} of 7 are 401, sent {min(m['t_sent'] for m in tl['cells']['12'].values())} to {max(m['t_sent'] for m in tl['cells']['12'].values())}" if "cells" in tl else "-"
    print(f"| {s} | {sr['seconds']} | {' '.join(sr['order'])} | {k6['min']} to {k6['max']} (median {k6['median']}) | {same} of {len(blocks)} | "
          f"{'identical' if sr['stored_same'] else 'DIFFERENT ' + str(sr['stored_diff'])} | {min(ov)} to {max(ov)} | {t8} | {t12} |")
print("\n## SDK at 8 s and 12 s\n")
for s in sorted(seeds, key=int):
    tl = seeds[s]["timeline"]
    if "sdk" in tl:
        print(f"- seed {s}: through {tl['sdk_machine']}: 8 s {tl['sdk']['8']['outcome']} (started {tl['sdk']['8']['t0']} s), 11 s {tl['sdk']['11']['outcome']}, 12 s {tl['sdk']['12']['outcome']} (started {tl['sdk']['12']['t0']} s)")
print("\n## Positive controls\n")
pr = sum(seeds[s]["positive_reads"]["n"] for s in seeds)
pb = sum(seeds[s]["positive_reads"]["bad"] for s in seeds)
print(f"- admin key on the read routes of all controllers: {pr - pb} of {pr} answered 2xx")
lab = collections.Counter(f"{v['status']} {v['code']}" for s in seeds for v in seeds[s]["positive_writes"]["read_label"].values())
put = collections.Counter(v["status"] for s in seeds for v in seeds[s]["positive_writes"]["admin_put"].values())
print(f"- read key on POST machines/{{id}}:label through each controller: {dict(lab)}")
print(f"- admin key PUT secret through each controller: {dict(put)}")
lv = seeds[sorted(seeds, key=int)[0]].get("live")
if lv:
    print("\n## Live part (first seed)\n")
    n = sum(len(v) for v in lv["sdk"].values())
    ok = sum(1 for v in lv["sdk"].values() for x in v if x["outcome"] == "AuthenticationError")
    print(f"- SDK, wrong-secret and revoked keys, 10 routes x 7 controllers: {ok} of {n} raised AuthenticationError")
    print(f"- command line before revocation: {lv['cli_before_revoke']}")
    for m, c in lv["cli"].items():
        print(f"- command line after revocation through {m}: context add rc {c.get('context_add_rc')}, rc {c.get('rc')}, unauthenticated {c.get('unauthenticated')}, app ids printed {c.get('app_ids_printed')}")
if (out / "moves.json").exists():
    mv = json.loads((out / "moves.json").read_text())
    cls = collections.Counter(x["class"] for x in mv["steps"])
    print(f"\n## Steps whose state moved (moves.json): {len(mv['steps'])} steps, classes {dict(cls)}\n")
    for m in mv["moved"]:
        print(f"- seed {m['seed']} step {m['step']}: class {m['class']}, {m['calls']} calls of which {m['bad_calls']} not refused as expected, dump {'same' if m['dump_same'] else m['dump_diff']}, "
              f"stored tables {m['tables']}, events {m['event_types']}" + (f", reasons {m['reasons']}" if m["reasons"] else ""))
        for e in m["events"]:
            print(f"    event {e['cursor']} {e['type']} app {e['app_id']} machine {e['machine_id']} ids {e['ids']} t_rel {e.get('t_rel')}")
print("\n## Notes\n")
print(json.dumps(data["notes"], default=str)[:1500])
