"""The control of judge.py: every number of the verdict gets a wrong value once, and its sentence may not be PASS any more.

    python3 others.py OUT     exit 0 only if each wrong number was seen
"""
import copy
import sys
from pathlib import Path

from judge import (BACK_BY, BROKEN, DEPLOYS, FAIL_BY, GOOD, ORDER, POSTS, RATE, SILENT, START_BY, STARTS, TAKE_BY, VOLUME, WINDOW, Run,
                   judge, ok, part)


def mended():
    """The files that a program without the two gaps would leave: every sentence has to be PASS on them. So the check can
    turn green, and a wrong number in them has to turn its sentence red."""
    deploys, requests, events, number = [], [], [], 0
    for letter in ORDER:
        at, old = 1000.0, f"v{letter}-0-good"
        for n in range(1, DEPLOYS[letter] + 1):
            begin, new = at, f"v{letter}-{n}-new"
            call = begin + 62
            pods = [{"id": f"{old}/{k}", "v": old, "running": True, "started": "then", "restarts": 0}
                    for k in range(1 if letter in VOLUME else 3)]
            ready = [] if letter in STARTS + "l" else [call + 2 + k / 10 for k in range(len(pods))]
            how = {"f": ("200", 2.0), "g": ("refused", 0.0), "h": ("200", 4.0)}.get(letter)
            minute = [{"g": g, "t": call - 20, "end": call - 20 + how[1], "how": how[0]} for g in (1, 2)] if how else []
            reason = {"a": "ready check: connection refused", "b": "exited with code 3", "c": "image not found", "d": "needs 1 TiB memory",
                      **dict.fromkeys(SILENT, "no answer within 3 s"), **dict.fromkeys(BROKEN + "m", "failed 3 of 3 requests (500)"),
                      "l": "exited with code 3"}.get(letter)
            d = {"case": letter, "n": n, "old": old, "new": new, "since": begin, "t_deploy": call, "before": pods, "ready": ready,
                 "after": copy.deepcopy(pods), "watchers_alive": True, "counts": True, "minute": minute, "got": [],
                 "minute_asked": {g: RATE[letter] * 30 for g in (1, 2)},
                 "refused": {"status": 400, "body": "image registry/vroll/none:1 was not found", "changed": False}}
            if letter in GOOD:
                turn = call + 15
                d.update(t_end=turn + 3, t_after=turn + 3, found={"alone": turn, "state": "ready"},
                         deployment={"state": "ready"}, status={"state": "ready", "message": None},
                         after=[{**c, "v": new, "id": f"{new}/{k}"} for k, c in enumerate(pods)])
                old, serves = new, [(begin, turn, old), (turn, turn + 3, new)]
            else:
                state = "pending" if letter == "d" else "failed"
                over = call + {"a": 602, "b": 15, "c": 602, "d": 665, "l": 140, "m": 140}.get(letter, 20)
                turn, better = over + 90, f"v{letter}-{n}-good"
                d.update(ended=state, t_end=over, t_after=over + 76, deployment={"state": state},
                         states=[[call + 1, "rolling_out", None], [call + 15 if letter in "dlm" else over, state, reason]],
                         status={"state": state, "message": reason}, good=better, t_good=over + 77, t_good_end=turn + 10,
                         good_found={"alone": turn, "state": "ready"}, first=call + 3, back=call + 20, helped=[],
                         file={"before": "one", "after": "one"})
                serves = [(begin, turn, old), (turn, turn + 10, better)]
                old = better
            at = serves[-1][1]
            for since, until, version in serves:
                for k in range(round(RATE[letter] * (until - since))):
                    number += 1
                    sent = since + k / RATE[letter]
                    odd = number % 10 == 3
                    requests.append({"app": f"v{letter}", "i": number, "g": k % 2 + 1, "m": "P" if number % 5 == 0 else "G", "s": sent,
                                     "e": sent + (4.0 if odd and letter == "6" else 0.01), "v": version,
                                     "st": 500 if odd and letter == "7" else 200})
            deploys.append(d)
    return Run(deploys, requests, events, {1: 0, 2: 0, 3: 0})


