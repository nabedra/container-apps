#!/usr/bin/env python3
"""FT-014: numbers derived from the raw files of one run. Usage: summarize.py OUT_DIR  (standard library only).

Prints, per phase: the abandonment and retry times of the stalled pull (the pod's own state and message, and
Docker's journal on m2), the start-failure back-off between attempts, what the stub saw (and who ended each
connection), and what the machine answered to its peers.
"""

import json
import os
import re
import sys
from datetime import datetime, timezone

OUT = sys.argv[1]


def jl(path):
    out = []
    with open(path) as f:
        for line in f:
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    return out


def epoch(stamp):
    main, _, frac = stamp.rstrip("Z").partition(".")
    return datetime.strptime(main, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp() + float("0." + (frac or "0"))


def stub():
    return jl(os.path.join(OUT, "stub", "connections.jsonl"))


def main():
    stalls = [json.loads(l.split(" STALL_DEPLOY ", 1)[1])["answered"] for l in open(os.path.join(OUT, "run.log")) if " STALL_DEPLOY " in l]
    phases = [p for p, _ in zip("ab", stalls)]
    for p, t0 in zip(phases, stalls):
        port = 5000 if p == "a" else 5001
        print(f"== phase {p}: stalled deploy answered at epoch {t0:.3f}, port {port}")
        pods = [r for r in jl(os.path.join(OUT, f"stall-pod-{p}.jsonl")) if r["t"] >= t0 - 1]
        last = None
        for r in pods:
            row = r["pods"][0] if r["pods"] else {}
            key = (row.get("state"), row.get("message"))
            if key != last:
                print(f"   pod state at t0{r['t'] - t0:+.2f} s: {row.get('state')} ready={row.get('ready')} message={row.get('message')!r}")
                last = key
        never_ready = not any(x.get("ready") for r in pods for x in r["pods"])
        print(f"   stalled pod ready at any of {len(pods)} samples: {not never_ready}; last sample at t0{pods[-1]['t'] - t0:+.0f} s")
        opens = sorted(r["t"] for r in stub() if r.get("event") == "open" and r["port"] == port and r["peer"].startswith("172.31.237.12:") and r["t"] >= t0 - 1)
        # a new attempt starts with a connection to /v2/ ; group the connections of m2 into attempts by the TLS probe
        tls = sorted(r["open"] for r in stub() if r.get("event") == "closed" and r["port"] == port and r["peer"].startswith("172.31.237.12:") and r.get("first") == "tls-client-hello" and r["open"] >= t0 - 1)
        print(f"   attempts (first connection of each, s after t0): {[round(t - t0, 1) for t in tls]}")
        if len(tls) > 1:
            print(f"   gaps between attempts: {[round(b - a, 1) for a, b in zip(tls, tls[1:])]}")
        if p == "a":
            ends = sorted((r["open"], r["close"]) for r in stub() if r.get("event") == "closed" and r["port"] == port and r["peer"].startswith("172.31.237.12:") and r.get("first", "").startswith("GET /v2/") and r["open"] >= t0 - 1)
            gaps = [round(tls[i + 1] - e[1], 2) for i, e in enumerate(ends[: len(tls) - 1])]
            print(f"   pause between the end of an attempt (HTTP connection closed by Docker) and the next attempt: {gaps} s")
        else:
            layer = sorted((r for r in stub() if r.get("event") == "closed" and r["port"] == port and "layer_half_sent_at" in r and r["open"] >= t0 - 1), key=lambda r: r["open"])
            for r in layer:
                print(f"   layer connection {r['id']}: opened t0{r['open'] - t0:+.1f} s, half ({r['bytes_out']} bytes) sent, ended by {r['closed_by']} after {r['duration_s']} s")
        j = os.path.join(OUT, f"journal-docker-{p}.txt")
        if os.path.exists(j):
            posts, cancels = [], []
            for line in open(j):
                m = re.search(r'time="([^"]+)Z" level=\w+ msg="(Calling POST /images/create[^"]*|Not continuing with pull after error: context canceled)', line)
                if m and "stall" in line or (m and "context canceled" in line):
                    (posts if m.group(2).startswith("Calling") else cancels).append(epoch(m.group(1)))
            print(f"   dockerd POST /images/create at t0{[round(t - t0, 2) for t in posts]}; 'Not continuing with pull after error: context canceled' at t0{[round(t - t0, 2) for t in cancels]}")
            if p == "b":
                print(f"   pull runs (POST to cancel): {[round(c - q, 2) for q, c in zip(posts, cancels)]} s; next POST after a cancel: {[round(q2 - c, 2) for c, q2 in zip(cancels, posts[1:])]} s")
        rounds = jl(os.path.join(OUT, f"peers-{p}.jsonl"))
        times = [float(r["peer_curl_m1_to_m2"]["out"].split()[1]) for r in rounds]
        codes = sorted({r["peer_curl_m1_to_m2"]["out"].split()[0] for r in rounds})
        print(f"   peer rounds: {len(rounds)}, http codes {codes}, slowest curl m1->m2 {max(times):.3f} s, m2 'nca status' max {max(r['m2_status']['s'] for r in rounds):.2f} s, "
              f"m1's view of m2 {sorted({r['machines_seen_by_m1'].get('m2') for r in rounds})}, m2 admin API max {max(r['m2_admin_api']['s'] for r in rounds):.2f} s")
    print("== stub connections left open when the stub was stopped")
    for r in stub():
        if r.get("closed_by") == "stub-stopped":
            print(f"   port {r['port']} id {r['id']} from {r['peer']}: open {r['duration_s']} s, {r['bytes_out']} bytes sent")


main()
