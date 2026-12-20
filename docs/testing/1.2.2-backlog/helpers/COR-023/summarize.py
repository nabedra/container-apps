#!/usr/bin/env python3
"""Tables from the raw data of check.py. Usage: summarize.py OUT_DIR   (reads OUT_DIR/raw.json.gz, prints text)."""
import collections
import gzip
import json
import sys

R = json.load(gzip.open(sys.argv[1] + "/raw.json.gz", "rt"))
LET = "abchw"
NAME = {"a": "app a", "b": "app b", "c": "cron", "h": "handler", "w": "webhook"}
print("cluster", R["cluster"])
print("end", R["end"])
print()
print("seed | controller order (first deploys, rest) | picked A/B reader | load start..end")
tot = collections.Counter()
for s, S in sorted(R["seeds"].items(), key=lambda kv: int(kv[0])):
    p = S["plan"]
    print(f"{s:>4} | {p['controller_order']} | initial deploy {S['initial_deploy']['out']['action']} rev {S['initial_deploy']['out']['revision']} | "
          f"batch of C docs {S['batch_c']['action']} rev {S['batch_c']['revision']} (before {S['batch_c']['before']}) | load {p['load_start']}..{p['load_end']}")
    print(f"       audit: {S['audit']['fields_audited']} fields, at default {len(S['audit']['at_default'])}, rules {S['audit']['rule_kinds']}, exceptions {S['audit']['exceptions']}")
    for k in LET:
        r = S["res"][k]
        judged = [x for x in r["redeploy"] if not x["literal"]]
        lit = [x for x in r["redeploy"] if x["literal"]]
        acts = collections.Counter(x.get("action") for x in judged)
        fw = r["fieldwise"]
        tot[k, "leaves"] += fw["leaves"]
        tot[k, "bad"] += len(fw["bad"])
        tot[k, "judged"] += len(judged)
        tot[k, "unchanged"] += sum(1 for x in judged if x["action"] == "unchanged")
        tot[k, "revision_equal"] += sum(1 for x in judged if x["revision"] == r["rev_before"][0])
        tot[k, "literal_refused"] += sum(1 for x in lit if not x["ok"])
        tot[k, "literal"] += len(lit)
        print(f"       {NAME[k]:8s} {r['id']:7s} picked A@{r['picked']['A']} B@{r['picked']['B']} meta {r['meta_in_read']} A==B {r['eq']['A==B']} A==C {r['eq']['A==C']} "
              f"leaves {fw['leaves']} bad {len(fw['bad'])} order-changed {len(fw['order_changed'])} only-in-read {fw['only_in_read']} "
              f"redeploy {dict(acts)} rev {r['rev_before']}->{r['rev_after']} ver {r['version_before_after']} hist {r['history_before_after']}")
print()
for k in LET:
    print(f"{NAME[k]:8s} leaves compared {tot[k,'leaves']}, differing {tot[k,'bad']}; judged deploys {tot[k,'judged']}, unchanged {tot[k,'unchanged']}, "
          f"answer revision equal {tot[k,'revision_equal']}; literal deploys refused {tot[k,'literal_refused']} of {tot[k,'literal']}")
print("kept texts scanned for canaries:", R["leaks"])

# distribution of the controllers and the times of the answers
ctl = collections.Counter()
route = collections.Counter()
times = collections.defaultdict(list)
first = collections.Counter()
for S in R["seeds"].values():
    first[S["plan"]["controller_order"][0]] += 1
    for k in LET:
        for x in S["res"][k]["redeploy"]:
            if not x["literal"]:
                ctl[x["controller"]] += 1
                route[x["route"]] += 1
                times[x["route"]].append(x["t"][1] - x["t"][0])
print("controller of the initial batch deploy (nca deploy on):", dict(first))
print("controller of the 450 judged re-deploys:", dict(ctl), " by route:", dict(route))
loads = [float(S["plan"][k]) for S in R["seeds"].values() for k in ("load_start", "load_end")]
LO, HI = min(loads), max(loads)
for r, v in sorted(times.items()):
    v = sorted(v)
    print(f"answer time of a judged re-deploy by {r}: n {len(v)}, median {v[len(v)//2]*1000:.0f} ms, max {v[-1]*1000:.0f} ms (host load {LO} to {HI} during the run)")
orders = collections.Counter()
for S in R["seeds"].values():
    for k in LET:
        for o in S["res"][k]["fieldwise"]["order_changed"]:
            orders[NAME[k], o["path"]] += 1
print("order changes between the deployed file and the read (list, count over 10 seeds):", dict(orders))
