#!/usr/bin/env python3
"""FT-024: judge a run of run.py. Standard library only.

    analyze.py OUT_DIR [--control]

Reads timeline.jsonl, raw.json, samples.jsonl, q-cli-a.log, q-cli-b.log and journal-m3.txt of OUT_DIR and prints the
tables the evidence note quotes (and writes them to analysis.txt and analysis.json). Definitions, fixed before the run:

* A query is one line of a client's log: send time t, name, rcode, A addresses, latency, error.
* Internal name: web1.internal, web2.internal. Expected set: the sorted addresses of the app's ready pods read from
  the API before the fault (raw.json expected_sets). Sets are compared without order. A correct internal answer is
  rcode 0 with exactly that set.
* External name ft024.example.test: answered when rcode is 0 with the address of the test zone, 192.0.2.24.
* Periods by send time: warmup (before the baseline starts: the pods were still becoming ready, not counted),
  baseline [t_base, t_cut), phase 1 [t_cut, t_heal), between the phases [t_heal, t_phase2),
  phase 2 [t_phase2, t_phase2_end) where t_phase2 is the moment the stop of two voters is started.
* Window: queries of the restarted member's client (cli-a, on m3) sent in [t_cmd, t_cmd + 10 s), t_cmd being the
  moment just before the restart command. Everything else is outside the window.
* Failure kinds: nxdomain (rcode 3), servfail (rcode 2), other_rcode, timeout (no answer in 3 s), error (the socket
  raised), wrong_set (rcode 0, a set other than the expected one, including no address).
"""
import glob
import gzip
import json
import os
import re
import sys
from collections import Counter, defaultdict

OUT = os.path.abspath(sys.argv[1])
CONTROL = "--control" in sys.argv
EXT_ADDR = ["192.0.2.24"]
INTERNAL = ["web1.internal", "web2.internal"]
EXTERNAL = "ft024.example.test"
WINDOW = 10.0


def op(path):
    """The file, or its gzip copy (the evidence keeps the large logs compressed)."""
    return open(path) if os.path.exists(path) else gzip.open(path + ".gz", "rt")


def jl(path):
    rows = []
    with op(path) as f:
        for line in f:
            line = line.strip()
            if line.startswith("{"):
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    pass
    return rows


tl = jl(os.path.join(OUT, "timeline.jsonl"))
raw = json.load(open(os.path.join(OUT, "raw.json")))
samples = jl(os.path.join(OUT, "samples.jsonl"))


def first(name):
    return next((e for e in tl if e["ev"] == name), None)


sets = raw["expected_sets"]          # read from the API before the fault of phase 1
t_base = first("baseline-start")["t"]
t_cut = first("phase1-cut")["t"]
t_heal = first("phase1-healed")["t"]
t_cmd = raw["restart"]["t_cmd"]
t_p2 = first("phase2-stop-voters")["t"] if first("phase2-stop-voters") else None
t_p2_end = first("phase2-end")["t"] if first("phase2-end") else None
t_start = tl[0]["t"]
out_lines = []
res = {"control": CONTROL}


def p(text=""):
    out_lines.append(text)
    print(text)


def period(t):
    if t < t_base:
        return "warmup"
    if t < t_cut:
        return "baseline"
    if t < t_heal:
        return "phase1"
    if t_p2 is None or t < t_p2:
        return "between"
    if t < t_p2_end:
        return "phase2"
    return "after"


def sets_of_state(state):
    return {a: sorted(ip for p_ in state[a] if p_["ready"] for ip in p_["addresses"]) for a in ("web1", "web2")}


# Phase 2 starts from the state the cluster settled in after phase 1 (the leader may have replaced pods while the
# members were away; that is the cluster's decision, not the resolver's): its own "before the fault" reference.
sets2 = sets_of_state(raw["state_settled"]) if raw.get("state_settled") else sets


def exp(q):
    return sets if period(q["t"]) in ("warmup", "baseline", "phase1") else sets2


def kind(q):
    if q["e"]:
        return "timeout" if q["e"] == "timeout" else "error"
    if q["rc"] == 3:
        return "nxdomain"
    if q["rc"] == 2:
        return "servfail"
    if q["rc"] != 0:
        return "other_rcode"
    if q["n"] == EXTERNAL:
        return "ok" if q["a"] == EXT_ADDR else "wrong_set"
    return "ok" if q["a"] == exp(q)[q["n"].split(".")[0]] else "wrong_set"


