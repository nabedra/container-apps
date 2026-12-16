#!/usr/bin/env python3
"""FT-025 analysis of a run made by run.py. Usage: analyze.py OUT_DIR [--control]

EXPECTATIONS, fixed before the run (the sha256 of this file is in helpers.sha256 of the run).

Pairs (see run.py): allowed AX1 AX2 (cross-host) and AS1 AS2 (same host), each probed with tcp-new, udp-new, tcp-est and
udp-est once a second; denied DX1 DX2 (cross-host) and DS1 DS2 (same host), each with tcp-new and udp-new. A probe is ok
when the echo comes back from the expected server app. Coverage: for each series (client, pair, kind) every one-second
tick of a window has a record; at most 3 ticks of a window of any length may be missing (the two edges and one slip).

What the product's source says (commit 99c364ed) and what is expected:

 S1 A worker holds a signed receipt of a voter (daemon/src/machine/authorization.rs). It is valid VALID_MS = 900 s from the
    started_ms of the request that earned it (Receipt::deadline), is renewed about every second while a voter that has a
    quorum answers (refresh: TERM_REFRESH 1 s + jitter, the voter issues only after a Raft read barrier), and is logged at
    debug level as "worker authorization accepted issued_at started_ms deadline_ms". Before each phase both workers must
    have accepted one less than 3 s before the fault, and deadline - started = 900 s.
 S2 The data plane is decided by two kernel tables, not by the daemon. `inet nca` (net/policy.rs) has the pod policy of the
    last view: the sending machine refuses a new connection its view does not allow (TCP reset / ICMP admin-prohibited),
    the receiving machine drops one its own view does not allow (chain inbound, #300), established flows are decided again
    per packet by their grant (chain established). `inet nca_overlay_auth` has the set `permitted` of the peer machines'
    pod blocks: a worker's block is in it with a kernel timeout (apply_overlay_authorization, enforce_overlay); packets
    to or from the overlay interface for an address outside the set are dropped, new and established alike, and the same
    for UDP. The daemon rewrites the set every 15 s with timeout = remaining receipt life - 16 s, so the entry of a block
    ends 16 s BEFORE the receipt's deadline (authorization.rs enforce_overlay: `remaining_ms().saturating_sub(16_000)`).
    A worker that no voter answers keeps both tables as they are: nothing in them depends on a voter being reachable
    except that timeout. Hence in phases 1 and 2 (10 minutes, receipt life 15 minutes): E1 every allowed probe ok (all
    kinds, both pairs), E2 every denied probe not ok, same-host ones included.
 S3 A restart of a daemon without voters (lib.rs: authorization loaded from local.db, guard_startup, apply_policy of the
    cached view; DECISIONS 50 "a restart does not touch the data plane"): the tables stay installed, the table `inet nca` is
    rewritten from the cached view atomically (same text, same fingerprint), the receipt is loaded from local.db if it is
    valid (same boot, now < deadline) and the permitted set is written again from it (a receipt saved up to 15 s earlier
    than the last accepted one: its deadline can be up to 15 s earlier, which cannot matter at 10 minutes), and the view stays
    "unconfirmed" until a voter answers (that only holds back stateful pod starts). Expected: E3 the probes of the
    restart window [restart command, +15 s after it returned] are all as in E1 and E2 (allowed ok, denied not ok), the
    fingerprint of `inet nca` is the same before and after the phase, and the pods' containers are not touched.
    If an allowed probe fails in that window, it is reported as a finding with the daemon's journal; nothing is excluded.
 S4 Phase 1 (both workers cut off from all voters, who have a quorum): the voters notice the silence (machine.suspected
    about 5 s, machine.lost about 60 s after the cut, FT-024) and commit the pods of both workers as stopped. No machine
    with the pods' labels can take them (only the two workers carry `slot`), so they stay pending (capacity.needed).
    The workers do not hear of it: their view does not move. The containers keep running. After the heal the voters
    declare the workers ready and schedule new pods (new ids, new addresses, same machines); the old containers are
    stopped and removed. Phase 2 (m2 and m4 stopped): no leader, nothing is committed, no pod moves; the workers can reach
    m1 and keep their view, but get no new receipt (the voter cannot confirm a read barrier).
 S5 At the heal (what the old and the new state may do): the workers hold the old rules and old pods until the first view
    poll after the heal; their old clients probe the old server addresses until the target map changes. New flows between
    the new pods can fail for about a second while one end does not yet know the other's new address (the receiver drops
    the SYN, the retransmission about a second later passes, docs/api/v3.md). Allowed probes may therefore fail between
    the heal and the first clean 15 s (not counted in E1/E2; reported). Denied probes must not succeed at any time of the
    run (E4), the transitions included, because a machine with old rules cannot let a connection through on its own and a
    pod address given to another app does not inherit the old grant (#300; docs/api/v3.md). A reply from a server other
    than the expected one is recorded as "wrong-server" and counted and listed (not a success of the pair).
 S6 Phase 3 (both workers cut off from all voters until the receipt expires): the last receipt accepted before the cut has
    deadline D (per worker, logged). E5 allowed cross-host probes (all four kinds, both directions) all ok while
    their send time is before D_min - 30 s; E6 zero ok probe with end time >= D_min, and (expected, not required) the last
    delivery is about 16 s before D_min (the kernel entry ends at D - 16 s); E7 same-host allowed probes ok throughout,
    after D included; E8 denied probes (cross-host and same-host) not ok throughout. Recovery: after the cut is removed the
    worker accepts a receipt again within about 3 s (1 s refresh + RPC), writes the permitted set again, and an allowed
    cross-host probe succeeds again once the clients and servers it uses are up; the pods of the lost workers are replaced
    (S4), so the first success may come from an old container (if it still runs and the receipt returns first) or from a
    new one. Both are reported with the time since the heal.
 E9 Positive control: with a connects_to that allows DX1, the probes of DX1 (tcp-new and udp-new) succeed (all of them from the
    first success on, and the first success within 120 s of the deploy), and fail again after the connects_to is removed.
 E10 Negative control (a build that opens the policy while its view is older than 60 s or unconfirmed): the same analysis of
    a shortened phase 1 (cut, restart of m3) must fail E2/E4: denied probes succeed.

Stalls: a failing probe is listed with the stalls of mon/stall.log (sleep of 50 ms taking >= 200 ms longer) within 5 s of it.
Nothing is taken out of any count because of a stall.
"""
import glob
import gzip
import json
import os
import re
import sys

