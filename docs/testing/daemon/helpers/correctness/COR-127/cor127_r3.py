"""COR-127 round 3 live check (tester, beta blocker run 2026-12-07). Run once against the 3-VM fixture.

Arms, in order, all on one cluster: usage per instance on every voter (instances without autoscaling),
custom metrics pushed through different voters seen on EVERY voter, stopped instances absent within 60 s
on every voter, then a leader kill (docker kill) and the custom metrics on the survivors plus a new push.
"""
import json
import subprocess
import time

from wave_c_lib import *  # noqa: F403

APP = "met"
VOTERS = ["m1", "m2", "m3"]
BURN = ("dd if=/dev/zero of=/dev/null & "
        "awk 'BEGIN{a=sprintf(\"%268435456s\",\"x\"); while(1) system(\"sleep 3\")}'")
bp = {"apps": [{"name": APP, "pods": [
    {"name": "burner", "image": "busybox:stable", "replicas": 2,
     "resources": {"cpu": 0.5, "memory": "768Mi"}, "command": ["sh", "-c", BURN]},
    {"name": "idle", "image": "busybox:stable", "replicas": 1,
     "resources": {"cpu": 0.1, "memory": "64Mi"}, "command": ["sh", "-c", "trap 'exit 0' TERM; while true; do sleep 1; done"]}]}]}


def mine(body):
    return [u for u in body["instances"] if isinstance(u["instance"], str) and u["instance"].startswith(APP + "/")]


def read(m):
    try:
        return api("GET", "/v1/metrics", m=m)
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)[:200]}


def read_all(ms):
    return {m: read(m) for m in ms}


def custom_of(body):
    return {c["name"]: c for c in body.get("custom", []) if c["app"] == APP}


machines = api("GET", "/v1/machines")["items"]
host_of = {i["id"]: i["info"]["hostname"] for i in machines}
emit(step="machines", host_of=host_of, voters=[i["info"]["hostname"] for i in machines if i["voter"]])

# --- arm 1: usage per instance -------------------------------------------------------------
t_apply = time.monotonic()
api("PUT", "/v1/blueprint", bp)


def running():
    return sum(1 for m in VOTERS for c in containers(m, APP + "/") if c[2] == "running") == 3


wait(running, 300, 3, "three instances running")
t_ready = time.monotonic()
emit(step="running", seconds=round(t_ready - t_apply, 1))
first = {}
while time.monotonic() - t_ready < 100:
    allm = read_all(VOTERS)
    now_ms = int(time.time() * 1000)
    row = {}
    for m, b in allm.items():
        mm = mine(b) if "instances" in b else []
        row[m] = {"n": len(mm), "age_ms": [now_ms - u["usage"]["at"] for u in mm]}
        if len(mm) >= 3 and m not in first:
            first[m] = round(time.monotonic() - t_ready, 1)
    emit(step="sample", since_running=round(time.monotonic() - t_ready, 1), row=row)
    if len(first) == 3 and time.monotonic() - t_ready > 45:
        break
    time.sleep(5)
emit(step="first_full_usage_s", per_voter=first)
final = read_all(VOTERS)
now_ms = int(time.time() * 1000)
emit(step="usage_final", now_ms=now_ms, per_voter={m: mine(b) if "instances" in b else b for m, b in final.items()})
views = {}
inst = "met/burner/0"
for name, q in [("instance", f"?instance={inst}"), ("pod", f"?app={APP}&pod=burner"), ("app", f"?app={APP}"),
                ("machine", "?machine=" + next(iter(host_of)))]:
    code, body = api("GET", "/v1/metrics" + q, raw=True)
    views[name] = (code, mine(body) if isinstance(body, dict) and "instances" in body else body)
emit(step="views", views=views)

# --- arm 2: custom metrics pushed through different voters, read on every voter ------------
leader_id = final["m1"].get("leader")
leader = host_of.get(leader_id)
followers = [m for m in VOTERS if m != leader]
emit(step="leader", id=leader_id, host=leader, followers=followers)
pushes = [("queue", 42, followers[0], "idle"), ("q2", 7, followers[1], "idle"), ("q3", 3, leader, "burner")]
push_info = {}
for name, val, via, pod in pushes:
    t0 = time.time()
    code, body = api("POST", f"/v1/apps/{APP}/pods/{pod}/metrics", {"name": name, "value": val}, m=via, raw=True)
    t1 = time.time()
    push_info[name] = {"via": via, "pod": pod, "value": val, "t_send_ms": int(t0 * 1000), "t_ack_ms": int(t1 * 1000), "ack_s": round(t1 - t0, 2), "code": code}
    seen = {}
    t_read = time.time()
    for m in VOTERS:
        seen[m] = custom_of(read(m)).get(name)
    emit(step="custom_push", name=name, info=push_info[name], seen_right_after=seen, read_s=round(time.time() - t_read, 2))
# settle read of everything, then per-voter comparison
time.sleep(3)
allc = {m: custom_of(read(m)) for m in VOTERS}
emit(step="custom_all_voters", push_info=push_info, per_voter=allc)

# --- arm 3: stopped instances absent within 60 s on every voter ---------------------------
rc, out, err = nca("m1", "pod", "scale", f"{APP}/burner", "--replicas", "0")
t_scale = time.monotonic()
emit(step="scale0", rc=rc, err=err[:200])
gone = {}
while time.monotonic() - t_scale < 90 and len(gone) < 3:
    for m in VOTERS:
        if m in gone:
            continue
        b = read(m)
        left = [u["instance"] for u in mine(b)] if "instances" in b else None
        if left is not None and not any("burner" in x for x in left):
            gone[m] = round(time.monotonic() - t_scale, 1)
    emit(step="after_scale0", since=round(time.monotonic() - t_scale, 1), gone=gone)
    time.sleep(1)
emit(step="burner_gone_s", per_voter=gone, idle_left={m: [u["instance"] for u in mine(read(m))] for m in VOTERS})

# --- arm 4: leader kill, custom metrics on the survivors, new push ----------------------------
t_kill = time.monotonic()
subprocess.run(["docker", "kill", ctr(leader)], capture_output=True, text=True)
survivors = followers
emit(step="killed", host=leader, survivors=survivors)
new_leader = None
t_el = None
while time.monotonic() - t_kill < 60:
    ls = {}
    for m in survivors:
        b = read(m)
        ls[m] = b.get("leader") if "leader" in b else None
    if all(v and v != leader_id for v in ls.values()) and len(set(ls.values())) == 1:
        new_leader = ls[survivors[0]]
        t_el = round(time.monotonic() - t_kill, 1)
        break
    time.sleep(1)
emit(step="new_leader", id=new_leader, host=host_of.get(new_leader), seconds=t_el)
after = {m: custom_of(read(m)) for m in survivors}
emit(step="custom_after_kill", per_voter=after)
t0 = time.time()
code, _ = api("POST", f"/v1/apps/{APP}/pods/idle/metrics", {"name": "q4", "value": 99}, m=survivors[0], raw=True)
emit(step="push_after_kill", via=survivors[0], code=code, ack_s=round(time.time() - t0, 2),
     seen={m: custom_of(read(m)).get("q4") for m in survivors})
emit(step="idle_after_kill", per_voter={m: [(u["instance"], u["usage"]["cpu_milli"], u["usage"]["memory_bytes"], int(time.time() * 1000) - u["usage"]["at"]) for u in mine(read(m))] for m in survivors})
api("DELETE", f"/v1/apps/{APP}", m=survivors[0], raw=True)
