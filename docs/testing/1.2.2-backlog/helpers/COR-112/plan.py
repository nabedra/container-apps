"""COR-112: the seeded plan of one seed. Same file is used by the host script and the driver.

Every choice of a seed comes from random.Random(seed), drawn in the order written here, so a seed
can be run again and gives the same plan. The plan is written into the raw data.
"""
import random

SEEDS = list(range(1, 21))
CASES = ["ok", "busy", "dead"]            # receiver answers 200, answers 503, nothing listens
CONTROLLERS = ["m1", "m2", "m4"]
FILTERS = [["app.*"], ["app.created", "app.deleted"], ["app.*", "pod.*"]]


def plan(seed):
    rng = random.Random(seed)
    filt = rng.choice(FILTERS)                       # the webhook's event filter
    pre = rng.randint(0, 2)                          # real events made (and delivered to the 200 webhook) before the baseline
    order = rng.sample(CASES, 3)                     # order of the three tests of this seed
    controller = {c: rng.choice(CONTROLLERS) for c in order}   # which controller receives each test call
    jitter = {c: round(rng.uniform(0.0, 0.4), 3) for c in order}   # seconds slept before each call
    start = round(rng.uniform(0.0, 1.0), 3)          # seconds after the common start
    return {"seed": seed, "events": filt, "pre": pre, "order": order, "controller": controller,
            "jitter": jitter, "start": start}


def wid(seed, case):
    return f"cor112-s{seed:02d}-{case}"


def matches(filters, etype):
    return any(f == etype or (f.endswith(".*") and etype.startswith(f[:-1])) for f in filters)
