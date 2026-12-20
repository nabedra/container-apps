#!/usr/bin/env python3
"""One line per round of a REC-015 run: python3 digest.py OUTDIR  (reads OUTDIR/results.json and OUTDIR/rounds/*/round.json)."""
import json
import os
import sys


def main(out):
    results = json.load(open(os.path.join(out, "results.json")))
    by = {}
    for r in results:
        by.setdefault(r["seed"], []).append(r)
    print("seed mode member pods(before>after) split ops | checks true/total | worst ready s (cache) | released gone s | added worst s | view cursor before>after | load start>end | false checks")
    tot = {"a": [0, 0], "b": [0, 0]}
    for seed in sorted(by):
        rj = os.path.join(out, "rounds", f"seed{seed:03d}", "round.json")
        rd = json.load(open(rj)) if os.path.exists(rj) else {}
        plan = rd.get("plan", {})
        checks = by[seed]
        ok = sum(1 for c in checks if c["ok"])
        cache = next((c for c in checks if c["check"].startswith("CACHE")), {})
        follow = next((c for c in checks if c["check"].startswith("FOLLOW: released instances")), {})
        view = next((c for c in checks if c["check"].startswith("VIEW")), {})
        worst = cache.get("worst_s", cache.get("worst_kept_s"))
        ops = ",".join(o["op"] + ":" + o["app"][-1] for o in plan.get("ops", [])) or "-"
        cursors = f"{follow.get('view_before')}>{follow.get('view_after')}"
        bad = [c["check"][:40] for c in checks if not c["ok"]]
        mode = plan.get("mode", "?")
        if mode in tot:
            tot[mode][0] += 1 if ok == len(checks) else 0
            tot[mode][1] += 1
        print(f"{seed:3d} {mode} {plan.get('member')} {follow.get('end', {}) and sum(len(v) for v in follow['end']['api'].values())} {'S' if rd.get('split') else 'R'} {ops} | {ok}/{len(checks)} | {worst} | {follow.get('released_gone_after_s')} | {follow.get('added_worst_s')} | {cursors} | {rd.get('load_start')}>{rd.get('load_end')} | {bad}")
    print("rounds with every check true: a %d of %d, b %d of %d" % (tot["a"][0], tot["a"][1], tot["b"][0], tot["b"][1]))


if __name__ == "__main__":
    main(sys.argv[1])
