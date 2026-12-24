#!/usr/bin/env python3
"""FT-203: judges OUT_DIR/data.jsonl[.gz]. Exit 0 when every check holds, 1 otherwise.

A pod is restarting from the first `kill` or `die` event of its container until the first ready
probe its new process passes (the container's own log line `ready200`); the narrower reading, until
Docker's `start` event, is computed beside it. Every such event counts, whatever caused it.
"""

import gzip
import json
import re
import sys
from collections import defaultdict
from datetime import datetime

path = sys.argv[1]
with (gzip.open if path.endswith(".gz") else open)(path, "rt") as file:
    rows = [json.loads(line) for line in file]
kinds = defaultdict(list)
for row in rows:
    kinds[row["k"]].append(row)

start = kinds["start"][0]
seeds = {int(s): v for s, v in start["seeds"].items()}
apps = kinds["deploy"][0]["apps"]
where = {a: {int(s): tuple(c) for s, c in slots.items()} for a, slots in kinds["pods"][0]["where"].items()}
t0 = kinds["t0"][0]["at"]
END = max(r["t"] for r in kinds["snap"])
failed = []


def stamp(text):
    return datetime.fromisoformat(re.sub(r"(\.\d{6})\d*", r"\1", text.replace("Z", "+00:00"))).timestamp()


def load_at(moment):
    samples = kinds["load"]
    return min(samples, key=lambda s: abs(s["t"] - moment))["load"] if samples else "?"


def check(name, ok, detail):
    print(f"{'ok    ' if ok else 'NOT OK'} {name}: {detail}")
    if not ok:
        failed.append(name)


def rel(moment):
    return "never" if moment is None else f"{moment - t0:.2f}"


events = defaultdict(list)  # container -> its events, in Docker's own order of time
for e in kinds["e"]:
    if e["alloc"]:
        events[e["cid"]].append(e)
for listed in events.values():
    listed.sort(key=lambda e: e["at"])
logs = {r["cid"]: [(stamp(t), text) for t, text in r["lines"]] for r in kinds["log"]}


def restarts(cid):
    """The restarts of a container after t0: stop signal, die, new start, first ready pass."""
    found, open_one = [], None
    for e in events[cid]:
        if e["at"] < t0:
            continue
        if e["action"] in ("kill", "die") and open_one is None:
            open_one = {"down": e["at"], "start": None, "ready": None}
        elif e["action"] == "start":
            one = open_one or {"down": e["at"], "start": None, "ready": None}
            one["start"] = e["at"]
            one["ready"] = next((t for t, line in logs.get(cid, []) if line == "ready200" and t > e["at"]), None)
            found.append(one)
            open_one = None
    return found + ([open_one] if open_one else [])


def most(intervals):
    """The largest number of intervals open at one instant: (count, when it was first reached)."""
    edges = sorted([(a, 1) for a, _ in intervals] + [(b, -1) for _, b in intervals], key=lambda x: (x[0], x[1]))
    best, when, now = 0, None, 0
    for moment, step in edges:
        now += step
        if now > best:
            best, when = now, moment
    return best, when


def restarting(app, until_key):
    return most([(r["down"], r[until_key] or END) for _, c in where[app].values() for r in restarts(c)])


def touched(cid):
    return [e["action"] for e in events[cid] if e["at"] >= t0 and e["action"] in ("kill", "die", "start", "stop")]


def polls(app):
    """(time asked, rows) of every poll of `apps.pods`; a repeated answer carries the one before."""
    last, out = None, []
    for r in sorted((r for r in kinds["p"] if r["a"] == app), key=lambda r: r["at"]):
        last = r.get("pods", last)
        out.append((r["at"], last))
    return out


def identity(app, slots):
    """The containers and start times of these slots in every snapshot after the baseline."""
    wrong, seen = [], 0
    for snap in kinds["snap"]:
        if snap["when"] not in ("baseline", "during", "end"):
            continue
        by_alloc = defaultdict(list)
        for machine, cid, alloc, state, started in snap["rows"]:
            by_alloc[alloc].append((machine, cid, state, started))
        seen += 1
        for slot in slots:
            found = by_alloc[f"{app}/main/{slot}"]
            first = first_start[where[app][slot][1]]
            if found != [(*where[app][slot], "running", first)]:
                wrong.append((snap["when"], round(snap["t"] - t0, 1), slot, found))
    return seen, wrong


