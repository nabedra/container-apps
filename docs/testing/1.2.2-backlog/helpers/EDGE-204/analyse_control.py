#!/usr/bin/env python3
"""EDGE-204: which seeds of a race commit a dangling reference that is their own?

    python3 analyse_control.py DIR        # DIR holds races.tsv of a run; writes DIR/races-own-dangling.txt

On the control build the sections before the races (the refusals, which that build accepts) leave dangling references of their own in the
cluster, so the per-seed expectation "no dangling reference" fails in every seed. This reads ``races.tsv`` and keeps, for each seed, only
the dangling references that name that race's own resources (``e204r1...`` for race 1, ``e204r2...`` for race 2), in the API and in the
stored state of each controller, and counts the baseline (references that were already there) apart.
"""

import ast
import collections
import csv
import sys
from pathlib import Path

d = Path(sys.argv[1])
rows = list(csv.DictReader(open(d / "races.tsv", encoding="utf-8"), delimiter="\t"))
out = []
total_own = 0
for race, prefix in (("race1", "e204r1"), ("race2", "e204r2")):
    r = [x for x in rows if x["race"] == race]
    out.append(f"{race}: {len(r)} seeds, answers (remove, deploy, winner): {dict(collections.Counter((x['remove_status'], x['deploy_status'], x['winner']) for x in r))}")
    own_seeds = []
    for x in r:
        api = ast.literal_eval(x["dangling_api"])
        stored = ast.literal_eval(x["dangling_stored"])
        mine_api = [e for e in api if prefix in e[0] or prefix in e[2]]
        mine_stored = sorted(m for m, v in stored.items() if any(prefix in e[0] or prefix in e[2] for e in v))
        baseline = len([e for e in api if prefix not in e[0] and prefix not in e[2]])
        out.append(f"  seed {int(x['seed']):2d} attempt {x['attempt']} first {x['first']:6s} remove {x['remove_status']} deploy {x['deploy_status']} "
                   f"overlap {x['overlap_ms']:>6} ms  baseline references {baseline}  own dangling in the API: {mine_api or '-'}  "
                   f"in the stored state of: {','.join(mine_stored) or '-'}")
        if mine_api or mine_stored:
            own_seeds.append(int(x["seed"]))
    out.append(f"  {race}: seeds whose own resources end with a dangling reference: {len(own_seeds)} {own_seeds}")
    total_own += len(own_seeds)
out.append(f"seeds with an own dangling reference, both races: {total_own} of {len([x for x in rows])}")
(d / "races-own-dangling.txt").write_text("\n".join(out) + "\n", encoding="utf-8")
print("\n".join(out))
