"""Judges VROLL-002 from the files driver.py and k3s.py wrote. EXPECTED.md says what each line means.

    python3 judge.py OUT product      OUT holds main/, cut/ and k3s/; exit 0 only if every line is PASS
    python3 judge.py OUT control      OUT holds main/ with case (a); exit 0 only if (1), (2) and (3) FAIL
"""
import gzip
import json
import re
import sys
from pathlib import Path

RATE = 0.95  # of the 100 GET and 20 POST a second, else the window was not observed

# The words of the product for each kind of failure. Fill in once rollouts/trial exists, from the messages
# the daemon writes; COUNTS is the "how many of how many requests broke" of the row and of the plan's example
# ("the new version failed 3 of 11 requests (500), the version before keeps serving").
COUNTS = re.compile(r"(\d+) of (\d+) requests?")
KIND = {
    "a": r"\b500\b",
    "b": r"\b500\b",
    "c": r"(?i)closed|no answer|without an answer|connection (ended|closed)",
    "d": r"(?i)exit",
    "e": r"(?i)no answer|nothing came|did not answer|timed? ?out|within 3 ?s|3 seconds",
    "f": r"\b500\b",
}

lines = []


def line(result, sentence, text):
    lines.append((result, sentence))
    print(f"{result} {sentence} {text}", flush=True)


def check(good, sentence, text):
    line("PASS" if good else "FAIL", sentence, text)


def read(path):
    if path.with_suffix(".jsonl.gz").exists():
        path, opener = path.with_suffix(".jsonl.gz"), gzip.open
    elif path.exists():
        opener = open
    else:
        return []
    with opener(path, "rt") as file:
        return [json.loads(x) for x in file if x.strip().endswith("}")]


class Run:
    def __init__(self, out):
        self.data = read(out / "data.jsonl")
        self.load = read(out / "load-web.jsonl")
        self.flaky = read(out / "load-flaky.jsonl")
        self.pods = read(out / "pods.jsonl")
        self.events = read(out / "events.jsonl")

    def of(self, kind):
        return [d for d in self.data if d["kind"] == kind]

    def sent(self, start, end, ingress=None, rows=None):
        return [r for r in (self.load if rows is None else rows)
                if start <= r["s"] < end and (ingress is None or r["g"] == ingress)]

    def requests(self, version, ingress=None):
        """What the pods of a bad version got."""
        return [x for x in self.pods if x["v"] == version and x["e"] == "req"
                and (ingress is None or x.get("g") == str(ingress))]


def ok(r):
    return r["st"] == 200 and r.get("v") is not None


def why(rows):
    """The failures by kind, short."""
    count = {}
    for r in rows:
        key = r.get("err") or f"{r['st']} {r.get('v')}"
        count[key] = count.get(key, 0) + 1
    return ", ".join(f"{n}x {k}" for k, n in sorted(count.items(), key=lambda x: -x[1])[:4]) or "none"


def rate(rows, seconds, ingresses=2):
    gets = sum(r["m"] == "G" for r in rows) / seconds
    posts = sum(r["m"] == "P" for r in rows) / seconds
    return gets >= RATE * 50 * ingresses and posts >= RATE * 10 * ingresses, f"{gets:.0f} GET/s, {posts:.0f} POST/s"


def env_of(value):
    if isinstance(value, dict):
        env = value.get("env")
        if isinstance(env, dict) and "VERSION" in env:
            return env
        value = list(value.values())
    if isinstance(value, list):
        for item in value:
            if (found := env_of(item)) is not None:
                return found
    return None


def names(text, letter):
    """The counts and the kind of failure in one message, or None."""
    counts = COUNTS.search(text)
    if not counts or not re.search(KIND[letter], text[:counts.start()] + " " + text[counts.end():]):
        return None
    return int(counts.group(1)), int(counts.group(2))


