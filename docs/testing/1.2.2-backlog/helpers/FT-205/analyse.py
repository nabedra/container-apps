#!/usr/bin/env python3
"""Judges the trials of driver.py against the expectations of EXPECTATIONS.md.

    analyse.py RESULT_DIR [--baseline DIR] [--kinds b] > summary.txt

Reads RESULT_DIR/r*-*.json.gz. The bound of E1 is the median of the 5 attached trials ("base") of the same
rollout, from RESULT_DIR or from --baseline, plus 30 s. Prints one line per trial and per expectation, then a table;
writes RESULT_DIR/summary.json. Exit status 1 when a judged trial fails an expectation.
"""
import glob
import gzip
import json
import os
import statistics
import sys

import fixtures as fx

BOUND_EXTRA = 30.0
STREAMS = 10
RELEASE_MAX = 30.0
BAD_STATES = {"failed", "superseded", "stopped"}


def load(dirname):
    out = {}
    for path in sorted(glob.glob(os.path.join(dirname, "r*-*.json.gz"))):
        if path.endswith("-observer.json.gz") or path.endswith("-conns.json.gz"):
            continue
        with gzip.open(path, "rt") as f:
            res = json.load(f)
        out[res["trial"]] = res
    return out


def rollout_time(res, group):
    t0 = (res.get("t_commit_obs") or {}).get(group)
    t1 = (res.get("t_new_obs") or {}).get(group)
    return None if t0 is None or t1 is None else round(t1 - t0, 2)


def judge(res, bounds):
    kind = res["kind"]
    out = {}
    out["issues"] = res.get("issues") or []
    # E1
    for g in ("a4", "batch"):
        t = rollout_time(res, g)
        lo, hi = bounds.get(g, (None, None))
        out[f"E1_{g}"] = {"seconds": t, "bound": lo, "bound_with_max": hi, "ok": t is not None and lo is not None and t <= lo}
    # E2
    seen = res.get("deployment_states_seen") or {}
    bad = {g: [s for s in states if s in BAD_STATES] for g, states in seen.items()}
    final = res.get("deployments_final") or {}
    out["E2"] = {"bad_states": {g: b for g, b in bad.items() if b}, "final": final,
                 "ok": not any(bad.values()) and bool(final) and all(v == "ready" for v in final.values())}
    # E3
    grown = {a: res["hist_len_after"][a] - res["hist_len_before"][a] for a in fx.ROLLED} if "hist_len_after" in res else {}
    rev = res.get("revision_after", 0) - res.get("revision_before", 0)
    out["E3"] = {"history_growth": grown, "revision_growth": rev, "ok": bool(grown) and all(v == 1 for v in grown.values()) and rev == 2}
    # E4
    events = res.get("events") or []
    by_events = [e for e in events if e.get("app_id") in fx.BYSTANDERS and str(e.get("type", "")).startswith(("pod.", "app."))]
    failed = [e for e in events if e.get("type") == "pod.failed"]
    updated = {a: sum(1 for e in events if e.get("type") == "app.updated" and e.get("app_id") == a) for a in fx.ROLLED}
    pods_after = res.get("pods_after") or {}
    final_ok = all(len(pods_after.get(a, [])) == fx.SCALES[a] and all(p["ready"] and p["state"] == "ready" and p["image"] == res["new_ref"]
                                                                   for p in pods_after.get(a, [])) for a in fx.ROLLED)
    same = res.get("bystanders_before") == res.get("bystanders_after")
    out["E4"] = {"bystanders_unchanged": same, "bystander_events": len(by_events), "pod_failed_events": len(failed),
                 "app_updated_per_app": updated, "final_pods_new_and_ready": final_ok,
                 "pod_stopped_events": sum(1 for e in events if e.get("type") == "pod.stopped"),
                 "ok": same and not by_events and not failed and all(v == 1 for v in updated.values()) and final_ok}
    # E5
    opened = (res.get("conns_streams_open") or {}).get("client", [None])[0]
    rel = res.get("release_s")
    out["E5"] = {"connections_with_streams_open": opened, "connections_before": (res.get("conns_before_streams") or {}).get("client", [None])[0],
                 "release_s": rel, "release_ref": "close of the client" if kind == "base" else "issue of the disconnect",
                 "ok": opened is not None and opened >= STREAMS and rel is not None and rel <= RELEASE_MAX}
    # E6
    watches = {}
    ok6 = bool(res.get("resumed"))
    for k, r in (res.get("resumed") or {}).items():
        page, got, last = r.get("page"), r.get("resumed"), r.get("last")
        if page is None:
            watches[k] = {"ok": False, "error": r.get("error")}
            ok6 = False
            continue
        prefix = got[:len(page)] == page and len(got) >= len(page)
        consecutive = (r.get("types") is not None) or page == list(range(last + 1, last + 1 + len(page)))
        needs_events = kind != "base" and (r.get("types") is None or r.get("types") == ["pod.*"])
        good = prefix and consecutive and (bool(page) or not needs_events) and r.get("error") is None
        watches[k] = {"last": last, "events_after": len(page), "resumed": len(got), "ok": good, "error": r.get("error")}
        ok6 = ok6 and good
    out["E6"] = {"watches": watches, "ok": ok6 and len(watches) == 5}
    # E7
    if kind != "base":
        before, after = res.get("old_pods_before_issue"), res.get("old_pods_after_issue")
        out["E7"] = {"old_pods_before": before, "old_pods_after": after, "ok": bool(before and after)}
    if kind == "d":
        alive = res.get("cli_alive_5s_after_issue")
        out["E8"] = {"alive_after_5s": alive, "ok": alive == []}
    out["ok"] = not out["issues"] and all(v["ok"] for k, v in out.items() if k.startswith("E") and isinstance(v, dict))
    return out


