#!/usr/bin/env python3
"""Reads what check.py kept and writes it next to each other. It decides nothing.

  analyze.py OUT [CAPTURE_TEXT_DIR]      -> OUT/summary.txt, OUT/failures.txt

CAPTURE_TEXT_DIR holds cap-m4.txt and cap-m5.txt (`tcpdump -nn -tt -A -r` of OUT/cap-mN.pcap.gz).
Without it, or without the files, the parts that need the capture say so.
"""
import collections
import datetime
import gzip
import json
import os
import re
import sys

OUT = sys.argv[1]
CAPS = sys.argv[2] if len(sys.argv) > 2 else OUT
DETAILED = 60          # failed requests shown with everything around them
SLOWEST = 5            # and the slowest ones of each window

HEADER = re.compile(r"^(\d{10}\.\d+) (?:(\S+) +(In|Out|B|P|M) +)?IP (\d+\.\d+\.\d+\.\d+)\.(\d+) > "
                    r"(\d+\.\d+\.\d+\.\d+)\.(\d+): (.*)$")
BOUNDARY = re.compile(r"^\d{10}\.\d+ ")
XREQ = re.compile(r"X-Req: (\d+)")
STAMP = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:?\d\d)")


def text_lines(name):
    path = os.path.join(OUT, name)
    if not os.path.exists(path):
        return []
    with gzip.open(path, "rt", errors="replace") as f:
        return f.read().splitlines()


def json_lines(name):
    out = []
    for line in text_lines(name):
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def iso(t):
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%H:%M:%S.%f")[:-3] + "Z"


def stamp_of(line):
    m = STAMP.match(line)
    if not m:
        return None
    zone = "+00:00" if m.group(3) == "Z" else m.group(3)[:3] + ":" + m.group(3)[-2:]
    return datetime.datetime.fromisoformat(f"{m.group(1)}.{(m.group(2) or '0')[:6]}{zone}").timestamp()


def stamped(name):
    out = []
    for line in text_lines(name):
        t = stamp_of(line)
        if t is not None:
            out.append((t, line))
    return out


def packets(machine):
    path = os.path.join(CAPS, f"cap-{machine}.txt")
    out, current = [], None
    if not os.path.exists(path):
        return None
    with open(path, errors="replace") as f:
        for line in f:
            line = line.rstrip("\n")
            if BOUNDARY.match(line):
                m = HEADER.match(line)
                current = None
                if m:
                    current = {"t": float(m.group(1)), "if": m.group(2) or "-", "dir": m.group(3) or "-",
                               "src": m.group(4), "sport": int(m.group(5)), "dst": m.group(6),
                               "dport": int(m.group(7)), "rest": m.group(8), "x": None, "m": machine}
                    out.append(current)
            elif current is not None and current["x"] is None:
                found = XREQ.search(line)
                if found:
                    current["x"] = int(found.group(1))
    return out


def shown(p, zero):
    return (f"      {(p['t'] - zero) * 1000:+10.1f} ms {p['m']} {p['if']:<14} {p['dir']:<3} "
            f"{p['src']}.{p['sport']} > {p['dst']}.{p['dport']}  {p['rest'][:110]}"
            + (f"  [X-Req {p['x']}]" if p["x"] is not None else ""))


def quantile(values, q):
    return values[min(len(values) - 1, int(len(values) * q))] if values else None


R = json.load(open(os.path.join(OUT, "results.json")))
rows = sorted(json_lines("app.jsonl.gz"), key=lambda r: r["wall"])
pods = {a: f"pod {p['id'][-8:]} on {p['machine']} ({a})" for p in R.get("pods", []) for a in p["addresses"]}
s4 = R.get("scenarios", {}).get("4", {})
base = R.get("baseline", {})
windows = []
if base.get("end"):
    windows.append(("baseline, no fault", base["begin"], base["end"]))
if s4.get("end"):
    windows.append(("scenario (4)" if R["mode"] == "diagnose" else "rehearsal of scenario (4), no fault",
                    s4["t0"] - 2, s4["end"]))
if rows:
    windows.append(("the client's whole run", rows[0]["wall"], rows[-1]["wall"]))

caps = {m: packets(m) for m in ("m4", "m5")}
client_ip = R.get("client_ip")
client_side, upstream, conns = collections.defaultdict(list), collections.defaultdict(list), collections.defaultdict(list)
dns = []
for machine, found in caps.items():
    for p in found or []:
        if 2053 in (p["sport"], p["dport"]):
            if machine == "m4":
                dns.append(p)
            continue
        if machine == "m4" and p["src"] == client_ip and p["dport"] == 80:
            client_side[p["sport"]].append(p)
        elif machine == "m4" and p["dst"] == client_ip and p["sport"] == 80:
            client_side[p["dport"]].append(p)
        if 8080 in (p["sport"], p["dport"]):
            key = (p["src"], p["sport"], p["dst"]) if p["dport"] == 8080 else (p["dst"], p["dport"], p["src"])
            conns[key].append(p)
            if p["x"] is not None:
                upstream[p["x"]].append(p)
