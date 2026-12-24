#!/usr/bin/env python3
"""FT-011: a bad image stays on its machine. Runs in the client container of the live fixture
(``live client m1 python3 - MODE ... < check.py``) with the clone's SDK.

Arguments: MODE (``sim``: 6 machines, scale 6; ``live``: 4 machines, scale 3), SEEDS, BATCH, WINDOW
(seconds). Raw data goes to ``/signals/MODE-*``; no key is printed or written.

One seed is one app of its own with its own digest-pinned reference that the registry does not hold,
``<registry>/live/busybox@sha256:<sha256 of "FT-011 seed N">``. The seed draws the controller that takes
the deploy, the order of the deploys in its batch, a delay of up to 0.5 s before the deploy, and the
controller of every read.

Expectations, fixed before the first run (required unless marked INFO):

  A1  every seed: within 60 s of its deploy its app lists SCALE pods, each with a machine (the baseline).
  A2  every seed: every read of the window lists the same pod ids, each with the machine and the
      generation of the baseline; so does the last listing through each of the 3 controllers.
  A3  every seed: the app has exactly SCALE ``pod.scheduled`` events over its whole life, one for each
      pod of the baseline, on its machine and generation: none after placement.
  A4  every seed: no ``pod.draining`` and no ``pod.stopped`` of the app before ``apps.remove`` is called.
  A5  every read of the machines lists every machine with state ``active``.
  A6  no ``machine.lost``, ``machine.drained`` or ``machine.left`` event in the whole run.
  N1  (the image is unpullable) every pod of every seed is read at least once with state ``failed``
      and a message that starts with ``pull failed:``; no read shows a pod ready or running.
  N2  (failures repeat; judged by analyze.py on the registry's log) every machine that holds a pod of a
      seed asked the registry for its digest in at least 2 attempts more than 0.5 s apart.
  INFO after the last window, a probe app of a good image with one pod per machine: where its pods go.
"""

import datetime
import gzip
import hashlib
import json
import os
import random
import sys
import threading
import time

sys.path.insert(0, "/sdk/src")
from nabedra_container_apps import App, Cluster  # noqa: E402

MODE, SEEDS, BATCH, WINDOW = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), float(sys.argv[4])
SCALE = {"sim": 6, "live": 3}[MODE]
MACHINES = {"sim": 6, "live": 4}[MODE]
TICK = 2.0
CONTROLLERS = {"m1": ".11", "m2": ".12", "m4": ".14"}

endpoint = os.environ["NCA_ENDPOINT"]
assert endpoint.endswith(".11:7400"), "the client must be pointed at m1"
prefix_ip = endpoint.removeprefix("https://").removesuffix(".11:7400")
clusters = {
    m: Cluster(f"https://{prefix_ip}{suffix}:7400", api_key=os.environ["NCA_API_KEY"])
    for m, suffix in CONTROLLERS.items()
}
good_image = os.environ["NCA_FIXTURE_IMAGE"]
repository = good_image.rsplit(":", 1)[0]


def digest_of(seed):
    return "sha256:" + hashlib.sha256(f"FT-011 seed {seed}".encode()).hexdigest()


def now_ms():
    return int(time.time() * 1000)


def stamp():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def say(text):
    print(f"[{stamp()}] {text}", flush=True)


# ── the event log, from its first event ─────────────────────────────────────────────────

events = []
events_lock = threading.Lock()
watch_error = []
watch = clusters["m1"].watch(cursor=0)


def follow():
    try:
        for e in watch:
            row = {"id": e.id, "type": e.type, "at_ms": int(e.timestamp.timestamp() * 1000),
                   "app": e.app_id, "machine": e.machine_id,
                   "pod": e.data.get("pod_id"), "generation": e.data.get("generation")}
            if e.type == "pod.failed":
                row["message"] = e.data.get("message")
                row["exit_code"] = e.data.get("exit_code")
            with events_lock:
                events.append(row)
    except Exception as error:  # reported, never swallowed
        watch_error.append(f"{type(error).__name__}: {error}")


