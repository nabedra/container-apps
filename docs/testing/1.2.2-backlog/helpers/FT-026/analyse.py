#!/usr/bin/env python3
"""FT-026 analysis of one run directory made by run.sh (run.py + egress.sh). Standard library only.

  analyse.py OUT_DIR [--control]

Every expectation is fixed here, before any run:

  R1  In phase 1 (from the cut to its removal) and in phase 2 (from the stop of the voters to their start) every request
      is answered 2xx: HTTPS and HTTP, both counted. A request counts in the window its connection began in.
  R2  Every HTTPS request sees the same leaf certificate: one SHA-256 over the whole run, equal to the certificate file in
      m4's proxy storage at the start and at the end.
  R3  The proxy's loaded configuration, read from its admin endpoint, is one single body (one SHA-256) in every sample of
      phase 1, so identical before and after the restart of the daemon, and every sample names both routes (it is never
      an empty configuration). The upstream file the proxy's resolver serves is also one body.
  R4  The sampling of that configuration is at least twice a second from 5 s before the restart to 30 s after it: every
      1 s bin of that stretch has 2 or more samples, and no sample failed.
  R5  The daemon's own log of loads ("Caddy config loaded routes=N") has N=2 for every load in the two phases, N=0 never,
      and the first load after the restart of phase 1 comes within 30 s.
  R6  Proxy log: every POST /load received in the two phases ends in "config is unchanged".
  R7  Each fault is real. Phase 1: from m4 the three voters time out (curl exit 28) early and late, the packets dropped by
      the UDP rules rise, m4's view age ends above 540 s and never falls in the window, a write sent from m4 is not
      accepted. Phase 2: a write on the leader is refused for lack of a quorum early and late.
  R8  The worker authorization lease of both members is still valid (remaining > 0) at the end of each phase; its age is
      reported at the start and the end of each phase.
  R9  Each phase lasts 600 s (+-5 s), the faults of both phases together, from the cut to the end of phase 2, last less
      than 30 minutes.

Prints CHECK lines, each ``CHECK {json}``, and a list of every non-2xx request. Exit status 1 if a check fails.
With --control (the negative control) the same checks of phase 1 run and phase 2 is not looked for.
"""
import collections
import datetime
import gzip
import json
import os
import re
import statistics
import sys

OUT = os.path.abspath(sys.argv[1])
CONTROL = "--control" in sys.argv
CHECKS = []


def p(*a):
    print(*a, flush=True)


def check(name, ok, **detail):
    CHECKS.append((name, bool(ok)))
    p("CHECK " + json.dumps({"check": name, "ok": bool(ok), **detail}, sort_keys=True, default=str))


def opened(name):
    path = os.path.join(OUT, name)
    if os.path.exists(path + ".gz"):
        return gzip.open(path + ".gz", "rt", errors="replace")
    return open(path, errors="replace")


def exists(name):
    return os.path.exists(os.path.join(OUT, name)) or os.path.exists(os.path.join(OUT, name + ".gz"))


def load_json(name, default=None):
    if not exists(name):
        return default
    with opened(name) as f:
        return json.load(f)


def iso(s):
    return datetime.datetime.fromisoformat(s).timestamp()


W = load_json("windows.json", {})
P1 = (W.get("p1_cut_on"), W.get("p1_cut_off"))
P2 = (W.get("p2_voters_stopped"), W.get("p2_voters_started"))
RESTART = (W.get("p1_restart_begin"), W.get("p1_restart_returned"))
WINDOWS = {"phase1": P1} if CONTROL else {"phase1": P1, "phase2": P2}


def inside(t, win):
    return win[0] is not None and win[1] is not None and win[0] <= t < win[1]


# ------------------------------------------------------------------------------------------------ requests
rows = []
with opened("requests.tsv") as f:
    next(f)
    for line in f:
        parts = line.rstrip("\n").split("\t")
        if len(parts) < 8:
            parts += [""] * (8 - len(parts))
        t, kind, seq, status, pod, lat, fp, err = parts[:8]
        rows.append({"t": float(t), "kind": kind, "seq": int(seq), "status": int(status), "pod": pod, "lat": float(lat),
                     "fp": fp, "err": err})
