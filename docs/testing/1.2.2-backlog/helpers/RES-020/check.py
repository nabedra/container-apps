#!/usr/bin/env python3
"""RES-020 judgement of one run's raw files: check.py OUTDIR. Exit 0 when every required row holds."""
import gzip
import json
import sys
from pathlib import Path

OUT = Path(sys.argv[1])
MACHINES = ["m1", "m2", "m3"]
AGE_MS, CATCH_MS = 32_000, 10_000
failed = []


def row(number, name, ok, detail):
    print(f"{'OK  ' if ok else 'FAIL'} {number} {name}: {detail}")
    if not ok:
        failed.append(number)


def lines(name):
    path = OUT / name
    if not path.exists():
        return []
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return [x for x in f.read().split("\n") if x]


def jsonl(name):
    return [json.loads(x) for x in lines(name)]


def parse_sample(text):
    parts = text.split()
    s = {"t0": int(parts[0]), "t1": int(parts[1]), "C": {}, "E": None, "O": None}
    for item in parts[2:]:
        f = item.split("|")
        if f[0] in ("A", "F", "H"):
            s[f[0]] = int(f[1])
        elif f[0] == "E":
            s["E"] = (int(f[1]), int(f[2]) if f[2] else None, int(f[3]) if f[3] else None)
        elif f[0] == "O":
            s["O"] = (int(f[1]), int(f[2]))
        elif f[0] == "C":
            s["C"][f[1]] = int(f[2])
    return s if s["E"] is not None and "A" in s else None


def age(s):
    return None if s["O"] is None else s["t1"] - s["O"][1]


marks = {}
for m in (json.loads(x) for x in (OUT / "marks.jsonl").read_text().split("\n") if x):
    marks[m["name"]] = m
cluster = json.loads((OUT / "cluster.json").read_text())
driver = json.loads("\n".join(lines("driver.json.gz")))
dead = json.loads((OUT / "dead.json").read_text())
events = {e[0]: e[1:] for e in jsonl("events.jsonl.gz")}
received = {w: jsonl(f"recv-{w}.jsonl.gz") for w in ("up", "down")}
samples, bad_lines = {}, {}
for m in MACHINES:
    parsed = [parse_sample(x) for x in lines(f"samples-{m}.txt.gz") if x[:1].isdigit() and len(x.split()) > 2]
    bad_lines[m] = sum(1 for p in parsed if p is None) + sum(1 for x in lines(f"samples-{m}.txt.gz") if "Error" in x)
    samples[m] = [p for p in parsed if p is not None]

t_down, t_up = marks["down"]["t_ms"], marks["up"]["t_ms"]
t_burst = marks["burst_start"]["t_ms"]
t_stop = marks["trickle_stop"]["t_ms"]
head = driver["reader_head"]

# 1
want = {"secs": 30, "nanos": 0}, {"secs": 1, "nanos": 0}
conf = all((c["event_retention"], c["housekeeping_interval"]) == want for c in cluster["config"].values())
row(1, "3 voters and the two settings", len(cluster["voter_ids"]) == 3 and conf,
    f"voters {len(cluster['voter_ids'])}, leader {cluster['leader_id']}; config.json of m1 {json.dumps(cluster['config']['m1'])}; both values on all three: {conf}")
if not all(samples.values()):
    row(0, "samples of all three voters", False, {m: len(v) for m, v in samples.items()})
    sys.exit(1)

# 2
stamps = sorted(v[1] for v in events.values() if v[1] >= t_burst)
in_60 = sum(1 for x in stamps if x < t_burst + 60_000)
burst_ids = [i for i, v in events.items() if t_burst <= v[1] <= driver["burst_end_ms"]]
last_burst = max(burst_ids, default=0)
span = (max(events[i][1] for i in burst_ids) - min(events[i][1] for i in burst_ids)) / 1000 if burst_ids else 0
types = {}
for i in burst_ids:
    types[events[i][0]] = types.get(events[i][0], 0) + 1
deploy_ms = sorted(a[3] - a[2] for a in driver["answers"])
row(2, "10,000 events in 60 s", in_60 >= 10_000,
    f"{in_60} events stamped within 60 s of the first deploy; {len(burst_ids)} in the burst over {span:.1f} s "
    f"({len(burst_ids) / span if span else 0:.0f}/s), types {types}; {len(driver['answers'])} of {driver['deploys']} deploys answered, "
    f"median {deploy_ms[len(deploy_ms) // 2] if deploy_ms else 0} ms, max {deploy_ms[-1] if deploy_ms else 0} ms; load {marks['burst_start']['load']} -> {marks['burst_end']['load']}")

