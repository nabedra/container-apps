#!/usr/bin/env python3
"""The numbers of "The first check's own data, read again" in evidence/cluster_link/VLINK-005.md, from the
first check's kept assets. It reads files only.

  python3 -I reread.py
"""
import datetime
import gzip
import json
import os

BASE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../../evidence/cluster_link/assets/VLINK-005/full")


def lines(name):
    with gzip.open(os.path.join(BASE, name), "rt", errors="replace") as f:
        for line in f:
            try:
                yield json.loads(line)
            except ValueError:
                continue


def iso(t):
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%H:%M:%S.%f")[:-3]


rows = sorted(lines("app.jsonl.gz"), key=lambda r: r["wall"])
episodes = []
for r in (r for r in rows if r["ms"] > 990):
    if episodes and r["wall"] - episodes[-1][-1]["wall"] < 30:
        episodes[-1].append(r)
    else:
        episodes.append([r])
print("episodes of requests over 990 ms:")
for e in episodes:
    print(f"  {iso(e[0]['wall'])} to {iso(e[-1]['wall'])}: {len(e)} requests, {sum(not r['ok'] for r in e)} failed, "
          f"{sum(r['n'] % 2 for r in e)} with an odd number")

start = datetime.datetime(2026, 12, 22, 17, 53, 42, 850000, tzinfo=datetime.timezone.utc).timestamp()
print("from 17:53:42.85 to 17:53:46.5 (n, sent, ms, answered, client late ms):")
for r in rows:
    if start <= r["wall"] <= start + 3.65:
        print(f"  {r['n']} {iso(r['wall'])} {r['ms']} {r['ok']} {r['late_ms']}")

results = json.load(open(os.path.join(BASE, "results.json")))
switched = results["scenarios"]["4"]["t0"]
print("calls at the website in the 500 period, s after the switch:",
      [round(c["t"] / 1000 - switched, 2) for c in lines("calls.jsonl.gz") if switched <= c["t"] / 1000 < switched + 120])
