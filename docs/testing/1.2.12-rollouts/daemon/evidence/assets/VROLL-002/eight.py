"""Why version fl5 was stopped in (8), from what the pods wrote down. The rule is the one in
daemon/src/ingress/trial.rs of 1.2.12.

eight.jsonl.gz has each answer of the versions fl1 to fl5 in order: [ingress machine, time in s, version, status,
second try]. Time 0 is the first answer. A GET that broke at a new version is sent once more, to the version
before. It is left out here.

Corrected on 2026-12-30: this said that the program does not count that second try. It does, as an answer of the
version before, unless the rollout has steps. With them fl4 had 83 of 1,022 on machine 1 instead of 78 of 963, and fl5
is stopped as well. ../VROLL-002-1.3.0/replay.sh runs the program's own code with them.

    python3 eight.py [trials]
"""
import gzip
import json
import math
import random
import sys
from pathlib import Path

rows = [json.loads(x) for x in gzip.open(Path(__file__).with_name("eight.jsonl.gz"), "rt")]
LOG = [0.0]
for i in range(1, 9000):
    LOG.append(LOG[-1] + math.log(i))


def chance(asked, broken, share):
    """That `broken` or more of `asked` break when each does with `share`."""
    if broken <= asked * share:
        return 1.0
    return sum(math.exp(LOG[asked] - LOG[i] - LOG[asked - i] + i * math.log(share) + (asked - i) * math.log1p(-share))
               for i in range(broken, asked + 1))


def least(new, share):
    """The least chance that the rule sees: after each broken request, for all of them and for the last 2 s."""
    low, broken = (1.0, ""), 0
    for i, (at, bad) in enumerate(new, 1):
        broken += bad
        if bad:
            last = [b for t, b in new[max(0, i - 130):i] if int(at * 10) - int(t * 10) < 20]
            low = min([low] + [(chance(n, b, share), f"{b} of {n}") for n, b in ((i, broken), (len(last), sum(last))) if b >= 3])
    return low


for g in (1, 2):
    mine = [r for r in rows if r[0] == g and not r[4]]
    new = [(t, s == 500) for _, t, v, s, _ in mine if v == "fl5"]
    print(f"machine {g}: fl5 {sum(b for _, b in new)} of {len(new)} broke in {new[-1][0] - new[0][0]:.1f} s")
    minute = [(v, s == 500) for _, t, v, s, _ in mine if v != "fl5" and new[0][0] - 60 <= t < new[-1][0]]
    for what, old in (("fl4 alone", [b for v, b in minute if v == "fl4"]), ("all versions of the minute before", [b for _, b in minute])):
        share = sum(old) / len(old)
        low, seen = least(new, share)
        print(f"  against {what}, {sum(old)} of {len(old)} = {share:.4f}: least chance {low:.1e} at {seen}{', STOPPED' if low < 1e-5 else ''}")
random.seed(1)
trials = int(sys.argv[1]) if len(sys.argv) > 1 else 20000
for known in (1000, 3700):
    stopped = 0
    for _ in range(trials):
        before = sum(random.random() < 0.1 for _ in range(known)) / known
        stopped += least([(i / 50, random.random() < 0.1) for i in range(500)], before)[0] < 1e-5
    print(f"old share from {known} answers: {stopped} of {trials} good trials at one machine are stopped, "
          f"one or more in 20 deploys at two machines: {1 - (1 - stopped / trials) ** 40:.1%}")
