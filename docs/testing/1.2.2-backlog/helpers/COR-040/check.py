#!/usr/bin/env python3
"""Judges a COR-040 run (``rounds.py`` output) by the rules of EXPECTATIONS.md.

    python3 check.py OUT_DIR            # writes OUT_DIR/checks.tsv and OUT_DIR/summary.txt, exit 1 when a required check fails

A check row is (round, observer, check, verdict, detail); verdict ``ok`` / ``FAIL`` for a required check, ``info`` for a number
that is reported and not judged. Every observer is judged on its own: the order rule runs on one observer's readings only.
"""
import collections
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import judge  # noqa: E402

RAW = ("leader", "follower")
ALL = ("leader", "follower", "cli")
FAIL_ROUNDS = {"fpull": ("pull", "pulling"), "fstart": ("start", "starting"), "fcrash": ("code 3", "running")}
JOB_STATES = {"pending", "pulling", "starting", "running", "draining", "stopped", "failed", "unknown"}
TERMINAL_HINT = ("draining", "stopped")


class Rows:
    def __init__(self):
        self.rows = []

    def add(self, rnd, obs, check, ok, detail=""):
        verdict = "info" if ok is None else ("ok" if ok else "FAIL")
        self.rows.append((rnd, obs, check, verdict, str(detail)[:300]))


def term_seconds(term):
    return None if term == "ignore" else float(term)


def seqs(tl):
    return {pid: judge.sequence(p["steps"]) for pid, p in tl.items()}


def real_pods(tl):
    """Pods that were placed on a machine (a placeholder `pending` pod has no machine)."""
    return {pid: p for pid, p in tl.items() if p["machine"]}


def general(rows, rnd, obs, tl, until_failed=False):
    sq = seqs(tl)
    bad = {pid: judge.violations(s, until_failed=until_failed) for pid, s in sq.items()}
    names = {pid: [v for v in b if v.startswith("unknown state name")] for pid, b in bad.items()}
    order = {pid: [v for v in b if not v.startswith("unknown state name")] for pid, b in bad.items()}
    rows.add(rnd, obs, "order", not any(order.values()),
             f"{len(sq)} pod ids; " + "; ".join(f"{pid}: {v}" for pid, v in order.items() if v)[:200])
    rows.add(rnd, obs, "state names", not any(names.values()), "; ".join(f"{pid}: {v}" for pid, v in names.items() if v)[:200])
    flag = {pid: judge.ready_flag_faults(p["steps"]) for pid, p in tl.items()}
    rows.add(rnd, obs, "ready flag", not any(flag.values()), "; ".join(f"{pid}: {v[:2]}" for pid, v in flag.items() if v)[:200])
    return sq


def drain_listing(p):
    """Seconds a pod stays listed from its first `draining` or `stopped` reading to the first reading without it."""
    first = next((s[0] for s in p["steps"] if s[2] in TERMINAL_HINT), None)
    if first is None or p["gone"] is None:
        return None
    return p["gone"] - first