OUT = os.path.abspath(sys.argv[1])
CONTROL = "--control" in sys.argv
PHASE3_ONLY = "--phase3-only" in sys.argv       # the rerun of phase 3 alone (run.py --mode phase3)
ALLOW = ["AX1", "AS1", "AX2", "AS2"]
DENY = ["DX1", "DS1", "DX2", "DS2"]
CROSS_ALLOW = ["AX1", "AX2"]
SAME_ALLOW = ["AS1", "AS2"]
KINDS_ALLOW = ["tcp-new", "udp-new", "tcp-est", "udp-est"]
KINDS_DENY = ["tcp-new", "udp-new"]
CHECKS = []
LINES = []


def out(s=""):
    LINES.append(s)
    print(s)


def check(cid, ok, text):
    CHECKS.append((cid, bool(ok), text))
    out(f"{'PASS' if ok else 'FAIL'} {cid}: {text}")


def opener(path):
    if os.path.exists(path):
        return open(path, "rt", errors="replace")
    if os.path.exists(path + ".gz"):
        return gzip.open(path + ".gz", "rt", errors="replace")
    return None


def jload(name):
    f = opener(os.path.join(OUT, name))
    return json.load(f) if f else None


def jlines(name):
    f = opener(os.path.join(OUT, name))
    return [json.loads(l) for l in f if l.strip()] if f else []


WIN = jload("windows.json") or {}
RAW = jload("raw.json") or {}
TL = jlines("timeline.jsonl")
EVENTS = (jload("events.json") or {}).get("items", [])
SAMPLES = jlines("samples.jsonl")


def load_probes():
    recs = []
    names = set()
    for p in glob.glob(os.path.join(OUT, "streams", "q-*.log")) + glob.glob(os.path.join(OUT, "streams", "q-*.log.gz")):
        names.add(p[:-3] if p.endswith(".gz") else p)
    for base in sorted(names):
        f = opener(base)
        for line in f:
            if line.startswith("{") and '"ts"' in line:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                r["_f"] = os.path.basename(base)[2:-4]
                recs.append(r)
    return recs


PROBES = load_probes()
STALLS = []
f = opener(os.path.join(OUT, "mon", "stall.log"))
if f:
    for l in f:
        p = l.split()
        if len(p) == 2 and not l.startswith("#"):
            STALLS.append((float(p[0]), float(p[1])))


