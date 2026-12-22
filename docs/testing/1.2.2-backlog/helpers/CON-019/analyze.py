#!/usr/bin/env python3
"""Judges a part's recorded files (seeds.jsonl[.gz], run.json) against expectations.md. Writes
DIR/checks.txt and DIR/seeds.csv; exits non-zero when a judged line fails.

    python3 analyze.py DIR
"""
import gzip
import json
import os
import sys

DIR = sys.argv[1]


def read(name):
    path = os.path.join(DIR, name)
    if os.path.exists(path):
        with open(path) as f:
            return f.read()
    with gzip.open(path + ".gz", "rt") as f:
        return f.read()


run = json.loads(read("run.json"))
seeds = [json.loads(line) for line in read("seeds.jsonl").splitlines() if line]
wanted = run["clients"] * run["rotations"]
bound = run["bound_seconds"]
replicas = run["replicas"]


def overlap(sets):
    """Most `set`s in flight at once, most clients at once, and the share of sets that overlap one of
    another client."""
    events = sorted([(s[2], 1, s[0]) for s in sets] + [(s[3], -1, s[0]) for s in sets])
    live, most, clients = {}, 0, 0
    for _, step, c in events:
        live[c] = live.get(c, 0) + step
        most = max(most, sum(live.values()))
        clients = max(clients, sum(1 for v in live.values() if v > 0))
    shared = 0
    for a in sets:
        shared += any(b[0] != a[0] and b[2] < a[3] and a[2] < b[3] for b in sets)
    return most, clients, shared / len(sets) if sets else 0.0


def order_faults(sets):
    """Pairs in which a set sent after another had answered did not get a higher version."""
    done = sorted(sets, key=lambda s: s[3])
    faults, i, high = 0, 0, 0
    for s in sorted(sets, key=lambda s: s[2]):
        while i < len(done) and done[i][3] < s[2]:
            high = max(high, done[i][4])
            i += 1
        faults += s[4] <= high
    return faults


def on_top(reading, sd):
    return (len(reading["pods"]) == replicas
            and all(g == sd["final_generation"] and ready for _, g, ready in reading["pods"])
            and len(reading["containers"]) == replicas
            and all(c["version"] == sd["top"] and c["sha"] == sd["top_sha"] for c in reading["containers"])
            and reading["state"] == "ready")


rows, fails = [], {}


def judge(tag, seed, ok):
    if not ok:
        fails.setdefault(tag, []).append(seed)


for sd in sorted(seeds, key=lambda sd: sd["seed"]):
    n = sd["seed"]
    sets = sd.get("sets", [])
    versions = [s[4] for s in sets]
    v0 = sd.get("v0")
    judge("E1", n, len(sets) == wanted and not sd.get("errors"))
    distinct = len(set(versions)) == len(versions)
    expected = set(range(v0 + 1, v0 + 1 + len(sets))) if v0 is not None else set()
    missing = sorted(set(range(v0 + 1, max(versions) + 1)) - set(versions)) if versions else []
    judge("E2", n, bool(versions) and distinct and set(versions) == expected and len(versions) == wanted)
    faults = order_faults(sets)
    judge("E3", n, faults == 0)
    most, clients, share = overlap(sets)
    judge("E4", n, clients == run["clients"])
    top = sd.get("top")
    gets = sd.get("get_after", {})
    probes = sd.get("same_value", [])
    judge("E5", n, len(gets) == 3 and all(v == top for v in gets.values()) and len(probes) == 3 and all(
        p["answered_version"] == top and p["get_after"] == top and p["generation_after"] == sd["final_generation"]
        for p in probes))
    converged = sd.get("converged_after")
    judge("E6", n, converged is not None and converged <= bound)
    held = sd.get("held")
    inspect = [c for c in sd.get("inspect", []) if c["state"] == "running"]
    judge("E7", n, held is not None and on_top(held, sd) and len(inspect) == replicas
          and all(c["sha"] == sd["top_sha"] for c in inspect))
    judge("seed ran to the end", n, "failed" not in sd)
    rows.append({
        "seed": n, "leader": (sd.get("leader_before") or "")[-1:], "leader_after": (sd.get("leader_after") or "")[-1:],
        "via": " ".join(sd["via"]), "successes": len(sets), "errors": len(sd.get("errors", [])),
        "retries": len(sd.get("retries", [])), "sdk_attempts": sd.get("sdk_put_attempts"), "v0": v0, "top": top,
        "missing": len(missing), "duplicates": len(versions) - len(set(versions)), "order_faults": faults,
        "max_in_flight": most, "clients_at_once": clients, "overlap_share": round(share, 3),
        "burst_s": sd.get("burst_seconds"), "g0": sd.get("g0"), "final_generation": sd.get("final_generation"),
        "converged_s": converged, "containers_on_top_s": sd.get("three_containers_on_top_after"),
        "load_stop": sd.get("load_at_stop"), "load_converged": sd.get("load_at_converged"),
    })

