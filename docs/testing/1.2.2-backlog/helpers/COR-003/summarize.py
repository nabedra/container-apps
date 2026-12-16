#!/usr/bin/env python3
"""Prints the measured values of a COR-003 run: summarize.py OUT_DIR/results.json"""
import json
import sys

r = json.load(open(sys.argv[1]))
print("meta", r["meta"].get("nca_bin"), "load start", r["meta"]["load_start"], "load end", r["meta"].get("load_end"))
for tag, c in sorted(r["cases"].items()):
    b = c["baseline"]
    print(f"\n== sequence {tag} on {c['machine']}  leader before {c['leader_before']} after {c.get('leader_after')}  load {c['load_start']} -> {c['load_end']}")
    kinds = {}
    for x in b["containers"]:
        kinds[x["kind"]] = kinds.get(x["kind"], 0) + 1
    print("containers before:", kinds, "policies", sorted({x["policy"] for x in b["containers"]}), "pods on machine", b["pods_on_machine"])
    for v in ("stop", "start", "restart"):
        k = c["commands"][v]
        print(f"nca {v}: rc {k['rc']} took {k['t_ret'] - k['t_call']:.2f}s stdout {k['stdout']!r} stderr {k['stderr']!r}")
    print("is-active after stop (0 s, 10 s, 19 s):", [x["out"] for x in c["is_active"]["stop"]], "after start", c["is_active"]["start"]["out"], "after restart", c["is_active"]["restart"]["out"])
    s = c["status_after_stop"]
    print("status --json after stop: rc", s["rc"], "stdout", repr(s["stdout"]), "stderr", s["stderr"])
    print("running with cluster id after call: start", c["t_running_after_call"]["start"], "s, restart", c["t_running_after_call"]["restart"], "s")
    print("status attempts start:", [(a["after_call"], a["rc"], a["daemon"]) for a in c["status_attempts"]["start"]][:12])
    print("status attempts restart:", [(a["after_call"], a["rc"], a["daemon"]) for a in c["status_attempts"]["restart"]][:12])
    print("main pid", c["nca_unit"]["before"].get("MainPID"), c["nca_unit"]["stopped"].get("MainPID"), c["nca_unit"]["started"].get("MainPID"), c["nca_unit"]["restarted"].get("MainPID"))
    print("docker events counts since stop call:", c["docker_event_counts"])
    print("poller reads", c["poller_reads"], "errors", len(c["poller_errors"]), c["poller_errors"][:3])
    print("cluster event types", c["cluster_event_types"])
    print("daemon events", c["daemon_events"])
    print("stream", c["stream_requests"], "requests,", len(c["stream_failures"]), "failures")
    print("journal (restart):")
for x in r["checks"]:
    if not x["ok"]:
        print("FAILED" if x["required"] else "failed (info)", x["check"])
print("summary", r.get("summary"))