dns.sort(key=lambda p: p["t"])


def pods_of(n):
    """The pod addresses a request was sent to, in the order first seen."""
    out = []
    for p in sorted(upstream.get(n, []), key=lambda p: p["t"]):
        if p["dst"] not in out:
            out.append(p["dst"])
    return out


samples = {m: json_lines(f"sample-{m}.jsonl.gz") for m in ("m4", "m5")}
loads = json_lines("load.jsonl.gz") or []
if not loads and os.path.exists(os.path.join(OUT, "load.jsonl")):
    loads = [json.loads(x) for x in open(os.path.join(OUT, "load.jsonl")) if x.strip().endswith("}")]
watch = json_lines("pods.jsonl.gz")
journals = {f"m{i}": stamped(f"journal-m{i}.log.gz") for i in range(1, 6)}
proxy_logs = {f"{short} {m}": stamped(f"{short}-{m}.log.gz") for short in ("caddy", "coredns") for m in ("m4", "m5")}
events = []
for m in ("m4", "m5"):
    for e in json_lines(f"docker-events-{m}.jsonl.gz"):
        if "timeNano" in e:
            actor = (e.get("Actor") or {}).get("Attributes", {})
            events.append((e["timeNano"] / 1e9, f"{m} {e.get('Type')} {e.get('Action', '')[:80]} "
                                                 f"{actor.get('nca.alloc') or actor.get('name', '')}"))
events.sort()

summary = []
say = summary.append
say(f"mode {R['mode']}, started {R['started_iso']}, finished {R.get('finished_iso')}")
say(f"{R.get('nca_version')}, binary sha256 {R.get('binary_sha256')}")
say(f"runner {R.get('runner')}")
say("limits of the machines: " + "; ".join(R.get("machine_limits", [])))
say("limits of the containers on the workers:")
for c in R.get("limits", []):
    say(f"  {c['machine']} {c['pod'] or c['name']} {c['id']}: cpu.max {c['cpu.max']}, memory.max {c['memory.max']}, "
        f"cpu.weight {c['cpu.weight']}, NanoCpus {c['NanoCpus']}, CpuQuota {c['CpuQuota']}, "
        f"CpuPeriod {c['CpuPeriod']}, CpuShares {c['CpuShares']}, Memory {c['Memory']}")
say(f"pods: {sorted(pods.values())}; client {client_ip}; ingress asked: m4")
say("capture: " + ", ".join(f"{m}: {'none' if c is None else str(len(c)) + ' packets'}" for m, c in caps.items()))