def app_round(rows, rnd, spec, ev, tls):
    term = term_seconds(spec["term"])
    absent_round = not spec.get("cached")
    named = {e["e"]: e for e in ev}
    for obs in ALL:
        tl = tls[obs]
        sq = general(rows, rnd, obs, tl)
        placed = real_pods(tl)
        ready_pods = {pid: p for pid, p in placed.items() if "ready" in sq[pid]}
        all_states = set().union(*sq.values()) if sq else set()
        if spec.get("cached"):
            rows.add(rnd, obs, "cached image: no pulling", "pulling" not in all_states,
                     f"states seen {sorted(all_states)}")
        elif obs in RAW:
            by_machine = collections.defaultdict(list)  # every pod placed on a machine that ran a ready pod
            for m in {p["machine"] for p in ready_pods.values()}:
                by_machine[m] = [("pulling" in sq[pid]) for pid, p in placed.items() if p["machine"] == m]
            miss = [m[-1:] for m, v in by_machine.items() if not any(v)]
            rows.add(rnd, obs, "absent image: pulling on each machine that ran a ready pod", not miss,
                     f"machines {sorted(m[-1:] for m in by_machine)}; without pulling: {miss}")
        else:
            seen = any("pulling" in s for s in sq.values())
            rows.add(rnd, obs, "absent image: pulling seen (lower rate)", None, f"seen={seen}")
        slow = spec["ready_after"] >= 2
        run_miss = [pid for pid in ready_pods if "running" not in sq[pid]]
        rows.add(rnd, obs, "running before ready (ready_after >= 2)" if slow else "running before ready (ready_after < 2)",
                 (not run_miss) if (slow and obs in RAW) else None,
                 f"{len(ready_pods)} ready pods, {len(run_miss)} without running")
        stop_mode = bool(spec.get("stop")) and "stop" in named
        if term is None or term >= 2:
            need = [pid for pid in ready_pods if not (set(sq[pid]) & set(TERMINAL_HINT))]
            rows.add(rnd, obs, "draining (or stopped) after ready (term >= 2)", (not need) if obs in RAW else None,
                     f"{len(ready_pods)} ready pods, {len(need)} without")
        if stop_mode:
            pods_stop = [pid for pid in ready_pods if "stopped" in sq[pid]]
            rows.add(rnd, obs, "stop: pods read stopped", None, f"{len(pods_stop)} of {len(ready_pods)} ready pods saw stopped; "
                     f"draining seen on {sum(1 for pid in ready_pods if 'draining' in sq[pid])}")
        if obs in RAW:
            for pid, p in ready_pods.items():
                d = drain_listing(p)
                if d is None:
                    if set(sq[pid]) & set(TERMINAL_HINT):
                        rows.add(rnd, obs, "drain listing", False, f"{pid} still listed at the end")
                    continue
                lo, hi = ((29.0, 40.0) if term is None else (term - 0.5, 5 + term + 10))
                rows.add(rnd, obs, "drain listing within bounds", lo <= d <= hi, f"{pid} {d:.1f} s (bounds {lo}..{hi})")
    # the leader's reading of the end of the round
    settled = named.get("settled", {})
    rows.add(rnd, "leader", "converged to its scale", bool(settled.get("ok")), f"target {settled.get('target')}, rows {settled.get('rows')}")
    start = named.get("scale0") or named.get("stop")
    emptied = named.get("emptied")
    if start and emptied:
        dt = emptied["t"] - start["t"]
        hi = 40.0 if term is None else 5 + term + 10
        rows.add(rnd, "leader", "list empty after scale 0/stop", bool(emptied.get("ok")) and dt <= hi, f"{dt:.1f} s (bound {hi})")


def job_round(rows, rnd, spec, ev, tls):
    jid = spec["id"] + "j"
    run = [e for e in ev if e["e"] == "run"]
    done = [e for e in ev if e["e"] == "run_done"]
    rows.add(rnd, "leader", "run finished", bool(done) and done[0].get("state") in ("succeeded",), f"run {run and run[0].get('run')}: {done and done[0].get('state')}")
    for obs in RAW:
        tl = {pid: p for pid, p in tls[obs].items() if p["slot"] == jid}
        sq = general(rows, rnd + "/job", obs, tl)
        rows.add(rnd + "/job", obs, "run pod listed", len(tl) >= 1, f"{len(tl)} pod ids {[ '>'.join(s) for s in sq.values()]}")
        never = [pid for pid, p in tl.items() if any(s[2] == "ready" or s[3] for s in p["steps"])]
        rows.add(rnd + "/job", obs, "run pod never ready", not never, never)
        extra = [pid for pid, s in sq.items() if set(s) - JOB_STATES]
        rows.add(rnd + "/job", obs, "run pod states", not extra, extra)
        if spec["run_for"] >= 3:
            miss = [pid for pid, s in sq.items() if "running" not in s]
            rows.add(rnd + "/job", obs, "run pod shows running (run_for >= 3)", not miss, f"{len(tl)} pods, {len(miss)} without running")


