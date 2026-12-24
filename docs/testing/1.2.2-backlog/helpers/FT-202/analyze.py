#!/usr/bin/env python3
"""FT-202: judge one run from the driver's and the sampler's logs, by EXPECTATIONS.md.

Usage: analyze.py DRIVER.jsonl[.gz] SAMPLER.jsonl[.gz]. Prints one CHECK line per sentence and app
and exits 1 when a CHECK fails. NOTE lines are observations that decide nothing.
"""

import gzip
import json
import sys
from collections import Counter

MACHINES = ["m1", "m2", "m3"]
BAD = {"die", "kill", "stop", "destroy", "oom"}
FAILED = []


def read(path):
    opener = gzip.open if path.endswith(".gz") else open
    with opener(path, "rt") as file:
        for line in file:
            if line.startswith("{"):
                yield json.loads(line)


driver = list(read(sys.argv[1]))
host = list(read(sys.argv[2]))
loads = [(r["t"], r["load"][0]) for r in host if r["k"] == "load"]


def load_at(t):
    return min(loads, key=lambda x: abs(x[0] - t))[1] if loads else "?"


def check(sentence, app, ok, text):
    print(f"CHECK {sentence} {app} {'PASS' if ok else 'FAIL'} {text}")
    if not ok:
        FAILED.append((sentence, app))


def note(sentence, app, text):
    print(f"NOTE {sentence} {app} {text}")


# Polls, with `same` lines filled in.
polls = {}
for r in driver:
    if r["k"] == "p":
        rows = polls.setdefault(r["a"], [])
        rows.append({**rows[-1], "t": r["t"]} if r.get("same") else r)
requests = {}
for r in driver:
    if r["k"] == "r":
        requests.setdefault(r["a"], []).append(r)
deploys = {(r["a"], r["phase"]): r for r in driver if r["k"] == "deploy"}
waits = {(r["a"], r["phase"]): r for r in driver if r["k"] == "wait"}
snaps = {(r["a"], r["when"]): r for r in driver if r["k"] == "snapshot"}
start = next(r for r in driver if r["k"] == "start")
period = start["period"]

# Docker samples, with `same` filled in; events.
samples = []
last = {}
for r in host:
    if r["k"] == "s":
        rows = last[r["m"]] if r.get("same") else r["c"]
        last[r["m"]] = rows
        samples.append((r["at"], r["m"], rows))
samples.sort(key=lambda s: s[0])
events = sorted((r for r in host if r["k"] == "e"), key=lambda r: r["at"])

print(f"RUN apps {start['only']} period {period} s")
for r in driver:
    if r["k"] == "machines":
        print("RUN machines", r["machines"][0])
    if r["k"] == "routes":
        check("setup", "all", not r["unanswered"], f"routes without v1 before the run: {r['unanswered']}")
counts = Counter(r["k"] for r in driver)
print(f"RUN api retries for a missing leader {counts['retry']}, poll or deploy errors {counts['error']}, "
      f"docker sample errors {sum(r['k'] == 'sample_error' for r in host)}, load samples {len(loads)}, "
      f"load min {min(float(x[1]) for x in loads)} max {max(float(x[1]) for x in loads)}")
for r in [r for r in driver if r["k"] in ("error", "retry")][:20]:
    print("RUN", r["k"], r.get("a"), r.get("where", r.get("what")), r["error"][:200])


def generation_of(app):
    return snaps[(app, "before")]["generation"]


def docker_rows(app, rows):
    return [row for row in rows if row[1].split("/")[0] == app]


def baseline_containers(app, zero):
    """{machine: set of running v1 container ids} at the last sample of each machine before zero."""
    out = {}
    for at, machine, rows in samples:
        if at < zero:
            out[machine] = {row[0] for row in docker_rows(app, rows) if row[3] == "running"}
    return out


