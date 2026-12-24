#!/usr/bin/env python3
"""COR-211: judges the driver's polls against the runtime's own record.

Usage: analyze.py polls.jsonl[.gz] docker.jsonl[.gz] full|shake|control
Prints one line per check, `ok` or `FAILED`, with its numbers. Exits 1 when a check failed.
"""

import gzip
import json
import sys
from collections import Counter

polls_path, docker_path, MODE, V2_DIGEST = sys.argv[1:5]


def read(path):
    opener = gzip.open if path.endswith(".gz") else open
    with opener(path, "rt") as file:
        return [json.loads(line) for line in file if line.strip()]


DRIVER, DOCKER = read(polls_path), read(docker_path)
FAILED = []


def check(name, ok, detail):
    print(f"{'ok    ' if ok else 'FAILED'} {name}: {detail}")
    if not ok:
        FAILED.append(name)


def of(kind, **match):
    return [r for r in DRIVER if r["k"] == kind and all(r.get(k) == v for k, v in match.items())]


# ---- the runtime's record: one entry per start of a pod container ----------------------------

events = sorted((r for r in DOCKER if r["k"] == "e"), key=lambda r: r["t"])
ready_lines = sorted({(r["id"], r["t"]) for r in DOCKER if r["k"] == "ready"})
RUNS, open_runs, destroyed, created = [], {}, {}, {}
for e in events:
    if e["action"] == "create":
        created[e["id"]] = e
    elif e["action"] == "start":
        app, _, slot = e["alloc"].split("/")
        run = {"id": e["id"], "app": app, "slot": int(slot), "gen": e["gen"], "start": e["t"],
               "die": float("inf"), "ready": None, "m": e["m"]}
        RUNS.append(run)
        open_runs[e["id"]] = run
    elif e["action"] == "die" and e["id"] in open_runs:
        open_runs.pop(e["id"])["die"] = e["t"]
    elif e["action"] == "destroy":
        destroyed[e["id"]] = e["t"]
last_death = {}
for run in RUNS:  # in order of start
    since = max(run["start"] - 0.05, last_death.get(run["id"], 0))
    times = [t for i, t in ready_lines if i == run["id"] and since < t <= run["die"] + 0.5]
    run["ready"] = min(times) if times else None
    last_death[run["id"]] = run["die"]
BY_APP = {}
for run in RUNS:
    BY_APP.setdefault((run["app"], run["gen"]), []).append(run)


def all_ready_at(app, generation, wanted, instant):
    slots = {
        r["slot"] for r in BY_APP.get((app, generation), [])
        if r["ready"] is not None and r["ready"] <= instant and instant < r["die"] and r["slot"] < wanted
    }
    return len(slots) >= wanted


def held_in_window(apps, generations, sent, got):
    instants = {sent, got}
    for app in apps:
        for r in BY_APP.get((app, generations[app]), []):
            instants.update(t for t in (r["ready"], r["die"]) if t is not None and sent <= t <= got)
    probe = set()
    for t in instants:
        probe.update((t, t + 1e-6, t - 1e-6))
    return any(
        all(all_ready_at(app, generations[app], wanted, t) for app, wanted in apps.items())
        for t in probe if sent <= t <= got
    )


def why_not(apps, generations, sent):
    reasons = []
    for app, wanted in apps.items():
        runs = BY_APP.get((app, generations[app]), [])
        for slot in range(wanted):
            mine = [r for r in runs if r["slot"] == slot]
            was = [r for r in mine if r["ready"] is not None and r["ready"] <= sent]
            if any(sent < r["die"] for r in was):
                continue
            if was:
                died = max(r["die"] for r in was)
                reasons.append(("died", app, slot, round(sent - died, 3)))
            else:
                later = [r["ready"] for r in mine if r["ready"] is not None]
                reasons.append(("never ready yet", app, slot,
                                round(min(later) - sent, 3) if later else None))
    return reasons


DEPS = {r["id"]: r for r in of("dep")}
POLLS = of("p")
BY_DEP = {}
for p in POLLS:
    BY_DEP.setdefault(p["id"], []).append(p)
BY_TAG = {}
for r in of("dep"):
    BY_TAG.setdefault(r["tag"], r)