def canon_round(rows, rnd, spec, ev, tls):
    for obs in ALL:
        tl = tls[obs]
        sq = seqs(tl)
        states = set().union(*sq.values()) if sq else set()
        for want in ("pulling", "running", "draining"):
            ok = want in states
            rows.add(rnd, obs, f"{want} observed at least once", ok if obs in RAW else (ok or None), f"states seen {sorted(states)}")
        placed = real_pods(tl)
        rows.add(rnd, obs, "three pods placed", len(placed) == 3, f"{len(placed)} placed pod ids")
        for pid, p in placed.items():
            steps = p["steps"]
            r0 = next((s[0] for s in steps if s[2] == "running"), None)
            y0 = next((s[0] for s in steps if s[2] == "ready"), None)
            if obs in RAW and r0 is not None and y0 is not None:
                rows.add(rnd, obs, "running lasts 9..25 s (health after 10 s)", 9.0 <= y0 - r0 <= 25.0, f"{pid} {y0 - r0:.1f} s")
            elif obs in RAW:
                rows.add(rnd, obs, "running lasts 9..25 s (health after 10 s)", False, f"{pid} running at {r0}, ready at {y0}")


def fail_round(rows, rnd, spec, ev, tls):
    keyword, before = FAIL_ROUNDS[rnd]
    for obs in ALL:
        tl = tls[obs]
        sq = general(rows, rnd, obs, tl, until_failed=True)
        placed = real_pods(tl)
        failed = {pid: p for pid, p in placed.items() if "failed" in sq[pid]}
        rows.add(rnd, obs, "failed observed", bool(failed) if obs in RAW else (bool(failed) or None), f"{len(failed)} of {len(placed)} placed pods; sequences "
                 + "; ".join(">".join(sq[pid]) for pid in failed)[:200])
        msgs = [m for p in failed.values() for m in p["messages"]]
        rows.add(rnd, obs, f"reason names '{keyword}'", any(keyword in m.lower() for m in msgs) if obs in RAW else None, msgs[:2])
        rows.add(rnd, obs, f"{before} seen before failed", all(before in sq[pid][:sq[pid].index('failed')] for pid in failed) if failed and obs in RAW else None,
                 "; ".join(">".join(sq[pid]) for pid in failed)[:200])
        after = sorted({s for pid in failed for s in judge.sequence(tl[pid]["steps"])[judge.sequence(tl[pid]["steps"]).index("failed") + 1:]})
        rows.add(rnd, obs, "states after the first failed", None, after)


def f1_round(rows, rnd, ev):
    named = {e["e"]: e for e in ev}
    ref = named.get("deploy_refused")
    rows.add(rnd, "client", "deploy of a missing tag is refused", bool(ref) and "ValidationError" in ref.get("type", ""),
             ref and f"{ref.get('type')}: {ref.get('text')}")
    rows.add(rnd, "client", "refusal names the image", bool(ref) and "image" in ref.get("text", ""), ref and ref.get("field"))
    aft = named.get("after", {})
    rows.add(rnd, "client", "no app and no pods left", aft.get("app_http") == 404 and aft.get("pods_http") == 404 and "c40f1" not in aft.get("apps", []), aft)


def unknown_round(rows, rnd, spec, ev, tls):
    named = {e["e"]: e for e in ev}
    for obs in ALL:
        tl = tls[obs]
        sq = general(rows, rnd, obs, tl)
        unk = {pid: p for pid, p in tl.items() if "unknown" in sq[pid]}
        rows.add(rnd, obs, "unknown observed", bool(unk) if obs in RAW else (bool(unk) or None), f"{len(unk)} pod ids; sequences " + "; ".join(">".join(sq[pid]) for pid in unk)[:200])
        faults = []
        for pid, p in unk.items():
            for s in p["steps"]:
                if s[2] == "unknown" and s[3]:
                    faults.append(pid)
        rows.add(rnd, obs, "unknown is never ready", not faults, faults)
        msgs = sorted({m for p in unk.values() for m in p["messages"]})
        rows.add(rnd, obs, "unknown message names the machine", all("is unreachable" in m for m in msgs) and bool(msgs) if obs in RAW else None, msgs)
        for pid, p in unk.items():
            steps = p["steps"]
            i = next(i for i, s in enumerate(steps) if s[2] == "unknown")
            before = steps[i - 1][2] if i else None
            back = [s[2] for s in steps[i + 1:]]
            rows.add(rnd, obs, "pod before and after unknown", None,
                     f"{pid}: before {before}; after {back}; unknown for {steps[i][1] - steps[i][0]:.1f} s; gone at {p['gone']}")
    ra = named.get("ready_again", {})
    rows.add(rnd, "leader", "four ready pods after the resume", bool(ra.get("ok")), ra.get("rows"))
    t_pause, t_res = named.get("pause", {}).get("t"), named.get("resume", {}).get("t")
    first_unknown = None
    for r in tls["leader"].values():
        for s in r["steps"]:
            if s[2] == "unknown" and (first_unknown is None or s[0] < first_unknown):
                first_unknown = s[0]
    rows.add(rnd, "leader", "seconds from pause to the first unknown", None, None if first_unknown is None or t_pause is None else round(first_unknown - t_pause, 1))
    rows.add(rnd, "leader", "paused seconds", None, None if t_pause is None or t_res is None else round(t_res - t_pause, 1))


