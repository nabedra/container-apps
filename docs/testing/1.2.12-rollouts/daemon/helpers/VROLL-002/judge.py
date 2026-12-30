"""Judges VROLL-002 as judge.py of 1.2.6 does, but for the numbers of (5): those have to be true by the packets.
And a good version of (8) that the program stopped is a FAIL there, whatever else is missing.

    python3 judge.py OUT product|control      as there
    python3 judge.py OUT others               the control of (5): the same run with other numbers in the message

(5) asks that the message names "how many of how many requests broke". The program adds up what its two ingress
machines said, and each says what was over at the moment when it spoke. So the numbers are true if there is such a
moment for each machine, not longer before the message than EXPECTED.md allows, and the requests that were over by
then add up to them.
"""
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[3] / "1.2.6-rollouts/daemon/helpers/VROLL-002"))
import judge as old  # noqa: E402

NEWS = 0.35  # s: a request that broke longer than this before the message is in it
QUIET = 1.35  # s: so is any other request that was over longer than this before it
WORDS = {"refused": "no connection", "unanswered": "no connection", "closed": "connection closed without an answer",
         "silent": "no answer within 3 s"}

OUT = Path(sys.argv[1])
check, case, eight = old.check, old.case, old.eight
now = {}  # the run and the case that are judged


def broke(row):
    return row["how"] in WORDS or int(row["how"]) >= 500


def reason(row):
    return WORDS.get(row["how"], row["how"])


def numbers_in(text, letter):
    """(broken, asked, reasons) of a message. The version of (d) may fail by either rule of the record."""
    text = text or ""
    if letter == "d" and (found := old.EXIT_VERDICT.search(text)):
        return int(found[1]), int(found[2]), ()
    if (found := old.REQUEST_VERDICT.search(text)) and (letter == "d" or old.KIND[letter] in found[3].split(", ")):
        return int(found[1]), int(found[2]), tuple(found[3].split(", "))
    return None


def counted_by(run, rows):
    """Adds "by" to each row: the program had counted the request before the visitor's answer was there. The load of (9)
    numbers its requests from 0 again, so the answer has to come within the 10 s that the load waits for one."""
    heads = {}
    for r in run.load:
        if "a" in r:
            heads.setdefault(str(r["i"]), []).append(r["a"])
    for row in rows:
        row["by"] = min((a for a in heads.get(row["i"], ()) if row["t"] <= a <= row["t"] + 10), default=None)
    most = max((row["by"] - row["end"] for row in rows if row["by"] and row["how"].isdecimal()), default=0)
    for row in rows:
        row["by"] = row["by"] or row["end"] + most
    return most


def said_by(at, rows):
    """{(broken, asked): the last moment when it was so} for all that one machine can have said before `at`."""
    news = [row["by"] for row in rows if broke(row) and row["by"] <= at - NEWS]
    begin = max([at - QUIET, *news])
    out = {}
    for moment in sorted({begin, at, *(t for row in rows for t in (row["end"] - 1e-6, row["end"], row["by"]) if begin <= t <= at)}):
        sure = [broke(row) for row in rows if row["by"] <= moment]
        just = [broke(row) for row in rows if row["end"] <= moment < row["by"]]
        for bad in range(sum(just) + 1):
            for good in range(len(just) - sum(just) + 1):
                out[sum(sure) + bad, len(sure) + bad + good] = moment
    return out


def true_numbers(at, rows, least):
    """{(broken, asked): the moments of both machines} for every message that would be true at `at`. At one machine at
    least `least` requests broke: each judges for itself, and by the record it takes 3."""
    one, two = (said_by(at, [row for row in rows if row["g"] == g]) for g in (1, 2))
    out = {}
    for (b1, a1), m1 in one.items():
        for (b2, a2), m2 in two.items():
            if max(b1, b2) >= least:
                key = b1 + b2, a1 + a2
                out[key] = max(out.get(key, (0, 0)), (m1, m2), key=min)
    return out


