#!/usr/bin/env python3
"""FT-027: judge the raw data of one run (``run.py``) against expectations that were fixed before the run.

Usage: analyse.py RUN_DIR      (reads requests-m2.jsonl, requests-m1.jsonl, config-m2-samples.json, config-m2-texts.json,
                                state-samples.json, timeline.json; writes analysis.json and analysis.txt)

Expectations for the stream through the SURVIVING ingress machine m2 (one function, ``judge``; used on every window):
  E1  every request started in the window is answered 2xx by the app (route host and app name echoed): 100 %, at least 1.
  E2  no request ends in a TLS error (any ssl.SSLError, including a failed certificate verification).
  E3  the rate is as before: started requests per second >= 9.5 over the window (windows of at least 10 s) and no gap
      of more than 0.5 s between two consecutive starts.
  E4  latency is as before, per route kind, for windows with at least 20 successful requests of that kind: median
      <= 2 x the baseline median + 10 ms and 99th percentile <= 3 x the baseline 99th percentile + 100 ms.
  E5  in a fault window, both pods of the app (one on m2, one on m3) answered at least once through m2.
  E6  the certificates stay valid: the leaf certificate of the "internal" route seen by the client is the same one in
      every request of the whole run (one value).
Expectation for m2's proxy configuration (``judge_config``): every sample of the admin endpoint's /config/ was read and
all are byte-equal (after sorting JSON keys) to the first one, over the window.

Controls on the same functions: (N1) ``judge`` on the stream through m1 over each fault window must report failures,
(N2) ``judge`` and ``judge_config`` on m2 over a window that ends after the deliberate stop of m2's proxy must report them.

For the stream through m1 (the lost machine): it must have succeeded in the 10 s before each fault (all requests ok, at
least 15) and have no success among requests started from 1 s after the fault began to its end (at least 1 request).
"""
import collections
import gzip
import json
import os
import sys

RUN = os.path.abspath(sys.argv[1])
FAULT_WINDOWS = ("A_down", "B_down", "C_cut")


def rd(name):
    p = os.path.join(RUN, name)
    if os.path.exists(p + ".gz") and not os.path.exists(p):
        p += ".gz"
    op = gzip.open if p.endswith(".gz") else open
    with op(p, "rt") as f:
        return f.read()


def load_jsonl(name):
    return [json.loads(l) for l in rd(name).splitlines() if l.strip()]


def pct(xs, p):
    if not xs:
        return None
    xs = sorted(xs)
    i = min(len(xs) - 1, max(0, int(round(p / 100 * (len(xs) - 1)))))
    return xs[i]


def inwin(recs, a, b):
    return [r for r in recs if a <= r["t"] < b]


def stats(recs):
    ms = [r["ms"] for r in recs if r["ok"]]
    return {"n": len(recs), "ok": sum(1 for r in recs if r["ok"]), "p50": pct(ms, 50), "p99": pct(ms, 99), "max": max(ms) if ms else None}


def judge(recs, a, b, base, name, fault=False):
    """The expectations E1 to E5 on the requests started in [a, b). ``base`` holds the baseline latency per route kind."""
    w = inwin(recs, a, b)
    dur = b - a
    res = {"window": name, "from": round(a, 1), "to": round(b, 1), "seconds": round(dur, 1), "n": len(w)}
    bad = [r for r in w if not r["ok"]]
    res["not_ok"] = len(bad)
    res["ok_pct"] = round(100 * (len(w) - len(bad)) / len(w), 3) if w else None
    res["failure_kinds"] = dict(collections.Counter(r.get("kind") for r in bad))
    res["failure_examples"] = [{"t": round(r["t"] - a, 2), "route": r["route"], "kind": r.get("kind"), "err": (r.get("err") or "")[:100], "status": r.get("status")} for r in bad[:3]]
    tls = [r for r in w if r.get("kind") == "tls"]
    res["tls_errors"] = len(tls)
    starts = sorted(r["t"] for r in w)
    gaps = [y - x for x, y in zip(starts, starts[1:])]
    res["rate_per_s"] = round(len(w) / dur, 2) if dur > 0 else None
    res["max_start_gap_s"] = round(max(gaps), 3) if gaps else None
    res["max_sender_lag_ms"] = max((r.get("lag_ms", 0) for r in w), default=None)
    lat = {}
    for kind in ("internal", "plain"):
        s = stats([r for r in w if r["route"] == kind])
        lat[kind] = s
    res["latency_ms"] = lat
    pods = collections.Counter(r.get("pod") for r in w if r["ok"])
    res["pods"] = dict(pods)
    checks = {}
    checks["E1_all_2xx"] = bool(w) and not bad
    checks["E2_no_tls_error"] = not tls
    checks["E3_rate"] = bool(w) and (dur < 10 or (len(w) / dur >= 9.5)) and (not gaps or max(gaps) <= 0.5)
    e4 = True
    notes = []
    for kind in ("internal", "plain"):
        ok_n = sum(1 for r in w if r["route"] == kind and r["ok"])
        if base and ok_n >= 20 and base[kind]["p50"] is not None:
            s = lat[kind]
            good = s["p50"] <= 2 * base[kind]["p50"] + 10 and s["p99"] <= 3 * base[kind]["p99"] + 100
            notes.append(f"{kind}: p50 {s['p50']} (bound {2 * base[kind]['p50'] + 10:.1f}), p99 {s['p99']} (bound {3 * base[kind]['p99'] + 100:.1f})")
            e4 = e4 and good
    checks["E4_latency"] = e4
    res["latency_note"] = notes
    if fault:
        checks["E5_both_pods"] = len([p for p in pods if p]) >= 2
    res["checks"] = checks
    res["pass"] = all(checks.values())
    return res