def polling(rows, meta):
    for key, st in sorted(meta.get("observer_stats", {}).items()):
        obs = key.split("/")[0]
        if obs in RAW:
            ok = st["gap_p50"] is not None and st["gap_p50"] <= 0.30
            rows.add("polling", key, "median gap <= 0.30 s", ok, st)
        else:
            rows.add("polling", key, "cli polls", None, st)


def main(out):
    lines = judge.read_log(os.path.join(out, "polls.jsonl.gz"))
    rounds = [json.loads(x) for x in open(os.path.join(out, "rounds.jsonl")) if x.strip()]
    meta = json.load(open(os.path.join(out, "meta.json")))
    rows = Rows()
    for r in rounds:
        spec, ev, kind = r["spec"], r["events"], r["kind"]
        rnd = spec["id"] if kind in ("seed", "canon", "ignore") else kind
        if kind == "seed":
            rnd = f"seed{spec['seed']:02d}"
        if r["error"]:
            rows.add(rnd, "harness", "round ran without error", False, r["error"][-200:])
        for e in ev:
            if e["e"] in ("timeout", "remove_failed", "job_remove_failed"):
                rows.add(rnd, "harness", e["e"], False, {k: v for k, v in e.items() if k != "e"})
        if kind == "f1":
            f1_round(rows, rnd, ev)
            continue
        tls = {o: judge.timelines(lines, o, spec["id"]) for o in ALL}
        mls = {o: judge.timelines(lines, o, "machines") for o in RAW}
        if kind in ("seed", "canon", "ignore"):
            app_round(rows, rnd, spec, ev, tls)
            if kind == "canon":
                canon_round(rows, rnd, spec, ev, tls)
            if spec.get("job"):
                job_round(rows, rnd, spec, ev, {**mls, "cli": {}})
        elif kind in FAIL_ROUNDS:
            fail_round(rows, kind, spec, ev, tls)
        elif kind == "unknown":
            unknown_round(rows, rnd, spec, ev, tls)
    polling(rows, meta)
    with open(os.path.join(out, "checks.tsv"), "w") as f:
        f.write("round\tobserver\tcheck\tverdict\tdetail\n")
        for r in rows.rows:
            f.write("\t".join(x.replace("\t", " ").replace("\n", " ") for x in r) + "\n")
    by = collections.Counter((r[2].split(" (")[0], r[3]) for r in rows.rows)
    names = sorted({k[0] for k in by})
    lines_out = [f"rounds judged: {len(rounds)} ({collections.Counter(r['kind'] for r in rounds)})",
                 f"seeds run: {len([r for r in rounds if r['kind'] == 'seed'])}"]
    for n in names:
        ok, bad, info = by.get((n, "ok"), 0), by.get((n, "FAIL"), 0), by.get((n, "info"), 0)
        lines_out.append(f"{n}: ok {ok}, FAIL {bad}, info {info}")
    fails = [r for r in rows.rows if r[3] == "FAIL"]
    lines_out.append(f"required checks failed: {len(fails)} of {sum(1 for r in rows.rows if r[3] != 'info')}")
    lines_out += ["FAIL " + " | ".join(r[:3]) + " | " + r[4][:160] for r in fails[:60]]
    text = "\n".join(lines_out)
    open(os.path.join(out, "summary.txt"), "w").write(text + "\n")
    print(text)
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
