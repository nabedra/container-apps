"""Prints the figures of the note from a run's raw data: summarise.py RUN_DIR."""
import collections, gzip, json, os, re, sys
run = sys.argv[1]
recs = json.load(gzip.open(os.path.join(run, "seeds", "seeds.json.gz"), "rt"))
acc = [r for r in recs if r["deploy"]["accepted"]]
print("seeds", len(recs), "accepted", len(acc))
def stat(name, v):
    v = sorted(v)
    print(f"{name}: n={len(v)} min {v[0]} median {v[len(v)//2]} max {v[-1]}")
if not acc:
    sys.exit()
stat("ready_s from join command", [r["join"]["ready_s"] for r in acc])
stat("ready - first active", [round(r["join"]["ready_s"] - r["join"]["active_s"], 3) for r in acc])
stat("active_s", [r["join"]["active_s"] for r in acc])
stat("placed_s", [r["join"]["placed_s"] for r in acc])
stat("join took_s", [r["join"]["took_s"] for r in acc])
stat("longest sample gap", [r["join"]["longest_sample_gap_s"] for r in acc])
stat("window_s", [r["window_s"] for r in acc])
stat("deploy took_s", [r["deploy"]["took_s"] for r in acc])
stat("small ready after deploy s", [r["small_ready_s"] for r in acc])
stat("settle", [r["plan"]["settle"] for r in acc])
stat("load1 at join", [float(r["load_at_join"].split()[0]) for r in acc])
for r in sorted(acc, key=lambda r: -r["join"]["ready_s"])[:4]:
    j = r["join"]
    print("slowest", r["tag"], j["ready_s"], "active", j["active_s"], "placed", j["placed_s"], "load at join", r["load_at_join"], "at ready", j["load_at_ready"])
# committed events: pod.ready of the large apps minus machine.joined
d = []
for r in acc:
    ev = r["cluster_events"]
    joined = [e["timestamp"] for e in ev if e["type"] == "machine.joined"]
    ready = [e["timestamp"] for e in ev if e["type"] == "pod.ready" and e["app_id"] in (r["tag"] + "-cpu", r["tag"] + "-mem")]
    assert len(joined) == 1 and len(ready) == 2, (r["tag"], joined, ready)
    d.append(round((max(ready) - joined[0]) / 1000, 3))
stat("committed pod.ready(last large) - machine.joined", d)
stat("committed pod.ready(last large) - join command", [round(max(e["timestamp"] for e in r["cluster_events"] if e["type"] == "pod.ready" and e["app_id"] in (r["tag"] + "-cpu", r["tag"] + "-mem")) / 1000 - r["join"]["t0"], 3) for r in acc])
print("unplaced samples total", sum(r["unplaced_samples"] for r in acc), "bad", sum(len(r["unplaced_bad"]) for r in acc))
print("pending messages", collections.Counter(re.sub(r"s\d+", "sN", m) for r in acc for m in r["pending_message"].values()))
print("large machine of both", collections.Counter(tuple(sorted(c["machine"] for v in r["large_containers"].values() for c in v)) for r in acc))
print("large restarts", sum(c["restarts"] for r in acc for v in r["large_containers"].values() for c in v))
print("m4 ids distinct", len({r["join"]["large_machine"]["id"] for r in acc}))
small = [(a, v) for r in acc for a, v in r["baseline"].items()]
print("small pods compared", len(small), "by machine", collections.Counter(v["containers"][0]["machine"] for _, v in small))
print("moved", sum(len(r["moved"]) for r in acc), "small events in windows", sum(len(r["small_events_in_window"]) for r in acc))
print("docker events by action/kind", collections.Counter((e[2], "large" if e[3].endswith(("-cpu", "-mem")) else "small", "in-window" if 0 <= e[1] <= r["window_s"] else "before") for r in acc for e in r["docker_events"]))
for f in ("deploy_via", "join_via"):
    print(f, collections.Counter(r["plan"][f] for r in acc))
print("leader", collections.Counter(r["leader"] for r in acc))
lead = {"0000000000000001": "m1", "0000000000000002": "m2", "0000000000000003": "m3"}
print("deploy to leader", sum(r["plan"]["deploy_via"] == lead.get(r["leader"]) for r in acc), "join via leader", sum(r["plan"]["join_via"] == lead.get(r["leader"]) for r in acc))
print("first order position of large", collections.Counter(min(i for i, a in enumerate(r["plan"]["order"]) if a.endswith(("-cpu", "-mem"))) for r in acc))
print("distinct orders", len({tuple(a.split("-")[1] for a in r["plan"]["order"]) for r in acc}))
disk = json.load(gzip.open(os.path.join(run, "disk", "disk.json.gz"), "rt"))
if disk["deploy"]["accepted"]:
    print("disk", {k: v for k, v in disk["join"].items() if k != "large_machine"}, "load at join", disk["load_at_join"], disk["large_containers"], disk["moved"], disk["unplaced_samples"])