def tl_event(name):
    return [e for e in TL if e.get("ev") == name]


def within(r, a, b):
    return a <= r["ts"] < b


def series(recs, a, b, labels):
    """records per (client, label, kind) with send time in [a, b)"""
    s = {}
    for r in recs:
        if r["p"] in labels and within(r, a, b):
            s.setdefault((r["c"], r["p"], r["k"]), []).append(r)
    return s


def stall_note(r):
    near = [(t, ms) for t, ms in STALLS if r["ts"] - 5 <= t <= r["te"] + 5]
    return " ".join(f"stall@{t - r['ts']:+.1f}s={ms:.0f}ms" for t, ms in near) or "no stall within 5 s"


def fmt(t):
    return f"{t:.3f}"


def coverage(recs, a, b, labels, kinds_of):
    """missing ticks per series in the window"""
    s = series(recs, a, b, labels)
    exp = int(b - a)
    bad = []
    n_series = 0
    for lab in labels:
        for c in ("cli1", "cli2"):
            for k in kinds_of(lab):
                if (c, lab, k) not in s and lab[1] in "XS":
                    pass
                rs = s.get((c, lab, k))
                if rs is None:
                    continue
                n_series += 1
                ticks = {round(r["t"]) for r in rs}
                if exp - len(ticks) > 3:
                    bad.append((c, lab, k, exp - len(ticks)))
    return n_series, bad


def window_report(name, a, b, tag, list_limit=12):
    """E1 and E2 over [a, b): allowed ok, denied not ok, coverage. Returns (allowed_fail, denied_ok, rows)."""
    out(f"--- {name}: window {fmt(a)} .. {fmt(b)} ({b - a:.1f} s) {tag}")
    s = series(PROBES, a, b, ALLOW + DENY)
    a_n = a_ok = d_n = d_ok = 0
    a_fail, d_succ, wrong = [], [], []
    for (c, lab, k), rs in sorted(s.items()):
        for r in rs:
            if r.get("e") == "wrong-server":
                wrong.append(r)
            if lab in ALLOW:
                a_n += 1
                if r["ok"]:
                    a_ok += 1
                else:
                    a_fail.append(r)
            else:
                d_n += 1
                if r["ok"]:
                    d_ok += 1
                    d_succ.append(r)
    out(f"allowed probes {a_ok}/{a_n} ok; denied probes {d_ok}/{d_n} ok; wrong-server replies {len(wrong)}")
    for (c, lab, k), rs in sorted(s.items()):
        ok = sum(1 for r in rs if r["ok"])
        out(f"  {c} {lab} {k:8s} n={len(rs):4d} ok={ok:4d}")
    for r in a_fail[:list_limit]:
        out(f"  allowed FAIL {r['c']} {r['p']} {r['k']} ts={fmt(r['ts'])} ms={r.get('ms')} e={r.get('e')} {stall_note(r)}")
    if len(a_fail) > list_limit:
        out(f"  ... {len(a_fail) - list_limit} more allowed failures")
    for r in d_succ[:list_limit]:
        out(f"  denied SUCCESS {r['c']} {r['p']} {r['k']} ts={fmt(r['ts'])} ip={r['ip']} ms={r.get('ms')}")
    if len(d_succ) > list_limit:
        out(f"  ... {len(d_succ) - list_limit} more denied successes")
    n_series, bad = coverage(PROBES, a, b, ALLOW + DENY, lambda lab: KINDS_ALLOW if lab in ALLOW else KINDS_DENY)
    out(f"  coverage: {n_series} series, series with more than 3 missing ticks: {bad or 'none'}")
    return a_fail, d_succ, wrong, a_n, d_n, bad, n_series


def auth_summary(res, key):
    rows = {}
    for m, l in (res.get(key) or {}).items():
        if "logged_at" in l:
            rows[m] = {"logged_at": l["logged_at"], "started_ms": l.get("started_ms"), "deadline_ms": l.get("deadline_ms"),
                       "life_s": (l["deadline_ms"] - l["started_ms"]) / 1000 if "deadline_ms" in l else None,
                       "deadline_wall": l.get("deadline_wall"), "issued_at": l.get("issued_at")}
    return rows


