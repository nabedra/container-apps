#!/usr/bin/env python3
"""Puts what the run kept side by side, for each scenario and each failed request. It decides nothing.

  summary.py OUT PREFIX      -> OUT/summary.txt, OUT/failures.txt, OUT/cap-mN-failures.pcap.gz

Runs while the machines are still up: `tcpdump` of a worker prints the packets around a failed request.
"""
import collections
import datetime
import gzip
import json
import os
import re
import struct
import subprocess
import sys

OUT, PREFIX = sys.argv[1], sys.argv[2]
DETAILED = 40          # failed requests shown with everything around them
PACKETS_FOR = 12       # and of them with the packets
STAMP = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:?\d\d)")


def iso(t):
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%H:%M:%S.%f")[:-3] + "Z"


def text_lines(name):
    path = os.path.join(OUT, name)
    if not os.path.exists(path):
        return []
    opener = gzip.open if name.endswith(".gz") else open
    with opener(path, "rt", errors="replace") as f:
        return f.read().splitlines()


def json_lines(name):
    out = []
    for line in text_lines(name):
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def stamped(name):
    out = []
    for line in text_lines(name):
        m = STAMP.match(line)
        if m:
            zone = "+00:00" if m.group(3) == "Z" else m.group(3)[:3] + ":" + m.group(3)[-2:]
            t = datetime.datetime.fromisoformat(f"{m.group(1)}.{(m.group(2) or '0')[:6]}{zone}").timestamp()
            out.append((t, line))
    return out


