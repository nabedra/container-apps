#!/usr/bin/env python3
"""SEC-024 on a live cluster, client side: secrets reach containers as named variables.

Runs in the client container (stdin), after run.sh has put one line `VALUES = {...}` in front of it:
    python3 - deploy < (VALUES line + check.py)    sets the two secrets, deploys api (scale 4), web and the job `report`
    python3 - quiet  < (VALUES line + check.py)    runs `report-quiet` once (it prints only sha256 of the variables)
    python3 - cron   < (VALUES line + check.py)    runs `report` once (it prints the values) and compares its log with them
The values are only compared, never printed: CHECK lines hold lengths, sha256 prefixes and booleans.
"""
import hashlib
import json
import os
import sys
import time

from nabedra_container_apps import App, Cluster, Job, Secret
from nabedra_container_apps.errors import ContainerAppsError

IMAGE = os.environ["NCA_FIXTURE_IMAGE"]
V1, V2 = VALUES["db"], VALUES["db-pad"]  # noqa: F821  (put in front by run.sh)
FAILS = []


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def check(name, ok, **data):
    if not ok:
        FAILS.append(name)
    print("CHECK " + json.dumps({"check": name, "ok": bool(ok), **data}, sort_keys=True), flush=True)


ENV = {"DB_PASS": Secret("db"), "DB_PAD": Secret("db-pad")}
KW = dict(image=IMAGE, reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="1s")
API_CMD = ["sh", "-c", "printenv DB_PASS | sha256sum; printenv DB_PAD | sha256sum; exec sleep 3600"]
WEB_CMD = ["sh", "-c", "printenv DB_PASS || echo absent; printenv DB_PAD || echo absent; exec sleep 3600"]
JOB_CMD = ["sh", "-c", "printenv DB_PASS; printenv DB_PAD"]
QUIET_CMD = ["sh", "-c", "printenv DB_PASS | sha256sum; printenv DB_PAD | sha256sum"]


def lines_of(logs, wanted, wait=40):
    """The (pod_id, message) lines of a log stream, re-read until `wanted(lines)` or the wait ends."""
    deadline = time.monotonic() + wait
    while True:
        with logs() as stream:
            lines = [(l.pod_id, l.stream, l.message) for l in stream]
        if wanted(lines) or time.monotonic() > deadline:
            return lines
        time.sleep(1)


def deploy(cluster):
    check("value shapes", len(V1) == 64 and "+" in V1 and "/" in V1 and "=" not in V1 and len(V2) == 64 and V2.endswith("=")
          and "+" in V2, db_len=len(V1), db_pad_len=len(V2), db_sha=sha(V1)[:12], db_pad_sha=sha(V2)[:12])
    cluster.secrets.set("db", V1)
    cluster.secrets.set("db-pad", V2)
    api = App("api", port=None, scale=4, command=API_CMD, env=ENV, **KW)
    web = App("web", port=None, command=WEB_CMD, **KW)
    report = Job("report", command=JOB_CMD, env=ENV, **KW)
    quiet = Job("report-quiet", command=QUIET_CMD, env=ENV, **KW)
    d = cluster.deploy(api, web, report, quiet)
    try:
        d.wait_ready(timeout="150s")
        check("deployment ready", True)
    except ContainerAppsError as e:
        check("deployment ready", False, error=f"{type(e).__name__}: {str(e)[:200]}")
    pods = {a: cluster.apps.pods(a) for a in ("api", "web")}
    for a, ps in pods.items():
        print("PODS " + json.dumps({"app": a, "pods": [{"id": p.id, "slot": p.slot, "machine": p.machine_id, "state": str(p.state),
                                                       "ready": p.ready, "generation": p.generation} for p in ps]}), flush=True)
    api_pods = pods["api"]
    check("api has 4 pods", len(api_pods) == 4, count=len(api_pods))
    check("api pods are spread", len({p.machine_id for p in api_pods}) >= 2, machines=sorted({p.machine_id for p in api_pods}),
          per_machine={m: sum(1 for p in api_pods if p.machine_id == m) for m in {p.machine_id for p in api_pods}})
    # What each container's own `printenv DB_PASS | sha256sum` printed, as the product logs it.
    want = (sha(V1 + "\n"), sha(V2 + "\n"))
    got = lines_of(lambda: cluster.apps.logs("api"), lambda ls: len({p for p, _, _ in ls}) >= 4 and len(ls) >= 8)
    per_pod = {}
    for pod, _, msg in got:
        per_pod.setdefault(pod, []).append(msg.split()[0] if msg.split() else "")
    check("each api container logged sha256 of printenv DB_PASS and DB_PAD",
          len(per_pod) == 4 and all(v == [want[0], want[1]] for v in per_pod.values()),
          pods=len(per_pod), expected_sha_db=want[0][:12], expected_sha_pad=want[1][:12],
          got={p: [h[:12] for h in v] for p, v in per_pod.items()})
    web_lines = lines_of(lambda: cluster.apps.logs("web"), lambda ls: len(ls) >= 2)
    check("web container: both variables absent", [m for _, _, m in web_lines] == ["absent", "absent"],
          lines=[m for _, _, m in web_lines])


def quiet(cluster):
    run = cluster.jobs.run("report-quiet")
    done = cluster.jobs.runs.wait(run.id, timeout="120s")
    check("quiet run succeeded", str(done.state) == "succeeded" and done.exit_code == 0, state=str(done.state),
          exit_code=done.exit_code, run_id=run.id)
    lines = lines_of(lambda: cluster.jobs.runs.logs(run.id), lambda ls: len(ls) >= 2, wait=30)
    got = [m.split()[0] if m.split() else "" for _, _, m in lines]
    check("quiet run printed sha256 of printenv DB_PASS and DB_PAD", got == [sha(V1 + "\n"), sha(V2 + "\n")],
          got_first_12=[g[:12] for g in got], expected_first_12=[sha(V1 + "\n")[:12], sha(V2 + "\n")[:12]])


def cron(cluster):
    run = cluster.jobs.run("report")
    done = cluster.jobs.runs.wait(run.id, timeout="120s")
    check("run succeeded", str(done.state) == "succeeded" and done.exit_code == 0, state=str(done.state), exit_code=done.exit_code,
          run_id=run.id)
    lines = lines_of(lambda: cluster.jobs.runs.logs(run.id), lambda ls: len(ls) >= 2, wait=30)
    msgs = [m for _, _, m in lines]
    check("cron run log is exactly the two values", msgs == [V1, V2], line_count=len(msgs),
          lengths=[len(m) for m in msgs], sha_first_12=[sha(m)[:12] for m in msgs],
          expected_sha_first_12=[sha(V1)[:12], sha(V2)[:12]])
    pods = [p for p in cluster.jobs.list() if p.id == "report"]
    check("job report exists", len(pods) == 1)


def main():
    with Cluster.from_env() as cluster:
        {"deploy": deploy, "quiet": quiet, "cron": cron}[sys.argv[1]](cluster)
    print("RESULT " + ("FAIL " + ", ".join(FAILS) if FAILS else "all checks held"), flush=True)
    return 1 if FAILS else 0


sys.exit(main())