def period_checks(app, sentence_old, window):
    zero, end = window
    g1 = generation_of(app)
    base = baseline_containers(app, zero)
    ids = set().union(*base.values()) if base else set()
    before = [p for p in polls[app] if p["t"] < zero]
    base_pods = sorted(p[0] for p in before[-1]["pods"] if p[1] == g1)
    inside = [p for p in polls[app] if zero <= p["t"] < end]
    gaps = [b["t"] - a["t"] for a, b in zip(inside, inside[1:])]
    bad_polls = []
    most_new = 0
    for p in inside:
        old = [x for x in p["pods"] if x[1] == g1]
        most_new = max(most_new, len([x for x in p["pods"] if x[1] > g1]))
        if sorted(x[0] for x in old) != base_pods or not all(x[2] for x in old):
            bad_polls.append(p)
    bad_samples = []
    state = {}
    new_running = new_any = 0
    seen = Counter()
    for at, machine, rows in samples:
        if not zero <= at < end:
            continue
        seen[machine] += 1
        mine = docker_rows(app, rows)
        state[machine] = mine
        running = {row[0] for row in mine if row[3] == "running"}
        if not base.get(machine, set()) <= running:
            bad_samples.append((at, machine))
        newer = [row for rows_ in state.values() for row in rows_ if int(row[2]) > g1]
        new_any = max(new_any, len(newer))
        new_running = max(new_running, len([row for row in newer if row[3] == "running"]))
    touched = [e for e in events if e["id"] in ids and e["action"] in BAD and zero <= e["at"] < end]
    new_ids = {e["id"] for e in events if e["alloc"].split("/")[0] == app and e["gen"] and int(e["gen"]) > g1
               and zero <= e["at"] < end}
    starts = [e for e in events if e["id"] in new_ids and e["action"] == "start"]
    ok = (len(base_pods) == 3 and len(ids) == 3 and inside and not bad_polls and not bad_samples and not touched
          and set(seen) == set(MACHINES))
    check(sentence_old, app, ok,
          f"v1 pods {base_pods} containers {sorted(x[:12] for x in ids)}; {end - zero:.1f} s, {len(inside)} polls "
          f"(longest gap {max(gaps, default=0):.2f} s), {sum(seen.values())} docker samples {dict(seen)}; polls without "
          f"the 3 ready: {len(bad_polls)}; samples without the 3 running: {len(bad_samples)}; die/kill/stop/destroy "
          f"events on them: {len(touched)}")
    if touched:
        note(sentence_old, app, "first events on v1 containers: " + str(
            [(e["action"], e["id"][:12], round(e["at"] - zero, 1)) for e in touched[:6]]))
    if bad_polls:
        first = bad_polls[0]
        note(sentence_old, app, f"first bad poll at {first['t'] - zero:.1f} s: {first['pods']}")
    note("new", app, f"most newer-generation pods in one poll {most_new}; most newer-generation containers running "
         f"{new_running}, in any state {new_any}; distinct new containers {len(new_ids)}, starts {len(starts)}, "
         f"first start {starts[0]['at'] - zero:.1f} s after the deploy was sent" if starts else
         f"most newer-generation pods in one poll {most_new}; containers running {new_running}, any {new_any}; no start")
    return most_new, new_running, new_any, starts


def request_counts(app, a, b):
    inside = [r for r in requests.get(app, []) if a <= r["s"] < b]
    bodies = Counter((r["code"], r["b"]) for r in inside)
    bad = [r for r in inside if not (r["code"] == 200 and r["b"] == "v1")]
    return inside, bodies, bad


def failed_time(app, sentence, bound, zero, end, dep, from_update=False):
    mine = [p for p in polls[app] if p["dep"] == dep and zero <= p["t"] < end]
    first = next((p for p in mine if p["state"] == "failed"), None)
    if first is None:
        check(sentence, app, False, f"never read failed in {end - zero:.0f} s; last state {mine[-1]['state'] if mine else None}")
        return
    after = [p for p in mine if p["t"] > first["t"] and p["state"] != "failed"]
    g1 = generation_of(app)
    placed = sorted(x[6] for p in mine for x in p["pods"] if x[1] > g1 and x[6])
    # Criterion 4 counts from the start of the new pod (its placement), criterion 14 from the update.
    from_pod = first["t"] - placed[0] if placed else None
    taken = first["t"] - zero if from_update else from_pod
    what = "the deploy was sent" if from_update else "the new pod was placed"
    check(sentence, app, taken is not None and taken <= bound and not after,
          f"failed {first['t'] - zero:.1f} s after the deploy was sent, "
          f"{'no new pod was placed' if from_pod is None else f'{from_pod:.1f} s after the first new pod was placed'}; "
          f"judged: {taken if taken is None else round(taken, 1)} s from when {what} (bound {bound} s); load "
          f"{load_at(first['t'])}; later polls not failed: {len(after)}; message: {first['message']}")


def history_check(app, sentence, when):
    before, after = snaps[(app, "before")], snaps[(app, when)]
    added = [h for h in after["history"] if h not in before["history"]]
    image = deploys[(app, "v2")]["image"]
    ok = len(added) == 1 and len(after["history"]) == len(before["history"]) + 1 and added[0][1] == image and after["image"] == image
    check(sentence, app, ok, f"history before {[h[0] for h in before['history']]}, at the end of the period "
          f"{[h[0] for h in after['history']]}; added images {[h[1].rsplit('/', 1)[-1] for h in added]}; declared image "
          f"{after['image'].rsplit('/', 1)[-1]}; app revision {after['revision']}, v2 deploy revision {deploys[(app, 'v2')]['revision']}")


