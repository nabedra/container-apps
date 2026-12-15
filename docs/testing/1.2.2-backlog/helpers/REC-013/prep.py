#!/usr/bin/env python3
"""REC-013 preparation, run once before the check: deploy the four apps, show the placement, and measure one normal
start of a stateless pod and of the stateful pod on machine 2 (a ``docker kill`` of the container; the daemon starts it
again). The start and readiness time is counted from the engine's ``start`` event of the new container until the
controllers list the pod ready. The number fixed for the check is the larger of the two, rounded up to whole seconds.
Usage: prep.py OUT_DIR   (writes OUT_DIR/prep.json and OUT_DIR/prep.log)"""
import json
import math
import os
import subprocess
import sys
import threading
import time

from common import TARGET, apps, lib, live, mid, placement, sh_in

OUT = os.path.abspath(sys.argv[1])
os.makedirs(OUT, exist_ok=True)
H = os.path.dirname(os.path.abspath(__file__))


def log(tag, data):
    line = lib.log(tag, data)
    with open(os.path.join(OUT, "prep.log"), "a") as f:
        f.write(line + "\n")


def main():
    c = lib.cluster("m1")
    wid = mid(TARGET)
    st = c.status()
    log("CLUSTER", {"machines": st.machine_count, "voters": len(st.voter_ids)})
    c.deploy(*apps(5)).wait_ready(timeout="240s")
    time.sleep(10)
    pl = placement(c)
    log("PLACEMENT", {f"{a}/{s}": v for (a, s), v in sorted(pl.items())})
    cfg = lib.read_config(TARGET)
    log("CONFIG", {"machine_reconcile_interval": cfg["machine_reconcile_interval"]})
    # events stream of the machine into a file
    for f in ("events.sh", "snap.sh", "sampler.sh"):
        subprocess.run(["docker", "cp", os.path.join(H, f), f"{live.container(TARGET)}:/root/{f}"], check=True)
    evf = open(os.path.join(OUT, "events-prep.txt"), "w")
    evp = subprocess.Popen(["docker", "exec", live.container(TARGET), "bash", "/root/events.sh"], stdout=evf, stderr=subprocess.DEVNULL)
    res = {}
    for alloc, app, slot in (("web/main/1", "web", 1), ("db/main/1", "db", 1)):
        time.sleep(3)
        cid = sh_in(TARGET, f"docker ps -q --filter label=nca.alloc={alloc}\n")[1].split()[0]
        rows = []
        t_kill = time.time()
        sh_in(TARGET, f"docker kill {cid}\n")
        deadline = t_kill + 120
        seen_down = False
        t_ready = None
        while time.time() < deadline:
            t = time.time()
            pods = {(p.app_id, p.slot): p for p in c.machines.pods(wid)}
            p = pods.get((app, slot))
            rows.append((round(t - t_kill, 2), None if p is None else (str(p.state), p.ready)))
            if p is not None and not p.ready:
                seen_down = True
            if seen_down and p is not None and p.ready and str(p.state) == "ready":
                t_ready = t
                break
            time.sleep(0.2)
        time.sleep(4)
        _, ev = sh_in(TARGET, "cat /dev/null\n")
        evf.flush()
        lines = [ln.split() for ln in open(os.path.join(OUT, "events-prep.txt")) if ln.strip()]
        starts = sorted({(int(x[0]) / 1e9, x[2], x[3]) for x in lines if len(x) >= 4 and x[1] == "start" and x[3] == alloc and int(x[0]) / 1e9 >= t_kill})
        dies = sorted({(int(x[0]) / 1e9, x[2], x[3]) for x in lines if len(x) >= 4 and x[1] == "die" and x[3] == alloc and int(x[0]) / 1e9 >= t_kill - 1})
        t_start = starts[0][0] if starts else None
        res[alloc] = {"killed_container": cid, "t_kill": t_kill, "die_event_s": [round(d[0] - t_kill, 2) for d in dies], "start_event_s": None if t_start is None else round(t_start - t_kill, 2),
                      "ready_s_after_kill": None if t_ready is None else round(t_ready - t_kill, 2),
                      "start_to_ready_s": None if (t_start is None or t_ready is None) else round(t_ready - t_start, 2), "api_rows": rows[:60]}
        log("NORMAL_START", {k: v for k, v in res[alloc].items() if k != "api_rows"} | {"alloc": alloc, "first_api_rows": rows[:12], "uptime": " ".join(lib.loadavg())})
    evp.terminate()
    sh_in(TARGET, "pkill -f events.sh; pkill -f 'docker events'; true\n")
    vals = [r["start_to_ready_s"] for r in res.values()]
    if any(v is None for v in vals):
        raise SystemExit("normal start not measured")
    fixed = math.ceil(max(vals))
    out = {"start_ready_s": fixed, "measured": {k: v["start_to_ready_s"] for k, v in res.items()}, "machine_reconcile_interval_s": cfg["machine_reconcile_interval"]["secs"],
           "placement": {f"{a}/{s}": v for (a, s), v in sorted(pl.items())}, "details": res}
    out["bound_s"] = out["machine_reconcile_interval_s"] + 30 + fixed
    json.dump(out, open(os.path.join(OUT, "prep.json"), "w"), indent=1, default=str)
    log("FIXED", {"start_ready_s": fixed, "bound_s": out["bound_s"]})


main()
