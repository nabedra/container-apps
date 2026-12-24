#!/usr/bin/env python3
"""COR-307: judge what check.py wrote down. See expectations.md.

    python3 analyze.py OUT_DIR          reads steps.jsonl.gz and meta.json, writes summary.json and
                                        placements-zones.txt.gz, placements-no-zones.txt.gz; exit 1 on a violation
"""
import gzip
import json
import math
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import oracle  # noqa: E402

MIB = 1024 * 1024
ZONES = {
    "z31": {"m1": "a", "m2": "a", "m3": "a", "m4": "b"},
    "z6": {"m1": "a", "m2": "a", "m3": "b", "m4": "b", "m5": "c", "m6": "c"},
}


def judge(row):
    """(names of the sentences the step violates, facts about the step)."""
    ms = sorted(row["room"])
    room = {m: tuple(row["room"][m]) for m in ms}
    zone = row["zone"]
    q = tuple(row["q"])
    n, case = row["n"], row["case"]
    counts = [sum(1 for s in row["slots"].values() if s == m) for m in ms]
    by = dict(zip(ms, counts))
    placed = sum(counts)
    pending = n - placed
    bad = []
    if row["listed"] != n:
        bad.append("pods-listed")
    largest = tuple(max(row["alloc"][m][i] for m in ms) for i in (0, 1))
    ends = oracle.legal(ms, room, zone, n, q, largest=largest)
    if tuple(counts) not in ends:
        bad.append("oracle")
    # Sentence 7 and SPEC: nothing stays pending while a machine fits.
    left = {m: (room[m][0] - by[m] * q[0], room[m][1] - by[m] * q[1]) for m in ms}
    if pending and any(oracle.fits(left[m], q) for m in ms):
        bad.append("pending-while-fits")
    zcount = Counter()
    for m in ms:
        if zone[m]:
            zcount[zone[m]] += by[m]
    facts = {"placed": placed, "pending": pending, "counts": by,
             # a sentence "decided" the step when the oracle without it allows other counts
             "pack_decided": oracle.legal(ms, room, zone, n, q, pack=False, largest=largest) != ends,
             "zone_decided": bool(zcount) and oracle.legal(ms, room, zone, n, q, by_zone=False, largest=largest) != ends,
             # the record alone allows other counts: one machine had less CPU left and another less memory
             "two_dimensions_decided": oracle.legal(ms, room, zone, n, q) != ends}
    if case.startswith("L") or case in ("N", "MIX"):
        facts["had_room"] = all(oracle.capacity(room[m], q) >= math.ceil(n / len(ms)) for m in ms)
    if case == "N" and facts["had_room"]:
        facts["spread"] = max(counts) - min(counts)
        if facts["spread"] > 1:
            bad.append("counts-differ-by-more-than-1")
    if case == "C3" and sorted(zcount[z] for z in "abc") != [1, 1, 1]:
        bad.append("not-one-per-zone")
    if case == "C6" and counts != [1] * 6:
        bad.append("not-one-per-machine")
    if case == "C4":
        if sorted(zcount[z] for z in "abc") != [1, 1, 2]:
            bad.append("zones-not-2-1-1")
        if max(counts) >= 2 and any(by[m] == 0 and oracle.fits(room[m], q) for m in ms):
            bad.append("two-on-a-machine-while-an-empty-one-fits")
    if case == "D2" and not (zcount["a"] == 1 and zcount["b"] == 1):
        bad.append("not-two-zones")
    if case == "D4" and counts != [1, 1, 1, 1]:
        bad.append("not-one-per-machine")
    if case == "FZ":
        if pending or row["ready"] != n or row["waited_out"]:
            bad.append("pods-do-not-all-run")
        if any(by[m] for m in row["full"]):
            bad.append("pod-on-a-full-machine")
    if case == "NARROW":
        a, b = row["a"], row["b"]
        facts["narrow"] = {"a": a, "b": b, "room_a": room[a], "room_b": room[b], "got": [m for m in ms if by[m]]}
        if by[a] != 1:
            bad.append("narrow-margin-not-on-the-fuller")
    if case in ("SZ", "SZN"):
        w, o = row["w"], row["o"]
        alloc = row["alloc"]
        used = lambda m, i: 1 - room[m][i] / alloc[m][i]
        built = (all(room[w][i] < room[m][i] for m in ms if m != w for i in (0, 1))
                 and all(used(w, i) < used(o, i) and alloc[w][i] < alloc[o][i] for i in (0, 1)))
        if not built:
            bad.append("case-not-as-built")
        if by[w] != 1:
            bad.append("not-on-the-one-with-less-left")
        # What the share of each machine in use, after placing, would have chosen.
        most = max(ms, key=lambda m: sum((alloc[m][i] - room[m][i] + q[i]) / alloc[m][i] for i in (0, 1)))
        facts["on_w"] = by[w] == 1
        facts["share_in_use_would_choose_another"] = most != w
        facts["sized"] = {"w": w, "o": o, "alloc_w": alloc[w], "alloc_o": alloc[o], "room_w": room[w],
                          "room_o": room[o], "used_share_w": [round(used(w, i), 3) for i in (0, 1)],
                          "used_share_o": [round(used(o, i), 3) for i in (0, 1)]}
    if case == "XC":
        x, y = row["x"], row["y"]
        if not (room[x][0] < room[y][0] and room[y][1] < room[x][1]
                and all(room[w][i] < room[m][i] for w in (x, y) for m in ms if m not in (x, y) for i in (0, 1))):
            bad.append("case-not-as-built")
        want = min((x, y), key=lambda m: oracle.share(room[m], largest))
        if by[want] != 1:
            bad.append("not-on-the-smaller-shares-of-the-largest")
        facts["won_by_less_cpu"] = by[x] == 1
        facts["won_by_less_memory"] = by[y] == 1
    if case in ("PK", "NARROW"):
        fullest = min(ms, key=lambda m: room[m])
        emptiest = max(ms, key=lambda m: room[m])
        facts["chosen_is_fullest"] = by[fullest] == 1
        facts["chosen_is_emptiest"] = by[emptiest] == 1
    if case == "L1" and counts != [2, 2, 2]:
        bad.append("not-2-2-2")
    return bad, facts