rows.sort(key=lambda r: r["t"])
ok2 = lambda r: 200 <= r["status"] < 300 and not r["err"]

# which pod address is on which member: every snapshot of the pod containers
pod_machine = {}
for name in sorted(os.listdir(OUT)):
    if name.startswith("pods-") and name.endswith(".json"):
        for m, lines in load_json(name, {}).items():
            for l in lines:
                w = l.split()
                if len(w) >= 2:
                    pod_machine[f"{w[0]}@{w[1]}"] = m
p("pod -> member from the container snapshots:", json.dumps(pod_machine, sort_keys=True))


def machine_of(r):
    return pod_machine.get(r["pod"], "?" if r["pod"] else "-")


def summarize(rs):
    n = len(rs)
    good = sum(1 for r in rs if ok2(r))
    lat = sorted(r["lat"] for r in rs if ok2(r))
    q = lambda x: round(lat[min(len(lat) - 1, int(x * len(lat)))], 1) if lat else None
    return {"requests": n, "answered_2xx": good, "percent_2xx": round(100 * good / n, 3) if n else None,
            "latency_ms_p50": q(0.5), "p95": q(0.95), "p99": q(0.99), "max": round(lat[-1], 1) if lat else None}


p()
p("== requests")
span = (rows[0]["t"], rows[-1]["t"]) if rows else (0, 0)
p("whole run:", json.dumps({"https": summarize([r for r in rows if r["kind"] == "https"]),
                            "http": summarize([r for r in rows if r["kind"] == "http"]),
                            "seconds": round(span[1] - span[0], 1)}))
for wname, win in WINDOWS.items():
    for kind in ("https", "http"):
        rs = [r for r in rows if r["kind"] == kind and inside(r["t"], win)]
        s = summarize(rs)
        per = collections.Counter((machine_of(r), r["pod"]) for r in rs if ok2(r))
        bad = [r for r in rs if not ok2(r)]
        s["rate_per_s"] = round(len(rs) / (win[1] - win[0]), 3)
        s["answered_by"] = {f"{m} {pod}": n for (m, pod), n in sorted(per.items())}
        check(f"R1 {wname} {kind}: every request answered 2xx", s["requests"] > 0 and not bad, window_s=round(win[1] - win[0], 1),
              failures=len(bad), **s)
rest = [r for r in rows if not any(inside(r["t"], w) for w in WINDOWS.values())]
rb = [r for r in rest if not ok2(r)]
p("outside the two phases:", json.dumps(summarize(rest)), "failures", len(rb))
p()
p("== every request that was not answered 2xx (whole run): time, window, kind, status, pod, member, latency, error")
for r in rows:
    if not ok2(r):
        win = next((n for n, w in WINDOWS.items() if inside(r["t"], w)), "outside")
        rel = {n: round(r["t"] - w[0], 1) for n, w in WINDOWS.items() if w[0] is not None}
        p(f"  FAIL {datetime.datetime.fromtimestamp(r['t']).strftime('%H:%M:%S.%f')[:-3]} {win} {rel} {r['kind']} status={r['status']} "
          f"pod={r['pod'] or '-'} member={machine_of(r)} {r['lat']}ms {r['err']}")
if not any(not ok2(r) for r in rows):
    p("  (none)")

# certificate
fps = collections.Counter(r["fp"] for r in rows if r["kind"] == "https" and r["fp"])
leaf = {}
for tag in ("start", "end"):
    if exists(f"leaf-{tag}.sha256"):
        with opened(f"leaf-{tag}.sha256") as f:
            leaf[tag] = f.read().strip()
check("R2 one leaf certificate fingerprint over the whole run", len(fps) == 1 and all(v == leaf.get("start") == leaf.get("end") for v in leaf.values() if v) and len(leaf) == 2 and list(fps)[0] == leaf.get("start"),
      handshakes=sum(fps.values()), distinct=len(fps), fingerprints=dict(fps), file_start=leaf.get("start"), file_end=leaf.get("end"))
failed_handshakes = [r for r in rows if r["kind"] == "https" and not r["fp"]]
p("https requests without a certificate seen (handshake failed):", len(failed_handshakes))

