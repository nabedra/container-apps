#!/usr/bin/env python3
"""COR-068 on a live cluster: a missing or exited listed container runs again on the same machine.

Run on the WSL host by run.sh (LIVE_PREFIX, LIVE_SUBNET_PREFIX and OUT set; COR068_MODE=product|mutant):

  1. m2's daemon configuration gets machine_reconcile_interval = 1 s (default 5 s) and the daemon
     restarts. The container list requests the daemon sends to Docker (dockerd debug log) are counted
     in a 30 s window before and after, and the configuration is read back.
  2. App ``svc`` (busybox; its main process exits with code 1 on SIGUSR1) with scale 24; m2 must host
     at least 3 ready pods. 5 of them are used in turn.
  3. 15 actions, each case 5 times, case = a, b, c, a, b, c...:
       a  docker rm -f <container>             (container runtime CLI, on m2)
       b  docker stop -t 1 <container>
       c  docker exec <container> kill -USR1 1  (the main process exits with code 1)
     Each from a container that has run for at least 65 s (the daemon's start back-off ends after a
     minute of running). Time from just before the command to the first poll that sees a running
     container started after the action AND apps.pods showing the pod ready; polling goes on for 2 s
     to see that the state does not fall back.
  4. Before and after each action: nca.allocated_at, nca.generation, nca.alloc, slot, generation,
     machine_id, pod id, address, container id and start time, the cluster revision and the events.
"""

import collections
import hashlib
import json
import os
import statistics
import sys
import time

import lib
from lib import live, log

MODE = os.environ.get("COR068_MODE", "product")
OUT = os.environ["OUT"]
M = "m2"
MID = "0000000000000002"
INTERVAL = 1.0                      # seconds, machine_reconcile_interval on m2
BOUND = 2 * INTERVAL + 30           # 2 reconcile intervals plus 30 s
REPS = 5
CASES = "abc"
USED = 5                            # pods of m2 used in turn
AGE = 65.0                          # a container must have run this long before it is hit
PAUSE = 10.0
SETTLE = 2.0
APP = "svc"
CMD = ["sh", "-c", "trap 'exit 1' USR1; while :; do sleep 1 & wait $!; done"]

fails = []


def check(name, ok, **data):
    if not ok:
        fails.append(name)
    lib.log("CHECK", {"check": name, "ok": bool(ok), **data})


def cadence(window=30.0):
    start = time.time()
    time.sleep(window)
    end = time.time()
    calls = lib.list_calls(M, start, end)
    gaps = [b - a for a, b in zip(calls, calls[1:])]
    return {"window_s": round(end - start, 1), "list_calls": len(calls), "per_s": round(len(calls) / (end - start), 2),
            "epochs": [round(t, 3) for t in calls]}, gaps


def snapshot(c, alloc, slot):
    pods = [lib.pod_row(p) for p in c.apps.pods(APP)]
    mine = next(p for p in pods if p["slot"] == slot)
    cs = lib.containers(M, alloc)
    return {"pods": pods, "mine": mine, "containers": cs, "revision": c.status().revision}


def label(cs, key):
    return {x["id"][:12]: x["labels"].get(key) for x in cs}