def main():
    out = Path(sys.argv[1])
    rows = []
    with gzip.open(out / "steps.jsonl.gz", "rt") as f:
        for line in f:
            rows.append(json.loads(line))
    steps = [r for r in rows if not r["case"].endswith("-docker")]
    totals = defaultdict(Counter)  # (phase, leg) -> counters
    cases = defaultdict(Counter)  # (phase, case) -> counters
    violations = []
    zones_wrong = []
    tables = defaultdict(list)
    for r in steps:
        bad, facts = judge(r)
        phase, leg, case = r["phase"], r["leg"], r["case"]
        if phase in ZONES and r["zone"] != {m: ZONES[phase][m] for m in r["room"]}:
            zones_wrong.append((phase, r["seed"]))
        if phase in ("n3", "n7", "live", "sz") and any(r["zone"].values()):
            zones_wrong.append((phase, r["seed"]))
        t = totals[(phase, leg)]
        t["steps"] += 1
        t["pods_asked"] += r["n"]
        t["pods_placed"] += facts["placed"]
        t["pods_pending"] += facts["pending"]
        t["steps_with_pending"] += 1 if facts["pending"] else 0
        t["violating_steps"] += 1 if bad else 0
        t["pack_decided_steps"] += facts["pack_decided"]
        t["zone_decided_steps"] += facts["zone_decided"]
        t["two_dimensions_decided_steps"] += facts["two_dimensions_decided"]
        c = cases[(phase, case)]
        c["steps"] += 1
        c["violating"] += 1 if bad else 0
        c["pack_decided"] += facts["pack_decided"]
        c["zone_decided"] += facts["zone_decided"]
        c["two_dimensions_decided"] += facts["two_dimensions_decided"]
        for b in bad:
            c["bad:" + b] += 1
        if "had_room" in facts and facts["had_room"]:
            c["had_room"] += 1
            if "spread" in facts:
                c["had_room_max_spread"] = max(c["had_room_max_spread"], facts["spread"])
        for k in ("chosen_is_fullest", "chosen_is_emptiest", "on_w", "share_in_use_would_choose_another",
                  "won_by_less_cpu", "won_by_less_memory"):
            if k in facts:
                c[k] += facts[k]
        if bad:
            violations.append({"phase": phase, "seed": r["seed"], "leg": leg, "case": case, "app": r["app"],
                               "n": r["n"], "q": r["q"], "room": r["room"], "zone": r["zone"],
                               "counts": facts["counts"], "pending": facts["pending"], "bad": bad})
        if "sized" in facts:
            tables["sizes"].append(f"{phase} seed={r['seed']} run={leg} {case} {r['app']} " + json.dumps(facts["sized"])
                                   + f" got={[m for m, n in facts['counts'].items() if n]}")
        units = " ".join(f"{m}:{r['room'][m][0] // 5}{'/' + r['zone'][m] if r['zone'][m] else ''}={facts['counts'][m]}"
                         for m in sorted(r["room"]))
        tables["zones" if phase in ZONES else "sizes" if phase == "sz" else "no-zones"].append(
            f"{phase} seed={r['seed']} run={leg} {case} {r['app']} pods={r['n']} size={r['q'][0] // 5} | {units}"
            + (f" | VIOLATES {','.join(bad)}" if bad else ""))

    # Sentences 10 and 11: the same seed again, and with labels.
    keyed = defaultdict(dict)
    for r in steps:
        if r["phase"] in ZONES or r["phase"] == "sz":
            keyed[(r["phase"], r["seed"], r["case"], r["app"])][r["leg"]] = r
    same = defaultdict(Counter)
    differ = []
    for key, legs in sorted(keyed.items()):
        for other in ("B", "C"):
            if "A" not in legs or other not in legs:
                continue
            a, b = legs["A"], legs[other]
            s = same[(key[0], other)]
            s["steps"] += 1
            s["pods"] += a["n"]
            s["same_room_before"] += a["room"] == b["room"]
            s["same_slots"] += a["slots"] == b["slots"]
            s["same_counts"] += Counter(a["slots"].values()) == Counter(b["slots"].values())
            if other == "C":
                s["labelled_machines_before"] += bool(b["labels"]) and not a["labels"]
            if a["slots"] != b["slots"]:
                differ.append({"key": key, "leg": other, "A": a["slots"], other: b["slots"]})

    docker = {r["case"]: r["docker"] for r in rows if r["case"].endswith("-docker")}
    live = {}
    for r in steps:
        if r["phase"] == "live":
            live.setdefault(r["case"], []).append({"app": r["app"], "slots": r["slots"], "ready": r["ready"]})
    live_bad = []
    if live:
        d1 = {m: sum(1 for x in v if x.startswith("l1/")) for m, v in docker.get("L1-docker", {}).items()}
        if d1 != {"m1": 2, "m2": 2, "m3": 2} or any(x["ready"] != 6 for x in live["L1"]):
            live_bad.append("L1")
        where = [sorted(set(x["slots"].values())) for x in live.get("L2", [])]
        d2 = {m: sum(1 for x in v if x.startswith("l2")) for m, v in docker.get("L2-docker", {}).items()}
        if (len(where) != 3 or any(w != where[0] or len(w) != 1 for w in where) or sorted(d2.values()) != [0, 0, 3]
                or any(x["ready"] != 1 for x in live["L2"])):
            live_bad.append("L2")
        live = {"L1_api": live["L1"], "L1_docker_pods_per_machine": d1, "L2_api": live.get("L2"),
                "L2_docker_pods_per_machine": d2, "failed": live_bad}

    first = sum(t["pods_placed"] for (p, leg), t in totals.items() if p in ZONES and leg == "A")
    summary = {
        "placements_zoned_run_A": first,
        "totals": {f"{p}/{leg}": dict(t) for (p, leg), t in sorted(totals.items())},
        "cases": {f"{p}/{c}": dict(v) for (p, c), v in sorted(cases.items())},
        "identical": {f"{p}/A-{o}": dict(v) for (p, o), v in sorted(same.items())},
        "differences": len(differ), "first_differences": differ[:5],
        "violating_steps": len(violations), "first_violations": violations[:12],
        "zones_not_as_intended": len(zones_wrong),
        "live": live,
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=1))
    for name, lines in tables.items():
        with gzip.open(out / f"placements-{name}.txt.gz", "wt") as f:
            f.write("# machine:free-units-before[/zone]=pods placed by this app; 1 unit = 5 millicores\n")
            f.write("\n".join(lines) + "\n")
    if violations:
        with gzip.open(out / "violations.jsonl.gz", "wt") as f:
            f.write("".join(json.dumps(v) + "\n" for v in violations))

    print("placements in the zoned runs A:", first)
    for k, v in summary["totals"].items():
        print("TOTAL", k, json.dumps(v))
    for k, v in summary["cases"].items():
        print("CHECK", k, "PASS" if not v.get("violating") else "FAIL", json.dumps(v))
    for k, v in summary["identical"].items():
        ok = v["same_slots"] == v["steps"]
        print("CHECK identical", k, "PASS" if ok else "FAIL", json.dumps(v))
    if live:
        print("CHECK live", "PASS" if not live_bad else "FAIL", json.dumps(
            {k: live[k] for k in ("L1_docker_pods_per_machine", "L2_docker_pods_per_machine", "failed")}))
    if zones_wrong:
        print("CHECK zones FAIL", len(zones_wrong))
    for v in violations[:6]:
        print("VIOLATION", json.dumps(v))
    sys.exit(1 if violations or differ or live_bad or zones_wrong else 0)


if __name__ == "__main__":
    main()
