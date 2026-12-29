"""Works out the seven sentences of VROLL-004 from one run: OUT/load.tsv(.gz), OUT/deploys.jsonl and
OUT/events-mN.jsonl. EXPECTED.md says how each is read. Prints one line per sentence, writes OUT/verdicts.json
and OUT/numbers.json and exits 0 only when all seven are PASS.

    judge.py OUT [--readiness-probe]
"""
import bisect
import collections
import glob
import gzip
import json
import statistics
import sys
from pathlib import Path

RATE = 50
APPS = ("roll", "vol")
INGRESSES = ("m1", "m2")
TARGETS = {(app, ingress) for app in APPS for ingress in INGRESSES}
Row = collections.namedtuple("Row", "app ingress kept reused start end status version slot reason")


def read(out):
    path = out / "load.tsv"
    opened = path.open() if path.exists() else gzip.open(out / "load.tsv.gz", "rt")
    with opened as file:
        rows = [line.rstrip("\n").split("\t") for line in file]
    rows = [Row(r[0], r[1], r[2] == "1", r[3] == "1", float(r[4]), float(r[5]), int(r[6]), *r[7:10])
            for r in rows]
    rows.sort(key=lambda r: r.end)
    deploys = [json.loads(line) for line in (out / "deploys.jsonl").read_text().splitlines()]
    events = {}
    for name in glob.glob(str(out / "events-*.jsonl")):
        for line in Path(name).read_text().splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if event.get("Action") in ("die", "kill"):
                events.setdefault((event["Actor"]["ID"], event["Action"]), event["timeNano"] / 1e9)
    return rows, deploys, events


class Verdicts:
    def __init__(self):
        self.of = {}

    def give(self, number, failures, missing, text):
        """FAIL when something broke it, else NOT OBSERVED when something could not be seen, else PASS."""
        state = "FAIL" if failures else "NOT OBSERVED" if missing else "PASS"
        why = "; ".join((failures or missing)[:6])
        self.of[str(number)] = state
        print(f"{state} ({number}) {text}" + (f" -- {why}" if why else ""), flush=True)


def share(rows, version):
    return (sum(r.version == version for r in rows) / len(rows)) if rows else 0.0


def span(rows, ends, low, high):
    """The successful answers that arrived in [low, high)."""
    return [r for r in rows[bisect.bisect_left(ends, low):bisect.bisect_left(ends, high)]]