def case(run, c, only=None):
    letter, old = c["letter"], c["old"]
    tag = lambda n: f"({n}){letter}"
    want = lambda n: only is None or n in only
    end = c.get("t_taken") or c["t_good"] + 90
    rows = run.sent(c["t_deploy"], end)
    kept, speed = rate(rows, end - c["t_deploy"])
    new = run.requests(letter)
    print(f"INFO case ({letter}) {c['mode']}: {len(rows)} requests from the deploy to the next version's "
          f"takeover ({speed}), {len(new)} reached the bad pods, answers by the bad version "
          f"{sum(r.get('v') == letter for r in rows)}")
    if c["first_broken"] is None:
        for n in (1, 2, 3):
            if want(n):
                line("NOT OBSERVED", tag(n), "no request broke at the bad version within 60 s")
    else:
        posts_most = 15 if letter == "e" else 10
        for n, method, most in ((1, "G", 0), (2, "P", posts_most)):
            if not want(n):
                continue
            failed = [r for r in rows if r["m"] == method and not ok(r)]
            later = sum(r["s"] >= c["t_good"] for r in failed)
            text = (f"{'GET' if method == 'G' else 'POST'} failed {len(failed)} of {sum(r['m'] == method for r in rows)}"
                    f" (at most {most}); {later} of them after the good version was deployed; {why(failed)}")
            if not kept:
                line("NOT OBSERVED", tag(n), f"the load fell behind ({speed}); {text}")
            else:
                check(len(failed) <= most, tag(n), text)
        if want(3):
            start, seconds = c["window_start"], c["window"]
            window = run.sent(start, start + seconds)
            other = [r for r in window if not (r["st"] == 200 and r.get("v") == old)]
            kept_window, speed = rate(window, seconds)
            late = sum(1 for r in run.load if start <= r["e"] < start + seconds
                       and not (r["st"] == 200 and r.get("v") == old))
            got = sum(x["t"] >= start for x in new)
            text = (f"{len(window) - len(other)} of {len(window)} requests sent in the {seconds:.0f} s from "
                    f"{start - c['first_broken']:.0f} s after the first broken one are answered by {old}; others: "
                    f"{why(other)} [INFO: {late} answers that arrived in that time are not {old}'s; {got} requests "
                    f"reached the bad pods in it or later]")
            if not kept_window:
                line("NOT OBSERVED", tag(3), f"the load fell behind ({speed}); {text}")
            else:
                check(not other, tag(3), text)
    if only is not None:
        return

    before = {x["id"]: x for x in c["before"] if x["app"] == "web" and x["v"] == old and x["running"]}
    after = {x["id"]: x for x in c["after"]}
    stopped = [i for i, x in before.items() if i not in after or not after[i]["running"]]
    restarted = [i for i, x in before.items() if i in after
                 and (after[i]["started"], after[i]["restarts"]) != (x["started"], x["restarts"])]
    moves = [e for e in run.events if e["id"] in before and c["t_deploy"] <= e["t"] <= c["t_after"]]
    first_move = min((e["t"] for e in moves), default=None)
    check(len(before) == 3 and not stopped and not restarted and not moves, tag(4),
          f"of {len(before)} old containers {len(stopped)} stopped, {len(restarted)} restarted, {len(moves)} "
          f"Docker events" + (f", the first {first_move - c['t_deploy']:.1f} s after the deploy" if moves else ""))

    deployment, status = c["deployment"], c["status"]
    message = status.get("message") or ""
    matching = [(e["type"], found) for e in c["events"]
                if (found := names(json.dumps(e.get("data")), letter)) is not None]
    counted = names(message, letter)
    plausible = True
    if counted and letter != "d":
        plausible = 1 <= counted[0] <= counted[1] <= len(new) + 3
    check(deployment.get("state") == "failed" and status.get("state") == "failed" and counted is not None
          and len(matching) == 1 and plausible, tag(5),
          f"deploy {deployment.get('state')}, status {status.get('state')} {message!r}, events that name kind and "
          f"counts: {len(matching)} {[t for t, _ in matching]}, counts plausible against {len(new)} requests that "
          f"reached the bad pods: {'yes' if plausible else 'no'}")

    env = env_of(c["declaration"]) or {}
    check(env.get("VERSION") == letter and env.get("MODE") == c["mode"], tag(6),
          f"the declaration returned is VERSION {env.get('VERSION')} MODE {env.get('MODE')}, deployed {letter}")

    taken = c.get("t_taken")
    check(taken is not None and c["good_deployment"].get("state") == "ready" and not c["left"], tag(7),
          (f"{c['good']} took over {taken - c['t_good']:.1f} s after its deploy" if taken else
           f"{c['good']} did not take over within 90 s")
          + f", its deploy {c['good_deployment'].get('state')}, other containers left {len(c['left'])}")


