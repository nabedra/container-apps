#!/usr/bin/env python3
"""COR-310: judge the raw files of check.py against expectations.md with oracle.py.

    python3 analyze.py DIR      reads samples.jsonl.gz, events.jsonl.gz, marks.jsonl, meta.json; writes sets.tsv

Every line it prints ends in "holds" or "DOES NOT HOLD" when it is a check. Exit 1 when a check does not hold.
"""
import bisect
import gzip
import itertools
import json
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import oracle  # noqa: E402

SKIP = 2.0      # seconds of a window that are not judged
STABLE = 2.5    # a sample is "stable" when the state did not change for this long

D = Path(sys.argv[1])
META = json.loads((D / "meta.json").read_text())
SAMPLES = [json.loads(line) for line in gzip.open(D / "samples.jsonl.gz", "rt")]
EVENTS = [json.loads(line) for line in gzip.open(D / "events.jsonl.gz", "rt")]
MARKS = [json.loads(line) for line in open(D / "marks.jsonl")]
TIMES = [s["t"] for s in SAMPLES]
FAILED = []


def check(ok, text):
    print(f"{text}: {'holds' if ok else 'DOES NOT HOLD'}")
    if not ok:
        FAILED.append(text)
    return ok


def held(sample):
    return {n for n, m in sample["m"].items() if m["idle_since"]}


def state_of(sample):
    voters = set(META["voters"])
    machines = {n: {"controller": n in voters or m["role"] == "controller", "eligible": m["state"] == "active",
                    "cpu": m["cpu"], "mem": m["mem"], "labels": m["labels"], "zone": m["zone"]}
                for n, m in sample["m"].items()}
    disk = {(v[0], v[5]): v[2] for v in sample["v"] if v[1] == "external"}
    pods = [{"m": p[0], "cpu": p[3], "mem": p[4], "requires": p[7], "disk_zone": disk.get((p[1], p[2])),
             "app": p[1]} for p in sample["p"]]
    local = {v[4] for v in sample["v"] if v[1] == "local" and v[4]}
    return {"machines": machines, "pods": pods, "local": local}


def signature(sample):
    return json.dumps([
        sorted((n, m["state"], m["zone"], sorted(m["labels"].items())) for n, m in sample["m"].items()),
        sorted((p[0], p[1], p[2], p[5]) for p in sample["p"]),
        sorted(([v[0], v[1], v[2], v[4], v[3]] for v in sample["v"]), key=json.dumps)])


ORACLE_MEMO = {}


def removable(sample, chosen):
    if not chosen:
        return True
    key = (signature(sample), tuple(sorted(chosen)))
    if key not in ORACLE_MEMO:
        ORACLE_MEMO[key] = all(n in sample["m"] for n in chosen) and oracle.removable(state_of(sample), sorted(chosen))
    return ORACLE_MEMO[key]


def between(t0, t1):
    return SAMPLES[bisect.bisect_left(TIMES, t0):bisect.bisect_right(TIMES, t1)]


def events_between(t0, t1):
    return [e for e in EVENTS if t0 <= e["timestamp"] / 1000 <= t1]


def named(events):
    return sorted({e["machine"] for e in events})


def subsets(sample):
    return sorted(tuple(s) for s in oracle.removable_subsets(state_of(sample)))


# ───────────────────────────── the windows ─────────────────────────────

W = defaultdict(list)
for mark in MARKS:
    if mark["kind"] == "error":
        check(False, f"seed {mark['seed']} part {mark['part']} ran to its end ({mark['error'][:120]})")
        continue
    mark["samples"] = between(mark["t"] + SKIP, mark["t1"])
    mark["early"] = between(mark["t"], mark["t"] + SKIP)
    mark["events"] = events_between(mark["t"] + SKIP, mark["t1"])
    if not mark["samples"]:
        check(False, f"seed {mark['seed']} {mark['kind']} has judged samples")
        continue
    mark["last"] = mark["samples"][-1]
    mark["held_any"] = set().union(*(held(s) for s in mark["samples"]))
    mark["held_max"] = max(len(held(s)) for s in mark["samples"])
    mark["unremovable"] = sum(1 for s in mark["samples"] if not removable(s, held(s)))
    W[mark["kind"]].append(mark)

with open(D / "sets.tsv", "w") as f:
    f.write("kind\tseed\troles\theld_at_end\treported_at_end\theld_max\tsamples\tevents_named\toracle_violations\n")
    for kind, marks in W.items():
        for m in marks:
            roles = {k: m[k] for k in ("order", "holder", "removed", "left", "w1", "w2", "w3") if k in m}
            f.write("\t".join(map(str, [kind, m["seed"], json.dumps(roles), ",".join(m["held"]),
                                        ",".join(m["reported"]), m["held_max"], len(m["samples"]),
                                        ",".join(named(m["events"])), m["unremovable"]])) + "\n")