def five(run, c):
    """(result, text) of (5). Everything but the numbers is asked as in 1.2.6."""
    letter, deployment, status = c["letter"], c["deployment"], c["status"]
    generation = old.app_generation(deployment)
    named = numbers_in(status.get("message"), letter)
    events = [(e, found) for e in old.app_events(c["events"], generation)
              if (found := numbers_in(e["data"].get("message"), letter)) is not None]
    text = f"deploy {deployment.get('state')}, status {status.get('state')} {status.get('message')!r}"
    if not (deployment.get("state") == "failed" and status.get("state") == "failed"
            and generation == status.get("generation") and named is not None
            and named == numbers_in(deployment.get("message"), letter)
            and [(e["type"], found) for e, found in events] == [("app.degraded", named)]):
        return "FAIL", f"{text}, {len(events)} matching event(s): they do not agree on a kind and numbers"

    at = events[0][0]["timestamp"] / 1000
    said = [d for d in run.of("said") if d["letter"] == letter]
    rows = [row for row in old.read(OUT / "main" / "wire.jsonl") if row["case"] == letter]
    # The pods wrote down what they got: a second witness of the capture.
    missed = ({(x["g"], x["i"]) for x in run.requests(letter) if x["t"] <= at}
              - {(str(row["g"]), row["i"]) for row in rows})
    if len(said) != 1 or not rows or missed:
        return "NOT OBSERVED", f"{text}; the packets are not complete: {len(rows)} requests, {len(missed)} missed"
    if not said[0]["not_before"] - 1 <= at <= said[0]["not_after"]:
        return "NOT OBSERVED", (f"{text}; its event is of {at:.3f}, the deploy was first seen failed between "
                                f"{said[0]['not_before']:.3f} and {said[0]['not_after']:.3f}")
    most = counted_by(run, rows)
    over = [row for row in rows if row["end"] <= at]
    kinds = {}
    for row in filter(broke, over):
        kinds[reason(row)] = kinds.get(reason(row), 0) + 1
    true = true_numbers(at, rows, 3 if named[2] else 0)  # an exit needs none
    text += (f"; on the wire {sum(kinds.values())} of {len(over)} had broken by then {kinds}, "
             f"{sum(row['end'] > at - NEWS for row in filter(broke, over))} of these in the last {NEWS} s, "
             f"{sum(row['t'] <= at < row['end'] for row in rows)} more were not over; "
             f"an answer is counted within {most * 1000:.1f} ms")
    if not set(named[2]) <= set(kinds):
        return "FAIL", text + "; the message names a kind that is not on the wire"
    if named[:2] not in true:
        return "FAIL", f"{text}; {named[0]} of {named[1]} was true at no moment"
    old_news = at - min(true[named[:2]])
    return "PASS", (f"{text}; {named[0]} of {named[1]} was true {old_news:.2f} s before the message, "
                    f"one of {len(true)} pairs of numbers that (5) takes here")


def case_now(run, c, only=None):
    now.update(run=run, c=c)
    case(run, c, only)


def check_now(good, sentence, text):
    if sentence.startswith("(5)"):
        result, text = five(now["run"], now["c"])
        old.line(result, sentence, text)
    else:
        check(good, sentence, text)


def eight_now(run, steps):
    """A version that was stopped has no answers to compare with those of the next one, and 1.2.6 says NOT OBSERVED."""
    stopped = [d["version"] for d in steps if d["deployment"].get("state") == "failed"]
    line = old.line

    def told(result, sentence, text):
        if sentence == "(8)" and stopped:
            result, text = "FAIL", f"the program stopped {', '.join(stopped)}; {text}"
        line(result, sentence, text)

    old.line = told
    try:
        eight(run, steps)
    finally:
        old.line = line


def others():
    """Every case again with wrong numbers in all three places of the message. (5) has to fail each of them."""
    run, held = old.Run(OUT / "main"), True
    for c in run.of("case"):
        letter = c["letter"]
        broken, asked, _ = numbers_in(c["status"].get("message"), letter) or (0, 0, ())
        first = five(run, c)[0]
        print(f"({letter}) as it was, {broken} of {asked}: {first}")
        if first != "PASS":
            held = False
            continue
        at = next(e["timestamp"] for e in old.app_events(c["events"], old.app_generation(c["deployment"]))
                  if numbers_in(e["data"].get("message"), letter)) / 1000
        over = [broke(row) for row in old.read(OUT / "main" / "wire.jsonl") if row["case"] == letter and row["end"] <= at]
        wrong = [("one more broken than on the wire", sum(over) + 1, asked), ("one more asked than on the wire", broken, len(over) + 1),
                 ("3 more broken", broken + 3, asked), ("12 more asked", broken, asked + 12),
                 ("none broken", 0, asked - broken), ("all twice", 2 * broken, 2 * asked)]
        if letter == "d":  # the others ask so little that this can have been true a second before
            wrong.append(("the broken ones not among the asked", broken, asked - broken))
        for what, b, a in wrong:
            told = json.loads(re.sub(rf"\b{broken} of {asked} requests", f"{b} of {a} requests", json.dumps(c)))
            result = five(run, told)[0]
            held = held and result == "FAIL"
            print(f"({letter}) {what}, {b} of {a}: {result}")
    print(f"CONTROL {'held' if held else 'DID NOT HOLD'}")
    return 0 if held else 1


old.case, old.check, old.eight = case_now, check_now, eight_now
if __name__ == "__main__":
    sys.exit(others() if sys.argv[2] == "others" else old.main())