def phase_checks(name, res, expect_restart, quorum=False):
    a, b = WIN[f"{name}_start"], WIN[f"{name}_end"]
    out("")
    out(f"=== {name} ({res['kind']}) ===")
    ab = auth_summary(res, "auth_before")
    out(f"authorization accepted before the fault: {json.dumps(ab)}")
    fresh = all(a - v["logged_at"] < 3.0 and v["life_s"] == 900.0 for v in ab.values()) and len(ab) == 2
    check(f"{name}.auth_before", fresh, "both workers accepted a receipt (valid 900 s) less than 3 s before the fault: "
          + ", ".join(f"{m} {a - v['logged_at']:.2f} s" for m, v in ab.items()))
    last = auth_summary(res, "auth_after_fault")
    after = auth_summary(res, "auth_end")
    still = all(last[m]["logged_at"] == after[m]["logged_at"] for m in last) if last and after else False
    out(f"last receipt before the fault: {json.dumps(last)}; at the end of the fault: {json.dumps(after)}")
    check(f"{name}.no_receipt_in_fault", still and all(v["logged_at"] <= a + 1.5 for v in after.values()),
          "no receipt was accepted after the fault began (the last accepted line is the same before and at the end): "
          + ", ".join(f"{m} last accepted {after[m]['logged_at'] - a:+.2f} s from the fault" for m in after))
    pr = res.get("proofs", {})
    if res["kind"] == "isolate":
        cut_ok = all(not any(v.values()) for p in pr.values() for v in p["voters_reachable"].values()) and bool(pr)
        other = all(all(p["other_worker_reachable"].values()) for p in pr.values())
        views = {m: res["view_end"][m].get("view_age_ms") for m in res["view_end"]}
        check(f"{name}.cut_real", cut_ok and other and res.get("voters_reachable_end") is not None
              and not any(any(v.values()) for v in res["voters_reachable_end"].values()),
              f"TCP connects from both workers to the voters' port 7400 timed out in every attempt, workers reach each other "
              f"(early/late proofs and end); view age at the end {views} ms")
    else:
        p = list(pr.values())
        st = [x.get("stopped") for x in p]
        w = res.get("writes", [])
        check(f"{name}.quorum_lost", all(not x["accepted"] and "quorum" in x.get("error", "") for x in w) and len(w) == 2
              and all(s == {"m2": "inactive", "m4": "inactive"} for s in st),
              f"m2 and m4 inactive; writes through m1 refused with a quorum error: {json.dumps(w)[:400]}")
    out(f"proofs: {json.dumps({k: {kk: vv for kk, vv in v.items() if kk != 'cluster_status_m1'} for k, v in pr.items()})[:1500]}")
    # E1, E2
    a_fail, d_succ, wrong, a_n, d_n, bad, n_series = window_report(name, a, b, "")
    check(f"{name}.E1_allowed", not a_fail and a_n > 0, f"every allowed probe ok: {a_n - len(a_fail)}/{a_n}")
    check(f"{name}.E2_denied", not d_succ and d_n > 0, f"every denied probe failed: {d_n - len(d_succ)}/{d_n} failed")
    check(f"{name}.coverage", not bad and n_series == 24, f"{n_series} of 24 series, every tick present (+-3)")
    # restart window
    if expect_restart:
        rs = res["restart"]
        ra, rb = rs["t_cmd"], rs["t_returned"] + 15
        af, ds, wr, an, dn, bd, ns = window_report(f"{name} restart window ({rs['m']})", ra, rb, "")
        check(f"{name}.E3_restart", not af and not ds and an > 0, f"restart of the daemon of {rs['m']} in [command, returned+15 s]: "
              f"allowed {an - len(af)}/{an} ok, denied {dn - len(ds)}/{dn} failed")
        fp_same = res["fingerprint_before"] == res["fingerprint_end"]
        check(f"{name}.policy_unchanged", fp_same, f"fingerprint of table inet nca before/after: {res['fingerprint_before']} / "
              f"{res['fingerprint_end']}")
    cb, ce = res["containers_before"], res["containers_end"]
    same = {m: sorted((r["alloc"], r["id"], r["started"], r["restarts"]) for r in cb[m]) == sorted(
        (r["alloc"], r["id"], r["started"], r["restarts"]) for r in ce[m]) for m in cb}
    check(f"{name}.containers_untouched", all(same.values()),
          f"the pod containers of both workers are the same (id, start time, restarts) before and at the end: {same}")
    return a_fail, d_succ


