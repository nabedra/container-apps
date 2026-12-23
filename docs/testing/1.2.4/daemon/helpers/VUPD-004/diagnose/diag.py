#!/usr/bin/env python3
"""What the diagnostic run records beyond the check, beside each other: requests before and after the
start call, the host's load, the throttling and listen queues of pods and machines, and what the
journals show in the second of each failed request. Records, judges nothing.

    python3 -I diag.py <results>/s1

Reads `name.gz` where a file is kept compressed. Times are seconds from the start call.
"""
import datetime
import gzip
import json
import pathlib
import sys

d = pathlib.Path(sys.argv[1])


def text_of(path):
    if path.exists():
        return path.read_text(errors="replace")
    packed = path.with_name(path.name + ".gz")
    return gzip.decompress(packed.read_bytes()).decode(errors="replace") if packed.exists() else ""


def rows(name):
    return [json.loads(l) for l in text_of(d / name).splitlines() if l.startswith("{")]


var = dict(l.split("=", 1) for l in text_of(d / "vars").splitlines())
t0 = float(var["t0"])
marks = [(float(l.split()[0]), l.split(" ", 1)[1]) for l in text_of(d / "marks.txt").splitlines()
         if l[:1].isdigit() and "." in l.split()[0]]
started = next((e["event_time"] for e in rows("timeline.jsonl")
                if e.get("kind") == "event" and e["type"] == "update.started"), None)


def rel(t):
    return round(t - t0, 2)


def utc(t):
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%H:%M:%S.%f")[:-3]


print(f"start call at {utc(t0)} UTC; update.started {None if started is None else rel(started)} s after it")
for wall, mark in marks:
    print(f"  mark {rel(wall):8} {mark}")

probe = rows("probe.jsonl")
host = [p for p in probe if p.get("host")]
targets = {}
for p in probe:
    if not p.get("host"):
        targets.setdefault((p["machine"], p["name"]), []).append(p)


def avg10(p):
    for line in p["cpu_pressure"]:
        if line.startswith("some"):
            return float(line.split("avg10=")[1].split()[0])
    return None


print("\nrequests")
failures = []
for name in ("route", "pod"):
    r = sorted(rows(f"{name}.jsonl"), key=lambda x: x["wall"])
    before, after = [x for x in r if x["wall"] < t0], [x for x in r if x["wall"] >= t0]
    print(f"  {name}: {len(r)} sent, {sum(not x['ok'] for x in r)} failed; before the start call {len(before)} sent "
          f"{sum(not x['ok'] for x in before)} failed; after it {len(after)} sent {sum(not x['ok'] for x in after)} failed; "
          f"first {rel(r[0]['wall'])} s, last {rel(r[-1]['wall'])} s")
    ms = sorted(x["ms"] for x in r)
    print(f"      median {ms[len(ms) // 2]} ms, p99 {ms[int(len(ms) * 0.99)]} ms, p99.9 {ms[int(len(ms) * 0.999)]} ms, "
          f"max {ms[-1]} ms; over 500 ms {sum(m > 500 for m in ms)}, over 1000 ms {sum(m > 1000 for m in ms)}; "
          f"max late_ms {max(x['late_ms'] for x in r)}")
    for x in sorted(r, key=lambda x: -x["ms"])[:5]:
        print(f"      slow: {rel(x['wall']):8} s {x['ms']} ms status {x['status']} ok {x['ok']}")
    failures += [(name, x) for x in r if not x["ok"]]
r = rows("deploy.jsonl")
for label, part in (("before the start call", [x for x in r if x["wall"] < t0]),
                    ("after it", [x for x in r if x["wall"] >= t0])):
    print(f"  deploy {label}: {len(part)} calls, {sum(not x['deploy_ok'] for x in part)} failed, "
          f"{sum(x.get('deploy_ms', 0) > 10000 for x in part)} over 10 s, slowest "
          f"{max((x.get('deploy_ms', 0) for x in part), default=None)} ms, not Ready {sum(not x['ready'] for x in part)}")