QUERIES, HDR, LOGFILES = {}, {}, {}
for app in ("cli-a", "cli-b"):
    # one file per container the app had (the leader replaces the pods of a lost member): q-<app>-<container>.log
    files = sorted({re.sub(r"\.gz$", "", f) for f in glob.glob(os.path.join(OUT, f"q-{app}-*.log*"))})
    LOGFILES[app] = [os.path.basename(f) for f in files]
    rows = [r for f in files for r in jl(f)]
    QUERIES[app] = sorted((q for q in rows if "n" in q), key=lambda q: q["t"])
    HDR[app] = next((r for r in rows if r.get("hdr")), None)

p(f"FT-024 analysis of {OUT}" + (" (negative control)" if CONTROL else ""))
p(f"expected sets, baseline and phase 1 (API before the fault): {json.dumps(sets)}")
p(f"expected sets, phase 2 (API after the settling, before the stop of the voters): {json.dumps(sets2)}"
  + ("" if sets2 != sets else "  (same as before phase 1)"))
p(f"client log files: {json.dumps(LOGFILES)}")
p(f"clients' resolver: {json.dumps({a: (h or {}).get('resolv_conf') for a, h in HDR.items()})}")
p(f"t_cut {t_cut - t_start:.1f}s  t_heal {t_heal - t_start:.1f}s (phase 1 {t_heal - t_cut:.1f} s)  restart cmd at "
  f"{t_cmd - t_start:.1f}s (phase 1 + {t_cmd - t_cut:.1f} s)" +
  (f"  phase 2 {t_p2 - t_start:.1f}s .. {t_p2_end - t_start:.1f}s ({t_p2_end - t_p2:.1f} s)" if t_p2 else ""))
p(f"run: first event to last query {max(q['t'] for qs in QUERIES.values() for q in qs) - t_start:.0f} s; "
  f"load: " + "; ".join(f"{k}: {v.split('load average:')[1].strip()}" for k, v in raw["uptime"].items()))

# ---- table 1: per client, period, kind of name ----
p()
p("Table 1: queries by client, period and name kind (ok / failures); the window of the restart is counted apart")
rows = defaultdict(Counter)
for app, qs in QUERIES.items():
    for q in qs:
        in_win = app == "cli-a" and t_cmd <= q["t"] < t_cmd + WINDOW
        nk = "external" if q["n"] == EXTERNAL else "internal"
        rows[(app, "window" if in_win else period(q["t"]), nk)][kind(q)] += 1
        rows[(app, "window" if in_win else period(q["t"]), nk)]["total"] += 1
res["table1"] = {}
for key in sorted(rows):
    c = rows[key]
    fails = {k: v for k, v in c.items() if k not in ("ok", "total")}
    p(f"  {key[0]:6} {key[1]:9} {key[2]:9} total {c['total']:5}  ok {c['ok']:5}  failures {fails if fails else '-'}")
    res["table1"]["|".join(key)] = dict(c)

# ---- the criteria ----
p()
p("Criteria, internal names, every query outside the window (both clients, all periods up to the end of phase 2)")
tot = ok = 0
bad = Counter()
bad_lines = []
for app, qs in QUERIES.items():
    for q in qs:
        if q["n"] == EXTERNAL:
            continue
        if app == "cli-a" and t_cmd <= q["t"] < t_cmd + WINDOW:
            continue
        per = period(q["t"])
        if per in ("warmup", "between", "after"):
            continue
        tot += 1
        k = kind(q)
        if k == "ok":
            ok += 1
        else:
            bad[(per, k)] += 1
            bad_lines.append((app, q))
p(f"  internal queries {tot}, correct {ok} ({100.0 * ok / tot:.3f} %), not correct {tot - ok}: "
  f"{ {f'{a}/{b}': v for (a, b), v in sorted(bad.items())} if bad else '-' }")
res["internal_outside_window"] = {"total": tot, "correct": ok, "bad": {f"{a}/{b}": v for (a, b), v in bad.items()}}
for app, q in bad_lines[:15]:
    p(f"    {app} t+{q['t'] - t_start:.1f}s {q['n']} rc={q['rc']} a={q['a']} e={q['e']} ms={q['ms']}")

nx = sum(1 for qs in QUERIES.values() for q in qs if q["n"] != EXTERNAL and q["rc"] in (2, 3)
         and period(q["t"]) in ("baseline", "phase1", "phase2"))
