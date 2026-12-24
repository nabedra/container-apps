#!/usr/bin/env python3
"""Puts a run's data into an assets folder, small. Usage: collect.py OUT_DIR ASSETS_DIR

Kept whole (gzip where large): check.log, results.json, tables.txt, uptime.txt, the Docker and cluster events, the
machines' dockerd and containerd journals. Cut: each pod's log to its lines other than requests, plus the requests and
connections from 2 s before its SIGTERM on; the load records to those that did not answer 200 and those sent from 1 s
before to 2 s after the run's command.
"""
import glob
import gzip
import json
import os
import shutil
import sys

SRC, DST = sys.argv[1], sys.argv[2]
os.makedirs(DST, exist_ok=True)


def pack(name, text):
    with gzip.GzipFile(os.path.join(DST, name + ".gz"), "wb", 9, mtime=0) as f:
        f.write(text.encode())


for name in ("uptime.txt", "tables.txt", "exits.txt"):
    if os.path.exists(os.path.join(SRC, name)):
        shutil.copy(os.path.join(SRC, name), DST)
for path in sorted(glob.glob(f"{SRC}/check.log") + glob.glob(f"{SRC}/results.json") + glob.glob(f"{SRC}/*.jsonl")
                   + glob.glob(f"{SRC}/journal-docker-*.txt") + glob.glob(f"{SRC}/io.txt")):
    pack(os.path.basename(path), open(path).read())

cut = []
for path in sorted(glob.glob(f"{SRC}/pods/*.log")):
    lines = open(path).read().splitlines()
    term = next((float(x.split()[1]) for x in lines if x.startswith("SIGTERM ")), None)
    beats = [i for i, x in enumerate(lines) if x.startswith("HB ")]
    keep = []
    for i, x in enumerate(lines):
        tag = x.split(" ", 1)[0]
        if tag == "HB":
            if i in (beats[0], beats[-1]):
                keep.append(x)
        elif tag in ("REQ", "DONE", "CONN"):
            if term is not None and float(x.split()[1] if tag != "DONE" else x.split()[1]) >= term - 2.0:
                keep.append(x)
        else:
            keep.append(x)
    cut.append(f"===== {os.path.basename(path)} ({len(lines)} lines)\n" + "\n".join(keep))
pack("pod-logs.txt", "\n".join(cut) + "\n")

R = json.load(open(f"{SRC}/results.json"))
cmd = {name.replace(":", "-"): r["t_cmd"] for name, r in R["runs"].items()}
for tag, x in R["point11"].items():
    cmd["v-trap" if tag == "trap" else f"v-{tag}"] = x["t_cmd"]
out = []
for path in sorted(glob.glob(f"{SRC}/load/*.jsonl")):
    tag = os.path.basename(path)[:-6]
    rows = [json.loads(x) for x in open(path)]
    t = cmd.get(tag)
    kept = [r for r in rows if r["status"] != 200 or (t and t - 1 <= r["send"] <= t + 2)]
    head = {"run": tag, "t_cmd": t, "requests": len(rows), "not_200": sum(r["status"] != 200 for r in rows),
            "kept": len(kept)}
    if len(kept) > 400:
        head["kept"] = 400
        kept = kept[:200] + kept[-200:]
    out.append(json.dumps(head))
    out += [json.dumps(r) for r in kept]
pack("load.jsonl", "\n".join(out) + "\n")
total = sum(os.path.getsize(p) for p in glob.glob(f"{DST}/*"))
print(f"{DST}: {len(os.listdir(DST))} files, {total} bytes")
