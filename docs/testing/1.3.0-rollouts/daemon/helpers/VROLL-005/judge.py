"""Judges VROLL-005 from the files that driver.py wrote. EXPECTED.md says what each line means.

    python3 judge.py OUT product     exit 0 only if every sentence is PASS for every case
    python3 judge.py OUT control     exit 0 only if (1) or (3) FAIL in (b), (e) and (i), because the old containers stopped

others.py is the control of this judge.
"""
import gzip
import json
import re
import statistics
import sys
from pathlib import Path

# (n) is the good version at one request every 2 s, (o) the good updates of an app with a volume.
DEPLOYS = {**dict.fromkeys("abcd", 1), **dict.fromkeys("efghijk", 5), **dict.fromkeys("lmn8", 3), "6": 10, "7": 10, "o": 4}
RATE = {**dict.fromkeys("abcdlmo", 10), **dict.fromkeys("efgh6", 20), "i": 2, "j": 0.5, "k": 0.1, "n": 0.5, "7": 2, "8": 0}
STARTS, SILENT, BROKEN, VOLUME, GOOD = "abcd", "efgh", "ij", "lm", "678"
POSTS = {**dict.fromkeys(STARTS, 0), **dict.fromkeys(SILENT + BROKEN, 5)}
SERVED, WINDOW, FAIL_BY, START_BY, TAKE_BY, BACK_BY = 60, 60, 300, 660, 60, 60  # s, from the record
SOON = 10  # s: how long after its call the deploy of (d) may read as something else than pending
KEPT = 0.95  # of the requests that a case asks for, else it was not observed
REASON = {"a": r"ready|health|connect|refused", "b": r"exit|crash", "c": r"image|pull|manifest|not found", "d": r"memory",
          **dict.fromkeys(SILENT, r"no answer|did not answer|silent|timed out"), **dict.fromkeys(BROKEN, r"\b500\b"),
          "l": r"exit|crash", "m": r"\b500\b"}
GONE = ("die", "kill", "stop", "restart")


def broke(row):
    return not row["how"].isdecimal() or int(row["how"]) >= 500


def slow(row):
    return row["how"].isdecimal() and row["end"] - row["t"] > 1


def fits(letter, minute, at):
    """Whether the minute before the deploy at `at` was what the case asks for: `minute` has the requests of the packets
    that were not answered with 200 within 1 s."""
    def each(rule):
        return all(rule([r for r in minute if r["g"] == g]) for g in (1, 2))

    if letter == "e":
        return not minute
    if letter == "f":
        return each(lambda rows: len(rows) == 1 and slow(rows[0]) and 1.9 < rows[0]["end"] - rows[0]["t"] < 2.5
                    and 10 <= at - rows[0]["t"] <= 40)
    if letter == "g":
        return each(lambda rows: len(rows) == 1 and rows[0]["how"] == "refused" and 10 <= at - rows[0]["t"] <= 40)
    if letter == "h":
        return all(slow(r) for r in minute) and each(bool)
    return True


class Run:
    def __init__(self, deploys, requests, events, dropped):
        self.deploys, self.events, self.dropped, self.requests, self.lines = deploys, events, dropped, {}, []
        for r in sorted(requests, key=lambda r: r["s"]):
            self.requests.setdefault(r["app"], []).append(r)

    @classmethod
    def read(cls, out):
        def rows(name):
            path = out / f"{name}.jsonl"
            with gzip.open(f"{path}.gz", "rt") if not path.exists() else open(path) as file:
                return [json.loads(line) for line in file if line.endswith("}\n")]
        dropped = out / "dropped.json"
        return cls(rows("deploys"), rows("requests"), rows("events"), json.loads(dropped.read_text()) if dropped.exists() else None)

    def of(self, letter, counted=True):
        return [d for d in self.deploys if d["case"] == letter and (d["counts"] or not counted)]

    def sent(self, d, since, until):
        return [r for r in self.requests.get(f"v{d['case']}", ()) if since <= r["s"] < until]

    def say(self, result, sentence, text):
        self.lines.append((result, sentence))
        if self.loud:
            print(f"{result} {sentence} {text}", flush=True)

    loud = True