first_start = {}
for snap in kinds["snap"]:
    if snap["when"] == "baseline":
        first_start = {cid: started for _, cid, _, _, started in snap["rows"]}


def flags(app, action):
    return [r for r in kinds["flag"] if r["a"] == app and r["action"] == action]


print(f"mode {start['mode']}; times are seconds after t0 unless said otherwise")
print("\n== the record is complete ==")
markers = kinds["marker"]
check("events.streams", len(markers) == 2 and all(len(m["seen"]) == 4 and len(m["alive"]) == 4 for m in markers),
      "; ".join(f"{m['tag']}: seen on {m['seen']}, streams alive {m['alive']}" for m in markers))
containers = [c for slots in where.values() for _, c in slots.values()]
unlike = [(c, sum(t == "proc start" for _, t in logs.get(c, [])), sum(e["action"] == "start" for e in events[c]))
          for c in containers]
unlike = [u for u in unlike if u[1] != u[2]]
check("events.match_logs", not unlike,
      f"{len(containers)} containers, {sum(e['action'] == 'start' for c in containers for e in events[c])} start events; "
      f"containers whose log has another number of process starts: {unlike[:5]}")
youngest = min(t0 - stamp(first_start[c]) for c in containers)
check("grace.passed", youngest >= start["grace_age"],
      f"the youngest container was {youngest:.1f} s old at t0 (wanted {start['grace_age']})")
ready_at = kinds["pods"][0]["t"]
early = [(c, e["action"], round(e["at"] - t0, 1)) for c in containers for e in events[c]
         if ready_at < e["at"] < t0 and e["action"] in ("kill", "die", "start")]
check("before.quiet", not early, f"container stops or starts between all-ready and t0: {early[:5]}")
bad_on = [f for f in kinds["flag"] if f["action"] == "on" and not f["ok"]]
switched = sum(f["action"] == "on" for f in kinds["flag"])
check("faults.switched_on", not bad_on, f"{switched} faults switched on, {len(bad_on)} commands failed {bad_on[:2]}")
errors = kinds["error"] + kinds["fault"]
print(f"info   retries of a 503 naming no leader: {len(kinds['retry'])}; poll, watch and tool errors: {len(errors)}")
for e in errors[:8]:
    print(f"info     {e}")