def main():
    out = Path(sys.argv[1])
    use_second_probe = "--readiness-probe" in sys.argv[2:]
    verdicts = Verdicts()
    changes = []
    try:
        rows, deploys, events = read(out)
        changes = [d for d in deploys if d["kind"] != "first"]
        if not changes or {(r.app, r.ingress) for r in rows} != TARGETS:
            raise ValueError("the deployment record or an expected load stream is missing")
    except (OSError, ValueError, IndexError):
        print("INFO load: deployment, request or event data is missing or unreadable")
        sys.exit(2)

    # Check each of the four streams across the entire observation.
    starts = min(d["t_change"] for d in changes)
    finish = max(max([d["t_done"]] + [c["ready2"] + 15 for c in d["new"] if c.get("ready2")])
                 for d in changes)
    stream_ends = []
    for app, ingress in sorted(TARGETS):
        sent = sorted(r.start for r in rows if (r.app, r.ingress) == (app, ingress))
        duration = sent[-1] - sent[0]
        rate = (len(sent) - 1) / duration if duration > 0 else 0
        gap = max((b - a for a, b in zip(sent, sent[1:])), default=float("inf"))
        print(f"INFO load {app} on {ingress}: {len(sent)} requests, {rate:.1f}/s, longest pause {gap:.3f} s")
        if rate < 0.98 * RATE or gap > 0.5 or sent[0] > starts or sent[-1] < finish:
            print("INFO load: the stream missed the required rate or part of the deploy observation")
            sys.exit(2)
        stream_ends.append(sent[-1])
    last = min(stream_ends)
    good = {app: [r for r in rows if r.app == app and r.status == 200] for app in APPS}
    ends = {app: [r.end for r in good[app]] for app in good}

    for i, d in enumerate(changes):
        d["next"] = next((n["t_change"] for n in changes[i + 1:] if n["app"] == d["app"]), last)
        d["old"] = "a" if d["version"] == "b" else "b"
        ready = [c for c in d["new"] if c.get("by") == "nca-health" and c.get("ready")
                 and c.get("ready2") and d["t_change"] <= c["ready"] <= c["ready2"]]
        if ready:
            gap = max(c["ready2"] - c["ready"] for c in ready)
            print(f"INFO {d['kind']} {d['app']} -> {d['version']}: startup to readiness probe "
                  f"at most {gap * 1000:.3f} ms across {len(ready)} containers")
        if use_second_probe:
            for c in ready:
                c["ready"] = c["ready2"]
        d["ready"] = sorted(c["ready"] for c in ready)
        d["ready_slots"] = len({c["alloc"] for c in ready})
    roll = [d for d in changes if d["app"] == "roll"]
    seven = [d for d in roll if d["kind"] == "seven"]
    slow = [d for d in roll if d["kind"] == "slow"]
    volume = [d for d in changes if d["app"] == "vol"]
    number = {id(d): i + 1 for i, d in enumerate(roll)}
    all_roll = (len(roll) == 8 and len(seven) == 7 and len(slow) == 1
                and [d["version"] for d in roll] == list("babababa"))
    all_volume = len(volume) == 3 and [d["version"] for d in volume] == list("bab")

    # (1) and (2)
    one_failed, one_missing, two_failed, two_missing, first_after, shares, late = [], [], [], [], [], [], []
    all_after = []
    for d in roll:
        name = f"deploy {number[id(d)]}"
        if len(d["new"]) != 3 or len(d["ready"]) != 3 or d["ready_slots"] != 3:
            one_missing.append(f"{name}: startup and readiness not observed for all three new slots")
            two_missing.append(f"{name}: startup and readiness not observed for all three new slots")
            continue
        t1, window = d["ready"][0], span(good["roll"], ends["roll"], d["t_change"], d["next"])
        firsts = {n: min((r.end for r in window if r.version == d["version"] and r.ingress == n), default=None)
                  for n in ("m1", "m2")}
        seen = [t for t in firsts.values() if t]
        after = min(seen) - t1 if seen else float("inf")
        all_after.append(after)
        if d["kind"] == "seven":
            first_after.append(after)
        if after > 1.0:
            one_failed.append(f"{name}: first new answer {after:.2f} s after the first pod was ready")
        part = span(good["roll"], ends["roll"], t1 + 1, t1 + 2)
        value = share(part, d["version"])
        shares.append(value)
        if len(part) < RATE:
            two_missing.append(f"{name}: only {len(part)} answers in the second second")
        elif not 0.03 <= value <= 0.25:
            two_failed.append(f"{name}: {value:.1%} of {len(part)} answers in the second second")
        last_ready = d["ready"][-1]
        rest = span(good["roll"], ends["roll"], last_ready + 4, d["next"])
        old = [r for r in rest if r.version != d["version"]]
        late.append((len(old), len(rest)))
        if old:
            two_failed.append(f"{name}: {len(old)} of {len(rest)} answers from 4 s after the last pod are old, "
                              f"the last {old[-1].end - last_ready:.1f} s after it")
        if len(rest) < RATE:
            two_missing.append(f"{name}: only {len(rest)} answers from 4 s after the last pod")
        bins = [f"{share(span(good['roll'], ends['roll'], t1 + k / 2, t1 + (k + 1) / 2), d['version']):.0%}"
                for k in range(10)]
        print(f"INFO {name} ({d['kind']}, {d['old']}->{d['version']}): pods ready {t1 - d['t_change']:.2f} s after "
              f"the change, then +{[round(t - t1, 2) for t in d['ready'][1:]]}; first new answer after "
              + ", ".join(f"{n} {t - t1:.3f} s" if t else f"{n} never" for n, t in firsts.items())
              + f"; new share each 0.5 s from the first ready pod: {' '.join(bins)}")
    median = statistics.median(first_after) if first_after else float("inf")
    if len(first_after) == 7 and median > 0.5:
        one_failed.insert(0, f"median {median:.2f} s")
    if not all_roll:
        one_missing.append("not all eight deploys ran")
        two_missing.append("not all eight deploys ran")
    verdicts.give(1, one_failed, one_missing,
                  f"first new answer after the first ready pod: median {median:.3f} s over {len(first_after)} deploys, "
                  f"worst {max(first_after, default=float('inf')):.3f} s (at most 1, median 0.5)")
    verdicts.give(2, two_failed, two_missing,
                  f"new share in the second second {min(shares, default=0):.1%} to {max(shares, default=0):.1%} (3% to 25%); "
                  f"old answers from 4 s after the last pod: {sum(o for o, _ in late)} of {sum(t for _, t in late)}")

    # (3)
    failed, missing, worst, spans = [], [], 0.0, 0
    for d in slow:
        if len(d["new"]) != 3 or len(d["ready"]) != 3 or d["ready_slots"] != 3:
            missing.append("the slow deploy did not show readiness for all three slots")
            continue
        if d["ready"][1] - d["ready"][0] < 4:
            missing.append(f"the second pod was not ready 4 s or more after the first: {d['ready']}")
            continue
        t1, t2 = d["ready"][0], d["ready"][1]
        alone = span(good["roll"], ends["roll"], t1, t2)
        # Rows are recorded to microseconds. The share changes only when
        # an answer enters the right edge or drops out of the left edge.
        second = 1_000_000
        first, last_start = round(t1 * second), round(t2 * second) - second
        times = [round(r.end * second) for r in alone]
        boundaries = {first, last_start}
        for t in times:
            boundaries.update((t + 1, t - second + 1))
        for start in sorted(boundaries):
            if first <= start <= last_start:
                lo = bisect.bisect_left(times, start)
                hi = bisect.bisect_left(times, start + second)
                if hi - lo >= RATE:
                    spans += 1
                    worst = max(worst, share(alone[lo:hi], d["version"]))
        new = sum(r.version == d["version"] for r in alone)
        print(f"INFO slow deploy: one pod ready alone for {t2 - t1:.2f} s, {new} of {len(alone)} answers new")
        if not new:
            missing.append("the new version gave no answer while one pod was ready, so no share was seen")
    if worst > 0.45:
        failed.append(f"a second with {worst:.1%} of the answers new")
    if not slow or not spans:
        missing.append("no whole second with one pod ready")
    verdicts.give(3, failed, missing, f"most new answers in any second with one of 3 pods ready: {worst:.1%} "
                                      f"over {spans} spans (at most 45%)")

    # (4)
    failed, missing, kept, ordered, pairs = [], [], [], [], 0
    for d in roll:
        new = {c["alloc"]: c for c in d["new"]}
        if len(d["pre"]) != 3:
            missing.append(f"deploy {number[id(d)]}: {len(d['pre'])} old containers, not 3")
        for container in d["pre"]:
            repl = new.get(container["alloc"])
            if not repl or not repl.get("ready") or not repl.get("ready2") or repl.get("by") != "nca-health":
                missing.append(f"deploy {number[id(d)]}: no ready replacement for {container['alloc']}")
                continue
            pairs += 1
            died, told = events.get((container["id"], "die")), events.get((container["id"], "kill"))
            if container["id"] in d["left"]:
                failed.append(f"deploy {number[id(d)]}: {container['alloc']} was still running after the watch")
            if died is None:
                missing.append(f"deploy {number[id(d)]}: no end of {container['alloc']} was seen")
                continue
            kept.append(died - repl["ready"])
            if told:
                ordered.append(told - repl["ready"])
            if died - repl["ready"] < 9.5:
                failed.append(f"deploy {number[id(d)]}: {container['alloc']} stopped {died - repl['ready']:.2f} s after "
                              "its replacement was ready")
    if not all_roll:
        missing.append("not all eight deploys ran")
    left = sum(len(d["left"]) for d in roll)
    if left:
        print(f"INFO {left} old containers had not stopped when their deploy was watched to its end")
    if kept:
        print(f"INFO old containers: told to stop {min(ordered, default=0):.2f} s at the earliest and stopped "
              f"{min(kept):.2f} to {max(kept):.2f} s after their replacement was ready")
    verdicts.give(4, failed, missing, f"{pairs} old containers, the shortest ran {min(kept, default=0):.2f} s past "
                                      "its replacement's ready (at least 9.5)")

    # (5)
    mine = [r for r in rows if r.app == "roll"]
    broken = [r for r in mine if r.status != 200 or r.version not in ("a", "b")]
    reasons = collections.Counter(f"{r.status} {r.reason} {'kept' if r.kept else 'new'} connection" for r in broken)
    failed = [f"{count} x {reason}" for reason, count in reasons.most_common()]
    if broken:
        first = min(broken, key=lambda r: r.start)
        during = [d for d in roll if d["t_change"] <= first.start]
        failed.append(f"first one {first.start - during[-1]['t_change']:.2f} s after deploy {len(during)}" if during
                      else "first one before the first deploy")
    verdicts.give(5, failed, [] if all_roll and mine else ["not all eight deploys ran"],
                  f"{len(broken)} of {len(mine)} requests to the 3-pod app failed, "
                  f"the slowest answer took {max((r.end - r.start for r in mine if r.status), default=0):.3f} s")

    # (6)
    failed, missing, waits, gaps = [], [], [], []
    for index, d in enumerate(volume, 1):
        if len(d["pre"]) != 1 or len(d["new"]) != 1 or len(d["ready"]) != 1:
            missing.append(f"volume deploy {index}: expected one old pod and one new pod with both probe times")
            continue
        t = d["ready"][0]
        died = events.get((d["pre"][0]["id"], "die"))
        if died is not None:
            print(f"INFO volume deploy {index}: old pod exited {t - died:.3f} s before the first successful probe")
        answer = min((r.end for r in span(good["vol"], ends["vol"], d["t_change"], d["next"])
                      if r.version == d["version"]), default=None)
        after = answer - t if answer else float("inf")
        waits.append(after)
        if after > 1.0:
            failed.append(f"volume deploy {index}: first answer {after:.2f} s after the new pod was ready")
        later = [r for r in rows if r.app == "vol" and t + 1 <= r.start < d["next"]]
        bad = [r for r in later if r.status != 200 or r.version != d["version"]]
        if bad and answer:
            failed.append(f"volume deploy {index}: {len(bad)} of {len(later)} requests from 1 s after ready not "
                          "answered by the new pod")
        window = [r for r in rows if r.app == "vol" and d["t_change"] <= r.start < d["next"]]
        down = [r for r in window if r.status != 200]
        if down:
            gaps.append(max(r.end for r in down) - min(r.start for r in down))
    if not all_volume:
        missing.append(f"{len(volume)} volume deploys recorded, expected the three changes b, a, b")
    print(f"INFO volume app: from the first failed request of a deploy to the last: {[round(g, 2) for g in gaps]} s")
    verdicts.give(6, failed, missing, f"one-pod app with a local volume answered {[round(w, 3) for w in waits]} s after "
                                      "its new pod was ready (at most 1)")

    # (7)
    failed = [f"{d['kind']} {d['app']} -> {d['version']}: {d['state']} {d.get('message') or ''}".strip()
              for d in deploys if d["state"] != "ready"]
    first = [d["app"] for d in deploys if d["kind"] == "first" and d["version"] == "a"]
    missing = [] if all_roll and all_volume and sorted(first) == sorted(APPS) else ["not all deploys ran"]
    verdicts.give(7, failed, missing, f"{sum(d['state'] == 'ready' for d in deploys)} of {len(deploys)} deploys ended "
                                      f"as succeeded, the longest in {max((d['t_done'] - d['t_change'] for d in deploys), default=0):.1f} s")

    name = "verdicts-readiness-probe.json" if use_second_probe else "verdicts.json"
    (out / name).write_text(json.dumps(verdicts.of))
    if not use_second_probe:  # seconds from the ready check to the first answer, null for never
        numbers = {"first": all_after, "volume": waits}
        (out / "numbers.json").write_text(json.dumps(
            {k: [None if t == float("inf") else t for t in v] for k, v in numbers.items()}))
    sys.exit(0 if len(verdicts.of) == 7 and set(verdicts.of.values()) == {"PASS"} else 1)


main()