print(f"samples {len(SAMPLES)} over {TIMES[-1] - TIMES[0]:.0f} s; machine.idle events {len(EVENTS)}; "
      f"election retries {len(META['retries'])}; sampler errors {len(META['sampler_errors'])}; "
      f"volume requests answered {META['handler_answers']}, handler errors {len(META['handler_errors'])}; "
      f"voters {META['voters']}")
delays = sorted((e["timestamp"] / 1000 - __import__("calendar").timegm(
    __import__("time").strptime(e["data"]["idle_since"], "%Y-%m-%dT%H:%M:%SZ"))) for e in EVENTS)
if delays:
    print(f"machine.idle minus its idle_since (idle_since is cut to the second): min {delays[0]:.2f} s, "
          f"median {delays[len(delays) // 2]:.2f} s, max {delays[-1]:.2f} s")


def fixture(kind, title, precondition, judge):
    marks = W.get(kind, [])
    if not marks:
        return
    pre = [m for m in marks if precondition(m)]
    ok = [m for m in marks if judge(m)]
    bad = [m["seed"] for m in marks if m not in ok]
    check(len(pre) == len(marks), f"{kind} precondition by the oracle and the API, {len(pre)} of {len(marks)} seeds")
    check(len(ok) == len(marks), f"{kind} {title}: {len(ok)} of {len(marks)} seeds" + (f", not {bad}" if bad else ""))


def singles(names):
    return sorted((n,) for n in names)


FW = ["m4", "m5", "m6"]

fixture("a1", "exactly one machine reported at the end, never two",
        lambda m: subsets(m["last"]) == singles(FW) and len(m["last"]["p"]) == 6,
        lambda m: m["held_max"] <= 1 and len(m["held"]) == 1 and m["reported"] == m["held"]
        and len(named(m["events"])) <= 1 and set(named(m["events"])) <= set(m["held"]) and m["unremovable"] == 0)
fixture("a2", "after the drain and removal the other two are never reported",
        lambda m: subsets(m["last"]) == [] and m["removed"] not in m["last"]["m"] and len(m["last"]["p"]) == 6,
        lambda m: not (m["held_any"] & set(m["left"])) and not (set(named(m["events"])) & set(m["left"])))
fixture("b", "two reported at the end, never three",
        lambda m: subsets(m["last"]) == sorted(singles(FW) + list(itertools.combinations(FW, 2))),
        lambda m: m["held_max"] <= 2 and len(m["reported"]) == 2 and m["reported"] == m["held"]
        and m["unremovable"] == 0)
fixture("d0", "the worker with the pod on its local volume is never reported",
        lambda m: state_of(m["last"])["local"] == {m["holder"]},
        lambda m: m["holder"] not in m["held_any"] and m["holder"] not in named(m["events"]))
fixture("d1", "the empty worker holding only the retained volume is never reported; the two others are",
        lambda m: state_of(m["last"])["local"] == {m["holder"]}
        and not [p for p in m["last"]["p"] if p[0] == m["holder"]]
        and oracle.removable(state_of(m["last"]), [m["holder"]], local=False),
        lambda m: m["holder"] not in m["held_any"] and m["holder"] not in named(m["events"])
        and m["reported"] == sorted(set(FW) - {m["holder"]}) and m["unremovable"] == 0)
fixture("d2", "(positive control) once the volume is deleted the worker is reported",
        lambda m: state_of(m["last"])["local"] == set() and not m["last"]["p"],
        lambda m: m["holder"] in m["reported"] and m["unremovable"] == 0)


def e_pre(m, want):
    s = state_of(m["last"])
    zone = {n: v["zone"] for n, v in s["machines"].items()}
    return (m["disk"]["zone"] == "a" and m["disk"]["backing"] == "external"
            and [zone[m["w1"]], zone[m["w2"]], zone[m["w3"]]] == ["a", "b", "a"]
            and [p["disk_zone"] for p in s["pods"] if p["app"] == "e-disk"] == ["a"]
            and oracle.removable(s, [m["w1"]]) is want and oracle.removable(s, [m["w1"]], zones=False))


fixture("e1", "room only in zone b: no machine reported", lambda m: e_pre(m, False),
        lambda m: m["held_any"] == set() and m["events"] == [] and m["reported"] == [])
fixture("e2", "with room in zone a: the worker with the disk is reported, and only it", lambda m: e_pre(m, True),
        lambda m: m["reported"] == [m["w1"]] and m["held"] == [m["w1"]] and m["held_any"] <= {m["w1"]}
        and m["unremovable"] == 0)

early = sum(1 for marks in W.values() for m in marks for s in m["early"] if not removable(s, held(s)))
print(f"first {SKIP:.0f} s of the windows (not judged): {sum(len(m['early']) for k in W for m in W[k])} samples, "
      f"{early} with a set the oracle refuses")

# ───────────────────────────── (c) the controllers ─────────────────────────────

