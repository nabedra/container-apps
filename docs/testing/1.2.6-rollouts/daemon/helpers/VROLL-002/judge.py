"""Judges VROLL-002 from the files driver.py and k3s.py wrote. EXPECTED.md says what each line means.

    python3 judge.py OUT product      OUT holds main/, cut/ and k3s/; exit 0 only if every line is PASS
    python3 judge.py OUT control      OUT holds main/ with case (a); exit 0 only if (1), (2) and (3) FAIL
"""
import gzip
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

RATE = 0.95  # of the 100 GET and 20 POST a second, else the window was not observed

# The verdict sentence can be prefixed by batch or readiness context.
SUFFIX = r", the version before keeps serving\s*$"
REQUEST_VERDICT = re.compile(r"\bthe new version failed (\d+) of (\d+) requests \(([^)]+)\)" + SUFFIX)
EXIT_VERDICT = re.compile(r"\bthe new version exited with code (?:-?\d+|unknown) "
                          r"\((\d+) of (\d+) requests failed\)" + SUFFIX)
KIND = {
    "a": "500",
    "b": "500",
    "c": "connection closed without an answer",
    "e": "no answer within 3 s",
    "f": "500",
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
        key = f"{r.get('head_st', r['st'])} {r.get('v')}"
        if err := r.get("err"):
            key = f"{err} ({key})"
        count[key] = count.get(key, 0) + 1
    return ", ".join(f"{n}x {k}" for k, n in sorted(count.items(), key=lambda x: -x[1])[:4]) or "none"


def rate(rows, seconds, ingresses=(1, 2)):
    rates = {ingress: {method: sum(r["g"] == ingress and r["m"] == method for r in rows) / seconds
                      for method in ("G", "P")} for ingress in ingresses}
    kept = all(counts["G"] >= 50 * RATE and counts["P"] >= 10 * RATE for counts in rates.values())
    speed = ", ".join(f"m{i}: {counts['G']:.0f} GET/s, {counts['P']:.0f} POST/s" for i, counts in rates.items())
    return kept, speed


def late_wrong_replies(run, start, end, old, ingress=None):
    """HTTP heads of requests sent before the recovery window."""
    return [r for r in run.load if r["s"] < start <= r.get("a", float("inf")) < end
            and (ingress is None or r["g"] == ingress) and r.get("v") != old]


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
    if not isinstance(text, str):
        return None
    verdict = (EXIT_VERDICT if letter == "d" else REQUEST_VERDICT).search(text)
    if verdict is None:
        return None
    if letter != "d" and KIND[letter] not in verdict.group(3).split(", "):
        return None
    return int(verdict.group(1)), int(verdict.group(2))


def app_generation(deployment):
    apps = [app for app in deployment.get("apps", []) if app.get("app_id") == "web"]
    return apps[0].get("generation") if len(apps) == 1 else None


def app_events(events, generation):
    return [event for event in events if generation is not None
            and isinstance(data := event.get("data"), dict)
            and data.get("app_id") == "web" and data.get("generation") == generation]


def hang_baseline(run, hang, old):
    """The paired load start is the boundary; a retried hang can itself answer from old."""
    matches = [r for r in run.load if str(r["i"]) == hang.get("i") and str(r["g"]) == hang.get("g")
               and r["s"] <= hang["t"] <= r["e"]]
    where = f"request {hang.get('i')} from ingress {hang.get('g')} reached pod {hang['id'][:12]} at {hang['t']:.6f}"
    if len(matches) != 1:
        return False, f"{where}; {len(matches)} matching load requests, need one"
    end = matches[0]["s"]
    baseline = run.sent(end - 60, end)
    kept, speed = rate(baseline, 60)
    old_fast = sum(r["st"] == 200 and r.get("v") == old and r["e"] - r["s"] <= 1 for r in baseline)
    return kept and old_fast == len(baseline), (
        f"{where}, started at {end:.6f}; {old_fast} of {len(baseline)} requests started in the minute before it "
        f"answered from {old} within 1 s ({speed})")


def case(run, c, only=None):
    letter, old = c["letter"], c["old"]
    tag = lambda n: f"({n}){letter}"
    want = lambda n: only is None or n in only
    end = c.get("t_taken") or c["t_good"] + 90
    rows = run.sent(c["t_deploy"], end)
    kept, speed = rate(rows, end - c["t_deploy"])
    new = run.requests(letter)
    ready = [x for x in run.pods if x["v"] == letter and x["e"] == "ready"]
    exits = [e for e in run.events if e["v"] == letter and e["action"] == "die"]
    breaking = [x["t"] for x in new if x["w"] != 200]
    qualified = bool(ready and breaking)
    first = min(breaking, default=None)
    if letter == "d":
        exited = min(exits, key=lambda e: e["t"], default=None)
        first = exited["t"] if exited else None
        qualified = exited is not None and any(x["id"] == exited["id"] and 3 <= first - x["t"] <= 4 for x in ready)
    elif letter == "e":
        first_hang = min((x for x in new if x["w"] == "hang"), key=lambda x: x["t"], default=None)
        first = first_hang["t"] + 3 if first_hang else None
    elif letter == "f":
        qualified = qualified and any(x["w"] == 200 and x["t"] < first for x in new)
    print(f"INFO case ({letter}) {c['mode']}: {len(rows)} requests from the deploy to the next version's "
          f"takeover ({speed}), {len(new)} reached the bad pods, answers by the bad version "
          f"{sum(r.get('v') == letter for r in rows)}")
    if first is None or not qualified:
        for n in (1, 2, 3):
            if want(n):
                line("NOT OBSERVED", tag(n), "the intended ready-and-breaking version was not observed")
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
            delay = {"b": 5, "d": 2}.get(letter, 3)
            start, seconds = first + delay, c["window"]
            window = run.sent(start, start + seconds)
            other = [r for r in window if not (r["st"] == 200 and r.get("v") == old)]
            kept_window, speed = rate(window, seconds)
            got = sum(x["t"] >= start for x in new)
            late = late_wrong_replies(run, start, start + seconds, old)
            text = (f"{len(window) - len(other)} of {len(window)} requests sent in the {seconds:.0f} s from "
                    f"{delay} s after the first broken one are answered by {old}; others: "
                    f"{why(other)}; {got} reached the bad pods after the window started; "
                    f"{len(late)} earlier requests returned a wrong version inside the window: {why(late)}")
            if seconds != 60:
                kept_window, speed = False, f"{seconds:g} s recorded, 60 s required"
            baseline_kept = True
            if letter == "e":
                baseline_kept, baseline = hang_baseline(run, first_hang, old)
                text += f"; baseline: {baseline}"
            if not kept_window:
                line("NOT OBSERVED", tag(3), f"the load fell behind ({speed}); {text}")
            elif not baseline_kept:
                line("NOT OBSERVED", tag(3), f"the minute of old-version replies within 1 s was not observed; {text}")
            else:
                check(not other and not late, tag(3), text)
    if only is not None:
        return

    before = {x["id"]: x for x in c["before"] if x["app"] == "web" and x["v"] == old and x["running"]}
    after = {x["id"]: x for x in c["after"]}
    stopped = [i for i, x in before.items() if i not in after or not after[i]["running"]]
    restarted = [i for i, x in before.items() if i in after
                 and (after[i]["started"], after[i]["restarts"]) != (x["started"], x["restarts"])]
    moves = [e for e in run.events if e["id"] in before and c["t_deploy"] <= e["t"] <= c["t_after"]]
    first_move = min((e["t"] for e in moves), default=None)
    observations = (f"of {len(before)} old containers {len(stopped)} stopped, {len(restarted)} restarted, "
                    f"{len(moves)} Docker events"
                    + (f", the first {first_move - c['t_deploy']:.1f} s after the deploy" if moves else ""))
    if stopped or restarted or moves:
        line("FAIL", tag(4), observations)
    elif len(before) != 3 or not c.get("watchers_alive"):
        line("NOT OBSERVED", tag(4), observations + "; missing baseline or Docker event stream")
    else:
        line("PASS", tag(4), observations)

    deployment, status = c["deployment"], c["status"]
    generation = app_generation(deployment)
    message = status.get("message") or ""
    matching = [(event["type"], found)
                for event in app_events(c["events"], generation)
                if (found := names(event["data"].get("message"), letter)) is not None]
    counted = names(message, letter)
    deployment_count = names(deployment.get("message"), letter)
    broken = sum(row["w"] != 200 for row in new)
    plausible = (counted is not None and 0 < counted[1] <= len(new) + 3
                 and (0 if letter == "d" else 3) <= counted[0] <= min(counted[1], broken + 3))
    check(deployment.get("state") == "failed" and status.get("state") == "failed"
          and generation == status.get("generation") and counted == deployment_count
          and matching == [("app.degraded", counted)] and plausible, tag(5),
          f"deploy {deployment.get('state')} {deployment_count}, status {status.get('state')} {message!r}, "
          f"generation {generation}, matching events {matching}, observed {broken} broken of {len(new)} "
          f"requests at the bad pods, totals plausible: {plausible}")

    env = env_of(c["declaration"]) or {}
    check(env.get("VERSION") == letter and env.get("MODE") == c["mode"], tag(6),
          f"the declaration returned is VERSION {env.get('VERSION')} MODE {env.get('MODE')}, deployed {letter}")

    taken = c.get("t_taken")
    check(taken is not None and c["good_deployment"].get("state") == "ready" and not c["left"], tag(7),
          (f"{c['good']} took over {taken - c['t_good']:.1f} s after its deploy" if taken else
           f"{c['good']} did not take over within 90 s")
          + f", its deploy {c['good_deployment'].get('state')}, other containers left {len(c['left'])}")


def ten(run, d):
    old, startup, ready, broke = d["old"], d.get("startup"), d["ready"], d["first_broken"]
    acked = d.get("t_third_acked")
    third_generation = app_generation(d["third"])
    updates = [event for event in app_events(d["events"], third_generation) if event["type"] == "app.updated"]
    committed = updates[0]["timestamp"] / 1000 if len(updates) == 1 else None
    verdicts = [e["timestamp"] / 1000 for e in app_events(d["events"], app_generation(d["first"]))
                if e["type"] == "app.degraded" and names(e["data"].get("message"), "a")]
    # Until an ingress has seen its third 500, it cannot yet have rejected this version.
    third_failures = [times[2] for ingress in (1, 2)
                      if len(times := sorted(x["t"] for x in run.requests("a10", ingress) if x["w"] == 500)) >= 3]
    earliest_verdict = min(verdicts + third_failures, default=float("inf"))
    # Event time comes from the Raft entry; the successful reply bounds when it committed.
    if (startup is None or ready is None or broke is None or committed is None or acked is None
            or not startup <= ready <= broke <= d["t_third"] <= acked < min(startup + 10, earliest_verdict)
            or committed + 0.001 < d["t_third"] or committed > acked):
        line("NOT OBSERVED", "(10)", f"could not place the committed third deploy inside (a)'s active trial; "
             f"startup {startup}, ready {ready}, first broken {broke}, event {committed}, "
             f"deploy reply {acked}, earliest verdict {earliest_verdict}")
        return
    window_start = max(committed, d["t_third"])
    window = run.sent(window_start, d["t_end"])
    kept, speed = rate(window, d["t_end"] - window_start)
    other = [r for r in window if not (r["st"] == 200 and r.get("v") in (old, "t10"))]
    third = min((r["e"] for r in window if r.get("v") == "t10" and r["st"] == 200), default=None)
    olds = {x["id"] for x in d["before"] if x["app"] == "web" and x["v"] == old and x["running"]}
    early = [e for e in run.events if e["id"] in olds and e["action"] in ("die", "kill", "stop", "restart")
             and e["t"] >= d["t_deploy"] and (third is None or e["t"] < third)]
    left = [x for x in d["after"] if x["v"] == "a10"]
    bad_after = [x for x in run.requests("a10") if x["t"] >= committed]
    if not kept or len(olds) != 3 or not d.get("watchers_alive"):
        line("NOT OBSERVED", "(10)", f"baseline or load incomplete: {len(olds)} old pods, {speed}")
        return
    check(not other and not early and third is not None and d["t_taken"] is not None
          and d["third"].get("state") == "ready" and not left
          and not any(x["t"] >= d["t_taken"] for x in bad_after), "(10)",
          f"third committed {committed - ready:.3f} s after readiness and {committed - broke:.3f} s after first 500; "
          f"{len(window) - len(other)} of {len(window)} requests since commit answered by {old} or t10 "
          f"(others: {why(other)}); {len(early)} events stopping old pods before t10 answered; "
          f"third deploy {d['third'].get('state')}, took over: {d['t_taken'] is not None}; "
          f"{len(left)} containers of (a) left, {len(bad_after)} requests reached them after the third commit")


def pod_upstream(pod, docker, observed, live, ended):
    """A Docker start, a contiguous pod sequence, and a checkpoint covering its lifetime."""
    starts = [event for event in docker if event["action"] == "start"]
    died = [event for event in docker if event["action"] == "die"]
    opened = [event for event in observed if event["e"] == "start"]
    if len(starts) != 1 or len(opened) != 1:
        return [], f"pod {pod[:12]} has {len(starts)} Docker starts and {len(opened)} app starts"
    start, app_start = starts[0], opened[0]
    machine, version, host = start["m"], start["v"], app_start["pod"]
    replies = []
    checkpoint, final = None, False
    for event in observed:
        if (event["m"], event["v"], event["pod"]) != (machine, version, host):
            return [], f"pod {pod[:12]} has conflicting machine, version or hostname"
        if event["e"] not in ("upstream", "upstream_checkpoint"):
            continue
        if final:
            return [], f"pod {pod[:12]} has observations after its final checkpoint"
        if event["e"] == "upstream":
            if event["first"] != len(replies) + 1:
                return [], f"pod {pod[:12]} has a gap or duplicate at upstream offset {len(replies) + 1}"
            replies.extend(event["replies"])
        else:
            if event["n"] != len(replies):
                return [], f"pod {pod[:12]} checkpoint has {event['n']} replies but captured {len(replies)}"
            checkpoint, final = event["t"], event["final"]
    if live:
        covered = checkpoint is not None and checkpoint >= ended
    else:
        covered = final and len(died) == 1 and checkpoint <= died[0]["t"]
    if not covered:
        return [], f"pod {pod[:12]} has no checkpoint covering its {'load window' if live else 'retirement'}"
    return [(t, version, ident, ingress, method, status) for t, ident, ingress, method, status in replies], None


def flaky_upstream(run, steps, clients):
    start, end = run.of("eight_start"), run.of("eight_end")
    snapshots = start + steps + end
    if len(start) != 1 or len(end) != 1 or any("pods" not in snapshot for snapshot in snapshots):
        return [], ["missing flaky pod inventories or end of load"]
    end = end[0]
    issues = []
    if not end["watchers_alive"] or end["t_end"] < max((r["e"] for r in clients.values()), default=0):
        issues.append("the watchers or measurement did not cover the full client load")
    live = {c["id"] for c in end["pods"]}
    expected = {c["id"]: (c["m"], c["v"]) for snapshot in snapshots for c in snapshot["pods"]}
    docker, observed = defaultdict(list), defaultdict(list)
    for event in run.events:
        if event["mode"] == "p10":
            docker[event["id"]].append(event)
    for event in run.pods:
        if event["mode"] == "p10":
            observed[event["id"]].append(event)
    replies = []
    for pod in sorted(expected.keys() | docker.keys() | observed.keys()):
        if pod in expected and not any((event["m"], event["v"]) == expected[pod] for event in docker[pod]):
            issues.append(f"pod {pod[:12]} is missing its matching Docker lifecycle")
        received, problem = pod_upstream(pod, docker[pod], observed[pod], pod in live, end["t_end"])
        if problem:
            issues.append(problem)
        replies.extend(received)
    return replies, issues


def share(replies):
    failures = sum(row[-1] == 500 for row in replies)
    fraction = failures / len(replies) if replies else 0
    return fraction, f"{failures}/{len(replies)} ({fraction:.1%})"


def eight(run, steps):
    if not steps:
        line("NOT OBSERVED", "(8)", "no deploy was made")
        return
    good = 0
    for d in steps:
        answers = run.sent(d["t_over"] + 0.5, d["t_over"] + 3.5, rows=run.flaky)
        others = sum(r.get("v") != d["version"] or r["st"] not in (200, 500) for r in answers)
        kept, _ = rate(answers, 3)
        if d["deployment"].get("state") == "ready" and not d["left"] and kept and not others:
            good += 1
        else:
            print(f"INFO (8) {d['version']}: deploy {d['deployment'].get('state')} "
                  f"{d['deployment'].get('message')!r}, {others} of {len(answers)} requests did not complete "
                  f"with its own 200 or 500, left {d['left']}")

    # Retain the original client window. Attribute each upstream attempt by when the pod handled it.
    start, end = steps[0]["t_deploy"], steps[-1]["t_over"] + 4
    rows = run.sent(start, end, rows=run.flaky)
    kept, speed = rate(rows, end - start)
    clients = {str(r["i"]): r for r in run.flaky}
    replies, issues = flaky_upstream(run, steps, clients)
    if len(clients) != len(run.flaky):
        issues.append("duplicate client request IDs")
    by_id = defaultdict(list)
    unpaired = 0
    for reply in replies:
        at, _, ident, ingress, method, status = reply
        client = clients.get(ident)
        if (client is None or ingress != str(client["g"]) or method != {"G": "GET", "P": "POST"}[client["m"]]
                or at < client["s"] or status not in (200, 500)):
            unpaired += 1
        else:
            by_id[ident].append(reply)
    if unpaired:
        issues.append(f"{unpaired} upstream responses cannot be paired to their load request")
    missing = sum(
        r.get("v") is not None and r.get("head_st", r["st"]) in (200, 500)
        and not any(at <= r["a"] and version == r["v"] and status == r.get("head_st", r["st"])
                    for at, version, _, _, _, status in by_id[str(r["i"])])
        for r in run.flaky
    )
    if missing:
        issues.append(f"{missing} client 200/500 response headers have no matching upstream response")

    old, new = [], []
    previous = "fl0"
    for index, d in enumerate(steps):
        until = steps[index + 1]["t_deploy"] if index + 1 < len(steps) else end
        window = [r for r in replies if d["t_deploy"] <= r[0] < until]
        before = [r for r in window if r[1] == previous]
        after = [r for r in window if r[1] == d["version"]]
        old.extend(before)
        new.extend(after)
        print(f"INFO (8) {previous} -> {d['version']}: upstream 500s old {share(before)[1]}, "
              f"new {share(after)[1]}, other versions {len(window) - len(before) - len(after)} replies")
        if not before or not after:
            issues.append(f"{previous} -> {d['version']} lacks {'old' if not before else 'new'} upstream replies")
        previous = d["version"]

    for method, name in (("G", "GET"), ("P", "POST")):
        selected = [r for r in rows if r["m"] == method]
        visible = sum(r["st"] == 500 for r in selected)
        attempts = [len(by_id[str(r["i"])]) for r in selected]
        print(f"INFO (8) {name}: client 500s {visible}/{len(selected)}, "
              f"{sum(attempts)} upstream replies, {sum(n > 1 for n in attempts)} requests with multiple "
              f"upstream attempts, {attempts.count(0)} without an upstream reply")
    old_share, old_text = share(old)
    new_share, new_text = share(new)
    seconds = [d["t_over"] - d["t_deploy"] for d in steps]
    text = (f"{good} of {len(steps)} deploys took over (20 asked); upstream 500s old {old_text}, new {new_text}, "
            f"{len(replies)} upstream replies in the whole run; {min(seconds):.1f} to {max(seconds):.1f} s each; {speed}")
    if not kept:
        line("NOT OBSERVED", "(8)", f"the load fell behind; {text}")
    elif issues:
        proof = "; ".join(issues[:6])
        line("NOT OBSERVED", "(8)", f"upstream proof incomplete ({len(issues)} trace issues: {proof}); {text}")
    else:
        in_band = 0.08 <= old_share <= 0.12 and 0.08 <= new_share <= 0.12
        if not in_band:
            text += "; each upstream cohort must be within 8–12%"
        check(in_band and good == len(steps) == 20, "(8)", text)


def nine(run, d):
    how, version = d["how"], d["version"]
    tag = f"(9){how}"
    name = "leader killed" if how == "kill" else "ingress 2 cut off from the controller"
    proof, startup, ready, first = d["proof"], d.get("startup"), d.get("ready"), d.get("first_routed")
    voters = set(d["voters"]) if isinstance(d["voters"], list) else set()
    ingresses = {m["m"] for m in d["layout"] if m["ingress"]}
    if how == "kill":
        done = (voters == {1, 2, 3} and proof.get("leader") in voters and proof.get("pid", 0) > 1
                and proof.get("exit") == 0 and proof.get("stop") == 0 and proof.get("unit") == "inactive"
                and proof.get("still_down") and proof.get("t_back", 0) - d["landed"] >= 45
                and proof.get("new_leader") in voters - {proof.get("leader")})
    else:
        blocked = {"out": 124, "in": 124}
        drops, drops_end = proof.get("drops", {}), proof.get("drops_end", {})
        done = (voters == {proof.get("from")} and proof.get("from") in {1, 3} and proof.get("cut") == 2
                and proof.get("exit") == 0 and proof.get("before") == {"out": 0, "in": 0}
                and proof.get("after") == blocked and proof.get("end") == blocked
                and all(drops.get(chain, 0) > 0 and drops_end.get(chain, 0) > drops[chain]
                        for chain in ("inbound", "outbound")))
    in_time = (startup is not None and ready is not None and first is not None
               and startup <= ready <= first <= d["began"] <= d["landed"] <= startup + 1)
    if how == "kill":
        verdicts = [e["timestamp"] / 1000 for e in app_events(d["events"], app_generation(d["deployment"]))
                    if e["type"] == "app.degraded" and names(e["data"].get("message"), "a")]
        in_time = in_time and not any(at <= d["landed"] for at in verdicts)
    print(f"INFO {tag} {name}: {proof}; voters {sorted(voters)}, ingress {sorted(ingresses)}; "
          f"startup {startup}, ready {ready}, first routed {first}, started {d['began']}, landed {d['landed']}; "
          f"deploy {d['deployment'].get('state')}")
    for ingress in (1, 2):
        sentence = f"{tag}{ingress}"
        if not done or ingresses != {1, 2} or not in_time or first is None or d["window"] != 60:
            line("NOT OBSERVED", sentence, "first-second fault, its proof, layout, or full observation window missing")
            continue
        requests = run.requests(version, ingress)
        broke = min((x["t"] for x in requests if x["w"] == 500), default=None)
        if broke is None:
            line("NOT OBSERVED", sentence, f"ingress {ingress} saw no broken request")
            continue
        start = broke + 3
        end = start + d["window"]
        if how == "cut" and proof.get("checked_at", 0) < end:
            line("NOT OBSERVED", sentence, "cut was not checked after the 60 s window")
            continue
        if how == "cut" and ingress == 2 and not any(x["t"] >= d["landed"] for x in requests if x["w"] == 500):
            line("NOT OBSERVED", sentence, "the isolated ingress was not observed trying the new version after the cut")
            continue
        window = run.sent(start, end, ingress)
        other = [r for r in window if not (r["st"] == 200 and r.get("v") == d["old"])]
        reached = [x["t"] for x in requests if x["t"] >= start]
        last = max(x["t"] for x in requests)
        kept, speed = rate(window, d["window"], (ingress,))
        late = late_wrong_replies(run, start, end, d["old"], ingress)
        summary = (f"{name} {d['landed'] - ready:.2f} s after readiness; last request routed to trial "
                   f"{last - broke:.2f} s after first 500 (at most 3), {len(reached)} after the deadline; "
                   f"{len(window) - len(other)} of {len(window)} answered by {d['old']}; others: {why(other)}; "
                   f"{len(late)} earlier requests returned a wrong version inside the window: {why(late)}")
        if not kept:
            line("NOT OBSERVED", sentence, f"the load fell behind ({speed}); {summary}")
        else:
            check(not reached and not other and not late, sentence, summary)


def report_control(run, c):
    """Record whether the broken generation graduated and served both methods."""
    deployment = c["deployment"]
    failed = [e for e in app_events(c["events"], app_generation(deployment))
              if e["type"] == "app.degraded" and names(e["data"].get("message"), "a")]
    active = [pod for pod in c["after"] if pod["app"] == "web" and pod["running"]]
    all_bad = len(active) == 3 and all(pod["v"] == "a" for pod in active)
    replies = run.sent(c["t_deploy"], c["t_good"])
    direct_bad = [r for r in replies if r["st"] == 500 and r.get("v") == "a"]
    got = {method: sum(r["m"] == method for r in direct_bad) for method in ("G", "P")}
    print(f"INFO control completion: deploy {deployment.get('state')}, all 3 live pods are (a): {all_bad}, "
          f"{len(failed)} rejection events, responses from (a): {got['G']} GET and {got['P']} POST at 500")


def main():
    out, mode = Path(sys.argv[1]), sys.argv[2]
    run = Run(out / "main")
    cases = {c["letter"]: c for c in run.of("case")}
    for error in run.of("error"):
        print(f"INFO step {error['step']} ended early: {error['error']}")
    if mode == "control":
        if "a" in cases:
            case(run, cases["a"], only=(1, 2, 3))
            report_control(run, cases["a"])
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
    comparison = json.loads(k3s.read_text()) if k3s.exists() else {}
    if comparison.get("rate_kept") and comparison.get("first_answer_of_a_s") is not None:
        line("PASS", "k3s", f"60 s comparison recorded with no bound: {comparison}")
    else:
        line("NOT OBSERVED", "k3s", f"60 s comparison incomplete: {comparison}")
    total = {r: sum(x == r for x, _ in lines) for r in ("PASS", "FAIL", "NOT OBSERVED")}
    print(f"SUMMARY {total}")
    return 0 if lines and total["PASS"] == len(lines) else 1


if __name__ == "__main__":
    sys.exit(main())