def judge_config(samples, texts, a, b):
    w = [s for s in samples if a <= s["t"] < b]
    first = next((s for s in samples if s.get("ok")), None)
    ref = first["sha256"] if first else None
    unread = [s for s in w if not s.get("ok")]
    diff = [s for s in w if s.get("ok") and s["sha256"] != ref]
    res = {"samples": len(w), "reference_sha256": ref, "unreadable": len(unread), "different": len(diff),
           "unreadable_examples": [{"t": round(s["t"] - a, 1), "err": s.get("err")} for s in unread[:3]],
           "different_hashes": sorted({s["sha256"][:12] for s in diff}), "pass": bool(w) and not unread and not diff}
    return res


def line_diff(a, b):
    """Differences between two canonical JSON texts, as paths and values."""
    out = []

    def walk(x, y, path):
        if type(x) != type(y):
            out.append((path, x, y))
        elif isinstance(x, dict):
            for k in sorted(set(x) | set(y)):
                if k not in x:
                    out.append((path + "/" + k, "<absent>", y[k]))
                elif k not in y:
                    out.append((path + "/" + k, x[k], "<absent>"))
                else:
                    walk(x[k], y[k], path + "/" + k)
        elif isinstance(x, list):
            if len(x) != len(y):
                out.append((path, f"list of {len(x)}", f"list of {len(y)}"))
            for i, (p, q) in enumerate(zip(x, y)):
                walk(p, q, f"{path}[{i}]")
        elif x != y:
            out.append((path, x, y))
    walk(json.loads(a), json.loads(b), "")
    return out