# ------------------------------------------------------------------------------------------------ the proxy configuration
p()
p("== the proxy's loaded configuration (samples inside m4)")
samples = []
if exists("cfg/samples.txt"):
    with opened("cfg/samples.txt") as f:
        for line in f:
            w = line.split()
            if len(w) == 5:
                samples.append({"t": float(w[0]), "rc": int(w[1]), "sha": w[2], "size": int(w[3]), "hsha": w[4]})
bodies = {}
for sha in {s["sha"] for s in samples if s["sha"] != "-"}:
    path = os.path.join(OUT, "cfg", "bodies", sha[:16] + ".json")
    if os.path.exists(path):
        bodies[sha] = open(path).read()
hosts_bodies = {}
for sha in {s["hsha"] for s in samples}:
    path = os.path.join(OUT, "cfg", "bodies", sha[:16] + ".hosts")
    if os.path.exists(path):
        hosts_bodies[sha] = open(path).read()
DOMAINS = ("web.ft026.test", "plain.ft026.test")


def has_routes(body):
    return all(d in body for d in DOMAINS)


for name, win in WINDOWS.items():
    ss = [s for s in samples if inside(s["t"], win)]
    shas = collections.Counter(s["sha"] for s in ss)
    hs = collections.Counter(s["hsha"] for s in ss)
    empty = [s for s in ss if s["rc"] != 0 or s["sha"] not in bodies or not has_routes(bodies[s["sha"]])]
    gaps = [b["t"] - a["t"] for a, b in zip(ss, ss[1:])]
    check(f"R3 {name}: one configuration body, both routes in every sample, never empty", len(ss) > 0 and len(shas) == 1 and not empty,
          samples=len(ss), distinct_configurations=len(shas), shas={k[:16]: v for k, v in shas.items()}, empty_or_failed_samples=len(empty),
          distinct_upstream_files=len(hs), mean_sample_gap_s=round(statistics.mean(gaps), 3) if gaps else None,
          max_sample_gap_s=round(max(gaps), 3) if gaps else None)
whole = collections.Counter(s["sha"] for s in samples)
p("distinct configurations over the whole run:", {k[:16]: v for k, v in whole.items()}, "sizes", sorted({s["size"] for s in samples}))
for sha, body in bodies.items():
    try:
        d = json.loads(body)
        routes = [r for srv in d.get("apps", {}).get("http", {}).get("servers", {}).values() for r in srv.get("routes", [])]
        hosts = sorted({h for r in routes for m in r.get("match", []) for h in m.get("host", [])})
        p(f"  config {sha[:16]}: {len(body)} bytes, servers {sorted(d.get('apps', {}).get('http', {}).get('servers', {}))}, "
          f"routes {len(routes)}, hosts {hosts}")
    except Exception as e:
        p(f"  config {sha[:16]}: not JSON ({e})")
for sha, body in hosts_bodies.items():
    p(f"  upstream file {sha[:16]}: {body.strip().splitlines()}")

if RESTART[0] is not None and samples:
    lo, hi = RESTART[0] - 5, RESTART[1] + 30
    ss = [s for s in samples if lo <= s["t"] < hi]
    before = {s["sha"] for s in samples if lo <= s["t"] < RESTART[0]}
    after = {s["sha"] for s in samples if RESTART[1] <= s["t"] < hi}
    bins = collections.Counter(int(s["t"] - lo) for s in ss)
    short = [b for b in range(int(hi - lo)) if bins.get(b, 0) < 2]
    gaps = [b["t"] - a["t"] for a, b in zip(ss, ss[1:])]
    hbefore = {s["hsha"] for s in samples if lo <= s["t"] < RESTART[0]}
    hafter = {s["hsha"] for s in samples if RESTART[1] <= s["t"] < hi}
    check("R3 restart: the configuration before and after the restart of the daemon is identical", len(before) == 1 and before == after,
          before=sorted(x[:16] for x in before), after=sorted(x[:16] for x in after), restart_s=round(RESTART[1] - RESTART[0], 1),
          upstream_files_before=sorted(x[:16] for x in hbefore), upstream_files_after=sorted(x[:16] for x in hafter))
    check("R4 sampling at least twice a second from 5 s before to 30 s after the restart", len(ss) > 0 and not short and all(s["rc"] == 0 for s in ss),
          stretch_s=round(hi - lo, 1), samples=len(ss), bins_with_less_than_2=short, max_gap_s=round(max(gaps), 3) if gaps else None,
          rate_per_s=round(len(ss) / (hi - lo), 2), failed_samples=sum(1 for s in ss if s["rc"] != 0))