def whole_app_fails(app, label, name):
    print(f"\n== {label} ==")
    on, off = flags(app, "on"), flags(app, "off")
    injected = max(f["returned"] for f in on)
    clear_first, clear_last = min(f["sent"] for f in off), max(f["returned"] for f in off)
    held = clear_first - injected
    check(f"{name}.failure_lasted", held >= start["fail_a"],
          f"all 3 failing from {rel(injected)} to {rel(clear_first)}: {held:.1f} s (wanted {start['fail_a']}); "
          f"load {load_at(injected)} then, {load_at(clear_first)} at the end")
    changes = {s: touched(where[app][s][1]) for s in where[app]}
    check(f"{name}.no_restart", not any(changes.values()),
          f"Docker stop, die and start events of the 3 containers after t0: {changes}")
    seen, wrong = identity(app, list(where[app]))
    check(f"{name}.same_containers", not wrong,
          f"{seen} snapshots of every machine; containers {[where[app][s][1] for s in sorted(where[app])]} "
          f"with unchanged start times; differences {wrong[:3]}")
    listed = polls(app)
    down = next((t for t, p in listed if t >= t0 and not any(x[2] for x in p)), None)
    check(f"{name}.all_unready", down is not None and down - t0 <= 60,
          f"first poll with all 3 ready == False at {rel(down)} (bound 60)")
    inside = [(t, p) for t, p in listed if down and down <= t < clear_first]
    odd = [(round(t - t0, 1), [x[2] for x in p]) for t, p in inside if any(x[2] for x in p)]
    check(f"{name}.stay_unready", bool(inside) and not odd,
          f"{len(inside)} polls from then to the clearing, {len(odd)} with a ready pod {odd[:3]}; "
          f"largest gap between polls {max((b[0] - a[0] for a, b in zip(inside, inside[1:])), default=0):.2f} s")
    # Polls are samples; the event stream holds every change to ready.
    woke = [rel(e["at"]) for e in kinds["ev"]
            if e["type"] == "pod.ready" and e["app"] == app and down and down <= e["at"] < clear_first]
    check(f"{name}.no_pod_ready_event", bool(kinds["ev"]) and not woke,
          f"pod.ready events of the app between then and the clearing: {woke}")
    messages = sorted({x[4] for _, p in inside for x in p if x[4]})
    print(f"info   pod messages while failing: {messages}")
    same_ids = {tuple(x[0] for x in p) for _, p in listed}
    check(f"{name}.same_pods", len(same_ids) == 1, f"pod IDs over all {len(listed)} polls: {len(same_ids)} set(s)")
    back = next((t for t, p in listed if t >= clear_first and len(p) == 3 and all(x[2] for x in p)), None)
    took = None if back is None else back - clear_last
    check(f"{name}.ready_again", took is not None and took <= 30,
          f"faults cleared between {rel(clear_first)} and {rel(clear_last)}; all 3 ready at {rel(back)}: "
          f"{'never' if took is None else f'{took:.2f} s after the last clearing'} (bound 30); load {load_at(clear_last)}")
    later = [round(t - t0, 1) for t, p in listed if back and t > back and not all(x[2] for x in p)]
    print(f"info   polls with an unready pod after that: {len(later)}; watched to {rel(listed[-1][0])}")
    print(f"info   most pods restarting at one instant: {restarting(app, 'ready')[0]}")


if "a" in apps:
    whole_app_fails("a", "(a) 3 pods, all fail probe=live", "a")
if "atcp" in apps:
    whole_app_fails("atcp", "specification only, not in the pass criteria: 3 pods, all fail their TCP check", "tcp")


def one_fails(app, slot, label, name):
    print(f"\n== {label} ==")
    injected = flags(app, "on")[0]
    cid = where[app][slot][1]
    found = restarts(cid)
    first = found[0] if found else {"down": None, "start": None, "ready": None}
    took = None if first["start"] is None else first["start"] - injected["sent"]
    check(f"{name}.restarted_once_in_2_minutes", len(found) == 1 and took is not None and took <= 120,
          f"slot {slot} container {cid} on {where[app][slot][0]} failing from {rel(injected['returned'])}: "
          f"{len(found)} restart(s) to {rel(END)}; stop signal {rel(first['down'])}, new start {rel(first['start'])} "
          f"({'-' if took is None else f'{took:.2f}'} s after the fault, bound 120), ready again {rel(first['ready'])}; "
          f"load {load_at(injected['sent'])} at the fault, {load_at(first['start'] or END)} at the start")
    others = [s for s in where[app] if s != slot]
    if others:
        changes = {s: touched(where[app][s][1]) for s in others}
        seen, wrong = identity(app, others)
        check(f"{name}.others_untouched", not any(changes.values()) and not wrong,
              f"events of the other pods {changes}; containers {[where[app][s][1] for s in others]} unchanged "
              f"in {seen} snapshots, differences {wrong[:3]}")
    final = polls(app)[-1][1]
    check(f"{name}.ready_at_end", all(x[2] for x in final) and len(final) == apps[app],
          f"ready at the last poll: {[x[2] for x in final]}")
    most_wide = restarting(app, "ready")[0]
    print(f"info   most pods restarting at one instant: {most_wide} of {apps[app]}; pod messages "
          f"{sorted({x[4] for t, p in polls(app) if t >= t0 for x in p if x[4]})}")


if "b" in apps:
    one_fails("b", start["b_slot"], "(b) 3 pods, one fails probe=live", "b")
if "d" in apps:
    one_fails("d", 0, "(d) 1 pod fails probe=live", "d")