def polls_of(tag):
    return sorted(BY_DEP.get(BY_TAG[tag]["id"], []), key=lambda p: p["s"]) if tag in BY_TAG else []


def violations(polls, apps):
    found = []
    for p in polls:
        if p["st"] == "ready" and not held_in_window(apps, p["g"], p["s"], p["r"]):
            found.append({"id": p["id"], "s": p["s"], "r": p["r"], "why": why_not(apps, p["g"], p["s"])})
    return found


def shape(polls):
    states, out = [p["st"] for p in polls], []
    for s in states:
        if not out or out[-1][0] != s:
            out.append([s, 0])
        out[-1][1] += 1
    return " ".join(f"{s}x{n}" for s, n in out)


def cadence(polls):
    gaps = [b["s"] - a["s"] for a, b in zip(polls, polls[1:])]
    windows = sorted(p["r"] - p["s"] for p in polls)
    if not gaps:
        return "no polls"
    gaps.sort()
    return (f"{len(polls)} polls, gap median {gaps[len(gaps)//2]*1000:.0f} ms p99 {gaps[int(len(gaps)*.99)]*1000:.0f} ms "
            f"max {gaps[-1]:.2f} s, window median {windows[len(windows)//2]*1000:.0f} ms max {windows[-1]*1000:.0f} ms")


def waits(tag, name):
    return [w for w in of("wait") if w["tag"] == tag and w["name"] == name]


def one_wait(tag, name):
    found = waits(tag, name)
    return found[0] if found else {"result": "no answer recorded", "end": float("nan"), "start": float("nan"), "message": ""}


print(f"runtime record: {len(RUNS)} container starts, {sum(r['ready'] is not None for r in RUNS)} answered ready, "
      f"{sum(r['die'] != float('inf') for r in RUNS)} died")
errors = of("error")
check("driver errors", not errors, f"{len(errors)}" + "".join(f"; {e['where']}: {e['error']}" for e in errors[:5]))
print(f"       leader-election retries: {len(of('retry'))}; cluster: "
      + ", ".join(f"{c['label']}: leader m{int(c['leader'])} load {c['load']}" for c in of("cluster")))

# ---- (b) -------------------------------------------------------------------------------------
for name in ("b-held", "b-5s", "b-first"):
    v2, v3 = BY_TAG.get(f"{name}:v2"), BY_TAG.get(f"{name}:v3")
    if not v2 or not v3:
        check(f"(b) {name}", False, "not run")
        continue
    w = one_wait(f"{name}:v2", "v2 waiter")
    listing = of("listing", tag=name, when="before v3")[0]
    print(f"       (b) {name}: before v3, waiter waiting {listing['waiting']}, containers "
          f"{[(r[3], r[4]) for r in listing['rows']]} (generation, state)")
    check(f"(b) {name} the v2 waiter raises superseded", w["result"] == "DeploymentError superseded" and listing["waiting"],
          f"{w['result']}")
    check(f"(b) {name} within 2 s of the v3 commit", w["end"] - v3["sent"] <= 2.0 and w["result"] == "DeploymentError superseded",
          f"raised {w['end'] - v3['sent']:.3f} s after the v3 send, {w['end'] - v3['answered']:.3f} s after its answer "
          f"({v3['answered'] - v3['sent']:.3f} s), load {w.get('load')}")
    second = polls_of(f"{name}:v2")
    first_super = next((p for p in second if p["st"] == "superseded"), None)
    check(f"(b) {name} v2 never reads ready, superseded from the commit on",
          not any(p["st"] == "ready" for p in second) and first_super is not None
          and all(p["st"] == "superseded" for p in second if p["s"] >= v3["answered"]),
          f"{shape(second)}; first superseded poll answered "
          + (f"{first_super['r'] - v3['sent']:.3f} s after the v3 send" if first_super else "never"))
    third = polls_of(f"{name}:v3")
    ready = next((p for p in third if p["st"] == "ready"), None)
    if name != "b-held":
        v3run = [r for r in RUNS if r["app"] == name and r["start"] >= v3["sent"] and r["ready"]]
        check(f"(b) {name} v3 converges", ready is not None,
              (f"first ready poll {ready['r'] - v3['sent']:.3f} s after the send; its container answered ready "
               f"{min(r['ready'] for r in v3run) - v3['sent']:.3f} s after it" if ready and v3run else "never ready"))
        after = one_wait(f"{name}:v2", "v2 again, after v3 is ready")
        later = [p for p in second if ready and p["s"] > ready["r"]]
        check(f"(b) {name} v2 still superseded after v3 is ready",
              after["result"] == "DeploymentError superseded" and bool(later) and all(p["st"] == "superseded" for p in later),
              f"wait_ready: {after['result']}; {len(later)} polls after v3 read ready, all superseded "
              f"{all(p['st'] == 'superseded' for p in later)}")
        print(f"       (b) {name} v3 waiter: {one_wait(f'{name}:v3', 'v3')['result']}")
    else:
        print(f"       (b) b-held v3: {shape(third)}")