thread = threading.Thread(target=follow, daemon=True)
thread.start()


def events_of(app):
    with events_lock:
        return [e for e in events if e["app"] == app]


def read_pods(ctl, app):
    return [{"id": p.id, "slot": p.slot, "machine": p.machine_id, "generation": p.generation,
             "state": str(p.state), "ready": p.ready, "message": p.message, "image": p.image}
            for p in clusters[ctl].apps.pods(app)]


def read_machines(ctl):
    return [{"id": m.id, "address": m.address, "state": str(m.state), "role": m.role,
             "raft_role": m.raft_role} for m in clusters[ctl].machines.list()]


reads = gzip.open(f"/signals/{MODE}-reads.jsonl.gz", "wt")
machine_reads = gzip.open(f"/signals/{MODE}-machines.jsonl.gz", "wt")
machine_bad = []
machine_read_count = 0


def judge_machines(ctl):
    global machine_read_count
    ms = read_machines(ctl)
    machine_read_count += 1
    t = now_ms()
    machine_reads.write(json.dumps({"t": t, "ctl": ctl, "machines": ms}) + "\n")
    if len(ms) != MACHINES or any(m["state"] != "active" for m in ms):
        machine_bad.append({"t": t, "ctl": ctl, "machines": [(m["id"], m["state"]) for m in ms]})
    return ms


results = {"mode": MODE, "seeds": {}, "scale": SCALE, "machines": MACHINES, "window_s": WINDOW,
           "batch": BATCH, "started": stamp(), "repository": repository}
listings = {}

first_machines = judge_machines("m1")
results["cluster"] = first_machines
leader = [m["id"] for m in first_machines if m["raft_role"] == "leader"]
results["leader_at_start"] = leader
say(f"machines {[(m['id'][-2:], m['role'], m['raft_role'], m['state']) for m in first_machines]}")

