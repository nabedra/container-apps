#!/usr/bin/env python3
"""CON-013: the requests made for an allocation after a newer generation was committed, one by one.

    python3 late.py OUT_DIR

Written after the counted run, to say what its two failing lines are made of; it judges nothing. For each
such create or start: the delay after the commit, how Docker answered, how long the machine's own view
still listed the allocation as active, when the cluster committed the pod's retirement (`pod.draining`
or `pod.stopped`), and whether the container ever ran. Writes OUT_DIR/late.tsv and prints the counts.
"""
import collections
import gzip
import json
import os
import statistics
import sys

OUT = sys.argv[1]


def read(name):
    path = os.path.join(OUT, name)
    opener = open
    if not os.path.exists(path):
        path, opener = path + ".gz", gzip.open
    with opener(path, "rt") as f:
        return [json.loads(x) for x in f if x.strip()]


attempts = read("attempts.jsonl")
events = sorted(read("events.jsonl"), key=lambda e: e["id"])
driver = read("driver.jsonl")
apps = {r["app"] for r in driver if r.get("step") == "plan"}
# (app, cluster revision) -> when the client had the receipt of that deploy: surely after the commit.
answered = {(r["app"], r["revision"]): r["answered"] for r in driver if r.get("step", "").startswith("deploy ")}

commit = {}
for e in events:
    if e["type"] in ("app.created", "app.updated") and e["app_id"] in apps:
        commit.setdefault((e["app_id"], e["data"]["generation"]), e)


def superseding(app, gen):
    later = [e for (a, g), e in commit.items() if a == app and g > gen]
    return min(later, key=lambda e: e["id"]) if later else None


retired = {}
for e in events:
    if e["type"] in ("pod.draining", "pod.stopped"):
        retired.setdefault(e["data"]["pod_id"], e)

views = {}
for name in os.listdir(OUT):
    if name.startswith("views-"):
        m = name.split("-")[1].split(".")[0]
        held, versions = {}, []
        for row in read(name.removesuffix(".gz")):
            if "error" in row or "end" in row:
                continue
            held = dict(held)
            for k in row["del"]:
                held.pop(k, None)
            held.update(row["set"])
            versions.append((row["lo"], row["hi"], held))
        views[m] = versions

events_of_docker = collections.defaultdict(list)
for name in os.listdir(OUT):
    if name.startswith("docker-events-"):
        for e in read(name.removesuffix(".gz")):
            events_of_docker[e["id"]].append(e["e"])

rows = []
for r in attempts:
    if r["op"] not in ("create", "start"):
        continue
    app = r["alloc"].split("/")[0]
    s = superseding(app, r["gen"])
    if app not in apps or s is None or r["t"] <= s["timestamp"] / 1000:
        continue
    key = f"{r['alloc']}|{r['gen']}|{r['at']}"
    listed = [v for v in views[r["m"]] if v[1] <= r["t"] and key in v[2]]
    dropped = next((v[1] for v in views[r["m"]]
                    if v[1] > r["t"] and v[2].get(key, [None])[0] != "active"), None)
    slot = r["alloc"].rsplit("/", 1)[1]
    pod = f"{app}:{slot}:{r['at']}"
    gone = retired.get(pod)
    cid = r.get("cid")
    rows.append({
        "app": app, "gen": r["gen"], "at": r["at"], "m": r["m"], "op": r["op"],
        "after_commit": round(r["t"] - s["timestamp"] / 1000, 3),
        "after_answer": round(r["t"] - answered[(app, s["data"]["revision"])], 3),
        "answer": "injected failure" if r.get("injected") else r.get("status"),
        "view_dropped_after_request": None if dropped is None else round(dropped - r["t"], 3),
        "view_dropped_after_commit": None if dropped is None else round(dropped - s["timestamp"] / 1000, 3),
        "retired_after_commit": None if gone is None else round((gone["timestamp"] - s["timestamp"]) / 1000, 3),
        "ran": "start" in events_of_docker.get(cid, []) if cid else None,
        "destroyed": "destroy" in events_of_docker.get(cid, []) if cid else None,
        "seen_listed": bool(listed),
    })

with open(os.path.join(OUT, "late.tsv"), "w") as f:
    if rows:
        f.write("\t".join(rows[0]) + "\n")
        for r in rows:
            f.write("\t".join(str(v) for v in r.values()) + "\n")


def spread(values):
    v = sorted(x for x in values if x is not None)
    return f"{v[0]} / {statistics.median(v):.3f} / {v[-1]} s (min / median / max, {len(v)})" if v else "none"


print("requests after the newer commit:", len(rows), dict(collections.Counter((r["op"], str(r["answer"])) for r in rows)))
print("by generation:", dict(collections.Counter(r["gen"] for r in rows)))
print("allocations they belong to:", len({(r["app"], r["at"], r["gen"]) for r in rows}))
print("delay after the commit:", spread(r["after_commit"] for r in rows))
for op in ("create", "start"):
    print(f"  {op}:", spread(r["after_commit"] for r in rows if r["op"] == op))
print("made after the deploy call had answered:", sum(1 for r in rows if r["after_answer"] > 0))
print("made after the cluster had committed the retirement of the pod:",
      sum(1 for r in rows if r["retired_after_commit"] is not None and r["after_commit"] > r["retired_after_commit"]))
print("made while the machine's view still listed the allocation as active:",
      sum(1 for r in rows if r["view_dropped_after_request"] is None or r["view_dropped_after_request"] > 0))
print("the machine's view dropped the allocation, after the commit:", spread(r["view_dropped_after_commit"] for r in rows))
print("the cluster committed its retirement, after the commit:", spread(r["retired_after_commit"] for r in rows))
print("containers that ran (a Docker start event):", sum(1 for r in rows if r["ran"]))
print("containers destroyed:", sum(1 for r in rows if r["destroyed"]), "of", sum(1 for r in rows if r["destroyed"] is not None))
