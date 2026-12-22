#!/usr/bin/env python3
"""VUPD-004: print the observations of one scenario directory written by run.sh.

    python3 -I analyze.py <results>/<name> [...]

It prints facts; EXPECTED.md says what they are held against. Times are seconds after the
`update.started` event of the scenario unless marked otherwise. A file that is kept compressed
(`name.gz`, as under evidence/) is read in place.
"""
import gzip
import json
import pathlib
import re
import sys


def text_of(path):
    """The text of `path`, or of `path.gz`, or None when there is neither."""
    if path.exists():
        return path.read_text(errors="replace")
    packed = path.with_name(path.name + ".gz")
    if packed.exists():
        return gzip.decompress(packed.read_bytes()).decode(errors="replace")
    return None


def lines(path):
    out = []
    for line in (text_of(path) or "").splitlines():
        if line.startswith("{"):
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    return out


def one_json(path):
    text = text_of(path)
    if text is None:
        return None
    start = text.find("{")
    if start < 0:
        return None
    try:
        return json.JSONDecoder().raw_decode(text[start:])[0]
    except ValueError:
        return None


def report(d):
    d = pathlib.Path(d)
    print(f"\n######## {d.name}")
    var = dict(l.split("=", 1) for l in text_of(d / "vars").splitlines())
    names = {}
    for l in text_of(d / "machines.tsv").splitlines():
        p = l.split("\t")
        names[p[1]] = p[0]
    print("vars", var)
    print("marks:")
    for l in text_of(d / "marks.txt").splitlines():
        print("   ", l)

    timeline = lines(d / "timeline.jsonl")
    events, seen = [], set()
    for e in timeline:
        if e.get("kind") == "event" and e["id"] not in seen:
            seen.add(e["id"])
            events.append(e)
    started = next((e["event_time"] for e in events if e["type"] == "update.started"), None)
    t0 = float(var["t0"])
    zero = started or t0

    def rel(t):
        return round(t - zero, 2)

    print(f"update.started at {started} ({None if started is None else round(started - t0, 2)} s after the start call)")
    print("update events:")
    for e in events:
        data = e.get("data") or {}
        who = data.get("machine_id") or e.get("machine_id")
        print(f"    {rel(e['event_time']):9} {e['type']:24} {names.get(who, who)} {json.dumps(data)[:260]}")
    mev, seen = [], set()
    for e in lines(d / "mev.jsonl"):
        if e.get("kind") == "event" and e["id"] not in seen and e["event_time"] >= t0 - 5:
            seen.add(e["id"])
            mev.append(e)
    print("machine events after start:")
    for e in mev:
        data = e.get("data") or {}
        who = data.get("machine_id") or e.get("machine_id")
        print(f"    {rel(e['event_time']):9} {e['type']:24} {names.get(who, who)}")
    errors = [e for e in lines(d / "mev.jsonl") + timeline if e.get("kind") == "watch_error"]
    print("watch errors", len(errors), sorted({e["error"][:120] for e in errors})[:4])

    start = one_json(d / "start.json")
    print("start answered:", None if not start else {k: start["update"][k] for k in ("state", "target", "version")})
    for name in ("stop", "both", "after"):
        s = one_json(d / f"status.{name}.json")
        if not s:
            continue
        s = s.get("update", s)
        print(f"status.{name}: state={s['state']} version={s['version']} target={s['target']} automatic={s['automatic']}")
        print(f"    reason: {s['reason']}")
        print(f"    last_check: {s['last_check'] and (s['last_check']['result'], s['last_check']['message'])}")
        for m in s["machines"]:
            print(f"    {names.get(m['machine_id'])} {m['role']:10} {m['version']} {m['state']:8} {m['reason']}")
        ml = one_json(d / f"machines.{name}.json")
        if ml:
            items = ml.get("items", [])
            newest = max((m["last_seen"] for m in items), default=0)
            print("    nca machines (name, state, version, last seen behind the newest, s):",
                  [(names.get(m["id"]), m.get("state"), m.get("daemon_version"),
                    round((newest - m["last_seen"]) / 1000, 1)) for m in items])

    print("installed binary and unit (facts):")
    facts = {}
    for label in ("before", "stop", "both", "after"):
        content = text_of(d / f"facts.{label}")
        if content is not None:
            facts[label] = {l.split(" ", 1)[0]: l.split(" ", 1)[1] for l in content.splitlines() if " " in l}
            for m, v in sorted(facts[label].items()):
                print(f"    {label:6} {m} {v}")
    for m in sorted(facts.get("before", {})):
        keys = lambda v: re.findall(r"(?:inode|mtime|size|sha256)=\S+", v)
        print(f"    {m}: binary same before and after: {keys(facts['before'][m]) == keys(facts['after'].get(m, ''))}")

    print("1 s samples of the installed binary (inode mtime size) and main PID; one line per change:")
    for m in ("m1", "m2", "m3", "m4", "m5"):
        samples = []
        for l in text_of(d / f"{m}.sample.log").splitlines():
            g = re.match(r"S (\S+) (\d+) (\d+) (\d+) (.*)", l)
            if g:
                pid = re.search(r"MainPID=(\d+)", g[5])
                active = re.search(r"ActiveState=(\S+)", g[5])
                samples.append((float(g[1]), (g[2], g[3], g[4]), pid and pid[1], active and active[1],
                                g[5].split("files=", 1)[-1]))
        if not samples:
            print(f"    {m}: no samples")
            continue
        binaries = []
        for s in samples:
            if s[1] not in binaries:
                binaries.append(s[1])
        print(f"    {m}: {len(samples)} samples {rel(samples[0][0])}..{rel(samples[-1][0])} s, "
              f"{len(binaries)} different binaries")
        last = None
        printed = 0
        for t, binary, pid, active, files in samples:
            key = (binary, pid if active == "active" else None, files)
            if key != last and printed < 14:
                print(f"        {rel(t):9} binary={binary} pid={pid} {active} {files}")
                printed += 1
            last = key

    obs = one_json(d / "after" / "observe.json")
    print("daemon gaps from the journals (away_s):")
    for m, v in sorted(obs["machines"].items()):
        print(f"    {m}: {[(g['stopping'][11:23], g['started'][11:23], g['away_s']) for g in v['daemon_gaps']]}")
    print("containers per machine, before -> after (same id and start time / gone / new):")
    before = one_json(d / "before" / "observe.json")
    for m in sorted(obs["machines"]):
        b = {(c["id"], c["started_at"]) for c in before["machines"][m]["containers"]}
        a = {(c["id"], c["started_at"]) for c in obs["machines"][m]["containers"]}
        web = lambda o: sorted((c["labels"].get("nca.alloc"), c["id"][:12], c["state"]) for c in
                               o["machines"][m]["containers"] if str(c["labels"].get("nca.alloc")).startswith("web/"))
        print(f"    {m}: same {len(a & b)}, gone {len(b - a)}, new {len(a - b)}; web before {web(before)} after {web(obs)}")
    for label in ("setup", "before", "stop", "t100", "both", "after"):
        pods = lines(d / f"pods.{label}.jsonl")
        if pods:
            print(f"    web pods {label}: " + ", ".join(
                f"{p['pod']}@{names.get(p['machine_id'])} {p['state']}{'' if p['ready'] else ' not-ready'}" for p in pods if "pod" in p))

    fail = var["fail"]
    print(f"containers of the failing machine {fail} (sampled every 5 s): id alloc, first..last seen, states")
    seen = {}
    for l in text_of(d / f"{fail}.sample.log").splitlines():
        p = l.split(" ")
        if len(p) >= 5 and p[0] == "C":
            entry = seen.setdefault((p[2], p[3] or "(no nca.alloc label)"), [float(p[1]), float(p[1]), []])
            entry[1] = float(p[1])
            if p[4] not in entry[2]:
                entry[2].append(p[4])
    for (cid, alloc), (first, last, states) in sorted(seen.items(), key=lambda x: (x[1][0], x[0][1])):
        print(f"    {alloc:22} {cid[:12]} {rel(first):8}..{rel(last):8} {states}")

    print("state of the failing machine in `nca machines` (timeline, 1 s), changes only:")
    last = None
    for s in sorted((e for e in timeline if e.get("kind") == "status" and "machines" in e), key=lambda e: e["wall"]):
        m = next((m for m in s["machines"] if m["id"] == var["fail_id"]), None)
        key = m and (m["state"], m["daemon_version"], s["update"]["state"])
        if key != last:
            print(f"    {rel(s['wall']):9} machine {key}")
            last = key
    polls = [e for e in timeline if e.get("kind") == "status"]
    print(f"    polls {len(polls)}, with an error {sum('error' in e for e in polls)}")

    print("clients:")
    for name in ("route", "pod"):
        s = one_json(d / f"{name}.jsonl.summary.json")
        rows = lines(d / f"{name}.jsonl")
        bad = [r for r in rows if not r["ok"]]
        during = [r for r in rows if r["wall"] >= t0]
        print(f"    {name}: {s['url']} sent {s['sent']} failed {s['failed']} {s['failures']} max_ms {s['max_ms']} "
              f"p99 {s['p99_ms']} longest_gap_s {s['longest_gap_between_successes_s']}; after start: {len(during)} sent, "
              f"{sum(not r['ok'] for r in during)} failed; max late_ms {max(r['late_ms'] for r in rows)}")
        for r in bad[:8]:
            print(f"        {rel(r['wall'])} {r['status']} {r['error']} {r['ms']} ms")
    s = one_json(d / "deploy.jsonl.summary.json")
    rows = sorted(lines(d / "deploy.jsonl"), key=lambda r: r["n"])
    print(f"    deploy: {s['endpoint']} sent {s['sent']} unfinished {s['unfinished']} ok {s['deploy_ok']} "
          f"failed {s['deploy_failed']} over_10s {s['deploy_over_10s']} max_deploy_ms {s['max_deploy_ms']}")
    print(f"        ready {s['ready']} not_ready {s['not_ready']} states {s['ready_states']} max_ready_ms {s['max_ready_ms']}")
    after = [r for r in rows if r["wall"] >= t0]
    print(f"        after start: {len(after)} calls, ok {sum(r['deploy_ok'] for r in after)}, "
          f"max {max((r['deploy_ms'] for r in after), default=None)} ms")
    for r in rows:
        if not r["deploy_ok"] or r["deploy_ms"] > 10000 or not r["ready"]:
            print(f"        {rel(r['wall']):9} {r['app']} ok={r['deploy_ok']} {r['deploy_ms']} ms ready={r['ready']} "
                  f"{r.get('ready_state')} {r.get('error') or r.get('ready_error')}"[:260])
    stopped = next((e["event_time"] for e in events if e["type"] == "update.stopped"), None)
    removed = next((float(l.split()[0]) for l in text_of(d / "marks.txt").splitlines() if " rule removed " in l), None)
    if stopped and removed:
        window = [r for r in rows if stopped <= r["wall"] <= removed]
        print(f"    window update.stopped -> rule removed: {removed - stopped:.1f} s; {len(window)} deploys, "
              f"ok {sum(r['deploy_ok'] for r in window)}, ready {sum(r['ready'] for r in window)}, "
              f"max call {max((r['deploy_ms'] for r in window), default=None)} ms")
    for name in ("fault.log", "failing.at-end.log"):
        content = text_of(d / name)
        if content is not None:
            print(f"{name}:")
            for l in content.splitlines():
                print("    ", l[:200])


for directory in sys.argv[1:]:
    report(directory)
