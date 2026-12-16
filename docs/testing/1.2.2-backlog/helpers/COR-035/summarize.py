#!/usr/bin/env python3
"""One line per check of a COR-035 run, then the measured values of each cycle. Usage: summarize.py OUT_DIR/results.json"""
import json
import sys

r = json.load(open(sys.argv[1]))
for x in r["checks"]:
    print(("ok    " if x["ok"] else "FALSE ") + ("" if x["required"] else "(info) ") + x["check"])
print()
for name, c in r["cases"].items():
    print(f"== {name} via {c['via']} scale {c['scale']}  load at the stop {c.get('load_at_stop')}")
    print("stop call s", c.get("stop_call_s"), " last container gone by s", c.get("last_container_gone_by_s"), " stopped for s", c.get("stopped_window"))
    print("sigterm to exit s", c.get("sigterm_to_exit_s"))
    print("ready after start s", c.get("ready_after_s"), " final state", c.get("final_app_state"), " poll reads in 30 s", c.get("poll_count_30s"),
          " poll errors", len(c.get("poll_errors", [])))
    print("pod listing (s after stop, pods listed, states)", c.get("pod_listing_timeline", [])[:10])
    print("others unchanged B/S/C", c.get("others_changed"), " raw declaration keys that differ", c.get("decl_raw_diff"))
    print("second stop", {k: c["second_stop"][k] for k in ("answer", "revision", "event_head")} if c.get("second_stop") else None)
    print("second start", {k: c["second_start"][k] for k in ("answer", "revision", "event_head")} if c.get("second_start") else None)
    if c.get("leader_restart"):
        print("leader restart", c["leader_restart"])
    if c.get("tag_move"):
        print("tag move", c["tag_move"])
    if c.get("digest"):
        print("digest", c["digest"])
    print("events in the stop phase", c.get("events_stop_phase"))
    print("events in the start phase", c.get("events_start_phase"))
print()
for t in r["timeline"]:
    print(t["t"], "load", t["load"], t["event"])
print("summary", r.get("summary"))
