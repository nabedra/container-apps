#!/usr/bin/env python3
"""COR-103: figures for the note from one run's per-seed.json.gz and events-m1.json.gz.  Usage: stats.py OUT_DIR"""
import collections
import gzip
import json
import os
import statistics
import sys

d = sys.argv[1]
per = json.load(gzip.open(os.path.join(d, "per-seed.json.gz"), "rt"))
ev = json.load(gzip.open(os.path.join(d, "events-m1.json.gz"), "rt"))
sc, jd = per["scenario"], per["judged"]
seeds = sorted(int(k) for k in sc)
print("seeds", len(seeds))
print("events read", len(ev), "types", dict(collections.Counter(e["type"] for e in ev)))
print("missing per seed", {s: sum(x[-1] for x in jd[str(s)]["missing"]) for s in seeds if jd[str(s)]["missing"]} or "none")
print("extra per seed", {s: sum(x[-1] for x in jd[str(s)]["extra"]) for s in seeds if jd[str(s)]["extra"]} or "none")
print("app.degraded per seed", collections.Counter(sum(1 for e in jd[str(s)]["events"] if e[1] == "app.degraded") for s in seeds))
print("expected/observed sizes", collections.Counter((jd[str(s)]["n_expected"], jd[str(s)]["n_observed"]) for s in seeds))
print("strict reading: extra per seed", collections.Counter(tuple(map(tuple, jd[str(s)]["strict_reading_extra"])) == () for s in seeds), "(True = none)")
ex = [x for s in seeds for x in jd[str(s)]["strict_reading_extra"]]
print("strict reading extras by type", dict(collections.Counter(x[0] for x in ex)))
print("fail_slot draws", dict(collections.Counter(sc[str(s)]["draw"]["fail_slot"] for s in seeds)))
print("controller of each call (step, via) counts", dict(collections.Counter(m for s in seeds for _, m in sc[str(s)]["controllers"])))
dg = [sc[str(s)]["probe"].get("degraded_ts_after_set_s") for s in seeds]
dg = [x for x in dg if x is not None]
print("seeds with an app.degraded event", len(dg))
if dg:
    print("app.degraded committed (s after the file was created) min/median/max", min(dg), statistics.median(dg), max(dg))
held = [sc[str(s)]["probe"]["held_s"] for s in seeds]
print("failure held (s) min/median/max", min(held), statistics.median(held), max(held))
nready = []
for s in seeds:
    polls = sc[str(s)]["probe"]["polls"]
    nready.append((sum(1 for p in polls if p.get("ready") is False), len(polls)))
print("polls of the failing pod in the 60 s window: not ready / all", collections.Counter(nready))
print("degraded message example", sc["1"]["probe"].get("degraded_data"))
print("status after the probe passed", dict(collections.Counter(json.dumps(sc[str(s)]["status_after_probe"], sort_keys=True) for s in seeds)))
print("b pod state", dict(collections.Counter((p["state"], p["ready"]) for s in seeds for p in sc[str(s)]["b_pods"])))
print("b message prefix", dict(collections.Counter(p["message"][:34] for s in seeds for p in sc[str(s)]["b_pods"])))
print("deploy actions", dict(collections.Counter((k, sc[str(s)][k]["action"]) for s in seeds for k in ("deploy", "update", "scale_down"))))
print("unresolvable tag", dict(collections.Counter((sc[str(s)]["deploy_c"]["status"], sc[str(s)]["deploy_c"]["code"]) for s in seeds)))
# order facts per seed
bad = []
for s in seeds:
    evs = jd[str(s)]["events"]
    first = {}
    for i, t, a, p, m in evs:
        first.setdefault((t, p or a), i)
    A = sc[str(s)]["A"]
    for pid in (sc[str(s)]["pods"]["0"]["id"], sc[str(s)]["pods"]["1"]["id"]):
        if not (first[("pod.scheduled", pid)] < first[("pod.started", pid)] < first[("pod.ready", pid)] < first[("pod.draining", pid)] < first[("pod.stopped", pid)]):
            bad.append((s, pid))
    chain = [first[(t, A)] for t in ("app.created", "app.updated", "app.degraded", "app.stopped", "app.deleted") if (t, A) in first]
    if chain != sorted(chain):
        bad.append((s, "app order"))
print("order faults (scheduled<started<ready<draining<stopped per pod; created<updated<degraded<stopped<deleted)", bad or "none")