nx_win = sum(1 for q in QUERIES["cli-a"] if q["n"] != EXTERNAL and q["rc"] in (2, 3) and t_cmd <= q["t"] < t_cmd + WINDOW)
p(f"  NXDOMAIN or SERVFAIL for an internal name, the window included: {nx} (inside the window: {nx_win})")
res["nxdomain_servfail_internal"] = {"all": nx, "in_window": nx_win}

ext_tot = sum(1 for qs in QUERIES.values() for q in qs if q["n"] == EXTERNAL and period(q["t"]) in ("baseline", "phase1", "phase2"))
ext_ok = sum(1 for qs in QUERIES.values() for q in qs if q["n"] == EXTERNAL and period(q["t"]) in ("baseline", "phase1", "phase2")
             and kind(q) == "ok")
ext_ok_out = sum(1 for app, qs in QUERIES.items() for q in qs if q["n"] == EXTERNAL
                 and period(q["t"]) in ("baseline", "phase1", "phase2")
                 and not (app == "cli-a" and t_cmd <= q["t"] < t_cmd + WINDOW) and kind(q) == "ok")
ext_tot_out = sum(1 for app, qs in QUERIES.items() for q in qs if q["n"] == EXTERNAL
                  and period(q["t"]) in ("baseline", "phase1", "phase2")
                  and not (app == "cli-a" and t_cmd <= q["t"] < t_cmd + WINDOW))
p(f"  external name answered: {ext_ok} of {ext_tot} (outside the window {ext_ok_out} of {ext_tot_out})")
res["external"] = {"answered": ext_ok, "total": ext_tot, "outside_window_answered": ext_ok_out,
                   "outside_window_total": ext_tot_out}

# ---- latency ----
p()
lat = defaultdict(list)
for app, qs in QUERIES.items():
    for q in qs:
        if q["e"] is None and q["ms"] is not None:
            lat[("external" if q["n"] == EXTERNAL else "internal", period(q["t"]))].append(q["ms"])
