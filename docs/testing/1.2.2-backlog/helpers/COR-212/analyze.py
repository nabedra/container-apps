#!/usr/bin/env python3
"""Judge a COR-212 run from the files check.py wrote. Usage: analyze.py OUT_DIR PARTS
Prints one `ok` or `FAIL` line per check with its numbers, and `info` lines; exits 1 when a check failed.
"""
import collections
import glob
import gzip
import json
import lzma
import os
import sys

OUT, PARTS = sys.argv[1], set(sys.argv[2].split(","))
FAILS = []


def rows(name):
    path = os.path.join(OUT, name)
    if os.path.exists(path + ".xz"):
        f = lzma.open(path + ".xz", "rt")
    elif os.path.exists(path + ".gz"):
        f = gzip.open(path + ".gz", "rt")
    elif os.path.exists(path):
        f = open(path)
    else:
        return []
    out = []
    with f:
        for line in f:
            if line.startswith("{"):
                out.append(json.loads(line))
    return out


RAW = rows("raw.jsonl")
QRY = [r for r in rows("qry.jsonl") if "sent" in r]
BY = collections.defaultdict(list)
for r in RAW:
    BY[r["kind"]].append(r)


def one(kind):
    return BY[kind][-1] if BY[kind] else None


def check(ok, text):
    print(("ok   " if ok else "FAIL ") + text)
    if not ok:
        FAILS.append(text)


def info(text):
    print("info " + text)


def logs(alloc):
    """The log lines of the pod `app-slot`, from every container it had."""
    out = []
    for path in glob.glob(os.path.join(OUT, "logs", alloc + ".*.log*")):
        f = gzip.open(path, "rt") if path.endswith(".gz") else open(path)
        with f:
            out += [json.loads(line) for line in f if line.startswith("{")]
    return sorted(out, key=lambda r: r["t"])


def samples(app, slot):
    """(sent, got, pod) of every poll that shows the pod of `slot`."""
    return [(r["sent"], r["t"], r["pods"][str(slot)]) for r in BY["pods"] if r["app"] == app and str(slot) in r["pods"]]


def probes(lines, kind, since=0, until=9e12):
    return [r for r in lines if r["k"] == "PROBE" and r["probe"] == kind and since <= r["t"] <= until]


def same(inspects):
    return len({(r["cid"], r["started_at"], r["process_start"]) for r in inspects if r["process_start"] is not None}) == 1 \
        and len({(r["cid"], r["started_at"]) for r in inspects}) == 1


def inspects(pod, *tags):
    return [r for r in BY["inspect"] if r["pod"] == pod and r["tag"] in tags]