judge("every seed recorded", "all", sorted(sd["seed"] for sd in seeds) == run["seeds"])
judge("E8", "all", run.get("value_occurrences") == 0)

columns = list(rows[0]) if rows else []
with open(os.path.join(DIR, "seeds.csv"), "w") as f:
    f.write(",".join(columns) + "\n")
    for row in rows:
        f.write(",".join("" if row[c] is None else str(row[c]) for c in columns) + "\n")


def span(key):
    got = sorted(r[key] for r in rows if r[key] is not None)
    if not got:
        return "none"
    return f"{got[0]} / {got[len(got) // 2]} / {got[-1]} (min / median / max of {len(got)})"


TITLES = [
    ("every seed recorded", f"{len(run['seeds'])} seeds recorded"),
    ("seed ran to the end", "every seed ran to the end"),
    ("E1", f"{wanted} of {wanted} rotations succeeded"),
    ("E2", "successful versions distinct and contiguous from v0+1, one per success"),
    ("E3", "a set sent after another answered has a higher version"),
    ("E4", f"all {run['clients']} clients had a set in flight at once"),
    ("E5", "stored: get and a set of the same value answer the highest version through all 3 controllers"),
    ("E6", f"every pod on the highest version within {bound} s of the last answer"),
    ("E7", "still so 10 s later, docker inspect agreeing"),
    ("E8", "no secret value in any output file"),
]
lines = [f"part {run['part']}: {len(seeds)} seeds, {run['clients']} clients x {run['rotations']}, "
         f"{len(run['machines'])} machines, voters {len(run['voters'])}, {run['parallel']} seeds at a time"]
for tag, title in TITLES:
    total = 1 if tag in ("every seed recorded", "E8") else len(seeds)
    bad = fails.get(tag, [])
    lines.append(f"{'PASS' if not bad and total else 'FAIL'}  {tag}: {title}: {total - len(bad)} of {total}"
                 + (f"; failing: {bad}" if bad else ""))
lines.append(f"successes {sum(r['successes'] for r in rows)} of {wanted * len(seeds)}, errors "
             f"{sum(r['errors'] for r in rows)}, duplicates {sum(r['duplicates'] for r in rows)}, missing "
             f"{sum(r['missing'] for r in rows)}, order faults {sum(r['order_faults'] for r in rows)}")
lines.append(f"retries by the check {sum(r['retries'] for r in rows)}, attempts by the SDK "
             f"{sum(r['sdk_attempts'] or 0 for r in rows)} for the burst's {sum(r['successes'] for r in rows)} answers")
lines.append(f"burst s: {span('burst_s')}")
lines.append(f"converged after s: {span('converged_s')}")
lines.append(f"most sets in flight: {span('max_in_flight')}")
lines.append(f"share of sets overlapping another client's: {span('overlap_share')}")
lines.append(f"load at the last answer: {span('load_stop')}")
lines.append(f"load at convergence: {span('load_converged')}")
lines.append(f"leader changes within a seed: {sum(r['leader'] != r['leader_after'] for r in rows)}; "
             f"leaders seen {sorted({r['leader'] for r in rows})}")
for probe in run.get("worker_probes", []):
    lines.append(f"set through worker {probe['machine']}: {probe['answer']}; without a key, TLS unverified: "
                 f"{probe['without_key_unverified']}; secret exists {probe['secret_exists']}")
lines.append(f"problems: {run.get('problems')}")
text = "\n".join(lines) + "\n"
with open(os.path.join(DIR, "checks.txt"), "w") as f:
    f.write(text)
print(text, end="")
sys.exit(1 if fails else 0)
