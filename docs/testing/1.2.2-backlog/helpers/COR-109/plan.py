#!/usr/bin/env python3
"""COR-109: the seeded plan of one seed. The host script, the driver and the receiver share this file.

Every choice of a seed comes from random.Random(seed), drawn in the order written here, so a seed can be run
again and gives the same plan. The plan is written into the raw data. The receiver's delays come from
random.Random(f"{seed}:{n}") for the n-th request (from 0) that reaches the path of that seed.
"""
import random

SEEDS = list(range(1, 21))
CONTROLLERS = ["m1", "m2", "m4"]
# The ten event types one app makes without any extra machinery: a pod is placed, started, ready, drained and
# stopped, and the app is created, ready, updated, stopped and deleted.
TYPES = ["app.created", "app.updated", "app.ready", "app.stopped", "app.deleted",
         "pod.scheduled", "pod.started", "pod.ready", "pod.draining", "pod.stopped"]
TARGET_EVENTS = 500          # the record: 500 events
SUBSCRIBED = 4               # the record: a webhook subscribed to 4 of the 10 types
DELAY_MAX_S = 0.1            # the receiver answers 200 after a seeded 0 to 100 ms (the record: within 1 s)
CYCLE_EVENTS = 21            # events one full app cycle makes (measured: 21)


def plan(seed):
    rng = random.Random(seed)
    types = sorted(rng.sample(TYPES, SUBSCRIBED))        # the 4 subscribed types
    workers = rng.randint(8, 14)                         # apps made and changed at the same time
    entry = [rng.choice(CONTROLLERS) for _ in range(workers)]   # the controller each worker's calls enter at
    start = [round(rng.uniform(0.0, 0.8), 3) for _ in range(workers)]   # a worker's delay before its first call
    variant = [rng.choice(["update-first", "stop-first"]) for _ in range(workers)]   # the order of its changes
    pause = [round(rng.uniform(0.0, 0.4), 3) for _ in range(workers)]   # a worker's pause between its calls
    hook_entry = rng.choice(CONTROLLERS)                 # the controller that takes the webhook's deploy
    return {"seed": seed, "events": types, "workers": workers, "entry": entry, "start": start,
            "variant": variant, "pause": pause, "hook_entry": hook_entry}


def wid(seed):
    return f"c109-s{seed:02d}"


def delay_s(seed, n):
    return random.Random(f"{seed}:{n}").uniform(0.0, DELAY_MAX_S)
