"""EDGE-019 live check (tester, beta blocker run 2026-12-07). Run once against a fresh 3-VM fixture."""
import os
import sys
import time

from wave_c_lib import *  # noqa: F403

APP = "edel"
M = os.environ.get("EDGE019_MACHINES", "m1 m2 m3").split()


def all_containers():
    out = []
    for m in M:
        for cid, alloc, state in containers(m, APP + "/"):
            out.append((m, cid, alloc, state))
    return out


def runs():
    return api("GET", f"/v1/apps/{APP}/job-runs?limit=100")["items"]


def events(kind):
    items = api("GET", f"/v1/events?cursor=0&types={kind}&limit=1000")["items"]
    return [e for e in items if (e.get("data") or {}).get("app") == APP]


bp = {"apps": [{"name": APP,
                "jobs": [{"name": "sleeper", "image": "busybox:stable", "command": ["sh", "-c", "sleep 600"]},
                         {"name": "slowcron", "image": "busybox:stable", "command": ["sh", "-c", "sleep 300"]}],
                "crons": [{"name": "every", "schedule": "* * * * *", "job": "slowcron"}]}]}
api("PUT", "/v1/blueprint", bp)
imm = api("POST", f"/v1/apps/{APP}/jobs/sleeper:run", {})
emit(step="immediate_run", run=imm)


def both_running():
    rs = runs()
    states = {r.get("id"): r.get("state") for r in rs}
    return len(rs) >= 2 and sum(1 for s in states.values() if s == "running") >= 2 and states


states = wait(both_running, 240, 3, "immediate and cron runs both running")
cs = all_containers()
emit(step="precondition", states=states, containers=cs)
assert sum(1 for c in cs if c[3] == "running") >= 2

import subprocess  # noqa: E402

t_del = time.monotonic()
rc, out, err = nca("m1", "app", "delete", APP)
emit(step="delete", rc=rc, out=out[:300], err=err[:300], seconds=round(time.monotonic() - t_del, 3))
if rc != 0:
    emit(step="delete_fallback_api")
    api("DELETE", f"/v1/apps/{APP}")
t_del = time.monotonic()
gone = None
while time.monotonic() - t_del < 130:
    cs = all_containers()
    emit(step="poll", since_delete=round(time.monotonic() - t_del, 1), containers=[(c[0], c[2], c[3]) for c in cs])
    if not cs and gone is None:
        gone = time.monotonic() - t_del
        break
    time.sleep(5)
emit(step="containers_absent_after_s", value=gone)
code, body = api("GET", f"/v1/apps/{APP}/job-runs?limit=100", raw=True)
emit(step="runs_after_delete", code=code, body=body)
ev = events("job.cancelled")
emit(step="job.cancelled_events", count=len(ev), events=[(e.get("data")) for e in ev])
# three minutes without job.started for the app
before = len(events("job.started"))
t_obs = time.monotonic()
while time.monotonic() - t_obs < float(os.environ.get("EDGE019_WINDOW", "190")):
    time.sleep(10)
after = events("job.started")
emit(step="job.started_during_window", before_window=before, after_window=len(after), new=len(after) - before)
cs = all_containers()
emit(step="containers_at_end", containers=cs)
# recreate
api("PUT", "/v1/blueprint", {"apps": [{"name": APP, "jobs": [{"name": "sleeper", "image": "busybox:stable", "command": ["sh", "-c", "true"]}]}]})
code, body = api("GET", f"/v1/apps/{APP}/job-runs?limit=100", raw=True)
emit(step="recreated_runs", code=code, body=body)
api("DELETE", f"/v1/apps/{APP}", raw=True)