controllers = set(META["voters"])
held_c = sum(1 for s in SAMPLES if held(s) & controllers)
named_c = sum(1 for e in EVENTS if e["machine"] in controllers)
empty = sum(1 for s in SAMPLES for c in controllers if not [p for p in s["p"] if p[0] == c])
loaded = sum(1 for s in SAMPLES for c in controllers if [p for p in s["p"] if p[0] == c])
check(len(controllers) == 3 and held_c == 0 and named_c == 0,
      f"c no controller ever reported: {len(SAMPLES)} samples ({empty} controller-samples empty, {loaded} with "
      f"pods), {held_c} samples with an idle_since on a controller, {named_c} machine.idle naming one")

# ───────────────────────────── the random phase ─────────────────────────────

R = W.get("random", [])
if R:
    print("seed\tzones\treported\tpods on reported\tremovable subsets of 15\teach alone\teach alone removable together")
    nonempty = nonempty_loaded = discriminating = 0
    kinds = defaultdict(int)
    bad = []
    for m in R:
        s = state_of(m["last"])
        subs = oracle.removable_subsets(s)
        alone = oracle.each_alone(s)
        together = oracle.removable(s, alone) if alone else True
        on = sum(1 for p in s["pods"] if p["m"] in m["reported"])
        nonempty += bool(m["reported"])
        nonempty_loaded += bool(on)
        discriminating += not together
        for spec in m["plan"]["workers"].values():
            kinds[spec["kind"] if spec["kind"] != "pods" else "with apps"] += 1
            for pod in spec.get("pods", []):
                kinds["app " + pod[0]] += 1
        if not (oracle.removable(s, m["held"]) if m["held"] else True) or m["unremovable"] or m["held"] != m["reported"]:
            bad.append(m["seed"])
        print(f"{m['seed']}\t{''.join(m['zones'][w] for w in ('m4', 'm5', 'm6', 'm7'))}\t{','.join(m['reported'])}"
              f"\t{on}\t{len(subs)}\t{','.join(alone)}\t{'yes' if together else 'no'}")
    check(len(R) == META["seeds"] and not bad,
          f"random: the reported set of every seed and of every judged sample is removable by the oracle, "
          f"{len(R)} seeds, {sum(len(m['samples']) for m in R)} samples" + (f", not in seeds {bad}" if bad else ""))
    check(nonempty >= 8 or META["seeds"] < 20,
          f"random: {nonempty} of {len(R)} seeds report a non-empty set (at least 8); {nonempty_loaded} report a "
          f"machine that holds pods")
    print(f"random: in {discriminating} of {len(R)} seeds the machines removable one by one are not removable "
          f"together; workers and apps drawn: {dict(sorted(kinds.items()))}")

# ───────────────────────────── the whole run ─────────────────────────────

wrong_events, closed = [], 0
for e in EVENTS:
    i = bisect.bisect_left(TIMES, e["timestamp"] / 1000)
    if i >= len(SAMPLES):
        continue
    s = SAMPLES[i]
    emitted = {x["machine"] for x in EVENTS if x["timestamp"] <= e["timestamp"]
               and s["m"].get(x["machine"], {}).get("idle_since") == x["data"]["idle_since"]}
    if e["machine"] not in emitted:
        closed += 1
        emitted.add(e["machine"])
    if not removable(s, emitted):
        wrong_events.append((e["id"], e["machine"], sorted(emitted), round(e["timestamp"] / 1000, 2)))
check(not wrong_events, f"every machine.idle of the run, with the open episodes that had their event, against the "
      f"first sample after it: {len(EVENTS)} events, {len(wrong_events)} refused by the oracle "
      f"({closed} whose episode had ended by that sample) {wrong_events[:5]}")

stable, unstable, wrong_stable, wrong_unstable, since = 0, 0, [], 0, None
previous = None
refused_from, longest = None, 0.0
for s in SAMPLES:
    if removable(s, held(s)):
        refused_from = None
    else:
        refused_from = s["t"] if refused_from is None else refused_from
        longest = max(longest, s["t"] - refused_from)
    sig = signature(s)
    if sig != previous:
        previous, since = sig, s["t"]
    ok = removable(s, held(s))
    if s["t"] - since >= STABLE:
        stable += 1
        if not ok:
            wrong_stable.append((round(s["t"], 1), sorted(held(s))))
    else:
        unstable += 1
        wrong_unstable += not ok
check(not wrong_stable, f"every sample of the run whose state did not change for {STABLE} s: {stable} samples, "
      f"{len(wrong_stable)} with an idle_since set the oracle refuses {wrong_stable[:5]}")
print(f"samples within {STABLE} s of a change (not judged): {unstable}, {wrong_unstable} with a set the oracle refuses")
print(f"longest the reported set stayed refused over the whole run, first to last such sample: {longest:.1f} s")
print(f"checks that do not hold: {len(FAILED)}")
sys.exit(1 if FAILED else 0)
