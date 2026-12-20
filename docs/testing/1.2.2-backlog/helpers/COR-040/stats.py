#!/usr/bin/env python3
"""Numbers for the note, from a COR-040 run directory: ``python3 stats.py OUT_DIR`` (also written to OUT_DIR/stats.txt)."""
import collections
import json
import os
import statistics
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import judge  # noqa: E402

ALL = ("leader", "follower", "cli")


def q(xs):
    xs = sorted(xs)
    if not xs:
        return "none"
    return f"n={len(xs)} min={xs[0]:.1f} median={statistics.median(xs):.1f} max={xs[-1]:.1f}"


def main(out):
    lines = judge.read_log(os.path.join(out, "polls.jsonl.gz"))
    rounds = [json.loads(x) for x in open(os.path.join(out, "rounds.jsonl")) if x.strip()]
    meta = json.load(open(os.path.join(out, "meta.json")))
    P = []
    p = P.append
    p(f"rounds {dict(collections.Counter(r['kind'] for r in rounds))}")
    seeds = [r for r in rounds if r["kind"] == "seed"]
    sp = [r["spec"] for r in seeds]
    p(f"seeds run {len(seeds)}: cached {sum(1 for s in sp if s['cached'])}, absent {sum(1 for s in sp if not s['cached'])}, "
      f"job {sum(1 for s in sp if s['job'])}, shrink {sum(1 for s in sp if s['shrink'])}, stop {sum(1 for s in sp if s['stop'])}; "
      f"pods per app {dict(sorted(collections.Counter(s['n'] for s in sp).items()))}; ready_after {dict(sorted(collections.Counter(s['ready_after'] for s in sp).items()))}; "
      f"term {dict(sorted(collections.Counter(s['term'] for s in sp).items()))}")
    p(f"load: start {meta.get('load_at_start')} end {meta.get('load_at_end')}; phase A {meta.get('phase_A_s')} s, phase B {meta.get('phase_B_s')} s")
    # state of the pods when the scale-down was sent
    sc = [(r["spec"]["seed"], [e for e in r["events"] if e["e"] == "scale"][0]) for r in seeds if any(e["e"] == "scale" for e in r["events"])]
    p("scale-down while pods start: the leader's list at the call (state counts): " + "; ".join(
        f"seed{sd} to {e['to']}: {dict(collections.Counter(e['rows']))}" for sd, e in sc))
    p(f"rounds with a harness timeout or exception: {[r['spec']['id'] for r in rounds if r['error'] or any(e['e'] in ('timeout', 'remove_failed') for e in r['events'])]}")
    # per observer
    for obs in ALL:
        pods, trans, seen, readings = 0, collections.Counter(), collections.Counter(), 0
        subs = {r["spec"]["id"] for r in rounds if r["kind"] != "f1"}
        for sub in subs:
            tl = judge.timelines(lines, obs, sub)
            readings += sum(rec["n"] for rec in lines if rec["o"] == obs and rec["a"] == sub)
            for pid, pod in tl.items():
                sq = judge.sequence(pod["steps"])
                pods += 1
                for s in set(sq):
                    seen[s] += 1
                for a, b in zip(sq, sq[1:]):
                    trans[f"{a}>{b}"] += 1
        p(f"observer {obs}: {readings} polls with an answer, {pods} pod ids; pods that showed each state {dict(seen)}")
        p(f"  steps between consecutive states {dict(sorted(trans.items(), key=lambda kv: -kv[1]))}")
    # job pods
    for obs in ("leader", "follower"):
        tl = judge.timelines(lines, obs, "machines")
        seqs = collections.Counter(">".join(judge.sequence(pod["steps"])) for pod in tl.values() if pod["slot"].startswith("c40s"))
        p(f"observer {obs}: pods of job runs (machine lists) {sum(seqs.values())}: {dict(seqs)}")
    # durations (leader and follower)
    for obs in ("leader", "follower"):
        pull, run, drain_by_term = [], [], collections.defaultdict(list)
        for r in rounds:
            if r["kind"] not in ("seed", "canon", "ignore"):
                continue
            sp0 = r["spec"]
            tl = judge.timelines(lines, obs, sp0["id"])
            for pid, pod in tl.items():
                st = pod["steps"]
                for i, s in enumerate(st):
                    end = st[i + 1][0] if i + 1 < len(st) else pod["gone"]
                    if end is None:
                        continue
                    if s[2] == "pulling":
                        pull.append(end - s[0])
                    if s[2] == "running" and i + 1 < len(st) and st[i + 1][2] == "ready":
                        run.append((sp0["ready_after"], end - s[0]))
                    if s[2] in ("draining", "stopped") and any(x[2] == "ready" for x in st):
                        drain_by_term[str(sp0["term"])].append(end - s[0])
        p(f"{obs}: seconds in pulling {q(pull)}")
        p(f"{obs}: seconds in running before ready, by ready_after: " + "; ".join(
            f"{k}: {q([d for ra, d in run if ra == k])}" for k in sorted({ra for ra, _ in run})))
        p(f"{obs}: seconds listed as draining/stopped (pods that had been ready), by stop time: " + "; ".join(
            f"{k}: {q(v)}" for k, v in sorted(drain_by_term.items())))
    # the named rounds
    for r in rounds:
        if r["kind"] in ("canon", "ignore", "fpull", "fstart", "fcrash", "unknown"):
            for obs in ALL:
                tl = judge.timelines(lines, obs, r["spec"]["id"])
                for pid, pod in tl.items():
                    if not pod["machine"]:
                        continue
                    p(f"{r['kind']} {obs} {pid} machine {pod['machine'][-1:]}: " + " ".join(f"{s[2]}@{s[0]:.1f}" for s in pod["steps"]) + f" gone@{pod['gone']}")
    for r in rounds:
        if r["kind"] in ("canon", "ignore", "unknown", "f1", "fpull", "fstart", "fcrash"):
            p(f"events of {r['kind']}: " + json.dumps(r["events"])[:1800])
    # raw observers against each other
    same = diff = only = 0
    for r in rounds:
        if r["kind"] == "f1":
            continue
        a = judge.timelines(lines, "leader", r["spec"]["id"])
        b = judge.timelines(lines, "follower", r["spec"]["id"])
        for pid in set(a) | set(b):
            if pid in a and pid in b:
                if judge.sequence(a[pid]["steps"]) == judge.sequence(b[pid]["steps"]):
                    same += 1
                else:
                    diff += 1
            else:
                only += 1
    p(f"leader and follower: {same} pod ids with the same sequence, {diff} with another sequence (a state shorter than a poll seen by one only), {only} listed by one only")
    for key, st in sorted(meta.get("observer_stats", {}).items()):
        pass
    raw = [v for k, v in meta["observer_stats"].items() if k.split("/")[0] in ("leader", "follower") and v["polls"]]
    p(f"raw pollers: {len(raw)}; polls {sum(v['polls'] for v in raw)}; median of their medians {statistics.median(v['gap_p50'] for v in raw):.3f} s; "
      f"largest gap {max(v['gap_max'] for v in raw):.3f} s; gaps over 0.5 s {sum(v['gaps_over_0.5'] for v in raw)}; errors {sum(v['errors'] for v in raw)}")
    cli = [v for k, v in meta["observer_stats"].items() if k.startswith("cli/")]
    p(f"cli pollers: {len(cli)}; polls with an answer {sum(v['polls'] for v in cli)}; median of medians {statistics.median(v['gap_p50'] for v in cli if v['gap_p50'] is not None):.2f} s; errors (exit not 0, app absent) {sum(v['errors'] for v in cli)}")
    text = "\n".join(P)
    open(os.path.join(out, "stats.txt"), "w").write(text + "\n")
    print(text)


if __name__ == "__main__":
    main(sys.argv[1])