def run_action(c, i, case, slot, cursor, dies):
    alloc = f"{APP}/main/{slot}"
    cs = lib.containers(M, alloc)
    running = [x for x in cs if x["running"]]
    if len(running) != 1:
        raise RuntimeError(f"action {i}: {alloc} has {len(running)} running containers")
    cid = running[0]["id"]
    waited = 0.0
    while time.time() - running[0]["started_epoch"] < AGE:
        time.sleep(1)
        waited += 1
    age = time.time() - running[0]["started_epoch"]
    time.sleep(0.2)
    before = snapshot(c, alloc, slot)
    if not (before["mine"]["ready"] and before["mine"]["machine_id"] == MID):
        raise RuntimeError(f"action {i}: pod {slot} not ready on {M} before the action: {before['mine']}")
    cursor_before = cursor
    load_before = lib.loadavg()
    t0 = time.time()
    if case == "a":
        cmd = ["docker", "rm", "-f", cid]
    elif case == "b":
        cmd = ["docker", "stop", "-t", "1", cid]
    else:
        cmd = ["docker", "exec", cid, "kill", "-USR1", "1"]
    out = live.mx(M, *cmd, timeout=60)
    t_done = time.time()
    immediate = None
    if case == "c":
        try:
            immediate = [{"id": x["id"][:12], "status": x["status"], "exit_code": x["exit_code"]} for x in lib.containers(M, alloc)]
        except Exception as e:  # the container may be gone for a moment
            immediate = str(e)[:100]
    # poll
    deadline = t0 + BOUND + 5
    trace = []
    first_not_ready = None
    found = None
    last_cs = cs
    while time.time() < deadline + SETTLE:
        cs_now = lib.containers(M, alloc)
        pods = c.apps.pods(APP)
        now = time.time()
        mine = next((p for p in pods if p.slot == slot), None)
        again = [x for x in cs_now if x["running"] and (x["id"] != cid or x["started_epoch"] > t0)]
        row = {"t": round(now - t0, 3), "pod_state": str(mine.state) if mine else None, "ready": bool(mine and mine.ready),
               "containers": [(x["id"][:12], x["status"]) for x in cs_now]}
        if not trace or (trace[-1]["pod_state"], trace[-1]["ready"], trace[-1]["containers"]) != (row["pod_state"], row["ready"], row["containers"]):
            trace.append(row)
        last_cs = cs_now
        if mine and not mine.ready and first_not_ready is None:
            first_not_ready = now - t0
        if mine and not mine.ready:
            found = None
        if found is None and again and mine and mine.ready:
            found = now - t0
        if found is not None and (now - t0) >= found + SETTLE:
            break
        if found is None and now > deadline:
            break
        time.sleep(0.05)
    recovered = found is not None
    cleanup = None
    if not recovered:
        # Put the pod back by the path that works on any build (a removed container is created again),
        # so that the next action has a running pod. Not part of any timing.
        stuck = [{"id": x["id"][:12], "status": x["status"], "exit_code": x["exit_code"]} for x in last_cs]
        live.mx(M, "sh", "-c", f"docker ps -aq --filter label=nca.alloc={alloc} | xargs -r docker rm -f", timeout=60)
        t1 = time.time()
        live.wait_until(f"pod {slot} running again after cleanup",
                        lambda: any(x["running"] for x in lib.containers(M, alloc)) and
                        next(p for p in c.apps.pods(APP) if p.slot == slot).ready, 90, every=0.5)
        cleanup = {"stuck_containers": stuck, "cleanup_s": round(time.time() - t1, 2)}
    time.sleep(0.5)
    after = snapshot(c, alloc, slot)
    ev = lib.events_after(c, cursor_before)
    cursor = max([cursor] + [e["id"] for e in ev])
    ev_mine = [e for e in ev if e.get("app_id") == APP]
    die = [d for d in lib.read_die_log(dies) if d["id"] == cid and d["epoch"] >= t0 - 0.5]
    b, a = before["mine"], after["mine"]
    bc = next(x for x in before["containers"] if x["id"] == cid)
    ac = [x for x in after["containers"] if x["running"]]
    ac = ac[0] if ac else None
    other_changes = []
    ba = {p["id"]: p for p in before["pods"]}
    aa = {p["id"]: p for p in after["pods"]}
    if set(ba) != set(aa):
        other_changes.append({"ids_before_only": sorted(set(ba) - set(aa)), "ids_after_only": sorted(set(aa) - set(ba))})
    for pid in ba.keys() & aa.keys():
        for k in ("machine_id", "slot", "generation", "addresses"):
            if ba[pid][k] != aa[pid][k]:
                other_changes.append({"pod": pid, "field": k, "before": ba[pid][k], "after": aa[pid][k]})
    types = collections.Counter(e["type"] for e in ev_mine)
    row = {
        "i": i, "case": case, "slot": slot, "t0_epoch": round(t0, 3), "command": " ".join(cmd[:3]) + " ...",
        "command_s": round(t_done - t0, 3), "age_before_s": round(age, 1), "waited_for_age_s": waited,
        "recovered": recovered, "recovery_s": None if found is None else round(found, 3),
        "recovery_from_command_return_s": None if found is None else round(found - (t_done - t0), 3),
        "within_bound": bool(recovered and found <= BOUND), "first_not_ready_s": None if first_not_ready is None else round(first_not_ready, 3),
        "pod_before": b, "pod_after": a,
        "same_pod_id": b["id"] == a["id"], "same_slot": b["slot"] == a["slot"], "same_generation": b["generation"] == a["generation"],
        "same_machine": a["machine_id"] == MID == b["machine_id"], "same_address": b["addresses"] == a["addresses"],
        "container_before": {"id": cid[:12], "started_at": bc["started_at"], "allocated_at": bc["labels"].get("nca.allocated_at"),
                             "generation": bc["labels"].get("nca.generation"), "alloc": bc["labels"].get("nca.alloc"), "restart_policy": bc["restart_policy"]},
        "container_after": None if ac is None else {"id": ac["id"][:12], "started_at": ac["started_at"], "allocated_at": ac["labels"].get("nca.allocated_at"),
                                                    "generation": ac["labels"].get("nca.generation"), "alloc": ac["labels"].get("nca.alloc")},
        "same_container_id": bool(ac and ac["id"] == cid),
        "same_allocated_at_label": bool(ac and ac["labels"].get("nca.allocated_at") == bc["labels"].get("nca.allocated_at")),
        "containers_of_alloc_after": [(x["id"][:12], x["status"]) for x in after["containers"]],
        "die_events": [{"exit_code": d["exit_code"], "at_s": round(d["epoch"] - t0, 3)} for d in die],
        "immediate_inspect": immediate,
        "revision_before": before["revision"], "revision_after": after["revision"],
        "events_in_window": dict(types), "events_ids": [e["id"] for e in ev_mine],
        "pod_scheduled_events": types.get("pod.scheduled", 0),
        "other_pods_changed": other_changes,
        "load_before": load_before, "load_after": lib.loadavg(), "trace": trace, "cleanup": cleanup,
    }
    return row, cursor


