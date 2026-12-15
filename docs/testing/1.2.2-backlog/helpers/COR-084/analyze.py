#!/usr/bin/env python3
"""COR-084: judge the four result files m1-http, m1-internal, m2-http, m2-internal in OUT_DIR. Exit 1 when a check fails.

A combination meets the record when
  * websocket: 1,000 of 1,000 messages echoed in order and equal, the connection carried nothing for at least
    300 s after the last echo (and was not readable or closed just before), and one more message was echoed;
  * event stream (/sse): 60 events, seq 0..59 in order, every latency (arrival - the server's write time) <= 1.0 s.
The plain chunked response is judged with the same stream rule and reported next to it.
Usage: analyze.py OUT_DIR [--control]   (--control: only the stream rule, and the first-event delay > 50 s is printed.)"""
import json
import os
import sys

OUT = sys.argv[1]
CONTROL = "--control" in sys.argv
combos = [("m1", "http"), ("m1", "internal"), ("m2", "http"), ("m2", "internal")]
fails = []
rows = []


def check(name, ok, detail=""):
    print(f"{'ok  ' if ok else 'FAIL'} {name} {detail}")
    if not ok:
        fails.append(name)


for m, mode in combos:
    name = f"{m}/{mode}"
    try:
        r = json.load(open(os.path.join(OUT, f"{m}-{mode}.json")))
    except Exception as exc:  # noqa: BLE001
        check(f"{name}: result file", False, str(exc))
        continue
    check(f"{name}: no client error", "error" not in r, r.get("error", ""))
    ws = r.get("ws")
    if ws:
        e = ws.get("echo", {})
        check(f"{name}: upgrade answered 101 with the right accept", ws.get("handshake", {}).get("accept_ok") is True, ws.get("handshake", {}).get("status_line", ""))
        check(f"{name}: 1000 messages echoed in order", e.get("sent") == 1000 and e.get("echoed_in_order") == 1000, f"{e.get('echoed_in_order')}/{e.get('sent')} mismatches {e.get('mismatches')}")
        b = ws.get("before_last_message", {})
        check(f"{name}: idle >= 300 s with the socket quiet", b.get("idle_s", 0) >= 300 and not b.get("socket_readable_or_closed", True), str(b))
        check(f"{name}: message after idle echoed", ws.get("last", {}).get("echoed") is True, str(ws.get("last")))
    for kind in ("sse", "chunked"):
        s = r.get(kind)
        if not s:
            continue
        lat = s.get("latency", {})
        n = len(s.get("events", []))
        required = kind == "sse"
        check(f"{name}: {kind} 60 events each within 1 s" + ("" if required else " (additional)"), bool(s.get("ok")),
              f"events {n}, latency min {lat.get('min')} median {lat.get('median')} max {lat.get('max')}, first event {s.get('first_event_after_request_s')} s after the request")
        rows.append((name, kind, n, lat.get("min"), lat.get("median"), lat.get("max"), s.get("first_event_after_request_s"), s.get("total_s")))
        if CONTROL:
            check(f"{name}: {kind} first event after more than 50 s (control)", (s.get("first_event_after_request_s") or 0) > 50)

print()
print("| combination | stream | events | min s | median s | max s | first event after request s | response s |")
print("|---|---|---:|---:|---:|---:|---:|---:|")
for x in rows:
    print("| " + " | ".join(str(v) for v in x) + " |")
print()
print("FAILED: " + ", ".join(fails) if fails else "ALL CHECKS PASS")
sys.exit(1 if fails else 0)