# ---- (a) -------------------------------------------------------------------------------------
v2 = BY_TAG.get("a:v2")
if v2:
    polls = polls_of("a:v2")
    ready = [p for p in polls if p["st"] == "ready"]
    span = polls[-1]["r"] - v2["sent"] if polls else 0
    want = {"full": 660, "shake": 40, "control": 110}[MODE]
    check("(a) status never ready", not ready and span >= want,
          f"{len(ready)} ready polls of {len(polls)}, over {span:.1f} s from the v2 send; {cadence(polls)}")
    w = one_wait("a:v2", "v2 waiter")
    failed = next((p for p in polls if p["st"] == "failed"), None)
    check("(a) wait_ready raises failed", w["result"] == "DeploymentError failed",
          f"{w['result']} at {w['end'] - v2['sent']:.1f} s; first failed poll "
          + (f"at {failed['r'] - v2['sent']:.1f} s" if failed else "none") + f"; message: {w['message']}")
    print(f"       (a) states: {shape(polls)}; messages: {[p['msg'] for p in polls if 'msg' in p]}")
    listing = of("listing", tag="a", when="end")
    if listing:
        print(f"       (a) containers at the end: {Counter((r[3], r[4]) for r in listing[0]['rows'])} (generation, state)")
    print(f"       (a) apps.status at the end: " + str([(r['state'], r['ready_pods'], r['running_pods']) for r in of('app', tag='a:end')]))
    again = BY_TAG.get("a:v2 again, unchanged")
    if again:
        other = polls_of("a:v2 again, unchanged")
        print(f"       beside: unchanged redeploy action {again['action']}, generations "
              f"{sorted({p['g']['a'] for p in other})} (v2: {sorted({p['g']['a'] for p in polls})}), states {shape(other)}")
    short = one_wait("a:v2", "beside: 30 s waiter")
    print(f"       beside: 30 s waiter: {short['result']} after {short['end'] - short['start']:.1f} s")
else:
    check("(a)", False, "not run")