def main():
    args = [a for a in sys.argv[1:]]
    if not args:
        print(__doc__)
        return 2
    base_dir = None
    kinds = None
    if "--baseline" in args:
        i = args.index("--baseline")
        base_dir = args[i + 1]
        del args[i:i + 2]
    if "--kinds" in args:
        i = args.index("--kinds")
        kinds = args[i + 1].split(",")
        del args[i:i + 2]
    d = args[0]
    results = load(d)
    base_trials = [r for r in load(base_dir or d).values() if r["kind"] == "base"]
    bounds = {}
    for g in ("a4", "batch"):
        times = [t for t in (rollout_time(r, g) for r in base_trials) if t is not None]
        if times:
            bounds[g] = (round(statistics.median(times) + BOUND_EXTRA, 2), round(max(times) + BOUND_EXTRA, 2))
    summary = {"baseline_trials": [r["trial"] for r in base_trials], "bounds": bounds, "trials": {}}
    print(f"baseline trials {summary['baseline_trials']}; bound (median+30 s, max+30 s): {bounds}")
    failed = 0
    by_kind = {}
    for name, res in results.items():
        if kinds and res["kind"] not in kinds:
            continue
        j = judge(res, bounds)
        j["load"] = {"start": res.get("uptime_start"), "end": res.get("uptime_end")}
        j["seed"] = res["seed"]
        j["client_endpoint"], j["leader"] = res.get("client_endpoint"), res.get("leader")
        summary["trials"][name] = j
        by_kind.setdefault(res["kind"], []).append(name)
        flags = {k: ("ok" if v["ok"] else "FAIL") for k, v in j.items() if k.startswith("E") and isinstance(v, dict)}
        print(f"{name} [{res['kind']}] seed {res['seed']} ok={j['ok']} " + " ".join(f"{k}={v}" for k, v in flags.items()))
        print(f"    E1 a4 {j['E1_a4']['seconds']} s (bound {j['E1_a4']['bound']}), batch {j['E1_batch']['seconds']} s (bound {j['E1_batch']['bound']}); "
              f"E5 streams {j['E5']['connections_with_streams_open']} -> release {j['E5']['release_s']} s; issues {j['issues']}")
        if res["kind"] != "base" and not j["ok"]:
            failed += 1
    print()
    for kind, names in by_kind.items():
        n_ok = sum(1 for n in names if summary["trials"][n]["ok"])
        print(f"{kind}: {n_ok} of {len(names)} trials pass every expectation")
    with open(os.path.join(d, "summary.json"), "w") as f:
        json.dump(summary, f, indent=1, default=str)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    sys.exit(main())