else:
    check("R4 sampling around the restart", False, reason="no restart mark or no samples")

# ------------------------------------------------------------------------------------------------ the daemon's log of loads
p()
p("== the daemon's own log (journal of m4, debug level)")
LOAD = re.compile(r"^(\S+) \S+ nca\[\d+\]: \S+ +DEBUG nabedra_container_apps::proxy: Caddy config loaded routes=(\d+)")
loads = []
journal = []
if exists("journal-m4.txt"):
    with opened("journal-m4.txt") as f:
        for line in f:
            journal.append(line.rstrip("\n"))
            m = LOAD.match(line)
            if m:
                loads.append((iso(m.group(1)), int(m.group(2))))
for name, win in WINDOWS.items():
    ls = [(t, n) for t, n in loads if inside(t, win)]
    counts = collections.Counter(n for _, n in ls)
    gaps = [b[0] - a[0] for a, b in zip(ls, ls[1:])]
    check(f"R5 {name}: every configuration the daemon loaded names 2 routes, none 0", len(ls) > 0 and set(counts) == {2},
          loads=len(ls), routes_per_load=dict(counts), max_gap_between_loads_s=round(max(gaps), 1) if gaps else None)
if RESTART[0] is not None:
    after_loads = [(t, n) for t, n in loads if t >= RESTART[0]]
    first = after_loads[0] if after_loads else None
    pre = [(t, n) for t, n in loads if t < RESTART[0]]
    check("R5 restart: the first load after the restart comes within 30 s and names 2 routes",
          first is not None and first[0] - RESTART[1] < 30 and first[1] == 2,
          first_load_after_restart_s=round(first[0] - RESTART[1], 2) if first else None, routes=first[1] if first else None,
          last_load_before_restart_s=round(RESTART[0] - pre[-1][0], 2) if pre else None)
    around = [l for l in journal if "WARN" in l or "ERROR" in l]
    in_window = [l for l in around if inside(iso(l.split()[0]), WINDOWS["phase1"])]
    p("WARN/ERROR lines of the daemon of m4 in phase 1:", len(in_window))
    for l in in_window[:40]:
        p("   ", l[:260])
    bad = [l for l in journal if "cached view unreadable" in l or "waiting for a voter" in l]
    p("lines 'cached view unreadable' or 'waiting for a voter':", len(bad))
    p("daemon lifecycle lines around the restart:")
    for l in journal:
        try:
            t = iso(l.split()[0])
        except Exception:
            continue
        if RESTART[0] - 3 <= t <= RESTART[1] + 8 and ("daemon" in l and ("start" in l or "stop" in l) or "swim: started" in l or "Caddy config loaded" in l):
            p("   ", l[:240])

# ------------------------------------------------------------------------------------------------ the proxy's own log
p()
p("== the proxy's log (docker logs nca-caddy on m4)")
caddy = []
if exists("caddy-m4.log"):
    with opened("caddy-m4.log") as f:
        for line in f:
            try:
                caddy.append(json.loads(line))
            except Exception:
                pass
posts = [e for e in caddy if e.get("msg") == "received request" and e.get("uri") == "/load"]
unchanged = [e for e in caddy if e.get("msg") == "config is unchanged"]
other = [e for e in caddy if e.get("logger") == "admin.api" and e.get("msg") not in ("received request", "load complete")]
for name, win in WINDOWS.items():
    ps = [e for e in posts if inside(e["ts"], win)]
    us = [e for e in unchanged if inside(e["ts"], win)]
    # a load that changed the configuration logs no "config is unchanged": pair each POST with the next such line
    changed = 0
    for e in ps:
        if not any(0 <= u["ts"] - e["ts"] < 1.0 for u in us):
            changed += 1
    check(f"R6 {name}: every POST /load to the proxy ends in 'config is unchanged'", len(ps) > 0 and changed == 0,
          posts=len(ps), unchanged_lines=len(us), posts_without_unchanged=changed)