print("\n== (c) random failure sets ==")
print("seed pods failing          onsets_s                restarted       most_restarting(to ready / to start)  load")
table = []
for row in sorted(kinds["seed"], key=lambda r: r["seed"]):
    seed, app, members = row["seed"], row["a"], row["members"]
    count = apps[app]
    done = {s: restarts(where[app][s][1]) for s in where[app]}
    restarted = {s: len(v) for s, v in done.items() if v}
    wide, narrow = restarting(app, "ready"), restarting(app, "start")
    outside = {s: touched(where[app][s][1]) for s in where[app] if s not in members}
    together = not any(row["offsets"])
    at_rest = [r for r in kinds["end_pods"][0]["pods"][app] if not r[2]]
    downs = sorted(round(r["down"] - row["begin"], 1) for v in done.values() for r in v)
    table.append(dict(seed=seed, count=count, members=members, offsets=row["offsets"], restarted=restarted,
                      wide=wide[0], narrow=narrow[0], outside=any(outside.values()), together=together,
                      unready_at_end=len(at_rest), stops_after_batch_start_s=downs, load=row["load"]))
    print(f"{seed:4} {count:4} {str(members):16} {str(row['offsets']):23} {str(restarted):15} {wide[0]} / {narrow[0]}"
          f"  stops at {downs}  {row['load']}")
expected_seeds = sorted(seeds)
check("c.every_seed_ran", sorted(t["seed"] for t in table) == expected_seeds,
      f"{len(table)} seeds over pod counts {sorted({t['count'] for t in table})}")
over = [t["seed"] for t in table if max(t["wide"], t["narrow"]) >= t["count"]]
check("c.below_pod_count", not over,
      f"seeds whose most pods restarting at one instant reached the pod count: {over}; largest (restarting, pods) "
      f"{sorted({(t['wide'], t['count']) for t in table})}")
stray = [t["seed"] for t in table if t["outside"] or not set(map(int, t["restarted"])) <= set(t["members"])]
check("c.only_failing_pods", not stray, f"seeds in which a pod outside the failure set stopped or started: {stray}")
partial = [t for t in table if len(t["members"]) < t["count"]]
short = [t["seed"] for t in partial if t["restarted"] != {s: 1 for s in t["members"]}]
check("c.subset_restarted", not short,
      f"{len(partial)} seeds with a proper subset failing; those in which not each failing pod restarted exactly "
      f"once: {short}")
full = [t for t in table if len(t["members"]) == t["count"]]
shared = [t for t in full if t["together"]]
check("c.all_together_none_restarted", not any(t["restarted"] for t in shared),
      f"full sets failing at once: seeds {[t['seed'] for t in shared]}, restarts {[t['restarted'] for t in shared]}")
print(f"info   full sets with staggered onsets: {[(t['seed'], t['restarted']) for t in full if not t['together']]}")
check("c.ready_at_end", not any(t["unready_at_end"] for t in table),
      f"seeds with an unready pod after all faults were cleared: {[t['seed'] for t in table if t['unready_at_end']]}")

print("\n== the cluster's event stream after t0 ==")
counted = defaultdict(int)
for e in kinds["ev"]:
    if e["at"] >= t0:
        counted[(e["app"] if e["app"] in ("a", "atcp", "b", "d") else "c*", e["type"])] += 1
print(f"info   {dict((f'{a} {t}', n) for (a, t), n in sorted(counted.items(), key=str))}")
print(f"info   leader and voters: {kinds['cluster'][0]['status'].get('leader_id', '?')[-2:]} of "
      f"{[v[-2:] for v in kinds['cluster'][0]['status'].get('voter_ids', [])]}")
for name in ("lock", "quiet"):
    for r in kinds[name]:
        print(f"info   {name}: waited {r['waited']} s, load {r['load']}")
loads = [float(r["load"].split()[0]) for r in kinds["load"]]
print(f"info   1-minute load while timed: min {min(loads)}, max {max(loads)} over {len(loads)} samples; "
      f"timed part {(END - t0):.0f} s")
with open(f"{path.rsplit('/', 1)[0]}/summary.json", "w") as file:
    json.dump({"failed": failed, "seeds": table}, file, indent=1)
print(f"\n{len(failed)} check(s) not ok: {failed}")
sys.exit(1 if failed else 0)