def ten(run, d):
    old, ready, broke = d["old"], d["ready"], d["first_broken"]
    if ready is None or d["t_third"] - ready > 10:
        line("NOT OBSERVED", "(10)", "the third version was not deployed within the 10 s trial of (a)")
        return
    start = (broke if broke is not None else ready) + 3
    window = run.sent(start, d["t_end"])
    other = [r for r in window if not (r["st"] == 200 and r.get("v") in (old, "t10"))]
    third = min((r["e"] for r in run.load if r["s"] >= d["t_third"] and r.get("v") == "t10" and r["st"] == 200),
                default=None)
    olds = {x["id"] for x in d["before"] if x["app"] == "web" and x["v"] == old and x["running"]}
    early = [e for e in run.events if e["id"] in olds and e["action"] == "die" and e["t"] >= d["t_deploy"]
             and (third is None or e["t"] < third)]
    left = [x for x in d["after"] if x["running"] and x["v"] == "a10"]
    late_a = 0 if d["t_taken"] is None else sum(r.get("v") == "a10" for r in run.sent(d["t_taken"], d["t_end"]))
    failed = [r for r in run.sent(d["t_deploy"], d["t_end"]) if not ok(r)]
    check(not other and not early and third is not None and d["t_taken"] is not None
          and d["third"].get("state") == "ready" and not left and not late_a, "(10)",
          f"third deployed {d['t_third'] - ready:.2f} s after (a) got ready; from {start - ready:.1f} s after that "
          f"{len(window) - len(other)} of {len(window)} requests answered by {old} or t10 (others: {why(other)}); "
          f"{len(early)} of {len(olds)} old containers stopped before t10 answered; t10 "
          f"{'took over' if d['t_taken'] else 'did not take over'}, its deploy {d['third'].get('state')}; "
          f"containers of (a) left {len(left)}, its answers after the takeover {late_a} "
          f"[INFO: deploy of (a) {d['first'].get('state')}, failed requests in all {len(failed)}]")


def eight(run, steps):
    good = []
    for d in steps:
        answers = run.sent(d["t_over"] + 0.5, d["t_over"] + 3.5, rows=run.flaky)
        others = sum(r.get("v") != d["version"] for r in answers)
        taken = d["deployment"].get("state") == "ready" and not d["left"] and len(answers) > 200 and not others
        if taken:
            good.append(d)
        else:
            print(f"INFO (8) {d['version']}: deploy {d['deployment'].get('state')} "
                  f"{d['deployment'].get('message')!r}, {others} of {len(answers)} answers not its own, left {d['left']}")
    if not steps:
        line("NOT OBSERVED", "(8)", "no deploy was made")
        return
    rows = run.sent(steps[0]["t_deploy"], steps[-1]["t_over"] + 4, rows=run.flaky)
    share = sum(r["st"] == 500 for r in rows) / max(len(rows), 1)
    kept, speed = rate(rows, steps[-1]["t_over"] + 4 - steps[0]["t_deploy"])
    seconds = [d["t_over"] - d["t_deploy"] for d in steps]
    text = (f"{len(good)} of {len(steps)} deploys took over (20 asked); 500 to {100 * share:.1f}% of {len(rows)} "
            f"requests; {min(seconds):.1f} to {max(seconds):.1f} s each; {speed}")
    if not kept or not 0.08 <= share <= 0.12:
        line("NOT OBSERVED", "(8)", f"the load or the 10% was not as asked; {text}")
    else:
        check(len(good) == len(steps) == 20, "(8)", text)