def fix_check(app, sentence, bound):
    if (app, "fix") not in deploys:
        check(sentence, app, False, "no fixed redeploy in this run")
        return
    d = deploys[(app, "fix")]
    mine = [p for p in polls[app] if p["dep"] == d["dep"]]
    ready = next((p for p in mine if p["state"] == "ready"), None)
    wait = waits.get((app, "fix"), {})
    if ready is None:
        check(sentence, app, False, f"the fixed redeploy never read ready; wait_ready {wait}")
        return
    took = ready["t"] - d["sent"]
    later = next((p for p in mine if p["t"] >= ready["t"] + 5), ready)
    gen = snaps[(app, "fixed")]["generation"]
    pods = later["pods"]
    final = {}
    for at, machine, rows in samples:
        if at <= later["t"] + 2:
            final[machine] = docker_rows(app, rows)
    containers = [row for rows in final.values() for row in rows]
    old_running = [row for row in containers if int(row[2]) < gen and row[3] == "running"]
    clean = (len(pods) == 3 and all(x[2] and x[1] == gen for x in pods) and not any(x[3] == "failed" for x in pods)
             and len([row for row in containers if row[3] == "running"]) == 3 and not old_running)
    check(sentence, app, took <= bound and clean and wait.get("state") == "ready",
          f"ready {took:.1f} s after the fixed redeploy was sent (bound {bound} s), load {load_at(ready['t'])}; "
          f"wait_ready {wait.get('state')}; pods {[(x[0], x[1], x[2], x[3]) for x in pods]}; containers "
          f"{[(row[0][:12], row[2], row[3]) for row in containers]}")


def wait_failed(app, sentence, zero):
    w = waits.get((app, "v2"), {})
    check(sentence, app, w.get("raised") == "DeploymentError" and w.get("state") == "failed",
          f"wait_ready raised {w.get('raised')} state {w.get('state')} "
          f"{(w['t'] - zero) if w else float('nan'):.1f} s after the deploy was sent: {w.get('error', '')[:220]}")


fix_sent = {a: d["sent"] for (a, phase), d in deploys.items() if phase == "fix"}


def window(app):
    zero = deploys[(app, "v2")]["sent"]
    return zero, fix_sent.get(app, zero + period)


