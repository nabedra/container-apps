#!/usr/bin/env python3
"""Sentence (3): what `wg show` prints on each machine against what the cluster's state holds.

  compare.py DIR

DIR holds, per machine mN: mN.state.json (the rows of machine + machine_overlay read from that
controller's state.db), mN.endpoints, mN.allowed-ips, mN.public-key (of `wg show nca-wg`),
mN.ip (the machine container's address) and machines.json (`nca --json machines`).
Prints one line per comparison and `EQUAL` or `DIFFERENT`; exit 0 only for EQUAL.
"""
import json
import os
import sys


def main():
    root = sys.argv[1]
    machines = ["m1", "m2", "m3"]

    def text(name):
        with open(os.path.join(root, name)) as f:
            return f.read()

    states = {m: json.loads(text(f"{m}.state.json") or "[]") for m in machines}
    good = True

    def check(what, ok, detail):
        nonlocal good
        good = good and ok
        print(f"{'ok  ' if ok else 'DIFF'} {what}: {detail}")

    check("the three controllers hold the same rows",
          states["m1"] == states["m2"] == states["m3"] and len(states["m1"]) == 3,
          f"{[len(states[m]) for m in machines]} rows")
    listed = {i["id"]: i["address"] for i in json.loads(text("machines.json"))["items"]}
    rows = {}
    for row in states["m1"]:
        ip = row["advertise"].rsplit(":", 1)[0]
        name = next((m for m in machines if text(f"{m}.ip").strip() == ip), None)
        check(f"state row {row['id']} is a machine of the cluster", name is not None, f"advertise {row['advertise']}")
        check(f"`nca machines` gives the same address for {row['id']}", listed.get(row["id"]) == row["advertise"],
              f"{listed.get(row['id'])}")
        if name:
            rows[name] = row
    check("one row per machine", sorted(rows) == machines, f"{sorted(rows)}")
    if sorted(rows) != machines:
        print("DIFFERENT")
        return 1

    def pairs(name):
        out = {}
        for line in text(name).splitlines():
            if "\t" in line:
                key, value = line.split("\t", 1)
                out[key] = value.strip()
        return out

    for me in machines:
        public = text(f"{me}.public-key").strip()
        check(f"{me} wg public key is the state's", public == rows[me]["public_key"], public)
        endpoints, allowed = pairs(f"{me}.endpoints"), pairs(f"{me}.allowed-ips")
        others = [rows[o] for o in machines if o != me]
        want = {r["public_key"] for r in others}
        check(f"{me} peers", set(endpoints) == want and set(allowed) == want,
              f"wg {sorted(set(endpoints) | set(allowed))} state {sorted(want)}")
        for other in machines:
            if other == me:
                continue
            row = rows[other]
            key = row["public_key"]
            endpoint = f"{row['advertise'].rsplit(':', 1)[0]}:{row['port']}"
            check(f"{me} -> {other} endpoint", endpoints.get(key) == endpoint,
                  f"wg {endpoints.get(key)} state {endpoint}")
            check(f"{me} -> {other} allowed ips", allowed.get(key) == row["block"],
                  f"wg {allowed.get(key)} state {row['block']}")
    print("EQUAL" if good else "DIFFERENT")
    return 0 if good else 1


if __name__ == "__main__":
    sys.exit(main())