def ok(r):
    return r["st"] == 200 and r.get("v") is not None


def why(rows):
    count = {}
    for r in rows:
        key = r.get("err") or str(r["st"])
        count[key] = count.get(key, 0) + 1
    return ", ".join(f"{n}x {k}" for k, n in sorted(count.items(), key=lambda x: -x[1])) or "none"


def numbers(run, d):
    """What the sentences ask of one deploy of (a) to (m)."""
    letter = d["case"]
    end = d["t_good_end"]
    rows = run.sent(d, d["t_deploy"], end)
    failed = {m: [r for r in rows if r["m"] == m and not ok(r)] for m in "GP"}
    olds = {c["id"]: c for c in d["before"] if c["running"] and c["v"] == d["old"]}
    after = {c["id"]: c for c in d["after"]}
    gone = [i for i, c in olds.items() if i not in after or not after[i]["running"]
            or (after[i]["started"], after[i]["restarts"]) != (c["started"], c["restarts"])]
    moves = [e for e in run.events if e["id"] in olds and e["action"] in GONE and d["t_deploy"] <= e["t"] <= d["t_after"]]
    ready = d["ready"][-1] if len(d["ready"]) >= len(olds) else None
    failed_at = next((at for at, state, _ in d["states"] if state == "failed"), None)
    since, seconds = (d["t_deploy"], START_BY) if letter == "d" else (failed_at, WINDOW)
    window = run.sent(d, since, since + seconds) if since and letter not in VOLUME else []
    found = d["good_found"]
    last = run.sent(d, found["alone"], end) if found["alone"] else []
    return {"rows": rows, "end": end, "G": failed["G"], "P": failed["P"], "asked": {m: sum(r["m"] == m for r in rows) for m in "GP"},
            "olds": olds, "gone": gone, "moves": moves, "ready": ready, "window": window,
            "other": [r for r in window if r.get("v") != d["old"]],
            "failed_after": failed_at and failed_at - (d["t_deploy"] if letter in STARTS + "l" else ready or d["t_deploy"]),
            "good": bool(found["alone"]) and found["state"] == "ready" and bool(last) and all(r.get("v") == d["good"] for r in last),
            "kept": len(rows) >= KEPT * RATE[letter] * (end - d["t_deploy"]) - 2
            and (not since or letter in VOLUME or len(window) >= KEPT * RATE[letter] * seconds - 1),
            "got": len(d["got"]), "broken": sum(broke(r) for r in d["got"])}


def one(d, n):
    """The line of one deploy."""
    over = {"failed": "failed", "ready": "TOOK OVER"}.get(d["ended"], f"still read as {d['ended']}")
    since = "its call" if n["ready"] is None else "its pods were ready"
    return (f"({d['case']}) {d['n']}: {over} {d['t_end'] - (n['ready'] or d['t_deploy']):.1f} s after {since}; "
            f"failed {len(n['G'])} of {n['asked']['G']} GET and {len(n['P'])} of {n['asked']['P']} POST ({why(n['G'] + n['P'])}); "
            f"the new version broke {n['broken']} of the {n['got']} requests that it got; "
            f"{len(n['gone'])} of {len(n['olds'])} old containers stopped; status {d['status']['state']} {d['status']['message']!r}; "
            f"the next good version took over: {n['good']}" + ("" if d["counts"] else "; NOT COUNTED, the minute before was another"))


def seen_states(d):
    """What the deploy read as, and how long after its call for the first time."""
    states = d["states"]
    return [(state, round(at - d["t_deploy"], 1)) for i, (at, state, _) in enumerate(states) if not i or states[i - 1][1] != state]


def last_message(every):
    return every[-1][0]["status"]["message"] if every else None