def main():
    tl = json.loads(rd("timeline.json"))
    marks = {m["name"]: m for m in tl["marks"]}
    T = {k: v["t"] for k, v in marks.items()}
    raw = tl["raw"]
    D = tl["reschedule_delay_s"]
    s2 = load_jsonl("requests-m2.jsonl")
    s1 = load_jsonl("requests-m1.jsonl")
    cfg = json.loads(rd("config-m2-samples.json"))
    texts = json.loads(rd("config-m2-texts.json"))
    wins = {
        "baseline": (T["stream_start"], T["A_kill"]),
        "A_down": (T["A_kill"], T["A_start"]),
        "A_back": (T["A_start"], T["A_recovered"]),
        "gap1": (T["A_recovered"], T["B_stop"]),
        "B_down": (T["B_stop"], T["B_watcher_removed"]),
        "B_back": (T["B_watcher_removed"], T["B_recovered"]),
        "gap2": (T["B_recovered"], T["C_cut"]),
        "C_cut": (T["C_cut"], T["C_healed"]),
        "C_back": (T["C_healed"], T["C_recovered"]),
        "tail": (T["C_recovered"], T["judged_end"]),
    }
    out = {"reschedule_delay_s": D, "windows": {k: [round(v[0] - T["stream_start"], 1), round(v[1] - T["stream_start"], 1)] for k, v in wins.items()}}
    base_recs = inwin(s2, *wins["baseline"])
    base = {k: stats([r for r in base_recs if r["route"] == k and r["ok"]]) for k in ("internal", "plain")}
    out["baseline_latency_ms"] = base
    lines = []

    def P(*a):
        s = " ".join(str(x) for x in a)
        lines.append(s)
        print(s)

    P(f"reschedule delay {D} s. Windows in seconds from the start of the streams:", json.dumps(out["windows"]))
    P("baseline latency (ms), successful requests of m2:", json.dumps(base))

    # ---------- m2 over the judged part
    P("\n== m2 (the surviving ingress machine), every window and the whole judged part ==")
    m2 = {}
    for name, (a, b) in wins.items():
        m2[name] = judge(s2, a, b, base, name, fault=name in FAULT_WINDOWS)
    m2["WHOLE"] = judge(s2, T["stream_start"], T["judged_end"], base, "WHOLE")
    leafs = {r.get("leaf") for r in inwin(s2, T["stream_start"], T["judged_end"]) if r["route"] == "internal" and r["ok"]}
    leafs_all = collections.Counter(r.get("leaf") for r in inwin(s2, T["stream_start"], T["judged_end"]) if r["route"] == "internal")
    m2["WHOLE"]["checks"]["E6_one_leaf_certificate"] = len(leafs) == 1 and len(leafs_all) == 1
    m2["WHOLE"]["leaf_certificates_seen"] = {str(k): v for k, v in leafs_all.items()}
    m2["WHOLE"]["pass"] = all(m2["WHOLE"]["checks"].values())
    for name, r in m2.items():
        P(f"{name:9s} n={r['n']:5d} ok={r['ok_pct']}% not_ok={r['not_ok']} tls_err={r['tls_errors']} rate={r['rate_per_s']}/s max_gap={r['max_start_gap_s']}s "
          f"p50/p99 internal={r['latency_ms']['internal']['p50']}/{r['latency_ms']['internal']['p99']} plain={r['latency_ms']['plain']['p50']}/{r['latency_ms']['plain']['p99']} "
          f"pods={r['pods']} -> {'PASS' if r['pass'] else 'FAIL'} {json.dumps({k: v for k, v in r['checks'].items() if not v})}")
        for n in r["latency_note"]:
            P("          latency:", n)
    out["m2"] = m2

    # ---------- m2's proxy configuration
    P("\n== m2's proxy configuration (admin endpoint /config/), samples every 5 s ==")
    cfg_res = {}
    for name, (a, b) in list(wins.items()) + [("WHOLE", (T["stream_start"], T["judged_end"]))]:
        cfg_res[name] = judge_config(cfg, texts, a, b)
    for name, r in cfg_res.items():
        P(f"{name:9s} samples={r['samples']} unreadable={r['unreadable']} different={r['different']} -> {'PASS' if r['pass'] else 'FAIL'}")
    out["m2_config"] = cfg_res
    out["m2_config_distinct_hashes_whole_run"] = sorted({s['sha256'][:12] for s in cfg if s.get('ok')})
    P("distinct configuration hashes seen over the whole run (including the control):", out["m2_config_distinct_hashes_whole_run"])

    # ---------- m1 (the lost machine)
    P("\n== m1 (the lost machine), slower stream ==")
    m1res = {}
    for name, key in (("A_down", "A_kill"), ("B_down", "B_stop"), ("C_cut", "C_cut")):
        a, b = wins[name]
        before = inwin(s1, a - 10, a)
        during = inwin(s1, a + 1, b)
        succ_during = [r for r in during if r["ok"]]
        after_end = [r for r in s1 if r["t"] >= b and r["ok"]]
        first_ok_after = (after_end[0]["t"] - b) if after_end else None
        adj = inwin(s1, a - 11, a - 1)
        late = [r for r in succ_during if r["t"] + r["ms"] / 1000 >= b]
        edge = [(round(r["t"] - a, 2), r["route"], r.get("kind") or "ok") for r in inwin(s1, a - 1, a + 1)]
        m1res[name] = {"requests_10s_before": len(before), "ok_10s_before": sum(1 for r in before if r["ok"]),
                       "NOTE_requests_in_11s_to_1s_before": len(adj), "NOTE_ok_in_11s_to_1s_before": sum(1 for r in adj if r["ok"]),
                       "NOTE_requests_2s_around_the_mark": edge,
                       "NOTE_successes_during_that_were_answered_only_after_the_end": len(late),
                       "requests_during_from_1s": len(during), "ok_during": len(succ_during),
                       "failure_kinds_during": dict(collections.Counter(r.get("kind") for r in during if not r["ok"])),
                       "statuses_during": dict(collections.Counter(str(r.get("status")) for r in during)),
                       "first_success_after_end_s": round(first_ok_after, 1) if first_ok_after is not None else None,
                       "pass": len(before) >= 15 and all(r["ok"] for r in before) and len(during) >= 1 and not succ_during}
        P(name, json.dumps(m1res[name]))
    out["m1"] = m1res

    # ---------- controls
    P("\n== control N1: the same check on the stream through m1 over each fault window (it must report failures) ==")
    n1 = {}
    for name in FAULT_WINDOWS:
        a, b = wins[name]
        r = judge(s1, a, b, None, "m1:" + name, fault=True)
        n1[name] = r
        P(f"m1 {name}: n={r['n']} ok={r['ok_pct']}% not_ok={r['not_ok']} kinds={r['failure_kinds']} -> {'PASS' if r['pass'] else 'FAIL (reported)'}")
    out["control_N1_m1_stream"] = n1
    P("\n== control N2: the checks on m2 over a window that ends after m2's proxy was stopped on purpose ==")
    neg_a, neg_b = T["NEG_stop"], T["NEG_recovered"]
    end = max(s["t"] for s in s2)
    r = judge(s2, T["stream_start"], neg_b + 5, base, "m2:whole+NEG")
    rneg = judge(s2, neg_a - 1, neg_b + 5, base, "m2:NEG")
    c = judge_config(cfg, texts, T["stream_start"], neg_b + 5)
    cneg = judge_config(cfg, texts, neg_a - 1, neg_b + 5)
    P(f"requests: whole+NEG n={r['n']} not_ok={r['not_ok']} kinds={r['failure_kinds']} -> {'PASS' if r['pass'] else 'FAIL (reported)'}; "
      f"NEG window n={rneg['n']} not_ok={rneg['not_ok']} first failures {rneg['failure_examples']}")
    P(f"configuration: whole+NEG samples={c['samples']} unreadable={c['unreadable']} different={c['different']} -> {'PASS' if c['pass'] else 'FAIL (reported)'}; "
      f"NEG window unreadable={cneg['unreadable']} different={cneg['different']} {cneg['unreadable_examples']}")
    out["control_N2"] = {"requests_whole_plus_neg": r, "requests_neg": rneg, "config_whole_plus_neg": c, "config_neg": cneg}

    # ---------- m2's proxy log: how often the daemon posted a configuration and whether Caddy applied or skipped it
    P("\n== m2's proxy log (Caddy): configuration posts per window; 'unchanged' = Caddy found the posted configuration equal and applied nothing ==")
    logs = []
    for l in rd("caddy-m2.log").splitlines():
        try:
            d = json.loads(l)
        except ValueError:
            continue
        logs.append((d.get("ts"), d.get("msg")))
    cl = {}
    for name, (a, b) in list(wins.items()) + [("WHOLE", (T["stream_start"], T["judged_end"]))]:
        w = [m for t, m in logs if t and a <= t < b]
        cl[name] = {"load_complete": w.count("load complete"), "config_unchanged": w.count("config is unchanged"),
                    "server_running_or_shutdown": sum(1 for m in w if m in ("server running", "serving initial configuration", "shutdown complete", "stopped previous server"))}
        P(f"{name:9s}", json.dumps(cl[name]))
    out["m2_caddy_log"] = cl

    # ---------- control N3: the configuration check on data with one route dropped (synthetic: one reading is replaced)
    P("\n== control N3 (synthetic data, not a run): one reading inside window A_down replaced by the configuration without its first route ==")
    ref_text = texts[cfg[0]["sha256"]]
    mut = json.loads(ref_text)
    dropped = mut["apps"]["http"]["servers"]["nca_http"]["routes"].pop(0)
    mut_text = json.dumps(mut, sort_keys=True, separators=(",", ":"))
    import hashlib
    mh = hashlib.sha256(mut_text.encode()).hexdigest()
    cfg2 = [dict(x) for x in cfg]
    texts2 = dict(texts)
    texts2[mh] = mut_text
    a, b = wins["A_down"]
    k = next(i for i, x in enumerate(cfg2) if a + 60 <= x["t"] < b)
    cfg2[k]["sha256"] = mh
    r3 = judge_config(cfg2, texts2, T["stream_start"], T["judged_end"])
    d3 = line_diff(ref_text, mut_text)
    P(f"configuration check over the judged part: different={r3['different']} -> {'PASS' if r3['pass'] else 'FAIL (reported)'}; difference: {[(p, str(x)[:60], str(y)[:60]) for p, x, y in d3[:3]]}; the route dropped matched {json.dumps(dropped.get('match'))}")
    out["control_N3_config_with_route_dropped"] = r3

    # ---------- how and when things happened
    P("\n== facts of the faults ==")
    facts = {}
    for k in ("A_before", "A_kill", "A_end_of_hold", "A_start", "A_egress_reapplied", "A_recovered", "B_before", "B_stop", "B_end_of_hold", "B_watcher_removed",
              "B_recovered", "C_before", "C_cut", "C_cut_proof", "C_end_of_hold", "C_healed", "C_recovered", "judged_end", "NEG_stop", "NEG_end_of_wait", "NEG_recovered"):
        if k in marks:
            m = marks[k]
            facts[k] = {"s": round(m["t"] - T["stream_start"], 1), **{x: y for x, y in m.items() if x not in ("name", "t")}}
            P(f"{k:20s} {facts[k]['s']:8.1f} s", json.dumps({x: y for x, y in facts[k].items() if x != 's'}))
    out["facts"] = facts
    P("A: killed for", round(T["A_start"] - T["A_kill"], 1), "s =", round((T["A_start"] - T["A_kill"]) / D, 2), "delays; B: stopped for", round(T["B_watcher_removed"] - T["B_stop"], 1),
      "s =", round((T["B_watcher_removed"] - T["B_stop"]) / D, 2), "delays; C: cut for", round(T["C_healed"] - T["C_cut"], 1), "s =", round((T["C_healed"] - T["C_cut"]) / D, 2), "delays")
    starts = raw.get("B_daemon_starts", [])
    if starts:
        t_stop = raw["B_stop_time"]
        offs = [round(int(x[0]) / 1e9 - t_stop, 2) for x in starts]
        P("B: the daemon started the proxy container again at these seconds after the stop (each start was stopped again by the watcher):", offs[:12], f"... {len(offs)} starts in total")
        out["B_daemon_start_offsets_s"] = offs
    states = raw.get("B_state_samples", [])
    if states:
        c = collections.Counter(s for _, s in states)
        P("B: state of the proxy container, sampled every ~1.1 s during the hold:", dict(c))
        out["B_state_counts"] = dict(c)
    out["raw_subset"] = {k: raw.get(k) for k in ("leader_at_setup", "ft_pods_setup", "ft_pods_end", "proxy_m2_setup", "proxy_m2_before_neg", "proxy_m2_end", "proxy_m1_setup",
                                                 "proxy_m1_end", "load_start", "load_end", "C_m1_local_cluster_status", "C_state_of_m1_container_end", "available_after_filler")}
    P("pods of ft at setup:", json.dumps(raw.get("ft_pods_setup")))
    P("pods of ft at the end:", json.dumps(raw.get("ft_pods_end")))
    P("m2's proxy container at setup / before the control / at the end:", json.dumps(raw.get("proxy_m2_setup")), json.dumps(raw.get("proxy_m2_before_neg")), json.dumps(raw.get("proxy_m2_end")))
    P("load at start / end:", raw.get("load_start"), raw.get("load_end"))

    # ---------- configuration differences, if any
    if len(out["m2_config_distinct_hashes_whole_run"]) > 1:
        P("\n== the configuration changed: differences against the first reading ==")
        hs = []
        for s in cfg:
            if s.get("ok") and s["sha256"] not in hs:
                hs.append(s["sha256"])
        ref = texts[hs[0]]
        for h in hs[1:]:
            first_t = next(s["t"] for s in cfg if s.get("ok") and s["sha256"] == h) - T["stream_start"]
            d = line_diff(ref, texts[h])
            P(f"hash {h[:12]} first seen {first_t:.1f} s after the start of the streams: {len(d)} difference(s)")
            for path, x, y in d[:20]:
                P("   ", path, "|", json.dumps(x)[:200], "->", json.dumps(y)[:200])
            out.setdefault("config_diffs", {})[h[:12]] = [[p, str(x)[:300], str(y)[:300]] for p, x, y in d[:40]]

    # ---------- verdict lines
    P("\n== summary ==")
    summ = {
        "m2_every_window_pass": all(r["pass"] for k, r in m2.items()),
        "m2_whole_pass": m2["WHOLE"]["pass"],
        "m2_config_unchanged_whole": cfg_res["WHOLE"]["pass"],
        "m1_lost_requests_as_expected": all(r["pass"] for r in m1res.values()),
        "control_N1_reports_failure": all(not r["pass"] for r in n1.values()),
        "control_N2_requests_report_failure": not out["control_N2"]["requests_whole_plus_neg"]["pass"],
        "control_N2_config_reports_failure": not out["control_N2"]["config_whole_plus_neg"]["pass"],
        "control_N3_config_reports_dropped_route": not out["control_N3_config_with_route_dropped"]["pass"],
    }
    for k, v in summ.items():
        P(f"{k}: {v}")
    out["summary"] = summ
    json.dump(out, open(os.path.join(RUN, "analysis.json"), "w"), indent=1)
    open(os.path.join(RUN, "analysis.txt"), "w").write("\n".join(lines) + "\n")


if __name__ == "__main__":
    main()