for name, begin, end in windows:
    mine = [r for r in rows if begin <= r["wall"] <= end]
    bad = [r for r in mine if not r["ok"]]
    ms = sorted(r["ms"] for r in mine)
    say("")
    say(f"== {name}: {iso(begin)} to {iso(end)} ({end - begin:.1f} s)")
    say(f"  requests {len(mine)}, failed {len(bad)}; steps of the failures "
        f"{dict(collections.Counter(r['step'] for r in bad))}; errors "
        f"{dict(collections.Counter((r['error'] or str(r['status']))[:60] for r in bad))}")
    say(f"  latency ms: p50 {quantile(ms, .5)}, p90 {quantile(ms, .9)}, p99 {quantile(ms, .99)}, "
        f"p99.9 {quantile(ms, .999)}, max {ms[-1] if ms else None}; over 100/200/500/1000 ms: "
        + "/".join(str(sum(x > limit for x in ms)) for limit in (100, 200, 500, 1000)))
    say(f"  connect ms max {max((r['connect_ms'] or 0 for r in mine), default=None)}; sent late ms max "
        f"{max((r['late_ms'] for r in mine), default=None)}")
    say(f"  bodies {dict(collections.Counter(r['body'] for r in mine if r['ok']))}")
    if any(caps.values()):
        where = collections.Counter(tuple(pods.get(a, a) for a in pods_of(r["n"])) for r in mine)
        say("  sent to (from the capture, by X-Req): "
            + "; ".join(f"{' then '.join(k) or 'no packet to any pod seen'}: {v}" for k, v in where.most_common()))
    else:
        say("  which pod: not observed (no capture)")
    inside = [x for x in loads if begin <= x["t"] <= end]
    if inside:
        one = [x["load"][0] for x in inside]
        first, last = inside[0]["cpu_ticks"], inside[-1]["cpu_ticks"]
        delta = [b - a for a, b in zip(first[:8], last[:8])]
        busy = 100 * (1 - (delta[3] + delta[4]) / sum(delta)) if sum(delta) else 0
        say(f"  runner load1 min {min(one)}, mean {sum(one) / len(one):.2f}, max {max(one)} ({len(one)} readings); "
            f"CPU busy {busy:.1f} % of {R['runner']['cpus']} CPUs")
    for machine, found in samples.items():
        for c in sorted({s["c"] for s in found} - {"hosts"}):
            series = [s for s in found if s["c"] == c and begin <= s["t"] <= end]
            if len(series) < 2:
                continue
            a, b = series[0], series[-1]

            def delta_of(key, a=a, b=b):
                return None if a.get(key) is None or b.get(key) is None else b[key] - a[key]

            if c == "machine":
                say(f"  {machine} machine: load1 max {max(s['load1'] for s in series)}, conntrack max "
                    f"{max(s['conntrack'] or 0 for s in series)}, listen drops +{delta_of('listen_drops')}")
                continue
            say(f"  {machine} {c}: CPU used {(delta_of('usage_usec') or 0) / 1e6:.3f} s, periods "
                f"{delta_of('nr_periods')}, throttled periods {delta_of('nr_throttled')}, throttled "
                f"{(delta_of('throttled_usec') or 0) / 1e6:.3f} s, pids max {max(s['pids'] or 0 for s in series)}, "
                f"memory max {max(s['memory'] or 0 for s in series)}, listen drops +{delta_of('listen_drops')} "
                f"({len(series)} readings)")
    changes, last = [], None
    for w in watch:
        cluster = w.get("cluster")
        leader = cluster.get("leader_id") if isinstance(cluster, dict) else "no answer"
        if begin <= w["t"] <= end and leader != last:
            changes.append(f"{iso(w['t'])} {R.get('machine_ids', {}).get(leader, leader)}")
            last = leader
    say(f"  leader as m1's `nca cluster status` named it (first reading, then each change): {changes}")
    terms = sorted((t, m, line) for m, found in journals.items() for t, line in found
                   if begin <= t <= end and ("became leader" in line or "leader term ended" in line))
    say(f"  'became leader' / 'leader term ended' lines in the five journals: {len(terms)}")
    for t, m, line in terms[:20]:
        say(f"    {m} {line[:200]}")

if s4:
    say("")
    say("== the sentences of scenario (4), as measured")
    say(f"  D (first 200 answer after the website answers normally again): {s4.get('D_s')} s, from "
        f"{s4.get('D_machine')}; bound 35 s")
    for period in s4.get("periods", []):
        say(f"  website status {period['status']} from {period['switched_at']}:")
        for listing in period["listings"]:
            say(f"    +{listing['after_switch_s']:>3} s exit {listing['exit']}: "
                + " | ".join(" ".join(x.split()) for x in listing["text"].splitlines())[:420])
    for label, key in (("before", "before"), ("after", "after")):
        say(f"  link {label}: {(s4.get(key) or {}).get('link')}")
    say(f"  link list after return: {s4.get('link_list_after_return', {}).get('text')}")
    say(f"  key SHA-256 values on calls since setup: {(s4.get('calls_since_setup') or {}).get('key_sha256')}")
    say(f"  failed calls at the website: "
        + str({k: {'count': v['count'], 'max_pause_s': max(v['between_s'], default=None)}
               for k, v in (s4.get('failed_calls') or {}).items()}))
    say(f"  answers to the waiting GET that were not 200: {s4.get('answers_not_200')}")
    say(f"  gate before it: {s4.get('gate')}")

say("")
failed = [r for r in rows if not r["ok"]]
say(f"== failed requests in the client's whole run: {len(failed)} of {len(rows)}")
for r in failed:
    say(f"  {iso(r['wall'])} n={r['n']} {r['ms']} ms step={r['step']} status={r['status']} {r['error']} "
        f"pods tried {[pods.get(a, a) for a in pods_of(r['n'])]}")
for name, begin, end in windows:
    if begin <= (failed[0]["wall"] if failed else 0) <= end and name != "the client's whole run":
        say(f"  the first of them is in: {name}")

detail = []


def around(title, found, begin, end, limit=60):
    inside = [(t, line) for t, line in found if begin <= t <= end]
    detail.append(f"    {title}: {len(inside)} lines in {iso(begin)} to {iso(end)}")
    for t, line in inside[:limit]:
        detail.append(f"      {line[:300]}")


