#!/usr/bin/env python3
"""COR-111: the seeded plan of one seed. The host script and the driver import this one file.

Every choice of a seed comes from random.Random(seed), drawn in the order written here, so a seed can be run
again and gives the same plan. The plan is written into the raw data.

A seed has two runs on its own webhook: `err` (the receiver answers 500 to the first 5 attempts of the first
event the webhook gets, then 200 to everything) and `refuse` (nothing listens on the seed's port for the first
5 attempts of that event, then the receiver listens and answers 200 to everything).
"""
import os
import random

ALL_SEEDS = list(range(1, 21))
SEEDS = [int(x) for x in os.environ["COR111_SEEDS"].split(",")] if os.environ.get("COR111_SEEDS") else ALL_SEEDS
MODES = ["err", "refuse"]
CONTROLLERS = ["m1", "m2", "m4"]
FILTERS = [["app.*"], ["app.created", "app.deleted"], ["app.*", "pod.*"]]
REFUSE_PORT_BASE = 9700          # the refuse run of seed N uses port 9700 + N
ERR_PORT = 9500                  # one HTTPS server for the err runs; the path says the seed


def plan(seed):
    rng = random.Random(seed)
    filt = rng.choice(FILTERS)                                   # the webhook's event filter (same in both runs)
    apps = rng.randint(1, 3)                                     # apps made after the first: each is a deploy and a remove
    controller = rng.choice(CONTROLLERS)                         # the controller that takes this seed's deploys and removes
    start = round(rng.uniform(0.0, 1.0), 3)                      # seconds after the common start of the seed threads
    gaps = [round(rng.uniform(0.3, 2.0), 3) for _ in range(2 * apps)]   # seconds slept between the seed's calls
    return {"seed": seed, "events": filt, "apps": apps, "controller": controller, "start": start, "gaps": gaps}


def wid(seed, mode):
    return f"cor111-s{seed:02d}-{mode}"


def url(client_ip, seed, mode):
    if mode == "err":
        return f"https://{client_ip}:{ERR_PORT}/s{seed:02d}/err"
    return f"https://{client_ip}:{REFUSE_PORT_BASE + seed}/s{seed:02d}/refuse"


def matches(filters, etype):
    return any(f == etype or (f.endswith(".*") and etype.startswith(f[:-1])) for f in filters)