def median(xs):
    xs = sorted(xs)
    return round(xs[len(xs) // 2], 3) if xs else None


def r3(x):
    return None if x is None else round(x, 3)


info("uptime " + " | ".join(f"{r['tag']}: {r['uptime'].split('load average:')[1].strip()}" for r in BY["uptime"]))
info(f"cluster leader {one('cluster') and one('cluster')['leader']}; poll errors {len(BY['poll_error'])}; "
     f"control errors {len(BY['ask_error'])}")
for r in BY["part_error"]:
    check(False, f"part {r['part']} stopped early: {r['error'].strip().splitlines()[-1]}")

# ── (1) request targets ──
for app, path in (("api", "/h"), ("never", "/h"), ("six", "/health"), ("seven", "/h")):
    lines = [r for s in range(3) for r in logs(f"{app}-{s}")]
    if not lines:
        continue
    got = collections.Counter((r["target"], r["ua"]) for r in lines if r["k"] == "PROBE")
    want = {(f"{path}?probe=ready", "nca-health"), (f"{path}?probe=live", "nca-health")}
    check(set(got) == want, f"(1) {app}: health requests by (target, user agent): "
          + ", ".join(f"{t} {u} x{n}" for (t, u), n in sorted(got.items())))
    info(f"    {app}: probe peers {sorted({r['peer'] for r in lines if r['k'] == 'PROBE'})}")

# cadence, from the pods of apps nothing toggles for long
for alloc in ("api-2", "six-0", "six-2"):
    lines = logs(alloc)
    first = next((r["t"] for r in probes(lines, "ready") if r["status"] < 400), None)
    if first is None:
        continue
    for kind in ("ready", "live"):
        t = [r["t"] for r in probes(lines, kind, first + 1)]
        d = [b - a for a, b in zip(t, t[1:])]
        info(f"cadence {alloc} {kind} after the first pass: n {len(d)}, median {median(d)} s, "
             f"min {r3(min(d, default=None))}, max {r3(max(d, default=None))}")

# ── (2) ──
if "2" in PARTS and one("p2_toggle") and one("p2_back"):
    t1, t2 = one("p2_toggle")["sent"], one("p2_back")["sent"]
    pod, address = one("p2_toggle")["pod"], one("p2_toggle")["address"]
    slot = pod.split("/")[1]
    lines = logs(f"api-{slot}")
    req = [r["t"] for r in lines if r["k"] == "REQ"]
    late = [t for t in req if t1 + 20 < t < t2]
    last = max((t for t in req if t1 < t < t2), default=None)
    sent = [r for r in rows("load-api.jsonl")]
    check(not late, f"(2) requests at {pod} from 20 s after the toggle to the toggle back ({r3(t2 - t1)} s after): "
          f"{len(late)}; the last one came {r3(None if last is None else last - t1)} s after the toggle")
    window = [r for r in sent if t1 + 20 < r["sent"] < t2]
    by_ip = collections.Counter(r.get("ip", str(r.get("status", r.get("error")))) for r in window)
    check(address not in by_ip, f"(2) route answers in that window by pod address: {dict(by_ip)} (toggled {address})")
    before = [r for r in sent if t1 - 20 < r["sent"] < t1]
    info(f"    before the toggle (20 s): {dict(collections.Counter(r.get('ip', r.get('status')) for r in before))}")
    rate = len(window) / max(1e-9, t2 - t1 - 20)
    info(f"    load: {len(sent)} requests in the run, {r3(rate)} per second in the window, "
         f"{sum(r.get('status') != 200 for r in sent)} not 200 "
         f"{dict(collections.Counter(str(r.get('status', r.get('error'))) for r in sent if r.get('status') != 200))}")
    q = [r for r in QRY if t1 + 20 < r["sent"] < t2]
    held = [r for r in q if address in r["addrs"]]
    sets = collections.Counter(",".join(sorted(r["addrs"])) or f"none:{r.get('error', r.get('rcode'))}" for r in q)
    check(bool(q) and not held, f"(2) api.internal answers in the window: {len(q)}, holding {address}: {len(held)}; "
          f"answer sets {dict(sets)}")
    pre = [r for r in QRY if t1 - 20 < r["sent"] < t1]
    info(f"    api.internal before the toggle: {dict(collections.Counter(len(r['addrs']) for r in pre))} addresses per answer")
    info(f"    last api.internal answer with the address after the toggle: "
         f"{r3(max((r['sent'] - t1 for r in QRY if t1 < r['sent'] < t2 and address in r['addrs']), default=None))} s; "
         f"first after the toggle back: {r3(min((r['sent'] - t2 for r in QRY if r['sent'] > t2 and address in r['addrs']), default=None))} s")
    st = [r for r in BY["status"] if t1 + 20 < r["sent"] < t2]
    values = collections.Counter(r["ready_pods"] for r in st)
    check(bool(st) and set(values) == {2}, f"(2) ready_pods in the window: {dict(values)} over {len(st)} reads "
          f"(desired {sorted({r['desired_pods'] for r in st})}, app state {sorted({r['state'] for r in st})})")
    s = samples("api", slot)
    out = next((got - t1 for snt, got, p in s if snt >= t1 and not p["ready"]), None)
    mid = [p for snt, got, p in s if t1 + 20 < snt < t2]
    info(f"    pod read not ready {r3(out)} s after the toggle; in the window: ready "
         f"{dict(collections.Counter(p['ready'] for p in mid))}, state {dict(collections.Counter(p['state'] for p in mid))}, "
         f"messages {sorted({str(p['message']) for p in mid})}")
    seen = inspects(pod, "p2-before", "p2-hold")
    span = max(r["t"] for r in seen) - t1
    check(same(seen) and span >= (300 if t2 - t1 >= 300 else 0),
          f"(2) {pod} container: {len(seen)} samples up to {r3(span)} s after the toggle, ids "
          f"{sorted({r['cid'][:12] for r in seen})}, StartedAt {sorted({r['started_at'] for r in seen})}, "
          f"process start {sorted({r['process_start'] for r in seen if r['process_start']})}, "
          f"RestartCount {sorted({r['restarts'] for r in seen})}")
    ids = collections.Counter(tuple(sorted(x.split()[1][:12] for x in r["rows"])) for r in BY["p2_containers"])
    check(len(ids) == 1 and all(len(k) == 3 for k in ids), f"(2) api containers on the four machines during the hold "
          f"(id sets, samples): {dict(ids)}")
    info(f"    the hold covered {r3(t2 - t1)} s")
    first = min((t for t in req if t > t2), default=None)
    check(first is not None and first - t2 <= 30, f"(2) first request at {pod} after the toggle back: "
          f"{r3(None if first is None else first - t2)} s (bound 30 s)")
    after = [r for r in sent if t2 + 30 < r["sent"] < t2 + 45]
    info(f"    route answers 30 to 45 s after the toggle back: {dict(collections.Counter(r.get('ip') for r in after))}")
elif "2" in PARTS:
    check(False, "(2) not run to the end")

# ── (3) ──
if "3" in PARTS and one("p3_302") and one("p3_end"):
    p = one("p3_302")
    pod, slot = p["pod"], p["pod"].split("/")[1]
    t, seen, end = p["sent"], p["seen"], one("p3_end")["t"]
    lines = logs(f"api-{slot}")
    u = one("p3_unready")
    info(f"(3) {pod} set to ready 503, read not ready after {r3(u['seen'] and u['seen'] - u['sent'])} s")
    check(u["seen"] is not None and seen is not None,
          f"(3) from not ready, set to 302/302: read ready {r3(seen and seen - t)} s after the set")
    if seen is not None:
        s = [x for snt, got, x in samples("api", slot) if seen < got <= end]
        rp = probes(lines, "ready", t, end)
        lp = probes(lines, "live", t, end)
        req = [r for r in lines if r["k"] == "REQ" and seen < r["t"] < end]
        check(all(x["ready"] for x in s) and end - seen >= 60, f"(3) read ready in all {len(s)} polls over "
              f"{r3(end - seen)} s after it became ready")
        check(len(lp) >= 4 and {r["status"] for r in rp} == {302} and {r["status"] for r in lp} == {302},
              f"(3) probes under the set: ready {len(rp)} with status {sorted({r['status'] for r in rp})}, live "
              f"{len(lp)} with status {sorted({r['status'] for r in lp})}")
        check(bool(req), f"(3) route requests at the pod while it answers 302: {len(req)}")
        followed = [r for r in lines if r["k"] == "FOLLOWED"]
        check(not followed, f"(3) requests at /followed (the Location of the 302): {len(followed)}")
        seen_i = inspects(pod, "p3-before", "p3-after")
        check(same(seen_i), f"(3) same container and process: StartedAt {sorted({r['started_at'] for r in seen_i})}")
elif "3" in PARTS:
    check(False, "(3) not run to the end")

# ── (4) ──
if "4" in PARTS and one("p4"):
    held = one("p4")["held"]
    lines = logs("never-2")
    start = min((r["t"] for r in lines if r["k"] == "START"), default=None)
    end = next(r["t"] for r in BY["uptime"] if r["tag"] == "driver end")
    req = [r for r in lines if r["k"] == "REQ"]
    sent = rows("load-never.jsonl")
    by_ip = collections.Counter(r.get("ip", str(r.get("status", r.get("error")))) for r in sent)
    check(not req and one("p4")["address"] not in by_ip, f"(4) {held} never answered ready: {len(req)} requests in "
          f"{r3(end - start)} s; {len(sent)} route requests answered by {dict(by_ip)} (its address {one('p4')['address']})")
    others = [sum(r["k"] == "REQ" for r in logs(f"never-{s}")) for s in (0, 1)]
    check(all(others), f"(4) requests at the two pods that became ready: {others}")
    s = [x for snt, got, x in samples("never", 2)]
    check(not any(x["ready"] for x in s), f"(4) held pod read ready in {sum(x['ready'] for x in s)} of {len(s)} polls; "
          f"states {dict(collections.Counter(x['state'] for x in s))}")
    rp = probes(lines, "ready")
    lp = probes(lines, "live")
    seen_i = inspects(held, "p4-before", "p4-end")
    hold = one("p2_back") and one("p2_back")["sent"] - one("p2_toggle")["sent"]
    if hold and hold >= 300:
        check(end - start >= 360, f"(4) {held} watched for {r3(end - start)} s from its start (at least 360 s)")
    info(f"    {held}: {len(rp)} ready probes, statuses {sorted({r['status'] for r in rp})}; {len(lp)} live probes, "
         f"the first {r3(lp[0]['t'] - start) if lp else None} s after its start; StartedAt "
         f"{sorted({r['started_at'] for r in seen_i})}, START lines {sum(r['k'] == 'START' for r in lines)}")
elif "4" in PARTS:
    check(False, "(4) not run to the end")

# ── (5) ──
if "5" in PARTS and one("p5"):
    p = one("p5")
    s = samples("shut", 0)
    closed = [x for snt, got, x in s if got < p["opened"]]
    lines = logs("shut-0")
    start = min(r["t"] for r in lines if r["k"] == "START")
    check(bool(closed) and not any(x["ready"] for x in closed) and p["opened"] - p["closed_from"] >= 40,
          f"(5) port closed for {r3(p['opened'] - start)} s from the process start: read ready in "
          f"{sum(x['ready'] for x in closed)} of {len(closed)} polls; states "
          f"{dict(collections.Counter(x['state'] for x in closed))}; "
          f"refused connections counted {sum(r['n'] for r in lines if r['k'] == 'RST' and r['t'] < p['opened'])}")
    check(p["seen"] is not None, f"(5) read ready {r3(p['seen'] and p['seen'] - p['opened'])} s after the port was opened")
    info(f"    shut: START lines {sum(r['k'] == 'START' for r in lines)}, restarts "
         f"{sorted({r['restarts'] for r in inspects('shut/0', 'p5-closed', 'p5-open')})}")
elif "5" in PARTS:
    check(False, "(5) not run to the end")

# ── (6) ──
if "6" in PARTS:
    for slot in range(3):
        lines = logs(f"six-{slot}")
        passed = next((r["t"] for r in probes(lines, "ready") if r["status"] == 200), None)
        s = samples("six", slot)
        ready = next(((snt, got) for snt, got, x in s if x["ready"]), None)
        failed = len([r for r in probes(lines, "ready", 0, passed or 9e12) if r["status"] == 503])
        start = min((r["t"] for r in lines if r["k"] == "START"), default=None)
        check(passed is not None and ready is not None and ready[1] > passed,
              f"(6) six/{slot}: first passing probe {r3(passed and passed - start)} s after the process start (after "
              f"{failed} failing ones), first poll reading ready {r3(ready and ready[1] - passed)} s after that; polls "
              f"before it reading ready: {sum(x['ready'] for snt, got, x in s if got <= (passed or 0))} of "
              f"{sum(got <= (passed or 0) for snt, got, x in s)}")
    gaps = [b[0] - a[0] for a, b in zip(samples("six", 0), samples("six", 0)[1:])]
    info(f"(6) poll gap on six: median {median(gaps)} s, max {r3(max(gaps, default=None))} s, {len(gaps) + 1} polls")
    p = one("p6_short")
    if p:
        lines = logs("six-1")
        end = one("p6_short_end")["t"]
        failed = [r for r in probes(lines, "ready", p["sent"], end) if r["status"] == 503]
        s = [x for snt, got, x in samples("six", 1) if p["sent"] < got < end]
        check(1 <= len(failed) <= 2, f"(6) ready held 503 for {r3(p['cleared'] - p['sent'])} s: {len(failed)} failed "
              f"ready probes, at {[r3(r['t'] - p['sent']) for r in failed]} s")
        check(bool(s) and all(x["ready"] for x in s), f"(6) read ready in {sum(x['ready'] for x in s)} of {len(s)} polls "
              f"from the set to {r3(end - p['sent'])} s after it")
    p = one("p6_long")
    if p:
        lines = logs("six-1")
        after = p["unready"] and p["unready"] - p["sent"]
        check(after is not None and after <= 45, f"(6) held for good: read not ready {r3(after)} s after the set (bound "
              f"45 s); failed ready probes before that: "
              f"{[r3(r['t'] - p['sent']) for r in probes(lines, 'ready', p['sent'], p['unready'] or 0) if r['status'] == 503]}")
        s = [x for snt, got, x in samples("six", 1) if (p["unready"] or 9e12) <= got and snt < p["cleared"]]
        check(bool(s) and all(not x["ready"] and x["state"] == "running" for x in s),
              f"(6) until the clear: ready {dict(collections.Counter(x['ready'] for x in s))}, state "
              f"{dict(collections.Counter(x['state'] for x in s))}, messages {sorted({str(x['message']) for x in s})}")
        seen = inspects("six/1", "p6-hold-before", "p6-held", "p6-hold-end")
        check(same(seen) and sum(r["k"] == "START" for r in lines if r["t"] < p["cleared"]) == 1,
              f"(6) container id and process start over {r3(max(r['t'] for r in seen) - p['sent'])} s: ids "
              f"{sorted({r['cid'][:12] for r in seen})}, StartedAt {sorted({r['started_at'] for r in seen})}, process "
              f"start {sorted({r['process_start'] for r in seen if r['process_start']})}, START lines "
              f"{sum(r['k'] == 'START' for r in lines)}")
        back = p["ready"] and p["ready"] - p["cleared"]
        check(back is not None and back <= 20, f"(6) cleared: read ready {r3(back)} s after the clear (bound 20 s)")
    else:
        check(False, "(6) the lasting hold not run")
    lines = logs("late-0")
    opened = next((r["t"] for r in lines if r["k"] == "OPEN"), None)
    start = min((r["t"] for r in lines if r["k"] == "START"), default=None)
    ready = next((got for snt, got, x in samples("late", 0) if x["ready"]), None)
    check(opened is not None and ready is not None and 0 < ready - opened <= 20,
          f"(6) no health, port opened {r3(opened and opened - start)} s after the start: read ready "
          f"{r3(opened and ready and ready - opened)} s after the open (bound 20 s); START lines "
          f"{sum(r['k'] == 'START' for r in lines)}")

# ── (7) ──
if "7" in PARTS:
    cases = BY["case"]
    names = list(dict.fromkeys(r["case"] for r in cases))
    want = {"200", "302", "399", "400", "404", "500", "late", "refused", "tcp-open", "tcp-closed"}
    check(not os.environ.get("COR212_CASES") and set(names) == want or bool(os.environ.get("COR212_CASES")),
          f"(7) cases run: {names}")
    for name in names:
        rs = [r for r in cases if r["case"] == name]
        expect = rs[0]["expect"]
        table = {f"{r['pod']}:{r['direction']}": r["ready"] for r in rs}
        check(all(v is expect for v in table.values()), f"(7) {name}: expected ready {expect}; read " + " ".join(
            f"{k}={v}" for k, v in sorted(table.items())))
        for r in sorted(rs, key=lambda r: (r["pod"], r["direction"])):
            ev = r["events"]
            n = [e for e in ev if e["k"] == "PROBE" and e["probe"] == "ready" and e["t"] >= r["applied"]]
            if r["flipped"] is not None:
                how = (f"changed {r3(r['flipped'] - r['applied'])} s after the change, after "
                       f"{sum(e['t'] <= r['flipped'] for e in n)} ready probes under it")
            else:
                how = "did not change"
            extra = ""
            if name == "refused":
                extra = f", refused connections {sum(e['n'] for e in ev if e['k'] == 'RST' and e['t'] >= r['applied'])}"
            if name == "late":
                extra = f", caller hung up after {[e['after'] for e in ev if e['k'] == 'GONE'][:3]} s"
            if name.startswith("tcp"):
                extra = f", TCP connects logged {sum(e['k'] == 'CONN' and e['t'] >= r['applied'] for e in ev)}"
            third = r3(n[2]["t"] - r["applied"]) if len(n) >= 3 else None
            beside = ""
            if "lead" in r:
                beside = (f"; third probe at {third} s; the poll read was sent "
                          f"{r3(r.get('poll_sent') and r['poll_sent'] - r['applied'])} s and answered in "
                          f"{r.get('poll_took')} s, state {r.get('state')}; load {r['load']}; votes {r['lead']}")
            info(f"    {name} {r['pod']} {r['direction']}: before {r['before']}, {how}, read at "
                 f"{r3(r['read'] - r['applied'])} s, ready probe statuses {sorted({e['status'] for e in n})}{extra}"
                 f"{beside}")
    for app in ("seven", "seventcp"):
        t = [r["took"] for r in BY["pods"] if r["app"] == app and "took" in r]
        errors = [r for r in BY["poll_error"] if r["app"] == app]
        info(f"(7) API answers to the pod polls of {app}: {len(t)}, median {median(t)} s, max {r3(max(t, default=None))} s, "
             f"over 1 s: {sum(x > 1 for x in t)}, errors {len(errors)}")
    for r in BY["vote"]:
        info(f"    vote on {r['machine']} from {r3(r['at'] - (cases[0]['applied'] if cases else r['at']))} s after the "
             f"first case's change: term {r['term']}, leader node {r['node']}, committed {r['committed']}"
             + (f", error {r['error']}" if r.get("error") else ""))
    info("(7) restarts in seven and seventcp: "
         + str({r['pod']: r['restarts'] for r in BY['inspect'] if r['tag'] == 'p7-end'}))

# restarts: a restarted container runs a second process, which logs a second START line
starts = {os.path.basename(p).split(".")[0]: 0 for p in glob.glob(os.path.join(OUT, "logs", "*.log*"))}
for alloc in starts:
    if not alloc.startswith("q-"):
        starts[alloc] = sum(r["k"] == "START" for r in logs(alloc))
info(f"pods whose logs hold other than one START line, of {sum(v > 0 for v in starts.values())}: "
     + str({k: v for k, v in starts.items() if v > 1}))
print(f"RESULT: {len(FAILS)} failed check(s)" if FAILS else "RESULT: every check ok")
sys.exit(1 if FAILS else 0)