batches = [list(range(i, min(i + BATCH, SEEDS))) for i in range(0, SEEDS, BATCH)]
probe_info = None
for number, batch in enumerate(batches, 1):
    order = list(batch)
    random.Random(f"batch {number}").shuffle(order)
    state = {}
    say(f"batch {number}/{len(batches)}: seeds {order}")
    for seed in order:
        rng = random.Random(seed)
        ctl = rng.choice(sorted(CONTROLLERS))
        app = f"ft011-{MODE}-s{seed:02d}"
        time.sleep(rng.uniform(0, 0.5))
        called = now_ms()
        clusters[ctl].deploy(App(
            app, image=f"{repository}@{digest_of(seed)}", scale=SCALE, port=None,
            reserved_cpu=0.01, reserved_memory="16Mi", stop_timeout="5s"))
        state[seed] = {"app": app, "rng": rng, "digest": digest_of(seed), "deploy_via": ctl,
                       "called_ms": called, "answered_ms": now_ms(), "baseline": None, "reads": 0,
                       "changed": [], "failed_pods": set(), "running": [], "states": {},
                       "messages": {}}

    def observe(seed, ctl, in_window):
        s = state[seed]
        pods = read_pods(ctl, s["app"])
        t = now_ms()
        reads.write(json.dumps({"t": t, "seed": seed, "ctl": ctl, "window": in_window, "pods": [
            [p["id"], p["slot"], p["machine"], p["generation"], p["state"], p["message"]]
            for p in pods]}) + "\n")
        for p in pods:
            s["states"][p["state"]] = s["states"].get(p["state"], 0) + 1
            if p["message"]:
                s["messages"][p["message"]] = s["messages"].get(p["message"], 0) + 1
            if p["state"] == "failed" and (p["message"] or "").startswith("pull failed:"):
                s["failed_pods"].add(p["id"])
            if p["ready"] or p["state"] in ("running", "ready"):
                s["running"].append({"t": t, "pod": p["id"], "state": p["state"]})
        if s["baseline"] is None:
            if len(pods) == SCALE and all(p["machine"] for p in pods):
                s["baseline"] = {p["id"]: [p["slot"], p["machine"], p["generation"]] for p in pods}
                s["placed_ms"] = t
                s["baseline_via"] = ctl
                listings.setdefault(s["app"], {})["baseline"] = {"via": ctl, "t": t, "pods": pods}
        else:
            got = {p["id"]: [p["slot"], p["machine"], p["generation"]] for p in pods}
            s["reads"] += 1 if in_window else 0
            if got != s["baseline"] or len(pods) != SCALE:
                s["changed"].append({"t": t, "ctl": ctl, "pods": got})
        return pods

    deadline = time.monotonic() + 60
    while any(s["baseline"] is None for s in state.values()) and time.monotonic() < deadline:
        for seed, s in state.items():
            if s["baseline"] is None:
                observe(seed, s["rng"].choice(sorted(CONTROLLERS)), False)
        time.sleep(0.3)
    placed = sum(1 for s in state.values() if s["baseline"])
    say(f"batch {number}: {placed}/{len(state)} seeds placed; window of {WINDOW:.0f} s starts")

    start = time.monotonic()
    window_start = now_ms()
    ticks = 0
    last_said = start
    while True:
        tick_started = time.monotonic()
        for seed, s in state.items():
            observe(seed, s["rng"].choice(sorted(CONTROLLERS)), True)
        judge_machines(random.Random(f"{number}/{ticks}").choice(sorted(CONTROLLERS)))
        ticks += 1
        if time.monotonic() - last_said >= 30:
            last_said = time.monotonic()
            moved = sum(1 for s in state.values() if s["changed"])
            say(f"batch {number}: {last_said - start:.0f} s, {ticks} ticks, seeds with a change: {moved}, "
                f"machine reads not all active: {len(machine_bad)}")
        if time.monotonic() - start >= WINDOW:
            break
        time.sleep(max(0.0, TICK - (time.monotonic() - tick_started)))
    window_end = now_ms()

    for seed, s in state.items():
        last = {}
        for ctl in sorted(CONTROLLERS):
            pods = observe(seed, ctl, True)
            last[ctl] = {"t": now_ms(), "pods": pods}
        listings.setdefault(s["app"], {})["end"] = last

    if number == len(batches):
        probe = f"ft011-{MODE}-probe"
        clusters["m1"].deploy(App(
            probe, image=good_image, port=None, scale=MACHINES, reserved_cpu=0.01,
            reserved_memory="16Mi", stop_timeout="5s",
            command=["sh", "-c", "trap 'exit 0' TERM; while true; do sleep 1; done"]))
        until = time.monotonic() + 90
        while True:
            pods = read_pods("m1", probe)
            done = len(pods) == MACHINES and all(p["ready"] for p in pods)
            if done or time.monotonic() > until:
                break
            time.sleep(1)
        probe_info = {"pods": pods, "all_ready": done,
                      "machines_used": sorted({p["machine"] for p in pods if p["machine"]})}
        judge_machines("m1")
        clusters["m1"].apps.remove(probe)

    for seed, s in state.items():
        s["remove_called_ms"] = now_ms()
        clusters[s["rng"].choice(sorted(CONTROLLERS))].apps.remove(s["app"])
    # The events of this batch are all here once the removals' app.deleted events are.
    until = time.monotonic() + 60
    while time.monotonic() < until:
        if all(any(e["type"] == "app.deleted" for e in events_of(s["app"])) for s in state.values()):
            break
        time.sleep(0.5)

    for seed, s in state.items():
        mine = events_of(s["app"])
        base = s["baseline"] or {}
        scheduled = [e for e in mine if e["type"] == "pod.scheduled"]
        want = sorted((pod, v[1], v[2]) for pod, v in base.items())
        got = sorted((e["pod"], e["machine"], e["generation"]) for e in scheduled)
        early_release = [e for e in mine if e["type"] in ("pod.draining", "pod.stopped")
                         and e["at_ms"] < s["remove_called_ms"]]
        counts = {}
        for e in mine:
            counts[e["type"]] = counts.get(e["type"], 0) + 1
        a1 = bool(base) and s["placed_ms"] - s["called_ms"] <= 60000
        results["seeds"][str(seed)] = {
            "app": s["app"], "batch": number, "digest": s["digest"], "deploy_via": s["deploy_via"],
            "called_ms": s["called_ms"], "answered_ms": s["answered_ms"],
            "placed_ms": s.get("placed_ms"), "window_start_ms": window_start,
            "window_end_ms": window_end, "remove_called_ms": s["remove_called_ms"],
            "baseline": base, "window_reads": s["reads"], "changed": s["changed"][:5],
            "changed_reads": len(s["changed"]), "states": s["states"], "messages": s["messages"],
            "event_counts": counts,
            "scheduled_ids": [e["id"] for e in scheduled],
            "A1": a1, "A2": bool(base) and not s["changed"],
            "A3": bool(base) and len(scheduled) == SCALE and got == want,
            "A4": not early_release,
            "N1": bool(base) and set(base) <= s["failed_pods"] and not s["running"],
        }
        r = results["seeds"][str(seed)]
        say(f"CHECK seed {seed:02d} {s['app']}: " + " ".join(
            f"{k}={'ok' if r[k] else 'FAIL'}" for k in ("A1", "A2", "A3", "A4", "N1"))
            + f" reads={r['window_reads']} scheduled={len(scheduled)} "
              f"failed_events={counts.get('pod.failed', 0)} machines={sorted(v[1][-2:] for v in base.values())}")

    # The next batch starts when the machines list none of this batch's apps.
    until = time.monotonic() + 90
    for s in state.values():
        while time.monotonic() < until:
            try:
                if not clusters["m1"].apps.pods(s["app"]):
                    break
            except Exception as error:
                if type(error).__name__ == "NotFoundError":
                    break
                raise
            time.sleep(0.5)

