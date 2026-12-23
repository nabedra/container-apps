#!/usr/bin/env python3
"""COR-307: what placements the record's sentences allow. Written from those sentences, not from the scheduler.

machines: names in any order. room[m] = (cpu millicores, memory bytes) left before the app is deployed.
zone[m] = a zone name or None (no zone: the machine is its own failure domain).
largest = (cpu, memory): the largest allocatable of each among the machines, or None to order machines by the
record's sentence alone, which says nothing of two machines of which one has less CPU left and the other less
memory.
"""
from fractions import Fraction


def fits(left, q):
    return left[0] >= q[0] and left[1] >= q[1]


def fuller(a, b):
    """`a` has less remaining CPU and memory than `b` (no more of either, less of one)."""
    return a[0] <= b[0] and a[1] <= b[1] and (a[0] < b[0] or a[1] < b[1])


def share(left, largest):
    """How much is left, for two machines of which neither has less of both. docs/api/v3.md: "the one with the
    least CPU and memory left, whatever the machines' sizes"; the comment on the product's `room`: "CPU and
    memory, each as a share of the `largest` allocatable of the candidates". The two shares are added."""
    return Fraction(left[0], largest[0]) + Fraction(left[1], largest[1])


def choices(machines, room, zone, have, added, q, by_zone=True, pack=True, largest=None):
    """The machines the next pod of the app may go to, after `added` pods of it were placed. `by_zone` and `pack`
    leave a sentence out; analyze.py uses that only to count the placements on which the sentence decided."""
    left = {m: (room[m][0] - added[i] * q[0], room[m][1] - added[i] * q[1]) for i, m in enumerate(machines)}
    count = {m: have.get(m, 0) + added[i] for i, m in enumerate(machines)}
    fit = [m for m in machines if fits(left[m], q)]
    if not fit:
        return []
    # "a machine holding the fewest pods of the same app (different machines first)"
    fewest = min(count[m] for m in fit)
    pool = [m for m in fit if count[m] == fewest]

    # "among those machines ... the zone holding the fewest pods of that app"
    def in_zone(m):
        if zone.get(m) is None:
            return count[m]
        return sum(count[o] for o in machines if zone.get(o) == zone[m])

    if by_zone:
        least = min(in_zone(m) for m in pool)
        pool = [m for m in pool if in_zone(m) == least]
    # "it picks the fullest (the one with the least remaining allocatable room)"
    if not pack:
        return pool
    pool = [m for m in pool if not any(fuller(left[o], left[m]) for o in pool)]
    if largest:
        least = min(share(left[m], largest) for m in pool)
        pool = [m for m in pool if share(left[m], largest) == least]
    return pool


def legal(machines, room, zone, n, q, have=None, **without):
    """Every legal per-machine count of the `n` new pods, as tuples in the order of `machines`. A tuple whose
    sum is below `n` is one where no machine fits any more (the rest stay pending)."""
    have = have or {}
    start = tuple(0 for _ in machines)
    seen, ends, stack = {start}, set(), [start]
    while stack:
        added = stack.pop()
        if sum(added) == n:
            ends.add(added)
            continue
        next_ = choices(machines, room, zone, have, added, q, **without)
        if not next_:
            ends.add(added)
            continue
        for m in next_:
            i = machines.index(m)
            after = added[:i] + (added[i] + 1,) + added[i + 1:]
            if after not in seen:
                seen.add(after)
                stack.append(after)
    return ends


def capacity(room, q):
    """How many pods of size q fit on a machine with `room` left."""
    return max(0, min(room[0] // q[0], room[1] // q[1]))


def self_check():
    """Hand-made cases, so that a broken oracle cannot pass anything."""
    six = ["m1", "m2", "m3", "m4", "m5", "m6"]
    z = {"m1": "a", "m2": "a", "m3": "b", "m4": "b", "m5": "c", "m6": "c"}
    free = {m: (1000, 1000) for m in six}
    for ends in legal(six, free, z, 3, (10, 10)):
        assert sorted(sum(ends[i:i + 2]) for i in (0, 2, 4)) == [1, 1, 1]
    assert legal(six, free, z, 6, (10, 10)) == {(1, 1, 1, 1, 1, 1)}
    four = ["m1", "m2", "m3", "m4"]
    z31 = {"m1": "a", "m2": "a", "m3": "a", "m4": "b"}
    room = {"m1": (100, 100), "m2": (200, 200), "m3": (900, 900), "m4": (950, 950)}
    assert legal(four, room, z31, 2, (10, 10)) == {(1, 0, 0, 1)}
    assert legal(four, room, z31, 4, (10, 10)) == {(1, 1, 1, 1)}
    flat = {m: None for m in four}
    assert legal(four, room, flat, 1, (10, 10)) == {(1, 0, 0, 0)}
    assert legal(four, room, flat, 2, (10, 10)) == {(1, 1, 0, 0)}
    tight = {"m1": (10, 10), "m2": (25, 25), "m3": (0, 0), "m4": (0, 0)}
    assert legal(four, tight, flat, 9, (10, 10)) == {(1, 2, 0, 0)}
    # One machine has less CPU left, the other less memory: without `largest` both may be chosen.
    pair = ["x", "y"]
    none = {"x": None, "y": None}
    apart = {"x": (100, 900), "y": (200, 500)}
    assert legal(pair, apart, none, 1, (10, 10)) == {(1, 0), (0, 1)}
    assert legal(pair, apart, none, 1, (10, 10), largest=(1000, 1000)) == {(0, 1)}
    assert legal(pair, apart, none, 1, (10, 10), largest=(200, 4000)) == {(1, 0)}
    assert legal(pair, apart, none, 1, (10, 10), largest=(1000, 4000)) == {(1, 0), (0, 1)}
    # Strictly less of both wins whatever the sizes.
    assert legal(pair, {"x": (100, 100), "y": (101, 101)}, none, 1, (10, 10), largest=(9000, 9000)) == {(1, 0)}


self_check()