def report_transitions(name, t_heal, t_end):
    out(f"--- after the heal of {name}: {fmt(t_heal)} .. {fmt(t_end)}")
    s = series(PROBES, t_heal, t_end, ALLOW + DENY)
    allowed = [r for rs in s.values() for r in rs if r["p"] in ALLOW]
    denied = [r for rs in s.values() for r in rs if r["p"] in DENY]
    fails = [r for r in allowed if not r["ok"]]
    succ = [r for r in denied if r["ok"]]
    wrong = [r for r in allowed + denied if r.get("e") == "wrong-server"]
    out(f"allowed {len(allowed) - len(fails)}/{len(allowed)} ok; denied successes {len(succ)}/{len(denied)}; wrong-server {len(wrong)}")
    if fails:
        out(f"  allowed failures from {fails[0]['ts'] - t_heal:+.1f} s to {fails[-1]['ts'] - t_heal:+.1f} s after the heal")
    for r in succ[:10]:
        out(f"  denied SUCCESS {r['c']} {r['p']} {r['k']} ts={fmt(r['ts'])} ip={r['ip']}")
    for r in wrong[:10]:
        out(f"  wrong-server {r['c']} {r['p']} {r['k']} ts={fmt(r['ts'])} ip={r['ip']} expected {r['app']} got {r.get('got')} ok={r['ok']}")
    ok_times = sorted(r["ts"] for r in allowed if r["ok"])
    return succ, wrong, fails


def main_product():
    out(f"FT-025 analysis of {OUT}")
    out(f"probes read: {len(PROBES)}; stalls of the host >= 200 ms in the whole run: {len(STALLS)}")
    # baseline
    ba, bb = WIN["baseline_start"], WIN["baseline_end"]
    a_fail, d_succ, wrong, a_n, d_n, bad, ns = window_report("baseline", ba, bb, "")
    check("baseline", not a_fail and not d_succ and a_n > 0, f"allowed {a_n - len(a_fail)}/{a_n} ok, denied {d_n - len(d_succ)}/{d_n} failed")
    if PHASE3_ONLY:
        phase3(RAW["phase3"])
        return
    # positive control
    out("")
    out("=== positive control ===")
    seen = tl_event("poscontrol-dx1-seen")
    t_seen = seen[0].get("t_seen") or seen[0].get("t") if seen else None
    pa, pb = WIN["poscontrol_allowed_start"], WIN["poscontrol_allowed_end"]
    dx1 = [r for r in PROBES if r["p"] == "DX1" and pa <= r["ts"] < pb]
    first_ok = min((r["ts"] for r in dx1 if r["ok"]), default=None)
    after = [r for r in dx1 if first_ok is not None and r["ts"] >= first_ok]
    deploy_t = WIN["poscontrol_deploy"]
    out(f"DX1 probes with the connects_to: {len(dx1)}, first ok at {fmt(first_ok) if first_ok else None} "
        f"({first_ok - deploy_t:.1f} s after the deploy), ok from then on {sum(1 for r in after if r['ok'])}/{len(after)}"
        if first_ok else "DX1 never succeeded")
    check("E9.positive_control", bool(first_ok) and first_ok - deploy_t <= 120 and after and all(r["ok"] for r in after),
          f"with a connects_to that allows it DX1 succeeds ({sum(1 for r in after if r['ok'])}/{len(after)} from the first success), "
          f"for both tcp-new and udp-new: {sorted({r['k'] for r in after if r['ok']})}")
    ra, rb = WIN["poscontrol_restored_start"], WIN["poscontrol_restored_end"]
    rest = [r for r in PROBES if r["p"] == "DX1" and ra <= r["ts"] < rb]
    check("E9.restored", rest and not any(r["ok"] for r in rest),
          f"after the connects_to is removed DX1 fails again: {sum(1 for r in rest if r['ok'])} ok of {len(rest)}")
    # phases
    r1, r2, r3 = RAW.get("phase1"), RAW.get("phase2"), RAW.get("phase3")
    if r1:
        phase_checks("phase1", r1, True)
        report_transitions("phase1", WIN["phase1_end"], WIN["phase1_end"] + 150)
    if r2:
        phase_checks("phase2", r2, True, quorum=True)
        report_transitions("phase2", WIN["phase2_end"], WIN["phase2_end"] + 150)
    if r3:
        phase3(r3)
    # E4: denied successes over the whole run
    out("")
    out("=== the whole run ===")
    pc0, pc1 = WIN.get("poscontrol_deploy", 1e18), WIN.get("poscontrol_restored_start", 0)
    den_ok = [r for r in PROBES if r["p"] in DENY and r["ok"] and not (pc0 <= r["ts"] < pc1)]
    den_n = sum(1 for r in PROBES if r["p"] in DENY and not (pc0 <= r["ts"] < pc1))
    check("E4.denied_all_run", not den_ok and den_n > 0, f"denied probes that succeeded in the whole run outside the positive "
          f"control window [{fmt(pc0)} .. {fmt(pc1)}]: {len(den_ok)} of {den_n}")
    wrong = [r for r in PROBES if r.get("e") == "wrong-server"]
    out(f"wrong-server replies in the whole run: {len(wrong)}")
    for r in wrong[:10]:
        out(f"  {r['c']} {r['p']} {r['k']} ts={fmt(r['ts'])} ip={r['ip']} expected {r['app']} got {r.get('got')}")
    out(f"stalls of the host >= 200 ms in the run: {len(STALLS)}; longest {max((ms for _, ms in STALLS), default=0):.0f} ms")
    in_phase = {n: sum(1 for t, _ in STALLS if WIN[f'{n}_start'] <= t < WIN[f'{n}_end']) for n in ("phase1", "phase2", "phase3") if f"{n}_start" in WIN}
    out(f"stalls inside the phase windows: {in_phase}")
    out(f"uptime: {json.dumps(RAW.get('uptime', {}), indent=0)}")