# ---- (c) -------------------------------------------------------------------------------------
if MODE != "control":
    for name in ("c-ready", "c-rolling"):
        tag = f"{name}:v1"
        stop = of("stop", app=name)
        if tag not in BY_TAG or not stop:
            check(f"(c) {name}", False, "not run")
            continue
        stop = stop[0]
        polls = polls_of(tag)
        after = [p for p in polls if p["s"] >= stop["answered"]]
        check(f"(c) {name} deployment.status() reads stopped", bool(after) and all(p["st"] == "stopped" for p in after),
              f"{shape(polls)}; {len(after)} polls after the stop's answer")
        states = [(r["tag"].split(":")[1], r["state"], r["running_pods"]) for r in of("app", app=name)]
        check(f"(c) {name} apps.status().state is stopped", bool(states) and all(s[1] == "stopped" for s in states),
              f"(when, state, running pods) {states}")
        gone = of("listing", tag=name, when="after stop")[0]
        w = one_wait(tag, "after the pods are gone")
        check(f"(c) {name} wait_ready raises stopped with no pods",
              w["result"] == "DeploymentError stopped" and not gone["rows"] and not gone["pods"],
              f"{w['result']} after {w['end'] - w['start']:.3f} s; containers {gone['rows']}, pods {gone['pods']}")
    w = one_wait("c-rolling:v1", "waiting while it is stopped")
    stop = of("stop", app="c-rolling")
    if stop:
        before = of("listing", tag="c-rolling", when="before stop")[0]
        check("(c) c-rolling the waiter raises stopped", w["result"] == "DeploymentError stopped" and before["waiting"],
              f"{w['result']} {w['end'] - stop[0]['sent']:.3f} s after the stop was sent; before it: waiting {before['waiting']}, "
              f"{len(before['rows'])} containers running")

    # ---- (d) ---------------------------------------------------------------------------------
    batch, other = BY_TAG.get("d:batch"), BY_TAG.get("d:c")
    if batch and other:
        polls, mine = polls_of("d:batch"), polls_of("d:c")
        failed = next((p for p in polls if p["st"] == "failed"), None)
        ready = sum(p["st"] == "ready" for p in polls)
        w = one_wait("d:batch", "batch waiter")
        check("(d) the batch is not ready", ready == 0 and failed is not None and w["result"].startswith("DeploymentError"),
              f"{ready} ready polls of {len(polls)}: {shape(polls)}; failed at "
              + (f"{failed['r'] - batch['sent']:.1f} s" if failed else "never")
              + f"; wait_ready {w['result']} at {w['end'] - batch['sent']:.1f} s: {w['message']}")
        c = one_wait("d:c", "c waiter")
        first = next((i for i, p in enumerate(mine) if p["st"] == "ready"), None)
        unaffected = (c["result"] == "returned ready" and first is not None
                      and all(p["st"] == "ready" for p in mine[first:])
                      and not any(p["st"] == "failed" for p in mine))
        after_fail = sum(1 for p in mine if failed and p["s"] > failed["r"])
        check("(d) app C is unaffected", unaffected,
              f"{shape(mine)}; wait_ready {c['result']} at {c['end'] - other['sent']:.1f} s; {after_fail} polls after "
              f"the batch failed; apps.status at the end " + str([(r['app'], r['state'], r['ready_pods']) for r in of('app', tag='d:end')]))
    else:
        check("(d)", False, "not run")

    # ---- (e) ---------------------------------------------------------------------------------
    seeds = [1] if MODE == "shake" else list(range(1, 21))
    ends = {r["seed"]: r for r in of("seed_end")}
    all_found, per_seed, ready_total, poll_total, windows = [], [], 0, 0, []
    for seed in seeds:
        name = f"e{seed:02d}"
        deps = [r for r in of("dep") if r["tag"].startswith(name + ":")]
        polls = [p for d in deps for p in BY_DEP.get(d["id"], [])]
        found = violations(polls, {name: 2})
        all_found += [dict(v, seed=seed) for v in found]
        ready = [p for p in polls if p["st"] == "ready"]
        ready_total += len(ready)
        poll_total += len(polls)
        windows += [p["r"] - p["s"] for p in ready]
        ops = of("op", seed=seed)
        kills = [o for o in ops if o["op"] == "kill"]
        per_seed.append(
            f"       seed {seed:2d}: ops {','.join(ends.get(seed, {}).get('ops', []))}; {len(deps)} receipts, "
            f"{len(polls)} polls ({len(ready)} ready, {sum(p['st'] == 'superseded' for p in polls)} superseded, "
            f"{sum(p['st'] == 'stopped' for p in polls)} stopped, {sum(p['st'] == 'failed' for p in polls)} failed), "
            f"kills {sum(1 for o in kills if o.get('ok'))} done {sum(1 for o in kills if 'skipped' in o)} skipped, "
            f"last {ends.get(seed, {}).get('last')}, violations {len(found)}")
    print("\n".join(per_seed))
    kills = [o for o in of("op") if o["op"] == "kill"]
    windows.sort()
    died = [v for v in all_found if all(w[0] == "died" for w in v["why"])]
    check("(e) zero violations", not all_found and len(ends) == len(seeds) and ready_total > 0,
          f"{len(all_found)} violations in {ready_total} ready polls of {poll_total}, {len(ends)} of {len(seeds)} seeds, "
          f"{sum(1 for o in kills if o.get('ok'))} kills ({sum(1 for o in kills if 'skipped' in o)} skipped), "
          f"{sum(1 for o in of('op') if o['op'] == 'stop')} stops and {sum(1 for o in of('op') if o['op'] == 'start')} starts; ready-poll window median "
          + (f"{windows[len(windows)//2]*1000:.0f} ms max {windows[-1]*1000:.0f} ms" if windows else "none"))
    if all_found:
        lags = sorted(w[3] for v in died for w in v["why"])
        print(f"       (e) violations with only a died container: {len(died)}; with a slot never ready: "
              f"{len(all_found) - len(died)}; time from the death to the poll's send: "
              + (f"min {lags[0]} s, median {lags[len(lags)//2]} s, max {lags[-1]} s" if lags else "none"))
        for v in all_found[:60]:
            print(f"         seed {v['seed']} {v['id']} sent {v['s']} window {(v['r'] - v['s'])*1000:.0f} ms {v['why']}")

    # ---- (f) ---------------------------------------------------------------------------------
    v1, v2 = BY_TAG.get("f:v1"), BY_TAG.get("f:v2")
    listing = of("return_listing", tag="f")
    if v1 and v2 and listing:
        listing = listing[0]
        polls = polls_of("f:v2")
        gen2 = polls[0]["g"]["f"]
        old = [r for r in RUNS if r["app"] == "f" and r["gen"] < gen2]
        ready = [p for p in polls if p["st"] == "ready"]
        while_old = [p for p in ready if any(p["s"] < r["die"] for r in old)]
        found = violations(polls, {"f": 3})
        w = one_wait("f:v2", "v2 waiter")
        first_new = [r["ready"] for r in RUNS if r["app"] == "f" and r["gen"] == gen2 and r["ready"]]
        check("(f) never ready while any pod runs v1", not while_old and not found and len(old) == 3,
              f"{len(while_old)} ready polls sent while a v1 container ran, {len(found)} without 3 ready v2 pods, "
              f"{len(ready)} ready polls of {len(polls)}: {shape(polls)}; last v1 died "
              f"{max(r['die'] for r in old) - v2['sent']:.3f} s after the send, first ready poll "
              + (f"{ready[0]['r'] - v2['sent']:.3f} s" if ready else "never") + f"; {cadence(polls)}")
        new_ready = sorted(round(t - v2["sent"], 1) for t in first_new)
        print(f"       (f) v2 containers answered ready {new_ready} s after the send")
        pods_ok = len(listing["pods"]) == 3 and all(
            g == gen2 and image.endswith("@" + V2_DIGEST) and is_ready for _, g, image, _, is_ready in listing["pods"])
        check("(f) at the return every pod runs v2", w["result"] == "returned ready" and pods_ok,
              f"wait_ready {w['result']} at {w['end'] - v2['sent']:.3f} s; pods (generation, image, state, ready) "
              f"{[p[1:] for p in listing['pods']]} (v2 digest {V2_DIGEST}) listed {listing['pods_done'] - w['end']:.3f} s after the return")
        listed_old = [r for r in listing["rows"] if r[3] < gen2]
        existed = [i for i in {r["id"] for r in old} if destroyed.get(i, float("inf")) > w["end"]]
        check("(f) at the return no v1 container is listed", not listed_old and not existed,
              f"docker ps -a, {listing['listed'] - w['end']:.3f} to {listing['done'] - w['end']:.3f} s after the return: "
              f"{len(listed_old)} v1 containers {listed_old}, {len(listing['rows'])} in all; v1 containers not destroyed "
              f"at the return: {len(existed)}; the last v1 was destroyed "
              f"{w['end'] - max(destroyed.get(r['id'], float('inf')) for r in old):.3f} s before it")
    else:
        check("(f)", False, "not run")

# ---- the rule of (e) on every other ready poll -----------------------------------------------
others = []
for dep in of("dep"):
    if dep["tag"].startswith("e"):
        continue
    others += violations(BY_DEP.get(dep["id"], []), dep["apps"])
ready = sum(1 for p in POLLS if p["st"] == "ready" and not DEPS[p["id"]]["tag"].startswith("e"))
check("outside (e): every ready poll had its generation ready in the runtime", not others,
      f"{len(others)} violations in {ready} ready polls" + "".join(
          f"; {DEPS[v['id']]['tag']} {v['why']}" for v in others[:5]))

print(f"{len(FAILED)} checks failed" + (": " + "; ".join(FAILED) if FAILED else ""))
sys.exit(1 if FAILED else 0)
