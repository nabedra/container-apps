#!/usr/bin/env python3
"""SEC-012: the host's own stalls, noted by a process that does nothing but watch its own clock.

    stall.py --out FILE

Sleeps 0.1 s at a time. A wake-up more than 0.2 s after the one before is a gap: one line in FILE and on
stdout, with the time of day. Every 10 s one line in FILE with the longest gap of the period and the CPU
time the hypervisor took away (`steal` of /proc/stat). It runs until it is killed.
"""
import argparse
import json
import time


def steal():
    with open("/proc/stat") as f:
        return int(f.readline().split()[8])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    with open(a.out, "a") as out:
        def note(**data):
            line = json.dumps(data, sort_keys=True)
            out.write(line + "\n")
            out.flush()
            return line

        last = period = time.monotonic()
        worst, stolen = 0.0, steal()
        while True:
            time.sleep(0.1)
            now = time.monotonic()
            gap = now - last
            last = now
            worst = max(worst, gap)
            if gap > 0.2:
                print("HOSTSTALL " + note(kind="gap", gap=round(gap, 3), utc=round(time.time(), 2)), flush=True)
            if now - period >= 10:
                s = steal()
                note(kind="period", max_gap=round(worst, 3), utc=round(time.time(), 2), steal_ticks=s - stolen)
                period, worst, stolen = now, 0.0, s


main()
