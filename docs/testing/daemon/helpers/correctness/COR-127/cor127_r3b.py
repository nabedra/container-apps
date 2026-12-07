"""COR-127 round 3 diagnostic (rerun of the one failed arm, once): which voters report usage, and where the
instances run. Starts after cor127_r3.py killed the leader m1; restarts m1, waits for it to rejoin, then
deploys the same app, polls /v1/metrics on every voter, records the custom metrics m1 holds after its restart,
scales the burner to 0 and records absence per voter."""
import subprocess
import time

from wave_c_lib import *  # noqa: F403

APP = "met"
VOTERS = ["m1", "m2", "m3"]
exec(open(__file__.replace("cor127_r3b.py", "cor127_r3.py")).read().split("machines = api")[0].split("from wave_c_lib import *  # noqa: F403")[1])  # bp, mine, read, custom_of

subprocess.run(["docker", "start", ctr("m1")], capture_output=True, text=True)
t_start = time.monotonic()
wait(lambda: read("m1").get("leader"), 120, 2, "m1 answers after restart")
emit(step="m1_back", seconds=round(time.monotonic() - t_start, 1), leader={m: read(m).get("leader") for m in VOTERS})
emit(step="custom_per_voter_after_restart", per_voter={m: sorted(custom_of(read(m))) for m in VOTERS})
t_apply = time.monotonic()
api("PUT", "/v1/blueprint", bp, m="m2")


def running():
    return sum(1 for m in VOTERS for c in containers(m, APP + "/") if c[2] == "running") == 3


wait(running, 300, 3, "three instances running")
t_ready = time.monotonic()
place = {m: [c[1] for c in containers(m, APP + "/") if c[2] == "running"] for m in VOTERS}
emit(step="running", seconds=round(t_ready - t_apply, 1), placement=place)
first = {}
while time.monotonic() - t_ready < 75:
    allm = {m: read(m) for m in VOTERS}
    now_ms = int(time.time() * 1000)
    row = {}
    for m, b in allm.items():
        mm = mine(b) if "instances" in b else []
        row[m] = {"leader": b.get("leader"), "n": len(mm), "inst": [(u["instance"], u["usage"]["cpu_milli"], u["usage"]["memory_bytes"], now_ms - u["usage"]["at"]) for u in mm]}
        if len(mm) >= 3 and m not in first:
            first[m] = round(time.monotonic() - t_ready, 1)
    emit(step="sample", since_running=round(time.monotonic() - t_ready, 1), row=row)
    time.sleep(5)
emit(step="first_full_usage_s", per_voter=first)
nca("m2", "pod", "scale", f"{APP}/burner", "--replicas", "0")
t_scale = time.monotonic()
gone = {}
while time.monotonic() - t_scale < 90 and len(gone) < 3:
    for m in VOTERS:
        if m not in gone:
            b = read(m)
            if "instances" in b and not any("burner" in u["instance"] for u in mine(b)):
                gone[m] = round(time.monotonic() - t_scale, 1)
    time.sleep(1)
emit(step="burner_gone_s", per_voter=gone)
api("DELETE", f"/v1/apps/{APP}", m="m2", raw=True)