def wrong_numbers(letter):
    """(sentence, what, change) for a case, and at the end what the judge has to say if that is not FAIL. A change gets the
    run and the last deploy of the case."""
    unseen = "NOT OBSERVED"

    def fail(method, many, status=0):
        def change(run, d):
            rows = [r for r in run.sent(d, d["t_deploy"], d["t_good_end"]) if r["m"] == method and ok(r)]
            for r in rows[len(rows) // 2 - many // 2:][:many]:
                r["st"] = status
        return change

    def container(**what):
        return lambda run, d: next(c for c in d["after"] if c["v"] == d["old"]).update(what)

    def event(run, d):
        run.events.append({"id": next(c["id"] for c in d["before"] if c["running"]), "action": "die", "t": d["t_deploy"] + 5,
                           "v": d["old"]})

    def answer(version, since, seconds):
        def change(run, d):
            begin = d["good_found"]["alone"] if since == "alone" else d[since]
            rows = run.sent(d, begin, min(begin + seconds, d["t_good_end"]))
            rows[len(rows) // 2]["v"] = d[version]
        return change

    def late(run, d):
        d["states"][-1][0] = (d["t_deploy"] + START_BY if letter in STARTS + "l" else d["ready"][-1] + FAIL_BY) + 1

    def passed(run, d):
        d.update(ended="ready", deployment={"state": "ready"}, states=[[d["t_deploy"] + 20, "ready", None]])

    def again(run, d):  # one request of the old version's last minute
        rows = run.sent(d, d["first"] + BACK_BY, d["t_end"])
        return rows[len(rows) // 2]

    if letter in GOOD:
        yield f"({letter})", "one deploy failed", lambda run, d: d["deployment"].update(state="failed")
        yield f"({letter})", "taken over after 61 s", lambda run, d: d["found"].update(alone=d["ready"][-1] + TAKE_BY + 1)
        yield f"({letter})", "an old container still runs", lambda run, d: d["after"][0].update(v=d["old"])
        yield f"({letter})", "one deploy is missing", lambda run, d: run.deploys.remove(d), unseen
        if letter == "8":
            row = {"app": "v8", "e": 0, "st": 200, "m": "G"}
            yield "(8)", "a request came", lambda run, d: run.requests.update(v8=[{**row, "s": d["t_deploy"], "v": d["new"]}]), unseen
        else:
            yield f"({letter})", "the old version still answers after 61 s", lambda run, d: (
                run.sent(d, d["t_deploy"], d["t_end"])[-1].update(v=d["old"], s=d["ready"][-1] + 61), d.update(t_end=d["ready"][-1] + 62))
        return
    if letter in VOLUME:
        yield f"(back){letter}", "a request fails 61 s after the trouble", lambda run, d: next(
            r for r in run.sent(d, d["first"] + BACK_BY + 1, d["t_end"])).update(st=503)
        yield f"(back){letter}", "the new version answers later", lambda run, d: again(run, d).update(v=d["new"])
        yield f"(back){letter}", "it needed help", lambda run, d: d.update(back=None)
        yield f"(file){letter}", "the file says something else", lambda run, d: d["file"].update(after="two")
        yield f"(file){letter}", "the file is gone", lambda run, d: d["file"].update(after=None)
        yield f"(back){letter}", "nothing was seen to break", lambda run, d: d.update(first=None), unseen
        yield f"(back){letter}", "one deploy is missing", lambda run, d: run.deploys.remove(d), unseen
    else:
        yield from outside(letter, fail, container, event, answer, passed, unseen)
    if letter == "d":
        yield "(4)d", "it failed", lambda run, d: d["states"].append([d["t_deploy"] + 602, "failed", "memory"])
        yield "(4)d", "the message names no memory", lambda run, d: d["states"].append([d["t_deploy"] + 602, "pending", "waiting"])
        yield "(4)d", "watched for 659 s", lambda run, d: d.update(t_end=d["t_deploy"] + START_BY - 1)
    else:
        yield f"(4){letter}", "the deploy passed", passed
        yield f"(4){letter}", f"failed 1 s after the limit of {START_BY if letter in STARTS + 'l' else FAIL_BY} s", late
    if letter == "c":
        yield "(name)c", "the call was taken", lambda run, d: d["refused"].update(status=200)
        yield "(name)c", "it names no image", lambda run, d: d["refused"].update(body="invalid")
        yield "(name)c", "the app changed", lambda run, d: d["refused"].update(changed=True)
    yield f"(4){letter}", "the status is another", lambda run, d: d["status"].update(state="ready")
    yield f"(4){letter}", "the status names no reason", lambda run, d: d["status"].update(message="it did not work")
    yield f"(5){letter}", "the good version did not take over", lambda run, d: d["good_found"].update(alone=None)
    yield f"(5){letter}", "the old version still answers", answer("old", "alone", 9)


def outside(letter, fail, container, event, answer, passed, unseen):
    """The wrong numbers of (1) to (3)."""
    yield f"(1){letter}", "one GET without an answer", fail("G", 1)
    yield f"(1){letter}", "one GET answered with 502", fail("G", 1, 502)
    yield f"(2){letter}", f"{POSTS[letter] + 1} POST without an answer", fail("P", POSTS[letter] + 1)
    yield f"(3){letter}", "an old container has stopped", container(running=False)
    yield f"(3){letter}", "an old container has started again", container(restarts=1)
    yield f"(3){letter}", "Docker saw an old container end", event
    time = ("t_deploy", START_BY) if letter == "d" else ("t_end", WINDOW)
    yield f"(3){letter}", "one answer of the new version in that time", answer("new", *time)
    yield f"(3){letter}", "the deploy passed", passed
    for what, change in (("the old version had served for 59 s", lambda run, d: d.update(since=d["t_deploy"] - 59)),
                         ("one deploy is missing", lambda run, d: run.deploys.remove(d)),
                         ("a dropped packet", lambda run, d: run.dropped.update({1: 1}))):
        yield f"(1){letter}", what, change, unseen
    if letter in SILENT:
        other = {"e": {"g": 1, "t": 0, "end": 2, "how": "200"}}.get(letter)
        yield f"(3){letter}", "the minute before was another", lambda run, d: d.update(minute=[other] if other else []), unseen


def others(real):
    """Each wrong number, in the files of a mended program and, where the sentence is PASS there, in the real ones."""
    held, tried = True, 0
    for name, base in (("a mended program", mended()), ("this run", real)):
        base.loud = False
        before = judge(base)
        if name == "a mended program":
            print(f"{name}: {sum(v == 'PASS' for v in before.values())} of {len(before)} sentences PASS")
            held = all(v == "PASS" for v in before.values())
        for letter in ORDER:
            changes = [c for c in wrong_numbers(letter) if before.get(c[0]) == "PASS"]
            files = Run([d for d in base.deploys if d["case"] == letter], base.requests.get(f"v{letter}", []), base.events,
                        base.dropped)
            for sentence, what, change, *wanted in changes:
                run = copy.deepcopy(files)
                run.loud, run.lines = False, []
                change(run, run.of(letter)[-1])
                part(letter)(run, letter)
                result = {s: r for r, s in run.lines}[sentence]
                wanted = wanted or ["FAIL"]
                tried += 1
                held = held and result in wanted
                print(f"{'ok ' if result in wanted else 'WRONG'} {name}, {sentence} {what}: {result}")
            if letter in SILENT + BROKEN and before.get(f"(2){letter}") == "PASS" and name == "a mended program":
                run = copy.deepcopy(files)
                run.loud, run.lines = False, []
                last = run.of(letter)[-1]
                for r in [r for r in run.sent(last, last["t_deploy"], last["t_end"] + 50) if r["m"] == "P"][:5]:
                    r["st"] = 0
                part(letter)(run, letter)
                result = {s: r for r, s in run.lines}[f"(2){letter}"]
                held = held and result == "PASS"
                print(f"{'ok ' if result == 'PASS' else 'WRONG'} {name}, (2){letter} 5 POST without an answer: {result}")
    print(f"{tried} wrong numbers. CONTROL {'held' if held else 'DID NOT HOLD'}")
    return 0 if held else 1


if __name__ == "__main__":
    sys.exit(others(Run.read(Path(sys.argv[1]))))
