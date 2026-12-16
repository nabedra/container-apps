#!/usr/bin/env python3
"""RES-203: print the per-trial table and the CPU windows from the files a run leaves in its output directory.

Usage: summarize.py OUT_DIR [TRIALS]      (OUT_DIR holds trial-NN.json and run.log; TRIALS defaults to the number of trial files)
Standard library only. Reads files, changes nothing.
"""
import glob
import json
import os
import sys

d = sys.argv[1]
n = int(sys.argv[2]) if len(sys.argv) > 2 else len(glob.glob(os.path.join(d, "trial-*.json")))
for k in range(1, n + 1):
    r = json.load(open(os.path.join(d, f"trial-{k:02d}.json")))
    h = r["host_during_burst"] or {}
    print(f"T{k:02d} first={r['first_victim']} kills={r['n_kills']} kill_lines={r['kill_lines_in_window']} signal_spread_s={r['signal_spread_s']} "
          f"p1_running_again_after_kernel_kill_s={r['p1_restart_s_after_kernel_kill']} load1={r['load_before'][0]}->{r['load_after'][0]} "
          f"host_idle_cores={h.get('host_idle_cores')} host_psi_cpu_some_avg10={h.get('psi_cpu_some_avg10_max')} mem_available_MiB={r['mem_available_MiB']}")
    for x in r["kernel_kills"]:
        print("    kernel kill:", x["app"], "rss_MiB", x["victim_anon_rss_MiB"], "limit_MiB", x["limit_MiB"], "footprint_MiB", x["footprint_at_kill_MiB"], "kernel_top_score_is_victim", x["argmax_matches_victim"],
              "top (pid, rss MiB, adj, points):", [(t["pid"], round(t["rss_pages"] / 256, 1), t["adj"], t["points"]) for t in x["top_scores"][:4]])
    print("    at die:", [(i["app"], i["exit_code"], i["oom_killed"], i["status"]) for i in r["inspect_at_die"]], "| docker oom events:", [o[0] for o in r["docker_oom"]],
          "| P3:", {a: b for a, b in r["container_after"]["res203-p3"].items() if a in ("new_start", "oom_killed", "restart_count", "running")})
    print("    P1 pod:", [(round(t["t"] - r["t_signal"], 1), t.get("state"), t.get("ready"), (t.get("message") or "")[:50]) for t in r["pod_trace"] if t["app"] == "res203-p1"])
log = os.path.join(d, "run.log")
if os.path.exists(log):
    for line in open(log):
        if " CPU_PHASE " in line:
            j = json.loads(line.split(" CPU_PHASE ", 1)[1])
            print(j["run"], "|", j["phase"], "|", {a: [w["cores"] for w in v] for a, v in j["windows"].items()}, "| host idle cores", [x["host_idle_cores"] for x in j["host"]],
                  "| host psi cpu some avg10", [x["psi_cpu_some_avg10_max"] for x in j["host"]], "| loadavg1", [x["loadavg1_max"] for x in j["host"]], "| starved", j["starved"],
                  "| machine cgroup periods/throttled", j["machine_throttle"])
