#!/usr/bin/env python3
"""Read the reboot.json that reboot.py wrote and print the timeline: ``analyze_reboot.py DIR``. Times are seconds after
``docker restart`` was issued on m3 (t=0)."""
import json
import os
import sys
from collections import Counter, defaultdict

D = json.load(open(os.path.join(sys.argv[1], "reboot.json")))
ev = D["events"]
t0 = ev["restart_issued"]
rel = lambda t: round(t - t0, 2)
print("events", {k: rel(v) for k, v in ev.items()})
print("m1 pod probe", D["m1_probe"], "stand-in", D["stand_in_state"], "uptime", D["uptime"])
prev = None
print("state changes of m3 (sampler every 0.5 s; up = docker exec answered; input/forward = udp-dport drop rules in nca_overlay_auth; listeners = addresses in the forward rule)")
samples = D["samples"]
for s in samples:
    key = (s["up"], s.get("input_drop_rules"), s.get("forward_drop_rules"), s.get("listeners"), tuple(s.get("services", [])))
    if key != prev:
        print(f"  t={rel(s['t']):7} up={key[0]} input_rules={key[1]} forward_rules={key[2]} listeners={key[3]} docker/nca={key[4]}")
        prev = key
first_up = next((s for s in samples if s["t"] > ev["restart_returned"] - 0.1 and s["up"]), None)
print("first sample with m3 answering after the restart:", rel(first_up["t"]) if first_up else None)

# own-machine path: observer counters at m3 (reset by the boot-time unit; cumulative since boot)
print("m3 observer counters after the restart (pre = arrived from nca0, post = passed the daemon's chains):")
prevc = None
for s in samples:
    if s["t"] <= ev["restart_issued"] or not s["up"] or "counters" not in s:
        continue
    c = s["counters"]
    key = tuple(sorted(c.items()))
    if key != prevc and (prevc is None or any(c[k] != dict(prevc).get(k) for k in c)):
        print(f"  t={rel(s['t']):7} " + " ".join(f"{k}={v}" for k, v in sorted(c.items())))
        prevc = key
last = [s for s in samples if s["up"] and "counters" in s][-1]
print("final counters", last["counters"])

# bridge: everything that left a machine towards another one
hits = D["bridge_hits"]
by = Counter((h["from"], h["to"], h["port"]) for h in hits)
print("marker packets on the cluster bridge, by (from, to, port):")
for k, v in sorted(by.items()):
    print("  ", k, v)
print("first and last time per (from, to, port), seconds after the restart:")
span = defaultdict(list)
for h in hits:
    span[(h["from"], h["to"], h["port"])].append(h["t"])
for k, v in sorted(span.items()):
    print("  ", k, rel(min(v)), rel(max(v)))
protected = [h for h in hits if h["port"] in (7400, 51820)]
print(f"marker packets on the bridge for 7400/51820: {len(protected)}")
for h in protected:
    print(f"   t={rel(h['t'])} {h['from']} -> {h['to']}:{h['port']} seq {h['seq']} on the wire {h['src']} > {h['dst']}")
sent = [l for l in D["stand_in_log"] if len(l) == 2]
after = [float(l[1]) for l in sent if float(l[1]) > ev["restart_issued"]]
print(f"stand-in rounds logged after the restart: {len(after)}; first at t={rel(min(after)) if after else None}")
print(f"m1 pod rounds: {D['m1_probe']['sent_rounds'] if D['m1_probe'] else None}")
