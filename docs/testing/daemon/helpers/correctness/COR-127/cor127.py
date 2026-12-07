"""COR-127 live check (tester, beta blocker run 2026-12-07). Run once against the 3-VM fixture."""
import json
import time

from wave_c_lib import *  # noqa: F403

APP = "met"
BURN = ("dd if=/dev/zero of=/dev/null & "
        "awk 'BEGIN{a=sprintf(\"%268435456s\",\"x\"); while(1) system(\"sleep 3\")}'")
bp = {"apps": [{"name": APP, "pods": [
    {"name": "burner", "image": "busybox:stable", "replicas": 2,
     "resources": {"cpu": 0.5, "memory": "768Mi"}, "command": ["sh", "-c", BURN]},
    {"name": "idle", "image": "busybox:stable", "replicas": 1,
     "resources": {"cpu": 0.1, "memory": "64Mi"}, "command": ["sh", "-c", "trap 'exit 0' TERM; while true; do sleep 1; done"]}]}]}
t_apply = time.monotonic()
api("PUT", "/v1/blueprint", bp)


def running():
    n = 0
    for m in ["m1", "m2", "m3"]:
        n += sum(1 for c in containers(m, APP + "/") if c[2] == "running")
    return n == 3


wait(running, 300, 3, "three instances running")
t_ready = time.monotonic()
emit(step="running", seconds=round(t_ready - t_apply, 1))


def mine(m):
    return [u for u in m["instances"] if str(u["instance"]).startswith(APP) or (isinstance(u["instance"], dict) and u["instance"].get("app") == APP)]


t_end = time.monotonic() + 100
first = None
samples = []
while time.monotonic() < t_end:
    m = api("GET", "/v1/metrics")
    mm = mine(m)
    samples.append((round(time.monotonic() - t_ready, 1), mm))
    if mm and first is None:
        first = time.monotonic() - t_ready
    emit(step="sample", since_running=round(time.monotonic() - t_ready, 1), n=len(mm), usage=mm)
    if len(mm) >= 3 and time.monotonic() - t_ready > 45:
        break
    time.sleep(5)
emit(step="first_usage_after_running_s", value=first)
full = api("GET", "/v1/metrics")
emit(step="full_cluster_metrics", body=full)
views = {}
inst = mine(full)[0]["instance"] if mine(full) else None
for name, q in [("app", f"?app={APP}"), ("pod", f"?app={APP}&pod=burner"), ("instance", f"?instance={json.dumps(inst)}" if inst else "?instance=none"),
                ("machine", "?machine=x")]:
    code, body = api("GET", "/v1/metrics" + q, raw=True)
    views[name] = (code, mine(body) if isinstance(body, dict) and "instances" in body else body)
emit(step="views", views=views)
t_push = time.time()
api("POST", f"/v1/apps/{APP}/pods/idle/metrics", {"name": "queue", "value": 42})
for _ in range(15):
    c = [x for x in api("GET", "/v1/metrics")["custom"] if x["app"] == APP]
    if c:
        break
    time.sleep(2)
emit(step="custom_metric", push_time_ms=int(t_push * 1000), seen=c, latency_s=round(time.time() - t_push, 1))
rc, out, err = nca("m1", "pod", "scale", f"{APP}/burner", "--replicas", "0")
t_scale = time.monotonic()
emit(step="scale0", rc=rc, err=err[:200])
gone = None
while time.monotonic() - t_scale < 120:
    mm = mine(api("GET", "/v1/metrics"))
    left = [u["instance"] for u in mm]
    emit(step="after_scale0", since=round(time.monotonic() - t_scale, 1), left=left)
    if not any("burner" in json.dumps(i) for i in left):
        gone = time.monotonic() - t_scale
        break
    time.sleep(5)
emit(step="burner_entries_gone_after_s", value=gone)
api("DELETE", f"/v1/apps/{APP}", raw=True)
