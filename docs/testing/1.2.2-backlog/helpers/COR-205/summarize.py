#!/usr/bin/env python3
"""One line per check of a COR-205 run, then the measured values. Usage: summarize.py OUT_DIR/results.json"""
import json
import sys

r = json.load(open(sys.argv[1]))
print("seed", r["meta"].get("seed"), "leader", r["meta"].get("leader_id"), "load start", r["meta"].get("load_start"), "load end", r["meta"].get("load_end"))
for x in r["checks"]:
    print(("ok    " if x["ok"] else "FALSE ") + ("" if x["required"] else "(info) ") + x["check"])
print()
a1 = r["cases"].get("a1", {})
print("a1 base", a1.get("base"), "gone after stop s", a1.get("gone_after_stop_s"), "ready after start s", a1.get("ready_after_start_s"))
for d in a1.get("redeploys", []):
    print("a1 redeploy", {k: d[k] for k in ("label", "via", "action", "revision", "deployment")}, "containers", d.get("containers"),
          "views", {m: (v["revision"], v["generation"], v["cluster_revision"], v["history"], v["stopped"], v["running_pods"]) for m, v in d.get("views_after", {}).items()})
print("a1 docker", json.dumps(a1.get("docker"), default=str)[:400])
a2 = r["cases"].get("a2", {})
print("a2", a2.get("redeploys"))
c1 = r["cases"].get("c1", {})
for k in ("occurrences", "deploy", "pause", "identical_redeploy", "timeout_redeploy", "resume", "runs_at_B4_plus_20", "first_run_seen_after_B4_s", "polls_while_paused",
          "docker_creates_after_B4"):
    print("c1", k, c1.get(k))
print()
for t in r["timeline"]:
    print(t["t"], "load", t["load"], t["event"])
print("summary", r.get("summary"))