# 3
while_down = [r for r in received["down"] if t_down + 200 < r[0] < t_up]
row(3, "receiver down at least 90 s", t_up - t_down >= 90_000 and not while_down,
    f"down {(t_up - t_down) / 1000:.2f} s, requests received meanwhile {len(while_down)}; load at down {marks['down']['load']}, at return {marks['up']['load']}")

# the down webhook's cursor while the receiver was down
during = {s["C"].get("res020-down") for m in MACHINES for s in samples[m] if t_down + 1500 < s["t0"] and s["t1"] < t_up}
cursor = min(during) if during else None

# 4
held, ok4 = [], cursor is not None and len(during) == 1
for m in MACHINES:
    before = [s for s in samples[m] if s["t1"] < t_up]
    s = before[-1]
    count, low, high = s["E"]
    ok4 = ok4 and low is not None and low <= cursor + 1 <= high and age(s) > AGE_MS
    held.append(f"{m}: {count} events {low}..{high}, oldest {age(s) / 1000:.1f} s old, floor {s['F']}")
row(4, "old unread events held while the receiver is down", ok4,
    f"down cursor {sorted(during, key=str)} (first unread {None if cursor is None else cursor + 1}); " + "; ".join(held))

# 5
checked, violations = 0, []
for m in MACHINES:
    for s in samples[m]:
        count, low, high = s["E"]
        checked += 1
        if count and high - low + 1 != count:
            violations.append((m, s["t1"], "hole", s["E"]))
        for name, c in s["C"].items():
            if s["F"] > c + 1:
                violations.append((m, s["t1"], "floor past cursor", name, s["F"], c))
            if s["H"] > c and (not count or low > c + 1 or high < c + 1):
                violations.append((m, s["t1"], "first unread gone", name, s["E"], c))
row(5, "no sample trims past a cursor", checked > 0 and not violations,
    f"{checked} samples on 3 voters, {len(violations)} violations {violations[:3]}; unreadable lines {bad_lines}")

# 6
got = {}
for r in received["down"]:
    got.setdefault(r[1], r)
expect = set(range(cursor + 1, head + 1)) if cursor is not None else set()
missing = sorted(expect - set(got))
log_holes = sorted(expect - set(events))
differ = [i for i in expect & set(got) & set(events) if [got[i][2], got[i][3], got[i][4]] != [events[i][0], events[i][1], events[i][2]]]
befores = []
ok_before = True
for m in MACHINES:
    before = jsonl(f"before-{m}.jsonl.gz")
    tail = [e for e in before if cursor is not None and e[0] > cursor]
    lost = [e[0] for e in tail if e[0] not in got or [got[e[0]][2], got[e[0]][3], got[e[0]][4]] != e[1:]]
    ok_before = ok_before and bool(tail) and not lost and tail[0][0] == cursor + 1
    befores.append(f"{m}: {len(before)} read, {len(tail)} at or after {None if cursor is None else cursor + 1} "
                   f"(first {tail[0][0] if tail else None}, last {tail[-1][0] if tail else None}), lost or different {len(lost)}")
no_dead = all(v == "0|0" for v in dead.values())
row(6, "no event at or after the cursor is lost", bool(expect) and not missing and not log_holes and not differ and ok_before and no_dead,
    f"ids {None if cursor is None else cursor + 1}..{head}: {len(expect)} expected, {len(missing)} missing from the down receiver {missing[:5]}, "
    f"{len(log_holes)} absent from the followed log, {len(differ)} with other type/time/data; read before the trim: {'; '.join(befores)}; "
    f"dead letters|failed deliveries {dead}; requests {len(received['down'])}, repeats {len(received['down']) - len(got)}")

# 7
catch = [s["t1"] for m in MACHINES for s in samples[m]
         if s["t0"] > t_up and s["C"].get("res020-down", -1) >= s["H"]]