def describe(r):
    zero, finish = r["wall"], max(r["end"], r["wall"] + 2)
    detail.append(f"---- n={r['n']} sent {iso(zero)} ({zero:.3f}), ended after {r['ms']} ms, ok={r['ok']}, "
                  f"status {r['status']}, step {r['step']}, error {r['error']}, port {r['port']}, connect "
                  f"{r['connect_ms']} ms, sent {r['late_ms']} ms late")
    if not any(caps.values()):
        detail.append("    capture: none")
    else:
        mine = [p for p in client_side.get(r["port"], []) if zero - 0.5 <= p["t"] <= finish + 3]
        detail.append(f"    client <-> ingress of m4 ({len(mine)} packets):")
        detail.extend(shown(p, zero) for p in sorted(mine, key=lambda p: p["t"])[:60])
        tried = upstream.get(r["n"], [])
        keys = {(p["src"], p["sport"], p["dst"]) for p in tried if p["dport"] == 8080}
        detail.append(f"    pods tried: {[pods.get(a, a) for a in pods_of(r['n'])] or 'none seen'}")
        for key in keys:
            stream = sorted((p for p in conns[key] if zero - 0.2 <= p["t"] <= finish + 3), key=lambda p: p["t"])
            detail.append(f"    ingress <-> pod {pods.get(key[2], key[2])}, connection from port {key[1]} "
                          f"({len(stream)} packets):")
            detail.extend(shown(p, zero) for p in stream[:80])
        if not keys:
            other = sorted((p for found in conns.values() for p in found
                            if p["m"] == "m4" and zero <= p["t"] <= finish), key=lambda p: p["t"])
            detail.append(f"    no packet with this X-Req went to a pod; all traffic to port 8080 on m4 meanwhile "
                          f"({len(other)} packets):")
            detail.extend(shown(p, zero) for p in other[:60])
        near = [p for p in dns if zero - 1 <= p["t"] <= finish]
        detail.append(f"    the ingress's lookups (port 2053 on m4), {len(near)} packets:")
        detail.extend(shown(p, zero) for p in near[:30])
    for machine, found in journals.items():
        around(f"journal {machine}", found, zero - 3, finish + 3, 30)
    for title, found in proxy_logs.items():
        around(title, found, zero - 3, finish + 3, 30)
    around("docker events", [(t, f"{iso(t)} {line}") for t, line in events], zero - 3, finish + 3, 30)
    for machine, found in samples.items():
        previous = {}
        detail.append(f"    samples of {machine} (per reading: change since the one before):")
        for s in found:
            if s["c"] == "hosts":
                if zero - 30 <= s["t"] <= finish + 3:
                    detail.append(f"      {iso(s['t'])} hosts file changed: {s['file'][:300]}")
                continue
            if s["c"] == "machine" or not zero - 4 <= s["t"] <= finish + 4:
                continue
            a = previous.get(s["id"])
            previous[s["id"]] = s
            if a and s.get("usage_usec") is not None:
                detail.append(f"      {iso(s['t'])} {s['c']}: CPU {(s['usage_usec'] - a['usage_usec']) / 1000:.1f} ms, "
                              f"periods {(s['nr_periods'] or 0) - (a['nr_periods'] or 0)}, throttled "
                              f"{(s['nr_throttled'] or 0) - (a['nr_throttled'] or 0)} for "
                              f"{((s['throttled_usec'] or 0) - (a['throttled_usec'] or 0)) / 1000:.1f} ms, pids "
                              f"{s['pids']}, listen drops {s['listen_drops']}, after {s['t'] - a['t']:.2f} s")
    detail.append("    runner load1 and pods as m1 listed them:")
    for x in loads:
        if zero - 3 <= x["t"] <= finish + 3:
            detail.append(f"      {iso(x['t'])} load {x['load']}")
    for w in watch:
        if zero - 3 <= w["t"] <= finish + 3:
            listed = w["pods"].get("items", []) if isinstance(w["pods"], dict) else w["pods"]
            if isinstance(listed, list):
                listed = [(p.get("id", "")[-8:], p.get("state"), p.get("ready")) for p in listed]
            cluster = w.get("cluster")
            leader = cluster.get("leader_id") if isinstance(cluster, dict) else cluster
            detail.append(f"      {iso(w['t'])} (asked {iso(w['asked'])}) leader "
                          f"{R.get('machine_ids', {}).get(leader, leader)} pods {listed}")


detail.append(f"FAILED REQUESTS: {len(failed)}; the first {min(len(failed), DETAILED)} with what was around them")
for r in failed[:DETAILED]:
    describe(r)
for name, begin, end in windows:
    if name == "the client's whole run":
        continue
    slow = sorted((r for r in rows if begin <= r["wall"] <= end and r["ok"]), key=lambda r: -r["ms"])[:SLOWEST]
    detail.append("")
    detail.append(f"THE {len(slow)} SLOWEST ANSWERED REQUESTS of {name}")
    for r in slow:
        describe(r)

with open(os.path.join(OUT, "summary.txt"), "w") as f:
    f.write("\n".join(summary) + "\n")
with open(os.path.join(OUT, "failures.txt"), "w") as f:
    f.write("\n".join(detail) + "\n")
print("\n".join(summary))
