#!/usr/bin/env python3
"""COR-034: summary of results.json. Usage: summarize.py OUT_DIR   (prints text; redirect to summary.txt)."""
import json
import os
import statistics
import sys

r = json.load(open(os.path.join(sys.argv[1], "results.json")))
seeds = r["seeds"]
print("meta:", {k: v for k, v in r["meta"].items() if k != "seeds"} | {"seeds": f"{seeds[0]['seed']}..{seeds[-1]['seed']}" if seeds else None})
print()
print("seed  deploy_via observer_via order        pause  ready_s  load_call load_ready cleanup_s  call_s")
for s in seeds:
    print(f"{s['seed']:4d}  {s['deploy_via']:10s} {s['observer_via']:12s} {s['order']:12s} {s['pause_before']:5.2f}  "
          f"{(s.get('ready_s') if s.get('ready_s') is not None else float('nan')):7.2f}  {s.get('load_at_call', 0):8.2f} {s.get('load_at_ready', 0):10.2f} {s.get('cleanup_s', 0):9.1f}  {s.get('call_s', 0):6.3f}")
ok = [s["ready_s"] for s in seeds if s.get("ready_s") is not None]
if ok:
    print()
    print(f"seeds ready: {len(ok)} of {len(seeds)}; ready_s min {min(ok):.2f} median {statistics.median(ok):.2f} max {max(ok):.2f}; "
          f"load at call min {min(s['load_at_call'] for s in seeds):.2f} max {max(s['load_at_call'] for s in seeds):.2f}")
    top = sorted(seeds, key=lambda s: -(s.get("ready_s") or 0))[:3]
    print("slowest:", [(s["seed"], s["ready_s"], s["load_at_call"]) for s in top])
    print("deploy via:", {m: sum(1 for s in seeds if s["deploy_via"] == m) for m in ("m1", "m2", "m3")}, "order:",
          {o: sum(1 for s in seeds if s["order"] == o) for o in ("web,worker", "worker,web")})
bad = [c for c in r["checks"] if not c["ok"]]
print()
print(f"checks: {len(r['checks'])}; not ok: {len(bad)}")
for c in bad:
    print("  NOT OK" + ("" if c.get("required", True) else " (optional)") + ":", c["check"])
if r.get("partB"):
    B = r["partB"]
    print()
    print("part B:", {k: B.get(k) for k in ("ready_s", "load_at_call", "load_at_ready", "leader", "uptime_start", "uptime_end", "deployment_status", "revision_before", "revision_after")})
    print("deploy client:", {k: B.get("deploy_client", {}).get(k) for k in ("exit", "deployment", "revision", "action")})
    dc = B.get("deploy_client", {})
    if dc:
        print(f"  call {dc['t_return'] - dc['t_call']:.3f} s, client closed {dc['t_closed'] - dc['t_call']:.3f} s after the call started, process exited {dc['t_exit'] - dc['t_call']:.3f} s after")
    print("pods:")
    for p in B.get("pods", []):
        print("  ", p["id"], p["app"], p["slot"], p["machine"], "gen", p["generation"], p["state"], p["ready"], p["image"])
    print("polls:", B.get("polls"))
    print("sampler:", B.get("sampler"))
    print("images before:", B.get("images_before"))
    print("images after:", B.get("images_after"))
    print("containers at ready:", json.dumps(B.get("containers_at_ready"), indent=0))
    for a, c in B.get("cli", {}).items():
        print(f"cli {a}: rc {c['rc_json']}/{c['rc_text']}\n{c['text']}")