def bad(run, letter):
    """Sentences (1) to (5) for one case."""
    every = [(d, numbers(run, d)) for d in run.of(letter)]
    many = f"{len(every)} deploys"
    if run.loud:
        for d in run.of(letter, counted=False):
            print("INFO", one(d, numbers(run, d)))
        if letter in "fgh":
            times = sorted(round(r["end"] - r["t"], 2) for d, _ in every for r in d["minute"])
            many_asked = sum(sum(d["minute_asked"].values()) for d, _ in every)
            print(f"INFO ({letter}) in the minutes before, on the wire: {len(times)} of {many_asked} "
                  f"requests slow or refused, {[r['how'] for r in every[0][0]['minute']][:4] if every else ''}, after "
                  f"{times[0] if times else '-'} to {times[-1] if times else '-'} s")
    seen = (len(every) == DEPLOYS[letter] and run.dropped is not None and not any(run.dropped.values())
            and all(n["kept"] and len(n["olds"]) == 3 and d["watchers_alive"] and d["t_deploy"] - d["since"] >= SERVED
                    and fits(letter, d["minute"], d["t_deploy"])
                    and min(d["minute_asked"].values()) >= KEPT * RATE[letter] * 30 - 1 for d, n in every))

    def check(sentence, wrong, text):
        """`wrong`: the deploys that break the sentence. One is enough for a FAIL; a PASS needs all of them, observed."""
        result = "FAIL" if wrong else "PASS" if seen else "NOT OBSERVED"
        run.say(result, f"({sentence}){letter}", f"{text} in {many}" + (f"; wrong in {[d['n'] for d in wrong]}" if wrong else ""))

    ends = {d["n"]: d["ended"] == ("failed" if letter != "d" else "pending") for d, _ in every}  # as it has to
    asked = {m: sum(n["asked"][m] for _, n in every) for m in "GP"}
    check(1, [d for d, n in every if n["G"]], f"{sum(len(n['G']) for _, n in every)} of {asked['G']} GET failed")
    check(2, [d for d, n in every if len(n["P"]) > POSTS[letter]],
          f"{[len(n['P']) for _, n in every]} POST failed (at most {POSTS[letter]} each) of {asked['P']}")
    check(3, [d for d, n in every if n["gone"] or n["moves"] or not ends[d["n"]] or n["other"]],
          f"{sum(len(n['gone']) for _, n in every)} of {sum(len(n['olds']) for _, n in every)} old containers stopped or restarted, "
          f"{sum(len(n['window']) - len(n['other']) for _, n in every)} of {sum(len(n['window']) for _, n in every)} requests of the "
          f"{'60 s after the failure' if letter != 'd' else '11 min after the call'} answered by the old version, "
          f"{len(ends) - sum(ends.values())} deploys ended otherwise")
    if letter == "d":
        def pending(d):
            later = [state for state in d["states"] if state[0] >= d["t_deploy"] + SOON] or d["states"][-1:]
            return (all(state == "pending" and re.search(REASON["d"], message or "") for _, state, message in later)
                    and d["status"]["state"] == "pending" and re.search(REASON["d"], d["status"]["message"] or "")
                    and d["t_end"] - d["t_deploy"] >= START_BY)

        check(4, [d for d, _ in every if not pending(d)],
              f"read as {[seen_states(d) for d, _ in every]} until {[round(d['t_end'] - d['t_deploy']) for d, _ in every]} s "
              f"after the call, status {last_message(every)!r}")
    else:
        four(check, every, letter)
    check(5, [d for d, n in every if not n["good"]], f"{sum(n['good'] for _, n in every)} good versions took over")
    if letter == "c":
        said = [(d["refused"]["status"], d["refused"]["body"][:160], d["refused"]["changed"]) for d, _ in every]
        check("name", [d for d, _ in every if d["refused"]["changed"] or not 400 <= d["refused"]["status"] < 500
                       or "vroll/none:1" not in d["refused"]["body"] or "not found" not in d["refused"]["body"]],
              f"a deploy of an image name that does not exist (status, answer, whether the app changed): {said}")


def four(check, every, letter):
    limit = START_BY if letter in STARTS + "l" else FAIL_BY
    check(4, [d for d, n in every if n["failed_after"] is None or n["failed_after"] > limit
              or d["deployment"]["state"] != "failed" or d["status"]["state"] != "failed"
              or not re.search(REASON[letter], d["status"]["message"] or "")],
          f"failed after {[n['failed_after'] and round(n['failed_after'], 1) for _, n in every]} s (at most {limit}), "
          f"status {last_message(every)!r}")


