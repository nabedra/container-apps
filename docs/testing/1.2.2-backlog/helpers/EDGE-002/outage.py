#!/usr/bin/env python3
"""EDGE-002, outside the criteria: what a user of a two-machine cluster sees while one machine is stopped for 2
minutes. Runs after check.py on the same cluster (``KEEP=1``). Usage: outage.py OUT_DIR

Phase A: stop m1 (the only voter and the leader) for 120 s; probe through m2 every 10 s.
Phase B: after everything is back, stop m2 (the learner) for 120 s; probe through m1 every 10 s.
A probe is: a write (PUT of a secret), a read of the app a2, the pods of a2 and a4, and the number of pod
containers that still run on the machine that is up. "Stop" is ``docker stop`` of the machine's container
(systemd, its inner Docker and its pods stop with it); "start" is ``docker start``. No requirement is judged here.
"""
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import lib  # noqa: E402
from lib import Channel, app, check, deploy_body, live, live_pods, note, parsed, placement, pods_of, say, save, wait_converged  # noqa: E402

OUT = Path(sys.argv[1])
lib.init(OUT)
HOLD = 120.0
EVERY = 10.0
ID = {"m1": "0000000000000001", "m2": "0000000000000002"}
T = {"m1": Channel("tls", "m1"), "m2": Channel("tls", "m2")}
rows = {"A": [], "B": []}


def containers(machine):
    r = subprocess.run(["docker", "exec", live.container(machine), "docker", "ps", "--format", '{{.Label "nca.alloc"}} {{.State}}'],
                       capture_output=True, text=True, timeout=20)
    return sorted(line for line in r.stdout.splitlines() if line.strip() and not line.startswith(" "))


def pod_view(ch, app_id):
    pods = pods_of(ch, app_id)
    if pods is None:
        return None
    return sorted(f"{p['id']}@m{int(p['machine_id'])}:{p['state']}" for p in pods)


def probe(phase, up, t_rel, n):
    ch = T[up]
    ws, wt, wsec = ch.call("PUT", "/v3/secrets/outage-probe", {"value": f"n{phase}{n}"}, timeout=8, step=f"{phase} write")
    rs, rt, rsec = ch.call("GET", "/v3/apps/a2", timeout=8, step=f"{phase} read a2")
    row = {"t": round(t_rel, 1), "write": {"status": ws, "seconds": round(wsec, 2), "error": None if ws else wt[:80], "body": wt[:90] if ws and ws >= 400 else None},
           "read_a2": {"status": rs, "seconds": round(rsec, 2), "error": None if rs else rt[:80]},
           "pods_a2": pod_view(ch, "a2"), "pods_a4": pod_view(ch, "a4"), "containers_up": containers(up)}
    rows[phase].append(row)
    say(f"{phase} t={t_rel:5.0f}s write={ws} ({wsec:.1f}s) read={rs} ({rsec:.1f}s) containers_on_{up}={len(row['containers_up'])} a2={row['pods_a2']}")


def settle(label):
    """All of a2 (2) and a4 (4) ready, through both machines, writes accepted through both."""
    t0 = time.perf_counter()
    ok = {}
    deadline = t0 + 240
    while time.perf_counter() < deadline:
        s1 = T["m1"].call("PUT", "/v3/secrets/outage-probe", {"value": "settle"}, timeout=8, keep=False)[0]
        s2 = T["m2"].call("PUT", "/v3/secrets/outage-probe", {"value": "settle"}, timeout=8, keep=False)[0]
        ok.setdefault("write_m1_s", round(time.perf_counter() - t0, 1)) if s1 and s1 < 300 else None
        ok.setdefault("write_m2_s", round(time.perf_counter() - t0, 1)) if s2 and s2 < 300 else None
        if "write_m1_s" in ok and "write_m2_s" in ok:
            break
        time.sleep(2)
    for app_id, n in (("a2", 2), ("a4", 4)):
        secs, place, pods = wait_converged(T["m1"], app_id, n, limit=max(5.0, deadline + 120 - time.perf_counter()))
        ok[f"{app_id}_ready_s"] = None if secs is None else round(time.perf_counter() - t0, 1)
        ok[f"{app_id}_placement"] = place
    note(f"settled after {label}", **ok)
    return ok


def phase(letter, down, up):
    t_base = time.perf_counter()
    base = {"pods_a2": pod_view(T[up], "a2"), "pods_a4": pod_view(T[up], "a4"), "containers_up": containers(up)}
    note(f"phase {letter}: before stopping {down}", **base)
    t0 = time.perf_counter()
    subprocess.run(["docker", "stop", "-t", "30", live.container(down)], check=True, capture_output=True, timeout=120)
    stopped_at = time.perf_counter()
    note(f"phase {letter}: {down} stopped", docker_stop_seconds=round(stopped_at - t0, 1), uptime=subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip())
    n = 0
    while time.perf_counter() - stopped_at < HOLD:
        probe(letter, up, time.perf_counter() - stopped_at, n)
        n += 1
        time.sleep(EVERY / 2)
    t1 = time.perf_counter()
    subprocess.run(["docker", "start", live.container(down)], check=True, capture_output=True, timeout=120)
    note(f"phase {letter}: {down} started after {round(t1 - stopped_at, 1)} s down")
    lib.RESULTS["notes"][f"phase_{letter}"] = {"down": down, "held_s": round(t1 - stopped_at, 1), "base": base, "settled": settle(f"{down} back")}
    lib.RESULTS["notes"][f"phase_{letter}_rows"] = rows[letter]
    save("outage.json")


note("start", uptime=subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip())
# the state of the cluster for the outage: a2 (2 pods) and a4 (4 pods), one pod of a2 and two of a4 on each machine
status, text, _ = T["m1"].call("POST", "/v3/deploy", deploy_body(app("a4", 4, 1), app("a2", 2, 3)), step="outage setup")
for app_id, n in (("a2", 2), ("a4", 4)):
    secs, place, _ = wait_converged(T["m1"], app_id, n)
    note(f"outage setup {app_id}", status=status, seconds=None if secs is None else round(secs, 1), placement=place)
phase("A", "m1", "m2")
phase("B", "m2", "m1")
save("outage.json")