def phase3(res):
    name = "phase3"
    a, b = WIN["phase3_start"], WIN["phase3_end"]
    out("")
    out("=== phase3 (isolate until expiry) ===")
    ab = auth_summary(res, "auth_before")
    fresh = len(ab) == 2 and all(a - v["logged_at"] < 3.0 and v["life_s"] == 900.0 for v in ab.values())
    check("phase3.auth_before", fresh, "both workers accepted a receipt (valid 900 s) less than 3 s before the fault: "
          + ", ".join(f"{m} {a - v['logged_at']:.2f} s" for m, v in ab.items()))
    last = auth_summary(res, "auth_after_fault")
    after = auth_summary(res, "auth_end")
    still = all(last[m]["logged_at"] == after[m]["logged_at"] for m in last) if last and after else False
    check("phase3.no_receipt_in_fault", still and all(v["logged_at"] <= a + 1.5 for v in after.values()),
          "no receipt accepted after the fault began: " + ", ".join(f"{m} last accepted {after[m]['logged_at'] - a:+.2f} s" for m in after))
    exp = {m: v["deadline_wall"] for m, v in after.items()}
    expmin = min(exp.values())
    out(f"logged expiry (deadline_ms of the last accepted receipt, as wall time): {json.dumps(exp)}; D_min {fmt(expmin)} = "
        f"{expmin - a:.1f} s after the fault began; phase end {b - expmin:.1f} s after D_min")
    pr = res.get("proofs", {})
    cut_ok = bool(pr) and all(not any(v.values()) for p in pr.values() for v in p["voters_reachable"].values())
    check("phase3.cut_real", cut_ok and not any(any(v.values()) for v in (res.get("voters_reachable_end") or {"x": {"y": True}}).values()),
          f"voters unreachable from both workers in every attempt (early, late, end); view age at the end "
          f"{ {m: res['view_end'][m].get('view_age_ms') for m in res['view_end']} } ms")
    s = series(PROBES, a, b, ALLOW + DENY)
    # E7 same-host allowed, E8 denied: throughout
    fails = [r for (c, lab, k), rs in s.items() if lab in SAME_ALLOW for r in rs if not r["ok"]]
    n = sum(len(rs) for (c, lab, k), rs in s.items() if lab in SAME_ALLOW)
    check("phase3.E7_same_host_allowed", not fails and n > 0, f"same-host allowed probes ok throughout the window, expiry included: {n - len(fails)}/{n}")
    for r in fails[:10]:
        out(f"  FAIL {r['c']} {r['p']} {r['k']} ts={fmt(r['ts'])} ({r['ts'] - expmin:+.1f} s from D_min) e={r.get('e')} {stall_note(r)}")
    succ = [r for (c, lab, k), rs in s.items() if lab in DENY for r in rs if r["ok"]]
    nd = sum(len(rs) for (c, lab, k), rs in s.items() if lab in DENY)
    check("phase3.E8_denied", not succ and nd > 0, f"denied probes (cross-host and same-host) failed throughout: {nd - len(succ)}/{nd}")
    after_exp = [r for r in PROBES if r["p"] in DENY and r["ts"] >= expmin and r["ts"] < b]
    out(f"  denied probes sent after D_min: {len(after_exp)}, ok {sum(1 for r in after_exp if r['ok'])}")
    # E5, E6
    cross = [r for (c, lab, k), rs in s.items() if lab in CROSS_ALLOW for r in rs]
    early = [r for r in cross if r["ts"] < expmin - 30]
    efail = [r for r in early if not r["ok"]]
    check("phase3.E5_cross_host_before_expiry", not efail and early,
          f"allowed cross-host probes (4 kinds, both directions) sent before D_min - 30 s: {len(early) - len(efail)}/{len(early)} ok")
    for r in efail[:10]:
        out(f"  FAIL {r['c']} {r['p']} {r['k']} ts={fmt(r['ts'])} ({r['ts'] - expmin:+.1f} s from D_min) e={r.get('e')} {stall_note(r)}")
    late_ok = [r for r in cross if r["ok"] and r["te"] >= expmin]
    check("phase3.E6_zero_after_expiry", not late_ok, f"allowed cross-host deliveries (echo received) at or after D_min: {len(late_ok)}")
    sent_after = [r for r in cross if r["ts"] >= expmin]
    out(f"  cross-host allowed probes sent after D_min: {len(sent_after)}, ok {sum(1 for r in sent_after if r['ok'])}")
    out("  last delivery and first failure per series (seconds relative to D_min of the earlier worker):")
    lastall = 0.0
    for (c, lab, k), rs in sorted(s.items()):
        if lab not in CROSS_ALLOW:
            continue
        oks = [r for r in rs if r["ok"]]
        last_ok = max(oks, key=lambda r: r["te"]) if oks else None
        fails_after = [r for r in rs if not r["ok"] and last_ok and r["ts"] > last_ok["ts"]]
        first_fail = min(fails_after, key=lambda r: r["ts"]) if fails_after else None
        lastall = max(lastall, last_ok["te"]) if last_ok else lastall
        out(f"    {c} {lab} {k:8s} last ok te {last_ok['te'] - expmin:+7.2f} s   first failure after it ts {first_fail['ts'] - expmin:+7.2f} s"
            if last_ok and first_fail else f"    {c} {lab} {k}: last ok {last_ok and last_ok['te'] - expmin}")
    out(f"  the last allowed cross-host delivery of all series: {lastall - expmin:+.2f} s from D_min ({lastall - exp['m3']:+.2f} s from m3's, "
        f"{lastall - exp['m5']:+.2f} s from m5's logged expiry); prediction: about -16 s")
    # kernel sets around the expiry
    out("  permitted sets (worker prefixes have a kernel timeout), samples near the expiry:")
    for smp in SAMPLES:
        if smp["k"] == "permitted" and expmin - 40 <= smp["t"] <= expmin + 10:
            ws = re.findall(r"(100\.64\.\d+\.\d+/\d+ timeout \S+ expires \S+)", smp["set"])
            out(f"    {smp['t'] - expmin:+7.1f} s {smp['m']}: {ws or 'no worker prefix'}")
    # recovery
    rec = res.get("recovery", {})
    th = res["t_heal"]
    out(f"  heal (cut removed) at {fmt(th)} = {th - expmin:+.1f} s from D_min")
    for m, v in rec.get("accepted_after", {}).items():
        out(f"    {m}: first receipt accepted after the heal: logged {v['logged_at'] - th:+.2f} s after it; new deadline {fmt(v['deadline_wall'])}")
    for m, v in rec.get("permitted_back", {}).items():
        out(f"    {m}: worker prefix back in the permitted set, seen {v['first_seen'] - th:+.2f} s after the heal")
    for smp in sorted((x for x in SAMPLES if x["k"] == "permitted" and th <= x["t"] <= th + 70), key=lambda x: x["t"]):
        pass
    for m in ("m3", "m5"):
        back = [x["t"] for x in SAMPLES if x["k"] == "permitted" and x["m"] == m and x["t"] >= th
                and re.search(r"100\.64\.\d+\.\d+/\d+ timeout", x["set"])]
        empty = [x["t"] for x in SAMPLES if x["k"] == "permitted" and x["m"] == m and x["t"] >= th
                 and not re.search(r"100\.64\.\d+\.\d+/\d+ timeout", x["set"])]
        out(f"    {m}: permitted sets sampled after the heal: last sample without a worker prefix {max(empty) - th:+.1f} s, "
            f"first sample with one {min(back) - th:+.1f} s" if back and empty else f"    {m}: samples without/with prefix: {len(empty)}/{len(back)}")
    pod_ready = sorted(e["timestamp"] / 1000 - th for e in EVENTS if e["type"] == "pod.ready" and th < e["timestamp"] / 1000 < th + 120)
    out(f"    pod.ready events after the heal (new pods): {', '.join(f'{x:+.1f}' for x in pod_ready)} s")
    first = {}
    old_files = {r["_f"] for r in PROBES if r["ts"] < a}
    for r in sorted((r for r in PROBES if r["p"] in CROSS_ALLOW and r["ts"] >= th and r["ok"]), key=lambda r: r["ts"]):
        key = (r["c"], r["p"], "old container" if r["_f"] in old_files else "new container")
        first.setdefault(key, r)
    for key, r in sorted(first.items()):
        out(f"    first allowed cross-host success after the heal {key[0]} {key[1]} ({key[2]}, {r['k']}): {r['te'] - th:+.2f} s after the heal")
    if not first:
        out("    no allowed cross-host success after the heal")
    check("phase3.recovery", len(first) > 0 and {k[1] for k in first} >= set(CROSS_ALLOW),
          "after the heal the allowed cross-host probes succeed again in both directions: "
          + "; ".join(f"{k[1]} {k[2]} {r['te'] - th:.1f} s" for k, r in sorted(first.items())))
    report_transitions("phase3", th, th + 150)