p("other admin lines in the proxy log (not 'received request' or 'load complete'):", len(other))
for e in other[:10]:
    p("   ", json.dumps(e)[:240])
p("total POST /load seen:", len(posts), " 'config is unchanged':", len(unchanged))

# ------------------------------------------------------------------------------------------------ the faults, proved
p()
p("== proof of the faults, and the lease")
states = []
if exists("states.jsonl"):
    with opened("states.jsonl") as f:
        states = [json.loads(l) for l in f if l.strip()]
p1 = load_json("proofs-p1.json", {})
if p1:
    reach_ok = True
    for tag in ("early", "late"):
        r = p1.get(tag, {}).get("reach", [])
        reach_ok &= len(r) == 3 and all("rc=28" in x for x in r)
        p(f"  phase 1 {tag}: voters from m4: {r}")
    p("  before the cut, voters from m4:", p1.get("before", {}).get("reach"))
    reach_before_ok = all("rc=0" in x for x in p1.get("before", {}).get("reach", []))
    counters = p1.get("late", {}).get("counters", "")
    p("  rule counters at the late proof (pkts bytes):")
    for l in counters.splitlines():
        if "DROP" in l or "Chain" in l:
            p("   ", l.strip())
    udp_dropped = sum(int(l.split()[0]) for l in counters.splitlines() if "DROP" in l and " udp " in l)
    ages = [(s["t"], s["status"].get("view_age_ms")) for s in states if s["machine"] == "m4" and inside(s["t"], P1) and s["status"].get("view_age_ms") is not None]
    falls = sum(1 for (a, x), (b, y) in zip(ages, ages[1:]) if y < x - 1000 and not (RESTART[0] <= b <= RESTART[1] + 15))
    age_end = max((a for _, a in ages), default=0)
    w_before = p1.get("before", {}).get("write", {})
    w_early, w_late = p1.get("early", {}).get("write", {}), p1.get("late", {}).get("write", {})
    p(f"  m4 view age: {len(ages)} samples in the window, first {ages[0][1] if ages else None} ms, last {ages[-1][1] if ages else None} ms, max {age_end} ms, falls outside the restart {falls}")
    p(f"  writes from m4: before {w_before.get('exit')} ({w_before.get('seconds')} s), at +30 s {w_early.get('exit')} {w_early.get('output','')[:120]}, late {w_late.get('exit')} {w_late.get('output','')[:120]}")
    check("R7 phase 1 is a real cut: voters time out, UDP dropped, view age grows to the end, writes from m4 not accepted",
          reach_ok and reach_before_ok and udp_dropped > 0 and age_end >= 0.9 * (P1[1] - P1[0]) * 1000 and falls == 0 and w_before.get("exit") == 0
          and w_early.get("exit") not in (0, None) and w_late.get("exit") not in (0, None),
          reach_ok=reach_ok, answered_before_the_cut=reach_before_ok, udp_packets_dropped=udp_dropped, view_age_max_ms=age_end,
          view_age_falls_outside_restart=falls, write_before_exit=w_before.get("exit"), write_early_exit=w_early.get("exit"),
          write_late_exit=w_late.get("exit"))
    rs = p1.get("restart", {})
    p("  restart:", json.dumps({k: v for k, v in rs.items() if k != "lease_after"}))
    la = rs.get("lease_after", {})
    p("  lease right after the restart:", json.dumps({k: v for k, v in la.items() if k != "nft"}))
    p("  voters' view of the machines at +30 s:", p1.get("early", {}).get("voter_view_of_machines"))
    api = load_json("api-p1-end.json", {})
    p("  at the end of phase 1 the voters say: pods", json.dumps(api.get("pods")), "machines", json.dumps(api.get("machines")))