def main():
    lib.log("START", {"mode": MODE, "bound_s": BOUND, "interval_s": INTERVAL, "uptime": " ".join(open("/proc/loadavg").read().split()[:3])})
    # ---- product under test
    ver = live.mx(M, "nca", "--version").strip()
    sha = live.mx(M, "sha256sum", "/usr/local/bin/nca").split()[0]
    lib.log("BINARY", {"version": ver, "sha256_on_m2": sha, "daemon_binary_on_host": os.environ.get("NCA_BIN_USED", "")})
    c = lib.cluster()
    log("CLUSTER", {"revision": c.status().revision, "machines": [(m.id, str(m.state)) for m in c.machines.list()]})

    # ---- 1. shorten the reconcile interval on m2 and show it took effect
    lib.docker_debug(M)
    time.sleep(2)
    base, _ = cadence()
    cfg = lib.set_machine_interval(M, INTERVAL)
    log("CONFIG", {k: v for k, v in cfg.items()})
    check("config key set and read back", cfg["read_back"] == {"secs": 1, "nanos": 0} and cfg["before"] == {"secs": 5, "nanos": 0}
          and cfg["other_keys_unchanged"], key=cfg["key"], before=cfg["before"], read_back=cfg["read_back"])
    check("daemon restarted after the edit", cfg["main_pid_before"] != cfg["main_pid_after"], pid_before=cfg["main_pid_before"],
          pid_after=cfg["main_pid_after"], active_enter=cfg["active_enter"])
    time.sleep(6)
    after, _ = cadence()
    log("CADENCE", {"before": {k: v for k, v in base.items() if k != "epochs"}, "after": {k: v for k, v in after.items() if k != "epochs"}})
    json.dump({"before": base, "after": after}, open(os.path.join(OUT, "list-calls.json"), "w"))
    check("container list requests per second rose with the shorter interval", after["per_s"] >= base["per_s"] + 0.5,
          before_per_s=base["per_s"], after_per_s=after["per_s"], before_calls=base["list_calls"], after_calls=after["list_calls"])

    # ---- 2. deploy
    from nabedra_container_apps import App
    app = App(APP, image=f"{live.SUBNET}.29:5000/live/busybox:stable", port=None, scale=24, reserved_cpu=0.05, reserved_memory="32Mi",
              stop_timeout="1s", command=CMD)
    t = time.time()
    c.deploy(app).wait_ready(timeout="240s")
    log("DEPLOYED", {"seconds": round(time.time() - t, 1), "load": lib.loadavg()})
    pods = c.apps.pods(APP)
    per_machine = collections.Counter(p.machine_id for p in pods if p.ready)
    check("m2 hosts at least 3 ready pods", per_machine[MID] >= 3, ready_on_m2=per_machine[MID], per_machine=dict(per_machine), total=len(pods))
    mine = sorted(p.slot for p in pods if p.machine_id == MID and p.ready)
    slots = mine[:USED]
    log("PODS_USED", {"slots": slots, "all_on_m2": mine})
    cursor = lib.events_after(c, 0)[-1]["id"]
    dies_path = os.path.join(OUT, "die-events.txt")
    watch = lib.start_die_watch(M, dies_path)
    time.sleep(1)

    # ---- 3. the 15 actions
    rows = []
    t_series = time.time()
    series_load = {"start": lib.loadavg()}
    for i in range(REPS * len(CASES)):
        case = CASES[i % 3]
        slot = slots[i % len(slots)]
        row, cursor = run_action(c, i, case, slot, cursor, dies_path)
        rows.append(row)
        log("ACTION", {k: row[k] for k in ("i", "case", "slot", "recovered", "recovery_s", "first_not_ready_s", "same_container_id",
                                           "same_allocated_at_label", "die_events", "revision_before", "revision_after", "events_in_window", "load_before")})
        time.sleep(PAUSE)
    series_load["end"] = lib.loadavg()
    lib.stop_die_watch(M, watch)
    json.dump(rows, open(os.path.join(OUT, "actions.json"), "w"), indent=1)
    calls = [(round(t - t_series, 2), mth, p) for t, mth, p in lib.docker_calls(M, t_series, time.time())
             if mth in ("POST", "DELETE") and "/containers/" in p]
    with open(os.path.join(OUT, "m2-docker-mutating-calls.txt"), "w") as f:
        for t, mth, p in calls:
            f.write(f"{t:8.2f} {mth} {p}\n")

    # ---- 4. verdicts
    summary = {}
    for case in CASES:
        rs = [r for r in rows if r["case"] == case]
        times = [r["recovery_s"] for r in rs if r["recovered"]]
        summary[case] = {"n": len(rs), "recovered": sum(r["recovered"] for r in rs), "within_bound": sum(r["within_bound"] for r in rs),
                         "min_s": min(times) if times else None, "median_s": round(statistics.median(times), 3) if times else None,
                         "max_s": max(times) if times else None, "loadavg_start_end": series_load}
        check(f"case {case}: 5 of 5 pods ready again within {BOUND:g} s", summary[case]["within_bound"] == REPS, **summary[case])
        check(f"case {case}: same allocation label, pod id, slot, generation, machine",
              all(r["same_allocated_at_label"] and r["same_pod_id"] and r["same_slot"] and r["same_generation"] and r["same_machine"] for r in rs),
              allocated_at=sorted({r["container_before"]["allocated_at"] for r in rs}), pod_ids=[r["pod_before"]["id"] for r in rs])
        check(f"case {case}: no allocation committed, no machine change",
              all(r["pod_scheduled_events"] == 0 and not r["other_pods_changed"] for r in rs),
              revisions=sorted({(r["revision_before"], r["revision_after"]) for r in rs}),
              events=dict(collections.Counter(k for r in rs for k, v in r["events_in_window"].items() for _ in range(v))))
    codes = [d["exit_code"] for r in rows if r["case"] == "c" for d in r["die_events"]]
    check("case c: the main process exited with code 1", len(codes) == REPS and set(codes) == {"1"}, exit_codes=codes)
    log("SUMMARY", summary)
    log("END", {"seconds": round(time.time() - t_series, 1), "fails": fails, "load_end": lib.loadavg()})
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
