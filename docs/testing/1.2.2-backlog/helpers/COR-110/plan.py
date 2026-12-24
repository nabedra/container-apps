#!/usr/bin/env python3
"""COR-110: the seeded plan of one seed. The same file is used by the driver (in the client container), by run.py and by check.py.

Every random choice of a seed comes from random.Random(seed), drawn in the order written here, so a seed can be run again and
gives the same plan. Two choices are not random but follow the seed number so that the 20 seeds cover every combination:
the hold mode of U (answer hold or connection gate) and whether U's new filter contains the held event's type, and the hold
mode of D. The plan is written into the raw data.
"""
import random

SEEDS = list(range(1, 21))
TYPES = ["app.created", "app.updated", "app.deleted"]      # the exact names an app with scale=0 produces
CONTROLLERS = ["m1", "m2", "m4"]
IN_FLIGHT = 5                                               # seeds running at the same time
CASES = ["a", "b", "u", "d"]


def wid(seed, case):
    return f"c110-s{seed:02d}-{case}"


def prefix(seed):
    return f"c110-s{seed:02d}-"


def port(seed, case, route):
    """Listener port of one (seed, case, route); route 1 = R1 (before the change), 2 = R2 (after it)."""
    return 10000 + seed * 10 + CASES.index(case) * 2 + (route - 1)


def plan(seed):
    rng = random.Random(seed)

    def subset():
        return sorted(rng.sample(TYPES, rng.randint(1, 3)))

    fa = subset()
    fb1 = subset()
    fb2 = subset()
    while fb2 == fb1:
        fb2 = subset()
    fu1 = subset()
    fd1 = subset()
    fd2 = subset()
    ctrl = {k: rng.choice(CONTROLLERS) for k in ("deploy", "edit", "remove", "recreate", "produce", "observe")}
    return {"seed": seed, "fa": fa, "fb1": fb1, "fb2": fb2, "fu1": fu1, "fd1": fd1, "fd2": fd2,
            "u_mode": "answer" if seed % 2 else "gate", "u_new_matches": (seed // 2) % 2 == 0,
            "d_mode": "gate" if (seed // 4) % 2 else "answer",
            "ctrl": ctrl, "start": round(rng.uniform(0.0, 2.0), 3)}


def fu2(seed, held_type):
    """U's new filter, chosen once the held event's type is known: contains it, or not, as the plan says."""
    rng = random.Random(seed * 1000 + 7)
    others = [t for t in TYPES if t != held_type]
    if plan(seed)["u_new_matches"]:
        return sorted([held_type] + rng.sample(others, rng.randint(0, 2)))
    return sorted(rng.sample(others, rng.randint(1, 2)))
