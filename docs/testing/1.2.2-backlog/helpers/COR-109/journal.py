#!/usr/bin/env python3
"""COR-109 reading aid, not a check: the daemons' journal lines around the receipts later than 5 s and around a doubled receipt.

    journal.py OUTDIR            needs journal-m1.txt, journal-m2.txt, journal-m4.txt (journalctl -o short-iso-precise --utc -u nca,
                                 plain or .gz), rx.jsonl, round-NN.json, uptime.txt in OUTDIR; writes journal-late.txt

For each receipt later than 5 s after the commit: the seed, the event id and type, the commit time, the receipt time, the
latency, the queue it stood in (the receipts of the same path that arrived between the commit and this receipt, with the receiver's
pause of each), the 1-minute load average at the start and the end of the seed, and every journal line of the three controllers
that names the webhook, or is about raft health or leadership, from 1 s before the commit to 1 s after the receipt (at most 60
lines per receipt, then a count).
For each event received twice: both receipts, and every journal line of the controller the requests came from (the leader) from 5 s
before the first to 5 s after the second receipt.
"""
import datetime as dt
import gzip
import json
import re
import sys
from pathlib import Path

OUT = Path(sys.argv[1])
SUBNET_LAST = {"11": "m1", "12": "m2", "13": "m3", "14": "m4"}
HEALTH = re.compile(r"no quorum|quorum acknowledges|became leader|lost leader|stepp|HeartbeatWorker|vote|election|term|lease|not the leader", re.I)


def read(name):
    for p in (OUT / name, OUT / (name + ".gz")):
        if p.exists():
            return (gzip.open(p, "rt", encoding="utf-8") if p.suffix == ".gz" else open(p, encoding="utf-8")).read()
    raise FileNotFoundError(name)


def when(line):
    m = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?)", line)
    if not m:
        return None
    return dt.datetime.fromisoformat(m.group(1)).replace(tzinfo=dt.timezone.utc).timestamp() * 1000


journal = {}
for m in ("m1", "m2", "m4"):
    journal[m] = [(when(x), x) for x in read(f"journal-{m}.txt").splitlines() if when(x) is not None]
rx = [json.loads(x) for x in read("rx.jsonl").splitlines() if x.strip()]
load = {}
for line in read("uptime.txt").splitlines():
    m = re.match(r"seed (\d+) (start|end): .*load average: ([\d.]+), ([\d.]+), ([\d.]+)", line)
    if m:
        load[(int(m.group(1)), m.group(2))] = [float(m.group(3)), float(m.group(4)), float(m.group(5))]
out = []
late_n = dup_n = 0
for seed in json.loads(read("seeds.json"))["seeds"]:
    rd = json.loads(read(f"round-{seed:02d}.json"))
    ev = {e["id"]: e for e in rd["events"]}
    hook = f"c109-s{seed:02d}"
    rows = sorted((r for r in rx if r["path"] == f"/s{seed:02d}"), key=lambda r: r["n"])
    seen = {}
    for r in rows:
        i = json.loads(r["body"])["id"]
        seen.setdefault(i, []).append(r)
    for r in rows:
        i = json.loads(r["body"])["id"]
        e = ev[i]
        t_in = r["t_in_ns"] / 1e6
        if t_in - e["timestamp"] <= 5000:
            continue
        late_n += 1
        queue = [(q["n"], round(q["t_in_ns"] / 1e6 - e["timestamp"], 1), round(q["delay_ms"], 1)) for q in rows
                 if e["timestamp"] <= q["t_in_ns"] / 1e6 < t_in]
        out.append(f"== seed {seed} event {i} {e['type']} commit {e['timestamp']} receipt n={r['n']} at {t_in:.1f} latency {t_in - e['timestamp']:.1f} ms "
                   f"receiver pause {r['delay_ms']:.1f} ms; load at seed start {load.get((seed, 'start'))} end {load.get((seed, 'end'))}")
        out.append(f"   queue: {len(queue)} receipts of this path between this event's commit and this receipt; (n, ms after this commit, receiver pause ms) first 3 {queue[:3]}, last 3 {queue[-3:]}")
        lo, hi = e["timestamp"] - 1000, t_in + 1000
        lines = []
        for m, rowsj in journal.items():
            for t, x in rowsj:
                if lo <= t <= hi and (hook in x or HEALTH.search(x)):
                    lines.append((t, m, x))
        lines.sort()
        for t, m, x in lines[:60]:
            out.append(f"   [{m}] {x[:300]}")
        if len(lines) > 60:
            out.append(f"   ... {len(lines) - 60} more lines")
        if not lines:
            out.append("   (no journal line of the webhook or about raft health in the window)")
    for i, rs in seen.items():
        if len(rs) < 2:
            continue
        dup_n += 1
        machine = SUBNET_LAST.get(rs[0]["source"].rsplit(".", 1)[-1], "?")
        lo = rs[0]["t_in_ns"] / 1e6 - 5000
        hi = rs[-1]["t_in_ns"] / 1e6 + 5000
        out.append(f"== DOUBLED seed {seed} event {i}: receipts " + ", ".join(
            f"n={q['n']} from {q['source']} at {q['t_in_ns'] / 1e6 - ev[i]['timestamp']:.1f} ms after the commit" for q in rs))
        for m in sorted(journal):
            for t, x in journal[m]:
                if lo <= t <= hi and (m == machine or HEALTH.search(x) or hook in x):
                    out.append(f"   [{m}] {x[:300]}")
out.insert(0, f"receipts later than 5 s: {late_n}; ids received twice: {dup_n}")
(OUT / "journal-late.txt").write_text("\n".join(out) + "\n")
print("\n".join(out[:1]))
