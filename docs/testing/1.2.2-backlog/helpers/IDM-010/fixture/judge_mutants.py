#!/usr/bin/env python3
"""Written after the second counted run, changes no judgement: shows that the rule for `apps.pods` can fail. The
control build of the record does not reach it (its `apps.pods` holds), so the raw data of one seed is damaged by
hand and judged again by analyse.py.

    judge_mutants.py SEEDS_TAR      the product run's seeds.tar.xz; exit 0 when the rule holds on the data as it
                                    is and fails on every damaged copy
"""
import copy
import importlib.util
import json
import os
import sys
import tarfile

tar = tarfile.open(sys.argv[1])
here = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("analyse", os.path.join(here, "analyse.py"))
analyse = importlib.util.module_from_spec(spec)
sys.dont_write_bytecode = True
spec.loader.exec_module(analyse)


def judge(d, v):
    ph = d["phases"]
    quiet = [(ph["ready"]["t_done"], ph["failed"]["kill"]["t"]), (ph["failed"]["t_done"], ph["stopped"]["t0"])]
    return analyse.pods_of(d, v, quiet, ph["ready"]["pods"][0][4])


# the first seed and voter that was stopped and showed a ready pod in its first answer afterwards
for name in sorted(tar.getnames()):
    d = json.load(tar.extractfile(name))
    found = [(v, e) for v in analyse.VOTERS for e in judge(d, v)["down"] if e["first_answer"] and e["first_answer"][0] == "ready"]
    if found:
        break
v, stop = found[0]
others = [w for w in analyse.VOTERS if w != v]
after = [i for i, r in enumerate(d["samples"][v]) if r[0] >= stop["t_start"]]
print(f"seed {d['seed']}, {v} stopped, {len(after)} answers after its start")


def change(i, view):
    def damage(x):
        sent, answered, pods = x["samples"][v][i]
        x["samples"][v][i] = [sent, answered, view(pods)]
    return damage


def generation(x):
    for i in after:
        change(i, lambda pods: [p[:4] + [p[4] + 1] for p in pods])(x)


def no_failed(x):
    for w in others:
        x["samples"][w] = [r for r in x["samples"][w] if not (r[2] and r[2][0][2] == "failed")]
    x["samples"][v] = [r for r in x["samples"][v] if not (r[2] and r[2][0][2] == "failed")]


ok = judge(d, v)["ok"]
print("as it is:", "holds" if ok else "FAILS")
for label, damage in [
    ("first answer after the start shows no pod", change(after[0], lambda pods: [])),
    ("another generation after the start", generation),
    ("a failed state once more after the start", change(after[1], lambda pods: [p[:2] + ["failed", False, p[4]] for p in pods])),
    ("no voter ever shows the failed state", no_failed),
]:
    x = copy.deepcopy(d)
    damage(x)
    holds = judge(x, v)["ok"]
    print(f"{label}:", "HOLDS" if holds else "fails")
    ok = ok and not holds
sys.exit(0 if ok else 1)