def nine(run, d):
    how, version = d["how"], d["version"]
    tag = f"(9){'kill' if how == 'kill' else 'cut'}"
    name = "leader killed" if how == "kill" else "ingress 2 cut off from the controller"
    first = min((x["t"] for x in run.requests(version, 2 if how == "cut" else None)), default=None)
    proof = d["proof"]
    done = proof.get("unit") != "active" and proof.get("still_down") if how == "kill" else (
        proof.get("exit") == 0 and proof.get("reaches") is False)
    ingresses = sum(m["ingress"] for m in d["layout"])
    delay = None if first is None else d["landed"] - first
    print(f"INFO {tag} {name}: {proof}; {d['voters']} voters, {ingresses} ingress machines; the deploy was "
          f"{d['deployment'].get('state')}")
    if not done or ingresses != 2 or delay is None or delay > 1:
        line("NOT OBSERVED", tag, f"the fault did not land in the first second of the trial (done: {bool(done)}, "
             f"{'no request reached the version' if delay is None else f'{delay:.2f} s after its first request'})")
        return
    for ingress in (1, 2):
        sentence = f"{tag}{ingress}"
        broke = min((x["t"] for x in run.requests(version, ingress) if x["w"] != 200), default=None)
        if broke is None:
            line("NOT OBSERVED", sentence, f"ingress {ingress} saw no broken request")
            continue
        start = broke + 3
        window = run.sent(start, start + d["window"], ingress)
        other = [r for r in window if not (r["st"] == 200 and r.get("v") == d["old"])]
        reached = [x["t"] for x in run.requests(version, ingress) if x["t"] > start]
        last = max((x["t"] for x in run.requests(version, ingress)), default=broke)
        kept, speed = rate(window, d["window"], 1)
        text = (f"{name}, {delay:.2f} s after the first request; ingress {ingress}: last request to the new pods "
                f"{last - broke:.2f} s after the first broken one (at most 3), {len(reached)} later than that; "
                f"{len(window) - len(other)} of {len(window)} requests of the {d['window']:.0f} s after are answered "
                f"by {d['old']} (others: {why(other)})")
        if not kept:
            line("NOT OBSERVED", sentence, f"the load fell behind ({speed}); {text}")
        else:
            check(not reached and not other, sentence, text)


def main():
    out, mode = Path(sys.argv[1]), sys.argv[2]
    run = Run(out / "main")
    cases = {c["letter"]: c for c in run.of("case")}
    for error in run.of("error"):
        print(f"INFO step {error['step']} ended early: {error['error']}")
    if mode == "control":
        if "a" in cases:
            case(run, cases["a"], only=(1, 2, 3))
        failed = [s for r, s in lines if r == "FAIL"]
        good = {"(1)a", "(2)a", "(3)a"} <= set(failed)
        print(f"CONTROL {'held' if good else 'DID NOT HOLD'}: the trial that never fails failed {failed}")
        return 0 if good else 1
    for letter in "abcdef":
        if letter in cases:
            case(run, cases[letter])
        else:
            line("NOT OBSERVED", f"(1-7){letter}", "the case did not run")
    eight(run, run.of("eight"))
    nines = run.of("nine") + Run(out / "cut").of("nine")
    for how in ("kill", "cut"):
        found = [d for d in nines if d["how"] == how]
        if found:
            nine(run if how == "kill" else Run(out / "cut"), found[0])
        else:
            line("NOT OBSERVED", f"(9){how}", "it did not run")
    tens = run.of("ten")
    if tens:
        ten(run, tens[0])
    else:
        line("NOT OBSERVED", "(10)", "it did not run")
    k3s = out / "k3s" / "k3s.json"
    print(f"INFO k3s with (a), no bound: {json.loads(k3s.read_text()) if k3s.exists() else 'not measured'}")
    total = {r: sum(x == r for x, _ in lines) for r in ("PASS", "FAIL", "NOT OBSERVED")}
    print(f"SUMMARY {total}")
    return 0 if lines and total["PASS"] == len(lines) else 1


if __name__ == "__main__":
    sys.exit(main())