p("Latency of answered queries (ms): n, median, p99, max")
res["latency"] = {}
for key in sorted(lat):
    v = sorted(lat[key])
    p(f"  {key[0]:9} {key[1]:9} n {len(v):5} median {v[len(v) // 2]:8.1f}  p99 {v[int(len(v) * 0.99)]:8.1f}  max {v[-1]:8.1f}")
    res["latency"]["|".join(key)] = {"n": len(v), "median": v[len(v) // 2], "p99": v[int(len(v) * 0.99)], "max": v[-1]}

# ---- the restart ----
p()
p("The restart of m3's daemon")
jr = op(os.path.join(OUT, "journal-m3.txt")).read().splitlines()
marks = []
for line in jr:
    try:
        ts = float(line.split(" ", 1)[0])
    except ValueError:
        continue
    if ts >= t_cmd - 5:
        marks.append((ts, line))
interesting = [m for m in marks if any(s in m[1] for s in ("Started", "Stopped", "Stopping", "DNS serving", "starting",
                                                            "daemon.started", "ready", "listening", "Deactivated"))]
for ts, line in interesting[:25]:
    p(f"  t_cmd{ts - t_cmd:+8.3f}s  {line[line.find(' ') + 1:][:170]}")
started = next((ts for ts, line in marks if "Started" in line and "nca" in line and ts >= t_cmd), None)
dns_up = next((ts for ts, line in marks if "DNS serving" in line and ts >= t_cmd), None)
res["restart"] = {"t_cmd": t_cmd, "systemd_started": started, "dns_serving_logged": dns_up}
if started:
    p(f"  daemon started {started - t_cmd:.3f} s after the command; DNS bound "
      f"{(dns_up - started) if dns_up else float('nan'):.3f} s after the start (journal)")
a = QUERIES["cli-a"]
after = [q for q in a if q["t"] >= t_cmd and q["n"] != EXTERNAL]
first_ok = {}
for n in INTERNAL:
    for q in after:
        if q["n"] == n and kind(q) == "ok":
            first_ok[n] = q
            break
    else:
        first_ok[n] = None
p("  first correct answer after the command, per internal name (send time; latency): " +
  "; ".join(f"{n}: " + (f"t_cmd+{q['t'] - t_cmd:.2f}s, {q['ms']} ms" if q else "none") for n, q in first_ok.items()))
if started:
    p("  after the daemon's start: " + "; ".join(
        f"{n}: " + (f"{q['t'] - started:.2f} s" if q else "none") for n, q in first_ok.items()))
res["restart"]["first_ok_after_cmd"] = {n: (q["t"] - t_cmd if q else None) for n, q in first_ok.items()}
if started:
    res["restart"]["first_ok_after_start"] = {n: (q["t"] - started if q else None) for n, q in first_ok.items()}
win = [q for q in a if t_cmd <= q["t"] < t_cmd + WINDOW]
wk = Counter(kind(q) for q in win)
wint = Counter(kind(q) for q in win if q["n"] != EXTERNAL)
p(f"  queries of cli-a in the window [t_cmd, t_cmd+10 s): {len(win)} (internal {sum(wint.values())}); outcomes {dict(wk)}")
res["restart"]["window_queries"] = len(win)
res["restart"]["window_outcomes"] = dict(wk)
p("  every query of cli-a from t_cmd-2 s to t_cmd+14 s (offset from t_cmd, name, rcode, set, latency, error):")
for q in a:
    if t_cmd - 2 <= q["t"] < t_cmd + 14:
        p(f"    {q['t'] - t_cmd:+7.2f}  {q['n']:20} rc={q['rc']} a={q['a']} {q['ms']} ms e={q['e']}  [{kind(q)}]")
last_bad_a = max((q["t"] for q in a if q["n"] != EXTERNAL and kind(q) != "ok" and t_cmd <= q["t"] < t_heal), default=None)
p(f"  last incorrect internal answer of cli-a in phase 1 after the command: "
  + (f"t_cmd+{last_bad_a - t_cmd:.2f} s" if last_bad_a else "none"))
res["restart"]["last_bad_after_cmd"] = (last_bad_a - t_cmd) if last_bad_a else None

# ---- other member's client around the restart (no restart there) ----
b = [q for q in QUERIES["cli-b"] if q["n"] != EXTERNAL and t_cmd <= q["t"] < t_cmd + WINDOW]
p(f"  cli-b (m5, not restarted) in the same 10 s: {len(b)} internal queries, "
  f"{dict(Counter(kind(q) for q in b))}")

# ---- the fine probe (50 ms) around the restart: supplement ----
fp = os.path.join(OUT, "fine-m3.log")
if os.path.exists(fp) or os.path.exists(fp + ".gz"):
    fq = [q for q in jl(fp) if "n" in q]
    fi = [q for q in fq if q["n"] != EXTERNAL]
    fe = [q for q in fq if q["n"] == EXTERNAL]
    p()
    p(f"Fine probe from inside m3's client pod, every 50 ms ({len(fq)} queries, {len(fi)} internal): supplement")
    kinds = Counter(kind(q) for q in fi if t_cmd <= q["t"] < t_cmd + WINDOW)
    p(f"  internal queries in [t_cmd, t_cmd+10 s): {sum(kinds.values())}, outcomes {dict(kinds)}")
    kinds_e = Counter(kind(q) for q in fe if t_cmd <= q["t"] < t_cmd + WINDOW)
    p(f"  external queries in the window: {sum(kinds_e.values())}, outcomes {dict(kinds_e)}")
    allk = Counter(kind(q) for q in fi)
    p(f"  internal queries outside the window: "
      f"{dict(Counter(kind(q) for q in fi if not (t_cmd <= q['t'] < t_cmd + WINDOW)))}")
    badq = sorted((q for q in fi if kind(q) != "ok"), key=lambda q: q["t"])
    if badq:
        p(f"  first not correct internal query t_cmd{badq[0]['t'] - t_cmd:+.3f}s, last t_cmd{badq[-1]['t'] - t_cmd:+.3f}s; "
          f"kinds {dict(Counter(kind(q) for q in badq))}; rcodes {dict(Counter(q['rc'] for q in badq))}; "
          f"errors {dict(Counter(q['e'] for q in badq))}")
        for q in badq[:6]:
            p(f"    t_cmd{q['t'] - t_cmd:+.3f}s rc={q['rc']} a={q['a']} e={q['e']} ms={q['ms']}")
    oks = sorted((q for q in fi if kind(q) == "ok" and q["t"] >= t_cmd), key=lambda q: q["t"])
    lastbad_before_ok = [q for q in badq if q["t"] >= t_cmd]
    if oks and lastbad_before_ok:
        t_ok = next((q["t"] for q in oks if q["t"] > lastbad_before_ok[-1]["t"]), None)
        p(f"  resolver serving again (first correct answer after the last incorrect one): "
          f"{('t_cmd+%.3f s' % (t_ok - t_cmd)) if t_ok else 'never'}"
          + (f", {t_ok - started:.3f} s after the daemon's start" if (t_ok and started) else ""))
        res["fine_serving_again_after_cmd"] = (t_ok - t_cmd) if t_ok else None
        if started and t_ok:
            res["fine_serving_again_after_start"] = t_ok - started
    elif oks:
        p("  no incorrect internal answer after the command: the resolver never stopped answering correctly "
          "within the 50 ms sampling")
    res["fine"] = {"internal": sum(allk.values()), "kinds": dict(allk), "window_kinds": dict(kinds)}

# ---- the fault was there: view age, probes ----
p()
p("Proof of the fault 1: view age of each member (ms since a voter last answered), sampled every 5 s")
views = {m: [(s["t"], s.get("view_age_ms")) for s in samples if s["k"] == "view" and s["m"] == m] for m in ("m3", "m5")}
res["view_age"] = {}
for m, v in views.items():
    marks_t = [0, 10, 30, 60, 120, 180, 240, 290, 310, 360, 420, 480, 540, 590]
    parts = []
    for off in marks_t:
        t = t_cut + off
        if t >= t_heal:
            break
        near = min(v, key=lambda x: abs(x[0] - t))
        parts.append(f"+{off}s:{near[1]}")
    p(f"  {m}: " + "  ".join(parts))
    inph = [x[1] for x in v if t_cut <= x[0] < t_heal and x[1] is not None]
    p(f"      during phase 1: samples {len(inph)}, max {max(inph) if inph else None} ms")
    res["view_age"][m] = {"phase1_samples": len(inph), "phase1_max_ms": max(inph) if inph else None}
    base_ages = [x[1] for x in v if x[0] < t_cut and x[1] is not None]
    p(f"      baseline: max {max(base_ages) if base_ages else None} ms")
    res["view_age"][m]["baseline_max_ms"] = max(base_ages) if base_ages else None
    if t_p2:
        ph2 = [x[1] for x in v if t_p2 <= x[0] < t_p2_end and x[1] is not None]
        p(f"      phase 2 (members not cut off): samples {len(ph2)}, max {max(ph2) if ph2 else None} ms")
        res["view_age"][m]["phase2_max_ms"] = max(ph2) if ph2 else None
probes = [s for s in samples if s["k"] == "probe"]
p("Proof of the fault 2: TCP connect to port 7400 from each member every 30 s of phase 1 (True = connected)")
for m in ("m3", "m5"):
    mine = [s for s in probes if s["m"] == m and t_cut <= s["t"] < t_heal]
    reach_v = sum(1 for s in mine for v, r in s["voters"].items() if r)
    p(f"  {m}: {len(mine)} probes, voter connects that succeeded {reach_v} of {3 * len(mine)}, other member reachable "
      f"{sum(1 for s in mine if s['other_member'])} of {len(mine)}, DROP rules {sorted({s['drops'] for s in mine})}")
    res.setdefault("probes", {})[m] = {"n": len(mine), "voter_ok": reach_v,
                                       "other_ok": sum(1 for s in mine if s["other_member"])}
pe = first("phase1-end")
p(f"  at the end of phase 1: {json.dumps(pe['voters_reachable'])}, view ages {json.dumps(pe['view'])}")
if t_p2:
    p("Proof of the fault 3 (phase 2): writes through the voter that is up")
    for e in tl:
        if e["ev"] == "write-attempt":
            p(f"  {e['tag']}: accepted={e['accepted']} after {e['seconds']} s  {e.get('error', '')}")
    for e in tl:
        if e["ev"] == "phase2-m1-view":
            cl = e["cluster"]
            p(f"  m1 cluster status at the start of phase 2: quorum_available={cl.get('quorum_available')} "
              f"leader_id={cl.get('leader_id')} voters={cl.get('voter_ids')}")
    res["writes"] = [{"tag": e["tag"], "accepted": e["accepted"], "error": e.get("error")}
                     for e in tl if e["ev"] == "write-attempt"]

# ---- pods ----
p()
p("Pods: the cluster's own view of them (read from m1 every 10 s) and the containers")
pods = [s for s in samples if s["k"] == "pods"]
res["pods"] = {}
for per, lo, hi in (("baseline", t_start, t_cut), ("phase1", t_cut, t_heal), ("between", t_heal, t_p2 or 1e18),
                    ("phase2", t_p2 or 1e18, t_p2_end or 1e18)):
    sel = [s for s in pods if lo <= s["t"] < hi]
    okc = errc = notready = 0
    changed = 0
    for s in sel:
        if "error" in s:
            errc += 1
            continue
        st = s["state"]
        okc += 1
        allr = all(x["ready"] for a in st.values() for x in a)
        if not allr:
            notready += 1
        if {a: sorted(ip for x in st[a] if x["ready"] for ip in x["addresses"]) for a in ("web1", "web2")} != \
                (sets if per in ("baseline", "phase1") else sets2):
            changed += 1
    p(f"  {per:9} samples {len(sel)}: read ok {okc}, read failed {errc}, with a pod not ready {notready}, "
      f"ready sets different from the expected {changed}")
    res["pods"][per] = {"samples": len(sel), "ok": okc, "failed": errc, "not_ready": notready, "set_changed": changed}
ctr = [x for x in samples if x["k"] == "ctr" and "rows" in x]
res["containers_sampled"] = {}
for m in ("m3", "m5"):
    base_rows = {r["alloc"]: (r["id"], r["started"], r["restarts"], r["status"]) for r in raw["containers_before"][m]}
    mine = [(x["t"], {r["alloc"]: (r["id"], r["started"], r["restarts"], r["status"]) for r in x["rows"]})
            for x in ctr if x["m"] == m]
    ph1 = [(t, r) for t, r in mine if t_cut <= t < t_heal]
    same = sum(1 for t, r in ph1 if r == base_rows)
    firstdiff = next((t for t, r in mine if t >= t_cut and r != base_rows), None)
    p(f"  containers of {m} sampled every 10 s: phase 1 {len(ph1)} samples, identical to the containers of the baseline "
      f"(ids, start times, restart counts, running) in {same}; first sample that differs: "
      + (f"t_heal{firstdiff - t_heal:+.1f} s" if firstdiff else "none"))
    res["containers_sampled"][m] = {"phase1_samples": len(ph1), "identical": same,
                                    "first_diff_after_heal_s": (firstdiff - t_heal) if firstdiff else None}
cb, ca = raw.get("containers_before", {}), raw.get("containers_after", {})
for m in ("m3", "m5"):
    b_ = {c["alloc"]: (c["id"], c["started"], c["restarts"]) for c in cb.get(m, [])}
    a_ = {c["alloc"]: (c["id"], c["started"], c["restarts"]) for c in ca.get(m, [])}
    same = b_ == a_
    p(f"  containers on {m}: {len(b_)} before, {len(a_)} after, same ids, start times and restart counts: {same}")
    if not same:
        for k in sorted(set(a_) | set(b_)):
            if a_.get(k) != b_.get(k):
                p(f"      {k}: before {b_.get(k)} after {a_.get(k)}")
    res["pods"][f"containers_unchanged_{m}"] = same

# ---- the test DNS server saw the external queries ----
try:
    dl = op(os.path.join(OUT, "dns-server.log")).read().count("ft024.example.test")
    p(f"  the test DNS server logged {dl} queries for ft024.example.test (all clients, all periods)")
    res["dns_server_ft024_queries"] = dl
except (OSError, FileNotFoundError):
    pass


if CONTROL:
    p()
    p("Negative control: queries of cli-a from the restart command (t_cmd) to the heal, by name and what they got")
    cc = defaultdict(Counter)
    for q in QUERIES["cli-a"]:
        if t_cmd <= q["t"] < t_heal:
            cc[q["n"]]["answered correctly" if kind(q) == "ok" else (
                "timeout (3 s)" if kind(q) == "timeout" else f"rcode {q['rc']} {kind(q)}, addresses {q['a']}")] += 1
    res["control_after_restart"] = {}
    for n, c_ in sorted(cc.items()):
        p(f"  {n:20} {sum(c_.values()):4} queries: {dict(c_)}")
        res["control_after_restart"][n] = dict(c_)
    unin = [line for line in jr if "daemon started uninitialised" in line]
    p(f"  journal of m3 after the restart: {len(unin)} line(s) 'daemon started uninitialised'; "
      f"'DNS serving' lines after the command: {sum(1 for ts, line in marks if 'DNS serving' in line and ts >= t_cmd)}")

with open(os.path.join(OUT, "analysis.txt"), "w") as f:
    f.write("\n".join(out_lines) + "\n")
with open(os.path.join(OUT, "analysis.json"), "w") as f:
    json.dump(res, f, indent=1, sort_keys=True, default=str)
