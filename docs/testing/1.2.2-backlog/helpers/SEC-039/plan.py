"""SEC-039: the seeded plan. Same file is used by the host script, the driver, the receiver and the check.

Every choice comes from random.Random(seed), drawn in the order written here, so a seed can be run again
and gives the same plan. The plan is written into the raw data (plan.json).
"""
import random

SEED = 20261221
TOTAL = 200                      # events delivered
REDELIVERED = 20                 # events answered 500 once, then 200
CONTROLLERS = ["m1", "m2", "m4"]
KEY = "sec039-test-signing-key"  # plain test value, not a secret: it lets the committed capture be verified again
OTHER_KEY = "sec039-another-test-key"
SECRET_ID = "sec039-key"
APP = "sec039-app"
PORT = 9443


def plan(seed=SEED):
    rng = random.Random(seed)
    forced = sorted(rng.sample(range(TOTAL), REDELIVERED))        # 0-based rank, in delivery order, answered 500 once
    calls = [{"i": i + 1, "controller": rng.choice(CONTROLLERS), "sleep": round(rng.uniform(0.0, 0.03), 4)}
             for i in range(TOTAL)]
    return {"seed": seed, "total": TOTAL, "forced_ranks": forced, "calls": calls}