time.sleep(2)
watch.close()
thread.join(timeout=10)
final_machines = judge_machines("m2")
machine_events = [e for e in events if e["type"].startswith("machine.")]
last_window_start = min((r["window_start_ms"] for r in results["seeds"].values()), default=0)
results.update({
    "finished": stamp(),
    "cluster_end": final_machines,
    "machine_reads": machine_read_count,
    "machine_reads_not_all_active": machine_bad,
    "machine_events": machine_events,
    "event_total": len(events),
    "watch_error": watch_error,
    "probe": probe_info,
    "A5": not machine_bad,
    "A6": not watch_error and not [e for e in machine_events
                                   if e["type"] in ("machine.lost", "machine.drained", "machine.left")],
})
reads.close()
machine_reads.close()
with gzip.open(f"/signals/{MODE}-events.jsonl.gz", "wt") as f:
    for e in events:
        f.write(json.dumps(e) + "\n")
with gzip.open(f"/signals/{MODE}-listings.json.gz", "wt") as f:
    json.dump(listings, f)
with open(f"/signals/{MODE}-results.json", "w") as f:
    json.dump(results, f, indent=1)

seeds = results["seeds"].values()
failed = []
for key in ("A1", "A2", "A3", "A4", "N1"):
    ok = sum(1 for r in seeds if r[key])
    say(f"SUMMARY {key}: {ok}/{SEEDS} seeds")
    if ok != SEEDS:
        failed.append(key)
for key in ("A5", "A6"):
    say(f"SUMMARY {key}: {'ok' if results[key] else 'FAIL'}")
    if not results[key]:
        failed.append(key)
say(f"SUMMARY machine reads {machine_read_count}, not all active {len(machine_bad)}; machine events "
    f"{sorted((e['type'], e['machine'][-2:] if e['machine'] else None) for e in machine_events)}")
if probe_info:
    say(f"SUMMARY INFO probe of a good image, scale {MACHINES}: all ready {probe_info['all_ready']}, "
        f"on {len(probe_info['machines_used'])} distinct machines")
say(f"SUMMARY failed: {failed or 'none'}")
sys.exit(1 if failed else 0)