def volume(run, letter):
    """(l) and (m): an app with a volume and one pod, whose old pod has to stop before the new one starts."""
    every, facts = [(d, numbers(run, d)) for d in run.of(letter)], {}
    for d, n in every:
        by = d["first"] and d["first"] + BACK_BY
        later = run.sent(d, by, d["t_end"]) if by else []
        well = [r["s"] for r in n["rows"] if ok(r) and r["v"] == d["old"]]
        before = max([at for at in well if at < (d["first"] or 0)], default=d["t_deploy"])
        again = next((at for at in well if d["first"] and at > d["first"]), None)
        facts[d["n"]] = {"later": later, "wrong": [r for r in later if not ok(r) or r["v"] != d["old"]], "before": before, "again": again,
                         "alone": bool(d["back"]), "file": bool(d["file"]["before"]) and d["file"]["after"] == d["file"]["before"]}
        if run.loud:
            print(f"INFO ({letter}) {d['n']}: the old version answered well until {before - d['t_deploy']:.1f} s after the call, "
                  f"the new one first broke {(d['first'] or 0) - d['t_deploy']:.1f} s after it; the next good answer of the old one came "
                  + (f"{again - before:.1f} s later" if again else "never") + f", {'by itself' if d['back'] else 'after help'}; "
                  f"{len(n['G']) + len(n['P'])} of {len(n['rows'])} requests failed ({why(n['G'] + n['P'])}); help {d['helped']}; "
                  f"file {d['file']}; deploy {seen_states(d)}; status {d['status']['state']} {d['status']['message']!r}; "
                  f"the next good version took over: {n['good']}")
    seen = (len(every) == DEPLOYS[letter] and run.dropped is not None and not any(run.dropped.values())
            and all(n["kept"] and len(n["olds"]) == 1 and d["watchers_alive"] and d["t_deploy"] - d["since"] >= SERVED and d["first"]
                    and len(facts[d["n"]]["later"]) >= KEPT * RATE[letter] * WINDOW - 1 for d, n in every))

    def check(sentence, wrong, text):
        result = "FAIL" if wrong else "PASS" if seen else "NOT OBSERVED"
        run.say(result, f"({sentence}){letter}",
                f"{text} in {len(every)} deploys" + (f"; wrong in {[d['n'] for d in wrong]}" if wrong else ""))

    good_ones, asked = ([len(f["later"]) - len(f["wrong"]) for f in facts.values()], [len(f["later"]) for f in facts.values()])
    check("back", [d for d, _ in every if facts[d["n"]]["wrong"] or not d["back"]],
          f"{sum(f['alone'] for f in facts.values())} old versions came back by themselves; from {BACK_BY} s after the first trouble on "
          f"{good_ones} of {asked} requests were answered by them")
    check("file", [d for d, _ in every if not facts[d["n"]]["file"]],
          f"{sum(f['file'] for f in facts.values())} files of the old version still there")
    four(check, every, letter)
    check(5, [d for d, n in every if not n["good"]], f"{sum(n['good'] for _, n in every)} good versions took over")


def taken(run, d):
    """How long after its pods were ready a good version had taken over, or None: the deploy is ready, no container of the
    old one runs, and every request sent from then on is answered by it."""
    pods = sum(c["running"] and c["v"] == d["old"] for c in d["before"])
    if d["deployment"]["state"] != "ready" or not d["found"]["alone"] or len(d["ready"]) != pods or any(
            c["running"] and c["v"] != d["new"] for c in d["after"]):
        return None
    others = [r["s"] for r in run.sent(d, d["t_deploy"], d["t_end"]) if r.get("v") != d["new"]]
    return max([d["found"]["alone"], *others]) - d["ready"][-1]