def load_json(name):
    try:
        with open(os.path.join(OUT, name)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


R, X = load_json("results.json"), load_json("recorded.json")
rows = sorted(json_lines("app.jsonl.gz"), key=lambda r: r["wall"])
samples = {m: json_lines(f"sample-{m}.jsonl.gz") for m in ("m4", "m5")}
loads = json_lines("load.jsonl.gz") or json_lines("load.jsonl")
watch = json_lines("pods.jsonl.gz")
journals = {f"m{i}": stamped(f"journal-m{i}.log.gz") for i in range(1, 6)}
proxy_logs = {f"{short} {m}": stamped(f"{short}-{m}.log.gz") for short in ("caddy", "coredns") for m in ("m4", "m5")}
pod_of = {a: f"pod {p['id']} on {p['machine']} ({a})"
          for p in (X.get("pods_at_start") or []) + (X.get("pods_at_end") or []) for a in (p.get("addresses") or [])}

windows = []
for number, s in sorted((R.get("scenarios") or {}).items()):
    if s.get("entered") and s.get("ended"):
        windows.append((f"scenario ({number}), from the fault's clock to the end of its observation",
                        s.get("t0", s["entered"]) - 2, s["ended"]))
if rows:
    windows.append(("the client's whole run", rows[0]["wall"], rows[-1]["wall"]))


def quantile(values, q):
    return values[min(len(values) - 1, int(len(values) * q))] if values else None


summary = []
say = summary.append
say(f"{R.get('nca_version')}, binary sha256 {R.get('binary_sha256')}")
say("limits of the containers on the workers:")
for c in X.get("limits", []):
    say(f"  {c['machine']} {c['pod'] or c['name']}: cpu.max {c['cpu.max']}, memory.max {c['memory.max']}, "
        f"cpu.weight {c['cpu.weight']}")
say(f"pods at the start: {X.get('pods_at_start')}")
say(f"pods at the end: {X.get('pods_at_end')}")
say(f"the watcher of the pod list was started again at {X.get('watch_restarted_at')}")

for name, begin, end in windows:
    mine = [r for r in rows if begin <= r["wall"] <= end]
    bad = [r for r in mine if not r["ok"]]
    ms = sorted(r["ms"] for r in mine)
    say("")
    say(f"== {name}: {iso(begin)} to {iso(end)} ({end - begin:.1f} s)")
    say(f"  requests {len(mine)}, failed {len(bad)}; steps {dict(collections.Counter(r['step'] for r in bad))}; "
        f"errors {dict(collections.Counter((r['error'] or str(r['status']))[:60] for r in bad))}")
    say(f"  latency ms: p50 {quantile(ms, .5)}, p99 {quantile(ms, .99)}, p99.9 {quantile(ms, .999)}, max "
        f"{ms[-1] if ms else None}; over 500/1000 ms: {sum(x > 500 for x in ms)}/{sum(x > 1000 for x in ms)}; "
        f"sent late ms max {max((r['late_ms'] for r in mine), default=None)}")
    inside = [x for x in loads if begin <= x["t"] <= end]
    if inside:
        one = [x["load"][0] for x in inside]
        delta = [b - a for a, b in zip(inside[0]["cpu_ticks"][:8], inside[-1]["cpu_ticks"][:8])]
        busy = 100 * (1 - (delta[3] + delta[4]) / sum(delta)) if sum(delta) else 0
        say(f"  runner load1 min {min(one)}, mean {sum(one) / len(one):.2f}, max {max(one)}; CPU busy {busy:.1f} %")
    for machine, found in samples.items():
        for c in sorted({s["c"] for s in found} - {"hosts", "machine"}):
            series = [s for s in found if s["c"] == c and begin <= s["t"] <= end]
            if len(series) < 2:
                continue

            def delta_of(key, a=series[0], b=series[-1]):
                return None if a.get(key) is None or b.get(key) is None else b[key] - a[key]

            say(f"  {machine} {c}: CPU used {(delta_of('usage_usec') or 0) / 1e6:.3f} s, throttled periods "
                f"{delta_of('nr_throttled')} of {delta_of('nr_periods')}, throttled "
                f"{(delta_of('throttled_usec') or 0) / 1e6:.3f} s, listen drops +{delta_of('listen_drops')}")
    changes, last = [], None
    for w in watch:
        cluster = w.get("cluster")
        leader = cluster.get("leader_id") if isinstance(cluster, dict) else "no answer"
        if begin <= w["t"] <= end and leader != last:
            changes.append(f"{iso(w['t'])} {leader}")
            last = leader
    say(f"  leader as m1 named it (first reading, then each change): {changes}")
    terms = sorted((t, m, line) for m, found in journals.items() for t, line in found
                   if begin <= t <= end and ("became leader" in line or "leader term ended" in line))
    say(f"  'became leader' / 'leader term ended' lines: {len(terms)}")
    for t, m, line in terms[:12]:
        say(f"    {m} {line[:220]}")

failed = [r for r in rows if not r["ok"]]
say("")
say(f"== failed requests in the client's whole run: {len(failed)} of {len(rows)}")
for r in failed[:200]:
    where = [n for n, b, e in windows[:-1] if b <= r["wall"] <= e]
    say(f"  {iso(r['wall'])} n={r['n']} {r['ms']} ms step={r['step']} status={r['status']} {r['error']}"
        f" ({where[0].split(',')[0] if where else 'between scenarios'})")


def slice_capture(machine, spans, target):
    """The packets of the machine's capture inside any of the spans, as a capture file."""
    source = os.path.join(OUT, f"cap-{machine}.pcap.gz")
    if not os.path.exists(source):
        return None
    out = bytearray()
    with gzip.open(source, "rb") as f:
        header = f.read(24)
        order = "<" if header[:4] in (b"\xd4\xc3\xb2\xa1", b"\x4d\x3c\xb2\xa1") else ">"
        scale = 1e9 if header[:4] in (b"\x4d\x3c\xb2\xa1", b"\xa1\xb2\x3c\x4d") else 1e6
        out += header
        while True:
            record = f.read(16)
            if len(record) < 16:
                break
            seconds, fraction, length, _ = struct.unpack(order + "IIII", record)
            data = f.read(length)
            t = seconds + fraction / scale
            if any(a <= t <= b for a, b in spans):
                out += record + data
    with gzip.open(os.path.join(OUT, target), "wb") as g:
        g.write(bytes(out))
    return bytes(out)


def packets_of(machine, data):
    done = subprocess.run(["docker", "exec", "-i", f"{PREFIX}-{machine}", "tcpdump", "-nn", "-tt", "-A", "-r", "-"],
                          input=data, capture_output=True, timeout=120)
    return done.stdout.decode("utf-8", "replace").splitlines()


spans = [(r["wall"] - 2, max(r["end"], r["wall"] + 2) + 2) for r in failed]
cut = {m: slice_capture(m, spans, f"cap-{m}-failures.pcap.gz") for m in ("m4", "m5")} if failed else {}

detail = [f"FAILED REQUESTS: {len(failed)}; the first {min(len(failed), DETAILED)} with what was around them"]


def around(title, found, begin, end, limit):
    inside = [line for t, line in found if begin <= t <= end]
    detail.append(f"    {title}: {len(inside)} lines in {iso(begin)} to {iso(end)}")
    detail.extend(f"      {line[:300]}" for line in inside[:limit])


for index, r in enumerate(failed[:DETAILED]):
    zero, finish = r["wall"], max(r["end"], r["wall"] + 2)
    detail.append(f"---- n={r['n']} sent {iso(zero)} ({zero:.3f}), ended after {r['ms']} ms, status {r['status']}, "
                  f"step {r['step']}, error {r['error']}, port {r['port']}, connect {r['connect_ms']} ms, sent "
                  f"{r['late_ms']} ms late")
    for x in loads:
        if zero - 2 <= x["t"] <= finish + 2:
            detail.append(f"    runner {iso(x['t'])} load {x['load']}")
    for machine, found in samples.items():
        previous = {}
        for s in found:
            if s["c"] in ("machine", "hosts") or not zero - 3 <= s["t"] <= finish + 3:
                continue
            a = previous.get(s["id"])
            previous[s["id"]] = s
            if a and s.get("usage_usec") is not None:
                detail.append(f"    {machine} {iso(s['t'])} {s['c']}: CPU {(s['usage_usec'] - a['usage_usec']) / 1000:.1f} "
                              f"ms, throttled {(s['nr_throttled'] or 0) - (a['nr_throttled'] or 0)} periods for "
                              f"{((s['throttled_usec'] or 0) - (a['throttled_usec'] or 0)) / 1000:.1f} ms, listen "
                              f"drops {s['listen_drops']}, after {s['t'] - a['t']:.2f} s")
    for w in watch:
        if zero - 3 <= w["t"] <= finish + 3:
            listed = w["pods"].get("items", []) if isinstance(w["pods"], dict) else w["pods"]
            if isinstance(listed, list):
                listed = [(p.get("id"), p.get("state"), p.get("ready")) for p in listed]
            cluster = w.get("cluster")
            leader = cluster.get("leader_id") if isinstance(cluster, dict) else cluster
            detail.append(f"    m1 {iso(w['t'])} leader {leader} pods {listed}")
    for machine, found in journals.items():
        around(f"journal {machine}", found, zero - 3, finish + 3, 20)
    for title, found in proxy_logs.items():
        around(title, found, zero - 3, finish + 3, 20)
    if index < PACKETS_FOR:
        for machine, data in cut.items():
            if not data:
                continue
            lines, keep, out = packets_of(machine, data), [], []
            for line in lines:
                if re.match(r"^\d{10}\.\d+ ", line):
                    out.append(line)
                elif "X-Req:" in line or line.startswith(("GET ", "HTTP/")):
                    out.append("      " + line.strip())
            for line in out:
                m = re.match(r"^(\d{10}\.\d+) (.*)", line)
                if m:
                    t = float(m.group(1))
                    inside = zero - 0.2 <= t <= finish + 0.5
                    if inside:
                        keep.append(f"      {(t - zero) * 1000:+9.1f} ms {m.group(2)[:200]}")
                elif keep:
                    keep.append(line)
            detail.append(f"    packets on {machine} ({len(keep)} lines, pods: {sorted(set(pod_of.values()))}):")
            detail.extend(keep[:200])

with open(os.path.join(OUT, "summary.txt"), "w") as f:
    f.write("\n".join(summary) + "\n")
with open(os.path.join(OUT, "failures.txt"), "w") as f:
    f.write("\n".join(detail) + "\n")
print("\n".join(summary))