for app in start["only"]:
    if (app, "v2") not in deploys:
        check("setup", app, False, "the v2 deploy was not accepted")
        continue
    zero, end = window(app)
    dep = deploys[(app, "v2")]["dep"]
    note("setup", app, f"v2 deploy sent at {zero:.1f}, returned in {deploys[(app, 'v2')]['returned'] - zero:.2f} s, "
         f"load {load_at(zero)}, period {end - zero:.1f} s, image {deploys[(app, 'v2')]['image'].rsplit('/', 1)[-1][:40]}")
    inside, bodies, bad = request_counts(app, zero, end)
    if app in ("p-a", "p-b", "p-c", "p-e"):
        period_checks(app, "S3", (zero, end))
        note("S3", app, f"route requests in the period {len(inside)}, not v1: {len(bad)}, answers {dict(bodies)}"
             + (f", first not v1 at {bad[0]['s'] - zero:.1f} s" if bad else ""))
        failed_time(app, "S4", 605, zero, end, dep)
        history_check(app, "S5", "period_end")
        fix_check(app, "S6", 120)
        wait_failed(app, "spec-wait", zero)
    elif app == "p-d":
        mine = [p for p in polls[app] if p["dep"] == dep]
        states = Counter(p["state"] for p in mine)
        ready = next((p for p in mine if p["state"] == "ready"), None)
        w = waits.get((app, "v2"), {})
        g1 = generation_of(app)
        last_pods = mine[-1]["pods"]
        ok = (states["failed"] == 0 and ready is not None and w.get("state") == "ready" and len(last_pods) == 3
              and all(x[2] and x[1] > g1 for x in last_pods))
        check("S7", app, ok, f"polls by state {dict(states)}; ready {(ready['t'] - zero) if ready else float('nan'):.1f} s "
              f"after the deploy was sent, load {load_at(ready['t']) if ready else '?'}; wait_ready {w.get('raised')} "
              f"{w.get('state')}; final pods {[(x[0], x[1], x[2], x[3]) for x in last_pods]}")
        creates = [e for e in events if e["alloc"].split("/")[0] == app and int(e["gen"]) > g1 and e["action"] == "create"]
        took = []
        for e in creates:
            slot, gen = e["alloc"].split("/")[2], int(e["gen"])
            became = next((p for p in mine if p["t"] > e["at"] and any(
                x[0].split(":")[1] == slot and x[1] == gen and x[2] for x in p["pods"])), None)
            took.append((e["alloc"], round(e["at"] - zero, 1), round(became["t"] - e["at"], 1) if became else None))
        note("S7", app, f"new containers (slot, created s after the deploy, ready s after its creation): {took}")
        bodies_all = request_counts(app, zero, mine[-1]["t"])[1]
        note("S7", app, f"route answers during the rollout {dict(bodies_all)}")
        history_check(app, "spec-history", "end")
    elif app.startswith("l-"):
        most_new, new_running, new_any, _ = period_checks(app, "S11", (zero, end))
        check("S12", app, most_new <= 1 and new_running <= 1,
              f"most new pods in one poll {most_new}, most new containers running {new_running}, in any state {new_any}")
        check("S13", app, not bad and len(inside) >= 0.99 * (end - zero),
              f"{len(inside)} requests in {end - zero:.1f} s, {len(bad)} not 200 v1, answers {dict(bodies)}")
        failed_time(app, "S14", 660, zero, end, dep, from_update=True)
        wait_failed(app, "S14-wait", zero)
        history_check(app, "spec-history", "period_end")
        fix_check(app, "S15", 180)
    elif app == "crash":
        inside, bodies, bad = request_counts(app, zero, zero + min(300, period))
        check("S8", app, not bad and len(inside) >= 0.99 * min(300, period),
              f"{len(inside)} requests from the deploy to {min(300, period):.0f} s after it, {len(bad)} failed, answers "
              f"{dict(bodies)}; load at start {load_at(zero)} and end {load_at(zero + min(300, period))}")
        period_checks(app, "crash-old", (zero, end))
        all_in = request_counts(app, zero, end)
        note("S8", app, f"over the whole period {len(all_in[0])} requests, {len(all_in[2])} failed")
        starts = [e for e in events if e["alloc"].split("/")[0] == app and e["action"] in ("start", "die")
                  and e["at"] >= zero and e["at"] < zero + 300 and int(e["gen"]) > generation_of(app)]
        note("S8", app, "new container starts and exits in the 300 s (action, s after deploy, code): "
             + str([(e["action"], round(e["at"] - zero, 1), e["code"]) for e in starts][:40]))
        failed_time(app, "crash-failed", 605, zero, end, dep)
        fix_check(app, "crash-fix", 120)
    elif app == "room":
        g1 = generation_of(app)
        mine = [p for p in polls[app] if p["dep"] == dep and zero <= p["t"] < end]
        states = Counter(p["state"] for p in mine)
        placed = [e for e in events if e["alloc"].split("/")[0] == app and e["gen"] and int(e["gen"]) > g1
                  and zero <= e["at"] < end]
        note("spec-room", app, f"polls by state {dict(states)} over {end - zero:.1f} s; new containers created "
             f"{len(placed)}; new pods in the last poll "
             f"{[(x[0], x[3], x[4], x[5]) for x in mine[-1]['pods'] if x[1] > g1]}")
        period_checks(app, "spec-room-old", (zero, end))
        check("spec-room", app, states["failed"] == 0 and not placed,
              f"not failed in any of {len(mine)} polls up to {end - zero:.1f} s, past the 10 minutes; no new container")

if ("p-b", "rollback") in deploys:
    again, back = deploys[("p-b", "again")], deploys[("p-b", "rollback")]
    mine = [p for p in polls["p-b"] if p["dep"] == back["dep"]]
    ready = next((p for p in mine if p["state"] == "ready"), None)
    w_again, w_back = waits.get(("p-b", "again"), {}), waits.get(("p-b", "rollback"), {})
    images = {when: snaps[("p-b", when)]["image"].rsplit("/", 1)[-1]
              for when in ("failed_again", "rolled_back")}
    history = snaps[("p-b", "rolled_back")]["history"]
    check("spec-rollback", "p-b", ready is not None and w_again.get("state") == "failed" and w_back.get("state") == "ready",
          f"second exit-1 deploy: {w_again.get('state')}; declared then {images['failed_again']}; apps.rollback to revision "
          f"{back['to']} read ready {(ready['t'] - back['sent']) if ready else float('nan'):.1f} s after the call, "
          f"wait_ready {w_back.get('state')}; declared now {images['rolled_back']}; history revisions "
          f"{[h[0] for h in history]}; pods {[(x[0], x[1], x[2]) for x in mine[-1]['pods']] if mine else None}")

print(f"RESULT failed checks {len(FAILED)}: {FAILED}")
sys.exit(1 if FAILED else 0)