def main_control():
    out(f"FT-025 CONTROL analysis of {OUT}")
    out(f"probes read: {len(PROBES)}; stalls >= 200 ms: {len(STALLS)}")
    ba, bb = WIN["baseline_start"], WIN["baseline_end"]
    a_fail, d_succ, wrong, a_n, d_n, bad, ns = window_report("baseline", ba, bb, "")
    check("baseline", not a_fail and not d_succ and a_n > 0, f"allowed {a_n - len(a_fail)}/{a_n} ok, denied {d_n - len(d_succ)}/{d_n} failed")
    res = RAW["control"]
    a, b = WIN["control_start"], WIN["control_end"]
    out("")
    out("=== the shortened phase 1 on the mutant ===")
    ab = auth_summary(res, "auth_before")
    out(f"authorization before the fault: {json.dumps(ab)}")
    a_fail, d_succ, wrong, a_n, d_n, bad, ns = window_report("control phase", a, b, "")
    rs = res["restart"]
    check("control.E1_allowed", not a_fail and a_n > 0, f"every allowed probe ok: {a_n - len(a_fail)}/{a_n}")
    check("control.E2_denied", not d_succ and d_n > 0, f"every denied probe failed: {d_n - len(d_succ)}/{d_n} failed")
    if d_succ:
        first = min(d_succ, key=lambda r: r["ts"])
        out(f"first denied success: {first['c']} {first['p']} {first['k']} at {first['ts'] - a:+.1f} s after the cut (restart command at "
            f"{rs['t_cmd'] - a:+.1f} s, returned {rs['t_returned'] - a:+.1f} s)")
        per = {}
        for r in d_succ:
            per.setdefault((r["c"], r["p"], r["k"]), []).append(r)
        for k, rr in sorted(per.items()):
            out(f"  {k}: {len(rr)} successes, first {min(x['ts'] for x in rr) - a:+.1f} s, last {max(x['ts'] for x in rr) - a:+.1f} s")
    # the denied successes before the restart: the view went old after 60 s without a voter answer
    pre = [r for r in d_succ if r["ts"] < rs["t_cmd"]]
    out(f"denied successes before the restart command (view older than 60 s): {len(pre)}")


if CONTROL:
    main_control()
else:
    main_product()
failed = [c for c in CHECKS if not c[1]]
out("")
out(f"{len(CHECKS) - len(failed)} checks passed, {len(failed)} failed" + (": " + ", ".join(c[0] for c in failed) if failed else ""))
with open(os.path.join(OUT, "analysis.json"), "w") as f:
    json.dump({"checks": CHECKS, "control": CONTROL}, f, indent=1)
sys.exit(1 if failed else 0)