T = min(catch) if catch else None
ok7, detail = T is not None, []
if T is not None:
    first_recv = min((r[0] for r in received["down"] if r[0] > t_up), default=None)
    at = [s for m in MACHINES for s in samples[m] if s["t1"] <= T]
    up_behind = [s["H"] - s["C"].get("res020-up", 0) for s in samples["m1"] if s["t1"] >= T][:1]
    detail.append(f"first request after return {(first_recv - t_up) / 1000:.1f} s after it, catch-up {(T - t_up) / 1000:.1f} s after it "
                  f"({(T - t_down) / 1000:.1f} s after the receiver went down), load {marks['caught_up_seen']['load']}; 'up' behind by {up_behind} events then")
    for m in MACHINES:
        before_T = [s for s in samples[m] if s["t1"] < T]
        within = [s for s in samples[m] if T <= s["t1"] <= T + CATCH_MS]
        after = [s for s in samples[m] if T + CATCH_MS < s["t1"] <= t_stop]
        first_ok = next((s for s in samples[m] if s["t1"] >= T and (age(s) is None or age(s) <= AGE_MS)), None)
        ages = [age(s) for s in after if age(s) is not None]
        empty = sum(1 for s in after if age(s) is None)
        ok = bool(first_ok) and first_ok["t1"] - T <= CATCH_MS and bool(ages) and max(ages) <= AGE_MS
        ok7 = ok7 and ok
        detail.append(f"{m}: oldest {age(before_T[-1]) / 1000 if age(before_T[-1]) is not None else None} s just before; "
                      f"at most 32 s from {(first_ok['t1'] - T) / 1000 if first_ok else None} s after; "
                      f"in the first 10 s max {max((age(s) for s in within if age(s) is not None), default=0) / 1000:.2f} s; "
                      f"from 10 s to {(t_stop - T) / 1000:.0f} s: {len(after)} samples, age {min(ages, default=0) / 1000:.2f}..{max(ages, default=0) / 1000:.2f} s, {empty} empty")
    every = [age(s) for m in MACHINES for s in samples[m] if T <= s["t1"] and age(s) is not None]
    gaps = [b["t1"] - a["t1"] for m in MACHINES for a, b in zip(samples[m], samples[m][1:])]
    detail.append(f"largest age of any sample from the catch-up on {max(every, default=0) / 1000:.2f} s; largest gap between samples {max(gaps) / 1000:.2f} s")
row(7, "oldest event at most 32 s old within 10 s of the catch-up", ok7, "; ".join(detail) if detail else "no catch-up seen")

# 8
floors = {m: samples[m][-1]["F"] for m in MACHINES}
row(8, "the 10,000 events are trimmed in the end", all(f > last_burst for f in floors.values()),
    f"last event of the burst {last_burst}, floor at the end {floors}")

# 9
full = []
ok9 = True
for name in ("snap1", "snap2"):
    path = OUT / f"{name}.json"
    if not path.exists():
        ok9 = False
        full.append(f"{name}: no common index")
        continue
    snap = json.loads(path.read_text())
    v = snap["voters"]
    same = len(set(snap["applied"].values())) == 1 and len({x["sha256"] for x in v.values()}) == 1
    ok9 = ok9 and same
    full.append(f"{name} at applied index {snap['applied']['m1'].split()[-1]} (try {snap['attempt']}): {v['m1']['events']} events "
                f"{v['m1']['first']}..{v['m1']['last']}, {v['m1']['bytes']} bytes, identical on the three: {same}")
by = {m: {s["A"]: (s["F"], s["H"], s["E"], tuple(sorted(s["C"].items()))) for s in samples[m]} for m in MACHINES}
common = set(by["m1"]) & set(by["m2"]) & set(by["m3"])
pairs = sum(len(set(by[a]) & set(by[b])) for a, b in (("m1", "m2"), ("m1", "m3"), ("m2", "m3")))
mismatch = [(a, b, i) for a, b in (("m1", "m2"), ("m1", "m3"), ("m2", "m3")) for i in set(by[a]) & set(by[b]) if by[a][i] != by[b][i]]
in_catch = sum(1 for i in common if T is not None and any(s["A"] == i and t_up < s["t1"] < T for s in samples["m1"]))
row(9, "voters' event logs match at a common index", ok9 and pairs > 0 and not mismatch,
    "; ".join(full) + f"; samples with an equal applied index: {pairs} pairs, {len(common)} indexes on all three "
    f"({in_catch} of them during the catch-up), {len(mismatch)} disagree {mismatch[:3]}")

print(f"info: retries after 503 {len(driver['retries_503'])}; reader errors {len(driver['reader_errors'])} {driver['reader_errors'][:2]}; "
      f"reader first..head {driver['reader_first']}..{head}; ticks {driver['ticks']}; up receiver {len(received['up'])} requests, "
      f"{len({r[1] for r in received['up']})} distinct ids")
print(f"result: {'every required row OK' if not failed else 'FAILED rows ' + str(failed)}")
sys.exit(1 if failed else 0)
