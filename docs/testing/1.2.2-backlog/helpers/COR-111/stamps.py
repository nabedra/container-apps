#!/usr/bin/env python3
"""COR-111: the receiver's times against a second record of the same traffic. Information, it judges nothing.

    stamps.py OUTDIR CLIENT_IP     reads OUTDIR/capture.pcap (tcpdump on the cluster network's bridge) and
                                   receiver.jsonl, writes stamps.json and capture-syn.txt

The capture's stamps are the kernel's, taken on the host bridge; the receiver's SYN stamps are the kernel's, taken
where the packet arrives in the client container; the other receiver times are time.time_ns() in the script.
From the capture alone the same gaps are built again: the failure of a 500 attempt is its first answer segment, of a
refused attempt its SYN, and an attempt arrives with the last request segment before the script's arrival time.
"""
import bisect
import json
import re
import statistics
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

OUT = Path(sys.argv[1])
CLIENT_IP = sys.argv[2]
NOMINAL = [1, 2, 4, 8, 16]
LINE = re.compile(r"^(\d+)\.(\d{9}) IP ([\d.]+)\.(\d+) > ([\d.]+)\.(\d+): Flags \[([^\]]*)\].*length (\d+)")

text = subprocess.run(["tcpdump", "-r", str(OUT / "capture.pcap"), "-n", "-tt", "--time-stamp-precision=nano"],
                      capture_output=True, text=True, check=True).stdout
syns = defaultdict(list)       # (client port, server port) -> SYN times
inbound = defaultdict(list)    # (client port, server port) -> times of request segments with data
outbound = defaultdict(list)   # (client port, server port) -> times of answer segments with data
syn_lines = []
for line in text.splitlines():
    m = LINE.match(line)
    if not m:
        continue
    sec, nsec, src, sport, dst, dport, flags, length = m.groups()
    t = int(sec) * 1_000_000_000 + int(nsec)
    if dst == CLIENT_IP:
        key = (int(sport), int(dport))
        if flags == "S":
            syns[key].append(t)
            if int(dport) != 9500:
                syn_lines.append(line)
        if int(length):
            inbound[key].append(t)
    elif src == CLIENT_IP and int(length):
        outbound[(int(dport), int(sport))].append(t)

rx = [json.loads(x) for x in (OUT / "receiver.jsonl").read_text().splitlines() if x.strip()]


def near(times, t):
    return min(times, key=lambda x: abs(x - t)) if times else None


def stats(v):
    return {"n": len(v), "min": round(min(v), 4), "median": round(statistics.median(v), 4), "max": round(max(v), 4)} if v else {"n": 0}


syn_diff_us, read_lag_ms, missing = [], [], []
for r in (x for x in rx if x["kind"] == "syn"):
    c = near(syns.get((r["sport"], r["port"])), r["t_ns"])
    if c is None:
        missing.append(["syn", r["port"], r["sport"]])
        continue
    syn_diff_us.append((r["t_ns"] - c) / 1e3)
    read_lag_ms.append((r["t_read_ns"] - r["t_ns"]) / 1e6)

# the attempts of the first event of every path, in the receiver's order
reqs = sorted((x for x in rx if x["kind"] == "request"), key=lambda x: x["t_in_ns"])
first = {}
for r in reqs:
    first.setdefault(r["path"], r["event_id"])
answer_ms, arrival_ms = [], []      # capture answer minus t_out; t_in minus capture arrival
attempts = defaultdict(list)        # path -> [(capture arrival, capture failure)]
for r in (x for x in rx if x["kind"] == "syn"):
    c = near(syns.get((r["sport"], r["port"])), r["t_ns"])
    seed = r["port"] - 9700
    if c is None:
        continue
    attempts[f"/s{seed:02d}/refuse"].append((c, c, r["t_ns"]))
for r in reqs:
    if r["event_id"] != first[r["path"]]:
        continue
    key = (r["sport"], r["port"])
    i = bisect.bisect_right(inbound[key], r["t_in_ns"])
    arrived = inbound[key][i - 1] if i else None
    j = bisect.bisect_left(outbound[key], r["t_in_ns"])
    answered = outbound[key][j] if j < len(outbound[key]) else None
    if arrived is None or answered is None:
        missing.append(["request", r["path"], r["sport"]])
        continue
    arrival_ms.append((r["t_in_ns"] - arrived) / 1e6)
    if r["status"] == 500:
        answer_ms.append((answered - r["t_out_ns"]) / 1e6)
    attempts[r["path"]].append((arrived, answered, r["t_in_ns"]))

gaps_rx = {(g["mode"], g["seed"], g["k"]): g for g in json.loads((OUT / "gaps.json").read_text())}
rows, diff_ms = [], []
for path, a in sorted(attempts.items()):
    a.sort(key=lambda x: x[2])
    seed, mode = int(path.split("/")[1][1:]), path.split("/")[2]
    for k in range(min(5, len(a) - 1)):
        gap = (a[k + 1][0] - a[k][1]) / 1e9
        rows.append({"mode": mode, "seed": seed, "k": k + 1, "gap_s": round(gap, 4), "ratio": round(gap / NOMINAL[k], 4),
                     "within": NOMINAL[k] <= gap <= 1.25 * NOMINAL[k]})
        if (mode, seed, k + 1) in gaps_rx:
            diff_ms.append((gaps_rx[(mode, seed, k + 1)]["gap_s"] - gap) * 1000)

summary = {
    "syn_receiver_minus_capture_us": stats(syn_diff_us),
    "syn_read_by_script_after_its_stamp_ms": stats(read_lag_ms),
    "answer_500_capture_minus_t_out_ms": stats(answer_ms),
    "t_in_minus_capture_arrival_ms": stats(arrival_ms),
    "gap_receiver_minus_capture_ms": stats(diff_ms),
    "capture_gaps": {"n": len(rows), "outside": sum(not r["within"] for r in rows),
                     "min_ratio": min((r["ratio"] for r in rows), default=None),
                     "max_ratio": max((r["ratio"] for r in rows), default=None)},
    "not_found_in_capture": missing,
}
(OUT / "stamps.json").write_text(json.dumps({"summary": summary, "capture_gaps": rows}, indent=0))
(OUT / "capture-syn.txt").write_text("\n".join(syn_lines) + "\n")
print(json.dumps(summary, indent=1))