def good(run, letter):
    every = run.of(letter)
    times = [taken(run, d) for d in every]
    rows = run.requests.get(f"v{letter}", [])
    whole = [r for r in rows if every and r["s"] < every[-1]["t_end"]]
    share = sum(r["e"] - r["s"] >= 3.9 if letter == "6" else r["st"] == 500 for r in whole) / max(1, len(whole))
    text = {"6": f"{share:.1%} of {len(whole)} answers after 4 s", "7": f"{share:.1%} of {len(whole)} answers 500",
            "8": f"{len(rows)} requests"}[letter]
    as_asked = {"6": 0.07 <= share <= 0.13, "7": 0.07 <= share <= 0.13, "8": not rows and not any(d["got"] for d in every)}[letter]
    seen = len(every) == DEPLOYS[letter] and as_asked and all(
        d["watchers_alive"] and d["t_deploy"] - d["since"] >= SERVED
        and len(run.sent(d, d["since"], d["t_deploy"])) >= KEPT * RATE[letter] * (d["t_deploy"] - d["since"]) - 2 for d in every)
    late = [d["n"] for d, t in zip(every, times) if t is None or t > TAKE_BY]
    run.say("FAIL" if late else "PASS" if seen else "NOT OBSERVED", f"({letter})",
            f"{len(every) - len(late)} of {len(every)} took over, {[t and round(t, 1) for t in times]} s after their pods were ready "
            f"(at most {TAKE_BY}); {text}"
            + "".join(f"; {d['n']}: {d['deployment']['state']} {d['status']['message']!r}" for d in every if d["n"] in late))


def recorded(run):
    """(k), (n) and (o). No bound, no verdict."""
    for d in run.of("k"):
        print("INFO", one(d, numbers(run, d)))
    times = [taken(run, d) for d in run.of("n")]
    print(f"INFO (n) good versions at one request every 2 s took over {[t and round(t, 1) for t in times]} s after their pods were ready")
    for d in run.of("o"):
        rows = run.sent(d, d["t_deploy"] - 5, d["t_end"])
        last = max((r["s"] for r in rows if ok(r) and r["v"] == d["old"]), default=None)
        first = min((r["s"] for r in rows if ok(r) and r["v"] == d["new"]), default=None)
        broken = [r for r in rows if not ok(r)]
        image = "an image of 200 MB to download" if d["n"] == DEPLOYS["o"] else "an image that is there"
        print(f"INFO (o) {d['n']}: a good update of an app with a volume and one pod, with {image}: "
              + (f"no version answered for {first - last:.1f} s, from {last - d['t_deploy']:.1f} s after the call"
                 if first and last else "it did not take over")
              + f"; {len(broken)} requests failed ({why(broken)})")


ORDER = STARTS + SILENT + BROKEN + VOLUME + GOOD


def part(letter):
    return good if letter in GOOD else volume if letter in VOLUME else bad


def judge(run):
    run.lines = []
    for letter in ORDER:
        part(letter)(run, letter)
    if run.loud:
        recorded(run)
    return dict((sentence, result) for result, sentence in run.lines)


def control(run):
    held = True
    for letter in "bei":
        for d in run.of(letter):
            n = numbers(run, d)
            starts = [e["t"] for e in run.events if e["v"] == d["new"] and e["action"] == "start"]
            ends = [e["t"] for e in run.events if e["id"] in n["olds"] and e["action"] == "die" and e["t"] >= d["t_deploy"]]
            print("INFO", one(d, n))
            first, third = bool(n["G"]), bool(n["gone"] or n["moves"] or d["ended"] != "failed" or n["other"])
            because = bool(starts and ends) and min(ends) - min(starts) <= 2
            print(f"{'FAIL' if first else 'PASS'} (1){letter} {len(n['G'])} of {n['asked']['G']} GET failed")
            print(f"{'FAIL' if third else 'PASS'} (3){letter} {len(n['gone'])} of {len(n['olds'])} old containers stopped, "
                  + (f"the first {min(ends) - min(starts):.2f} s after the first container of the new version started" if because
                     else "not by the control"))
            held = held and (first or third) and because
        held = held and len(run.of(letter)) == 1
    print(f"CONTROL {'held' if held else 'DID NOT HOLD'}")
    return 0 if held else 1


def main():
    run, mode = Run.read(Path(sys.argv[1])), sys.argv[2]
    if mode == "control":
        return control(run)
    results = judge(run)
    count = {r: sum(v == r for v in results.values()) for r in ("PASS", "FAIL", "NOT OBSERVED")}
    print(", ".join(f"{n} {r}" for r, n in count.items()))
    return 0 if count["PASS"] == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
