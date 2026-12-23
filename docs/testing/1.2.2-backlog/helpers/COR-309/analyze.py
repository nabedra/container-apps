#!/usr/bin/env python3
"""COR-309: judge the raw files of check.py against expectations.md. Reads only the output folder.

    python3 analyze.py OUT_DIR

Prints one line per expectation (held in how many cases of how many), the numbers behind the times, and writes
timeline.tsv (one row per episode). Exit 0 when every expectation holds.
"""
import gzip
import json
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

OUT = Path(sys.argv[1])
T = 60.0
KEYS = {"machine_id", "instance_id", "instance_type", "zone", "idle_since", "pods", "labels", "machines"}
ACTIONS = ("die", "stop", "kill", "destroy")


def rows(name):
    path = OUT / name
    if not path.exists():
        return []
    opener = gzip.open if name.endswith(".gz") else open
    with opener(path, "rt") as f:
        return [json.loads(line) for line in f if line.strip()]


def iso(ms):
    return datetime.fromtimestamp(ms // 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def secs(text):
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()


meta = json.loads((OUT / "meta.json").read_text())
mode = meta["mode"]
seed_rows = [r for r in rows("seeds.jsonl") if "block" in r]
events = rows("events.jsonl.gz")
watch = rows("watch.jsonl.gz")
hooks = rows("webhook.jsonl.gz")
runs = rows("handler.jsonl.gz")
samples = rows("samples.jsonl.gz")
docker = rows("docker.jsonl.gz")
idle = [e for e in events if e["type"] == "machine.idle"]
machines = meta["machines"]
name_of = {m["id"]: n for n, m in machines.items()}
workers = [n for n, m in machines.items() if m["role"] == "worker"]
removed = meta["removed_apps"]
scheduled = {e["app_id"]: e["timestamp"] for e in events if e["type"] == "pod.scheduled"}

FAILED = []
results = {}


def check(key, ok, detail=None):
    r = results.setdefault(key, [0, 0, []])
    r[1] += 1
    if ok:
        r[0] += 1
    else:
        r[2].append(detail)


seeds = sorted({r["seed"] for r in seed_rows})
want_seeds = {"product": 20, "shake": 1, "control": 4}[mode]
want_blocks = "A" if mode == "control" else "ACBSG"
periods = 1 if mode == "shake" else 12
for s in range(1, want_seeds + 1):
    have = "".join(sorted(r["block"] for r in seed_rows if r["seed"] == s and r.get("land")))
    check("0 every episode of the plan ran", have == "".join(sorted(want_blocks)), {"seed": s, "ran": have})

# episodes per worker, in time order: the events between one removal and the next belong to the earlier one
order = {w: sorted((r for r in seed_rows if r["m"] == w), key=lambda r: r["release"]["call"]) for w in workers}
episode_events = {}
setup_events = []
for e in idle:
    w = name_of.get(e["data"]["machine_id"])
    mine = order.get(w, [])
    at = None
    for i, r in enumerate(mine):
        if e["timestamp"] >= r["release"]["call"] * 1000:
            at = i
    if at is None:
        setup_events.append(e)
    else:
        episode_events.setdefault((w, at), []).append(e)

timeline = ["seed\tmachine\tblock\tplanned_s\tidle_since\tsince_minus_remove_call_s\tlength_lower_s\tlength_upper_s"
            "\texpected_events\tevents\tevent_ids\tevent_minus_idle_since_s\tnone_after_pod_s"]
oracle = Counter()
observed = Counter()
deltas, since_offsets, none_after = [], [], []
required_handler = []
late_handler = []
for w in workers:
    for i, r in enumerate(order[w]):
        rel = r["release"]
        key = {"seed": r["seed"], "m": w, "block": r["block"]}
        since = rel["idle_since"]
        got = episode_events.get((w, i), [])
        if since is None:
            check("1 idle_since set at once", False, {**key, "idle_since": None})
            continue
        off = since / 1000 - rel["call"]
        since_offsets.append(off)
        check("1 idle_since set at once", 0 <= off <= rel["ret"] - rel["call"] + 2 and rel["before"]["idle_since"] is None,
              {**key, "after_call_s": round(off, 3), "call_s": round(rel["ret"] - rel["call"], 3),
               "before": rel["before"]["idle_since"]})
        land = r.get("land")
        end = scheduled.get(land["app"]) if land else None
        if end is None:
            check("8 oracle count matches", False, {**key, "why": "no pod.scheduled of the landing app"})
            continue
        lower, upper = end / 1000 - rel["ret"], end / 1000 - rel["call"]
        expected = 1 if lower >= T + 7 else 0 if upper < T else None
        check("8 oracle count matches", expected is not None and len(got) == expected,
              {**key, "length_s": [round(lower, 2), round(upper, 2)], "expected": expected, "events": len(got)})
        oracle[r["seed"]] += expected or 0
        observed[r["seed"]] += len(got)
        ds = [e["timestamp"] / 1000 - secs(e["data"]["idle_since"]) for e in got]
        ready_none = land["none_seen"] - end / 1000 if land["none_seen"] else None
        timeline.append("\t".join(str(x) for x in (
            r["seed"], w, r["block"], r["length"] or "", iso(since), round(off, 3), round(lower, 2), round(upper, 2),
            expected, len(got), ",".join(str(e["id"]) for e in got), ",".join(f"{d:.3f}" for d in ds),
            "" if ready_none is None else round(ready_none, 3))))
        if ready_none is not None:
            none_after.append(ready_none)
        check("5 idle_since null once a pod has landed", land["after"]["idle_since"] is None,
              {**key, "idle_since": land["after"]["idle_since"]})

        if r["block"] in "AC":
            at59 = [e for e in r["at_59"]["events"]]
            check("2 no event read at idle_since+59 s", not at59 and r["at_59"]["t"] >= since / 1000 + T - 1.01,
                  {**key, "events": [e["id"] for e in at59]})
            at67 = r["at_67"]["events"]
            d = [e["timestamp"] / 1000 - secs(e["data"]["idle_since"]) for e in at67]
            deltas.extend(d)
            check("2 exactly one event at idle_since+67 s, 53..67 s after idle_since",
                  len(at67) == 1 and at67[0]["data"]["idle_since"] == iso(since) and 53 <= d[0] <= 67,
                  {**key, "events": [e["id"] for e in at67][:5], "count": len(at67), "after_s": [round(x, 2) for x in d[:5]]})
            fixture = machines[w]
            want = {"machine_id": fixture["id"], "instance_id": fixture["instance_id"],
                    "instance_type": fixture["instance_type"], "zone": fixture["zone"], "idle_since": iso(since),
                    "pods": 0, "labels": fixture["labels"], "machines": 4}
            data = at67[0]["data"] if at67 else {}
            check("3 payload equals the fixture", set(data) == KEYS and data == want
                  and fixture["instance_id"].startswith("i-cor309") and fixture["labels"].get("pin") == w,
                  {**key, "data": data, "want": want})
            required_handler.extend(e["id"] for e in got[:1])
        if r["block"] == "A" and "at_end" in r:
            s0 = since / 1000
            stop = s0 + T * (1 + periods)
            end_events = r["at_end"]["events"]
            check("4 still exactly one event after the further periods",
                  len(end_events) == 1 and r["at_end"]["t"] >= stop - 0.01,
                  {**key, "count": len(end_events), "periods": r["periods"]})
            window = [x for x in samples if since / 1000 + 0.5 <= x["t"] <= stop]
            bad_state = [x["m"][w] for x in window if x["m"][w] != ["active", since]]
            check("4 active with the same idle_since in every sample", window and not bad_state,
                  {**key, "samples": len(window), "other": bad_state[:3], "count": len(bad_state)})
            acts = [e["type"] for e in events if s0 + 2 <= e["timestamp"] / 1000 <= stop
                    and e.get("machine_id") == r["machine_id"]
                    and e["type"] in ("machine.drained", "machine.left", "machine.lost", "machine.suspected",
                                      "pod.draining", "pod.stopped")]
            check("4 no drain, removal or pod stop in the event log", not acts, {**key, "events": acts[:8]})
            dock = [d_ for d_ in docker if d_["m"] == w and s0 + 2 <= d_["t_ns"] / 1e9 <= stop
                    and d_["action"].split(":")[0] in ACTIONS]
            check("4 no die, stop, kill or destroy in the machine's Docker events", not dock,
                  {**key, "docker": dock[:5]})
        if r["block"] == "C":
            mine = [x for x in order[w] if x["seed"] == r["seed"] and x["block"] in "AC"]
            total = sum(len(episode_events.get((w, order[w].index(x)), [])) for x in mine)
            check("6 two events in total, one per episode of A and C", total == 2 and len(got) == 1,
                  {**key, "total": total})
        if r["block"] in "BSG":
            own = [e for e in idle if e["data"]["machine_id"] == r["machine_id"] and e["data"]["idle_since"] == iso(since)]
            want_n = 1 if r["block"] == "G" else 0
            label = "7 the episode ended above the boundary has one event" if want_n else \
                "7 an episode ended below the boundary has no event"
            check(label, len(own) == want_n, {**key, "events": [e["id"] for e in own]})

known = {e["id"] for v in episode_events.values() for e in v}
after_setup = [e for e in idle if e not in setup_events]
check("9 every event after the setup belongs to one episode", all(e["id"] in known for e in after_setup),
      {"other": [e["id"] for e in after_setup if e["id"] not in known][:8]})


def same(a, b):
    return all(a.get(k) == b.get(k) for k in ("id", "type", "timestamp", "machine_id", "data"))


if mode != "control":
    by_watch = {}
    for x in watch:
        by_watch.setdefault(x["id"], []).append(x)
    by_hook = {}
    for x in hooks:
        if x["verified"] and x["event"]:
            by_hook.setdefault(x["event"]["id"], []).append(x["event"])
    by_run = {}
    for x in runs:
        by_run.setdefault(x["event_id"], []).append(x)
    for e in idle:
        check("10 the event reaches the watch, equal", e["id"] in by_watch and all(same(x, e) for x in by_watch[e["id"]]),
              {"event": e["id"], "got": len(by_watch.get(e["id"], []))})
        check("10 the event reaches the webhook, signed and equal",
              e["id"] in by_hook and all(same(x, e) for x in by_hook[e["id"]]),
              {"event": e["id"], "got": len(by_hook.get(e["id"], []))})
    by_id = {e["id"]: e for e in idle}
    for i in required_handler:
        got = [x for x in by_run.get(i, []) if x["state"] == "succeeded" and x["event"]]
        check("10 the event of A or C reaches the handler, equal", bool(got) and all(same(x["event"], by_id[i]) for x in got),
              {"event": i, "runs": [(x["state"], x["message"]) for x in by_run.get(i, [])]})
    others = [e["id"] for e in idle if e["id"] not in required_handler]
    info = Counter()
    for i in others:
        got = by_run.get(i, [])
        info[got[0]["state"] if got else "no run"] += 1
        check("10 a handler run that succeeded saw the same event",
              all(x["event"] is None or same(x["event"], by_id[i]) for x in got), {"event": i})
    print(f"deliveries: {len(idle)} machine.idle in the log, {len(watch)} on the watch, {len(hooks)} webhook requests "
          f"({sum(x['verified'] for x in hooks)} verified), {len(runs)} handler runs "
          f"{dict(Counter(x['state'] for x in runs))}; runs of events not required: {dict(info)}")

check("9 every machine.idle names a worker", all(name_of.get(e["data"]["machine_id"]) in workers for e in idle),
      {"other": [e["id"] for e in idle if name_of.get(e["data"]["machine_id"]) not in workers][:8]})

# 11: no action of the daemon, over the whole run
acts = [e for e in events if e["type"] in ("machine.drained", "machine.left", "machine.lost")]
check("11 no machine.drained, machine.left or machine.lost", not acts, {"events": [(e["type"], e["id"]) for e in acts][:8]})
worker_ids = {machines[w]["id"] for w in workers}
stops = [e for e in events if e["type"] in ("pod.draining", "pod.stopped") and e.get("machine_id") in worker_ids]
for e in stops:
    ok = e["app_id"] in removed and e["timestamp"] >= removed[e["app_id"]] * 1000 - 1
    check("11 every pod stop on a worker follows the harness's removal of its app", ok,
          {"event": e["id"], "type": e["type"], "app": e["app_id"]})
docker_stops = [d for d in docker if d["action"].split(":")[0] in ("die", "stop", "kill")]
for d in docker_stops:
    app = (d["alloc"] or "").split("/")[0]
    check("11 every die, stop or kill in a worker's Docker follows the removal of its app",
          app in removed and d["t_ns"] / 1e9 >= removed[app] - 0.001,
          {"m": d["m"], "action": d["action"], "name": d["name"], "alloc": d["alloc"]})
bad = [(x["t"], w, x["m"][w][0]) for x in samples for w in workers if x["m"].get(w, ["missing"])[0] != "active"]
check("11 every worker active in every sample", samples and not bad, {"bad": bad[:5], "count": len(bad)})
check("12 the run itself: no error of the harness", not meta["errors"], meta["errors"][:5])

(OUT / "timeline.tsv").write_text("\n".join(timeline) + "\n")
for key in sorted(results, key=lambda k: (int(k.split()[0]), k)):
    ok, n, bad_ = results[key]
    print(f"{key}: {ok} of {n}: {'holds' if ok == n else 'DOES NOT HOLD'}")
    for d in bad_[:6]:
        print("      ", json.dumps(d)[:700])
    if ok != n:
        FAILED.append(key)


def span(name, values):
    if values:
        v = sorted(values)
        print(f"{name}: n {len(v)}, min {v[0]:.3f}, median {v[len(v) // 2]:.3f}, max {v[-1]:.3f}")


span("idle_since minus the remove call (s)", since_offsets)
span("event timestamp minus idle_since, episodes of A and C, read at 67 s (s)", deltas)
span("first read of idle_since null minus pod.scheduled (s)", none_after)
print("seeds with an episode:", len(seeds), "; expected events per seed (oracle):", dict(sorted(oracle.items())))
print("observed events per seed:", dict(sorted(observed.items())))
print("seeds where the counts are equal:", sum(oracle[s] == observed[s] for s in seeds), "of", len(seeds))
print(f"events: {len(events)} in the log, {len(idle)} machine.idle, {len(setup_events)} of them before the worker's "
      f"first seed; samples {len(samples)}; docker events {len(docker)} ({len(docker_stops)} die/stop/kill); "
      f"pod stop events on workers {len(stops)}")
print("election retries", len(meta["retries"]), "; observer errors", len(meta["sampler_errors"]), "; watch error",
      meta.get("watch_error"), "; docker taps alive at end", meta.get("docker_taps_alive_at_end"))
for p in meta["parts"]:
    print("part", p["label"], "seeds", p["seeds"][0], "to", p["seeds"][-1], "lock wait s", p.get("lock_wait_s"),
          "load wait s", p.get("load_wait_s"), "lock held s", p.get("lock_held_s"))
for t, where, line in meta["uptime"]:
    print("uptime", where, "|", line)
print("DOES NOT HOLD: " + "; ".join(FAILED) if FAILED else "every expectation holds")
sys.exit(1 if FAILED else 0)