print("\nhost, from probe.jsonl")
if host:
    loads = [float(p["load"][0]) for p in host]
    print(f"  {len(host)} samples {rel(host[0]['wall'])}..{rel(host[-1]['wall'])} s; 1-minute load "
          f"{min(loads)} to {max(loads)}; CPU pressure some avg10 up to {max(avg10(p) for p in host)} %")
    for label, part in (("warm-up", [p for p in host if p["wall"] < t0]), ("after start", [p for p in host if p["wall"] >= t0])):
        if part:
            v = [float(p["load"][0]) for p in part]
            print(f"    {label}: load {min(v)} to {max(v)}, pressure avg10 up to {max(avg10(p) for p in part)} %")

print("\ncgroups, from probe.jsonl (periods throttled/all, throttled time) warm-up | after the start call")
for (machine, name), s in sorted(targets.items()):
    live = [p for p in s if not p.get("gone")]
    if not live:
        continue
    parts = []
    for part in ([p for p in live if p["wall"] < t0], [p for p in live if p["wall"] >= t0]):
        if len(part) < 2:
            parts.append("-")
            continue
        a, b = part[0], part[-1]
        text = (f"{b.get('nr_throttled', 0) - a.get('nr_throttled', 0)}/{b.get('nr_periods', 0) - a.get('nr_periods', 0)}, "
                f"{(b.get('throttled_usec', 0) - a.get('throttled_usec', 0)) / 1e6:.1f} s, "
                f"used {(b.get('usage_usec', 0) - a.get('usage_usec', 0)) / 1e6:.1f} CPU s")
        if a.get("tcp"):
            text += ", " + " ".join(f"{k} {b['tcp'].get(k, 0) - a['tcp'].get(k, 0)}" for k in a["tcp"])
        parts.append(text)
    print(f"  {machine} {name:16} cpu.max '{live[0]['cpu_max']}' gone in {len(s) - len(live)} samples: {parts[0]} | {parts[1]}")

journal = []
for path in sorted((d / "journals").glob("*.journal.log.gz")) if (d / "journals").is_dir() else []:
    machine = path.name.split(".")[0]
    for line in gzip.decompress(path.read_bytes()).decode(errors="replace").splitlines():
        stamp = line.split(" ", 1)[0]
        try:
            journal.append((datetime.datetime.fromisoformat(stamp).timestamp(), machine, line))
        except ValueError:
            pass
for path in sorted((d / "journals").glob("*.proxies.log.gz")) if (d / "journals").is_dir() else []:
    machine, container = path.name.split(".")[0], "?"
    for line in gzip.decompress(path.read_bytes()).decode(errors="replace").splitlines():
        if line.startswith("=== "):
            container = line.split()[1]
            continue
        stamp = line.split(" ", 1)[0]
        try:
            journal.append((datetime.datetime.fromisoformat(stamp[:26].rstrip("Z") + "+00:00").timestamp(),
                            machine, f"{container}: {line}"))
        except ValueError:
            pass
journal.sort()

print(f"\nfailed requests: {len(failures)}")
for name, x in failures:
    w = x["wall"]
    near = [p for p in host if p["wall"] <= w]
    h = near[-1] if near else None
    print(f"  {name} n={x['n']} at {utc(w)} ({rel(w)} s, {'before' if w < t0 else 'after'} the start call) "
          f"status {x['status']} {x['error']} {x['ms']} ms; load {h and h['load']}, pressure avg10 {h and avg10(h)} %")
if failures:
    seconds = sorted({int(x["wall"]) for _, x in failures})
    for second in seconds:
        print(f"\n== second {utc(second)} ({rel(second)} s)")
        for (machine, name), s in sorted(targets.items()):
            live = [p for p in s if not p.get("gone")]
            a = [p for p in live if p["wall"] <= second]
            b = [p for p in live if p["wall"] >= second + 3]
            if a and b:
                a, b = a[-1], b[0]
                n = b.get("nr_throttled", 0) - a.get("nr_throttled", 0)
                tcp = {k: b.get("tcp", {}).get(k, 0) - v for k, v in a.get("tcp", {}).items()}
                if n or any(tcp.values()):
                    print(f"   {machine} {name}: throttled {n} of {b.get('nr_periods', 0) - a.get('nr_periods', 0)} periods "
                          f"between {rel(a['wall'])} and {rel(b['wall'])} s; {tcp or ''}")
        lines = [(t, m, l) for t, m, l in journal if second - 1 <= t <= second + 3]
        print(f"   journal and proxy lines from 1 s before to 3 s after: {len(lines)}")
        for t, m, line in lines[:40]:
            print(f"     {m} {line[:300]}")
