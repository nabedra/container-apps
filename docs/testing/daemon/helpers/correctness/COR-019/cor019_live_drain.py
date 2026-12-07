"""COR-019 live drain arm (tester, 2026-12-07 final checks).

Fixture: m1 m2 m3 voters, m4 (id ...0004) a non-voter member = "machine 3" of the rubric (the non-voter machine; a
5-machine fixture with m5 idle is fine, m5 is just another eligible machine).
A job whose process sleeps forever, retries 0, is pinned to m4 with a label selector; once its attempt runs on m4 the other
machines get the label too (so a second attempt has an eligible machine), then `nca machine drain m4` is issued and the
cluster is sampled every 5 s until 0 allocations are left on m4 and the run has a second attempt running, or 780 s.
Everything is read through the admin Unix socket on m1 and `docker ps` inside each machine.
Usage: LIVE_PREFIX=bbt-fin python3 cor019_live_drain.py OUT.jsonl
"""
import json
import os
import subprocess
import sys
import time

PREFIX = os.environ.get("LIVE_PREFIX", "bbt-fin")
OUT = open(sys.argv[1], "a")
T0 = time.monotonic()
APP = "cor019live"
LIMIT = 780


def emit(**kw):
    kw["t"] = round(time.monotonic() - T0, 2)
    kw["wall"] = time.time()
    OUT.write(json.dumps(kw, default=str) + "\n")
    OUT.flush()


def dx(m, *cmd, timeout=60):
    return subprocess.run(["docker", "exec", "-i", f"{PREFIX}-{m}", *cmd], capture_output=True, text=True,
                          timeout=timeout, stdin=subprocess.DEVNULL)


def api(method, path, body=None):
    cmd = ["curl", "-sS", "--unix-socket", "/run/nca/nca.sock", "-X", method, "-H", "content-type: application/json",
           "-w", "\n%{http_code}"]
    if body is not None:
        cmd += ["-d", json.dumps(body)]
    cmd.append("http://localhost" + path)
    p = dx("m1", *cmd)
    text, _, code = p.stdout.rpartition("\n")
    try:
        data = json.loads(text) if text.strip() else None
    except ValueError:
        data = text
    return int(code or 0), data


def containers(m):
    p = dx(m, "docker", "ps", "-a", "--no-trunc", "--filter", "label=nca.alloc", "--format",
           '{{.ID}} {{.State}} {{.Label "nca.alloc"}}')
    return [l.split(" ") for l in p.stdout.splitlines() if l.strip()]


def main():
    rc, machines = api("GET", "/v1/machines")
    items = machines["items"]
    emit(step="machines", rows=[{k: i.get(k) for k in ("id", "status", "voter", "role", "state", "instances")} for i in items])
    target = next(i for i in items if i["id"].endswith("4") and not i.get("voter") and i.get("status") == "ready")
    tid = target["id"]
    host = "m4"  # container name of the target machine
    tag = "cor019"
    label_ok = lambda mid, kv: api("POST", f"/v1/machines/{mid}:label", {"labels": kv})
    emit(step="label_target", resp=label_ok(tid, {"fixture-job": tag}))
    bp = {"apps": [{"name": APP, "placement": {"selector": {"labels": {"fixture-job": tag}}},
                    "jobs": [{"name": "forever", "image": "busybox:stable", "retries": 0,
                              "command": ["sh", "-c", "while :; do sleep 3600; done"]}]}]}
    rc, r = api("PUT", "/v1/blueprint", bp)
    emit(step="apply", rc=rc, resp=r)
    rc, run = api("POST", f"/v1/apps/{APP}/jobs/forever:run", {})
    emit(step="run", rc=rc, run=run)
    rid = run["id"]
    path = f"/v1/apps/{APP}/jobs/{rid}"
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        rc, st = api("GET", path)
        cs = containers(host)
        if st and st.get("state") == "running" and cs:
            break
        time.sleep(2)
    emit(step="precondition", run=st, containers_on_target=cs)
    for i in items:
        if i["id"] != tid:
            label_ok(i["id"], {"fixture-job": tag})
    emit(step="labelled_others")
    t_cmd = time.monotonic()
    wall_cmd = time.time()
    p = dx("m1", "nca", "--json", "machine", "drain", tid)
    emit(step="drain_issued", wall_cmd=wall_cmd, rc=p.returncode, out=p.stdout[:300], err=p.stderr[:300])
    done = None
    while time.monotonic() - t_cmd <= LIMIT:
        el = time.monotonic() - t_cmd
        rc, st = api("GET", path)
        rc2, mach = api("GET", f"/v1/machines/{tid}")
        per = {m: containers(m) for m in ("m1", "m2", "m3", "m4")}
        emit(step="sample", elapsed=round(el, 2), run=st, instances=(mach or {}).get("instances"),
             machine=(mach or {}).get("status"), containers=per)
        if done is None and not (mach or {}).get("instances") and (st or {}).get("attempt", 0) >= 2 and not per.get(host):
            done = el
        if done is not None and el - done > 15:
            break
        time.sleep(5)
    emit(step="end", drained_and_second_attempt_at=done)
    rc, rr = api("GET", f"/v1/apps/{APP}/job-runs?limit=10")
    emit(step="job_runs", rows=rr)
    rc, ev = api("GET", "/v1/events?cursor=0&limit=1000")
    emit(step="events", rows=[e for e in (ev or {}).get("items", []) if APP in json.dumps(e)])


main()