p2 = load_json("proofs-p2.json", {})
if p2 and not CONTROL:
    ok = True
    for tag in ("early", "late"):
        w = p2.get(tag, {}).get("write", {})
        out = w.get("output", "")
        p(f"  phase 2 {tag}: write on leader {p2.get('leader')}: exit {w.get('exit')} after {w.get('seconds')} s: {out[:260]}")
        ok &= w.get("exit") not in (0, None) and "quorum" in out
        p(f"  phase 2 {tag}: members' status {json.dumps(p2.get(tag, {}).get('status'))}")
        p(f"  phase 2 {tag}: stopped daemons {json.dumps(p2.get(tag, {}).get('stopped_units'))}")
        ok &= all(v.get("unit") != "active" for v in p2.get(tag, {}).get("stopped_units", {}).values()) and bool(p2.get(tag, {}).get("stopped_units"))
    ages = {m: [(s["t"], s["status"].get("view_age_ms")) for s in states if s["machine"] == m and inside(s["t"], P2) and s["status"].get("view_age_ms") is not None] for m in ("m4", "m5")}
    for m, a in ages.items():
        p(f"  {m} view age in phase 2: {len(a)} samples, first {a[0][1] if a else None}, last {a[-1][1] if a else None}, max {max((x for _, x in a), default=None)} ms")
    check("R7 phase 2 is a real loss of quorum: writes on the leader refused for lack of a quorum, early and late", ok, leader=p2.get("leader"),
          stopped=p2.get("stopped"))
p()
for ph, win in (("phase 1", P1), ("phase 2", P2)):
    if win[0] is None or (CONTROL and ph == "phase 2"):
        continue
    p(f"lease at the start and the end of {ph} (age of the receipt in s; 900 s is its life):")
    s_in = [s for s in states if inside(s["t"], win)]
    for m in ("m4", "m5"):
        ms = [s for s in s_in if s["machine"] == m and "age_db_s" in s["lease"]]
        if ms:
            first, last = ms[0], ms[-1]
            p(f"  {m}: first sample in the window +{first['t'] - win[0]:.0f} s: age_db {first['lease'].get('age_db_s')}, "
              f"last accepted {first['lease'].get('age_last_accepted_s')}; last sample +{last['t'] - win[0]:.0f} s: age_db {last['lease'].get('age_db_s')}, "
              f"last accepted {last['lease'].get('age_last_accepted_s')}, remaining {last['lease'].get('remaining_last_accepted_s')}")
proof_end = {}
if p1:
    proof_end["phase 1"] = p1.get("end_lease", {})
if p2 and not CONTROL:
    proof_end["phase 2"] = p2.get("end_lease", {})
lease_ok = True
for ph, d in proof_end.items():
    for m, l in d.items():
        rem = l.get("remaining_last_accepted_s")
        p(f"  end of {ph}, {m}: age_db {l.get('age_db_s')} s, last accepted age {l.get('age_last_accepted_s')} s, remaining {rem} s")
        lease_ok &= rem is not None and rem > 0 and l.get("age_db_s", 10**9) < 900
check("R8 the lease of both members is valid at the end of each phase", lease_ok and bool(proof_end), ends={ph: {m: {k: v for k, v in l.items() if k != 'nft'} for m, l in d.items()} for ph, d in proof_end.items()})
for ph, key in (("before phase 1", p1.get("before", {}).get("lease")),):
    if key:
        p(f"  {ph}:", json.dumps({m: {k: v for k, v in l.items() if k != 'nft'} for m, l in key.items()}))
if p2 and not CONTROL:
    p("  before phase 2:", json.dumps({m: {k: v for k, v in l.items() if k != 'nft'} for m, l in p2.get("before", {}).get("lease", {}).items()}))

# ------------------------------------------------------------------------------------------------ durations
p()
d1 = P1[1] - P1[0] if P1[0] else None
d2 = P2[1] - P2[0] if P2[0] else None
total = (P2[1] if P2[1] else P1[1]) - P1[0] if P1[0] else None
if CONTROL:
    p(f"control: phase 1 lasted {d1:.1f} s")
else:
    check("R9 each phase lasts 600 s and the faults together last under 30 minutes",
          d1 is not None and d2 is not None and abs(d1 - 600) <= 5 and abs(d2 - 600) <= 5 and total < 1800,
          phase1_s=round(d1, 1), phase2_s=round(d2, 1), first_cut_to_end_of_phase2_s=round(total, 1),
          load_started_to_client_stopped_s=round(W.get("client_stopped", 0) - W.get("load_started", 0), 1))
p()
bad = [n for n, ok in CHECKS if not ok]
p("RESULT:", "all checks hold" if not bad else "failed: " + "; ".join(bad))
sys.exit(1 if bad else 0)
