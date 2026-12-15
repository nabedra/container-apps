#!/usr/bin/env python3
"""EDGE-019 on a live cluster: removing the `infra` event job while one of its runs is going.

Runs on the WSL host against the cluster made by up.sh (m1 m2 m3 joined; m4 m5 m6 prepared and not joined).

Reading of the 1.1 record on 1.2.2 (README table: `Handler(event, ...)` in an app is `Job(on=[...])`; `apps.deliveries`
was dropped with no replacement for runs, `jobs.runs.list` is the run history; `Pod.kind` was dropped: a run's pod has
`job_id` and `run_id` and is listed by `machines.pods`, not by `apps.pods`):

  infra  Job(on=["machine.joined"]), `sleep 600`, 0.1 CPU, 32 Mi.   web  an ordinary App, scale 2, no port.

Procedure (every time is wall clock; the machine containers share the host clock):
  1. deploy infra and web; start a sampler (sampler.sh: `docker ps -a` of each machine's own Docker every 0.8 s, and
     `docker events`) on m1..m6; snapshot the containers of web.
  2. m4 joins -> machine.joined committed -> the run starts. Wait until the API lists the run `running` with a pod
     (machines.pods: job_id infra, state running) and `docker ps` of that pod's machine lists its container.
  3. m6 joins while the run is going: a second machine.joined is committed; the run for it waits behind the first.
  4. Precondition again, then T0: the removal, in the two ways 1.2 offers for an id that is an event job:
       a. cluster.apps.remove("infra")   (DELETE /v3/apps/infra: `infra` is not an app)
       b. cluster.jobs.remove("infra")   (DELETE /v3/jobs/infra: 1.2 text: refused while a run is pending or running)
     If (b) is accepted, T_rm is its time. If (b) is refused: the runs of infra that are not finished are cancelled
     (`jobs.runs.cancel`, pending first, then the running one) and `jobs.remove` is repeated every second until it is
     accepted (at most 90 s); T_rm is the time that call starts. That second route is not the record's removal and is
     reported as such.
  5. From T_rm: the infra containers on every machine (all states) are gone within 120 s; in the 180 s from T_rm no
     container is created for infra (samples and docker `create` events); m5 joins at T_rm + 10 s and its
     machine.joined is committed in that window.
  6. After the window: deploy infra again with the same id. What apps.pods, jobs.get, jobs.runs.list and machines.pods
     list for it. Then m5 leaves and joins again, to see whether the new infra gets a run for a fresh event.
  7. web: the same containers (id, StartedAt, restart count, state) at every snapshot, and listed `running` in every
     sample from the first to the last.

Usage: check.py OUT_DIR   (PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX)
Exit status 1 when a required check fails. The admin key is read by live.py and never printed; join tokens are passed on
stdin and never stored.
"""
import concurrent.futures
import gzip
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster, ConflictError, Job, NotFoundError  # noqa: E402

OUT = sys.argv[1]
ALL = ["m1", "m2", "m3", "m4", "m5", "m6"]
IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
GONE_WITHIN = 120.0
WINDOW = 180.0
JOIN5_AT = 10.0
RESULTS = {"checks": [], "timeline": [], "cases": {}}
T0 = time.monotonic()
INFRA_TOKEN = re.compile(r"(^|[/.])infra([/.]|$)")


def say(text):
    print(f"[{time.monotonic() - T0:7.1f}s] {text}", flush=True)


def jdefault(v):
    return str(v)


def save():
    with open(os.path.join(OUT, "results.json"), "w") as f:
        json.dump(RESULTS, f, indent=1, sort_keys=True, default=jdefault)


def check(name, ok, required=True, **data):
    RESULTS["checks"].append({"check": name, "ok": bool(ok), "required": required, **data})
    print("CHECK " + json.dumps(RESULTS["checks"][-1], sort_keys=True, default=jdefault), flush=True)


def note(name, **data):
    RESULTS["timeline"].append({"t": round(time.monotonic() - T0, 1), "wall": round(time.time(), 3), "event": name, **data})
    say(f"{name} {json.dumps(data, default=jdefault)[:600]}")


def parallel(fn, items):
    with concurrent.futures.ThreadPoolExecutor(len(items)) as ex:
        return dict(zip(items, ex.map(fn, items)))


def mid(m):
    """Machine id of ``m<n>``: the zero-padded number (the fixture's convention), replaced by the id the machine
    list gives for its address once the machine has joined (refresh_ids)."""
    return IDS.get(m) or f"{int(m[1:]):016d}"


IDS = {}


def refresh_ids(c):
    for mc in c.machines.list():
        for m in ALL:
            if mc.address.split(":")[0] == live.ip_of(m):
                IDS[m] = mc.id


def machine_name(machine_id):
    return "m" + str(int(machine_id))


# ---------------------------------------------------------------------------------------------- docker, CLI, events

def inspect_machine(m):
    script = ("ids=$(docker ps -a -q --no-trunc); [ -z \"$ids\" ] || docker inspect --format "
              "'{{.Id}}|{{index .Config.Labels \"nca.alloc\"}}|{{.State.Status}}|{{.State.StartedAt}}|{{.RestartCount}}|{{.Name}}' $ids")
    rows = []
    for line in live.mx(m, "sh", "-c", script).splitlines():
        cid, alloc, state, started, restarts, name = line.split("|")
        alloc = "" if alloc == "<no value>" else alloc
        rows.append({"id": cid, "alloc": alloc, "state": state, "started_at": started, "restarts": int(restarts), "name": name})
    return sorted(rows, key=lambda r: r["id"])


def snapshot():
    return parallel(inspect_machine, ALL)


def web_rows(snap):
    return {m: [(r["id"][:12], r["state"], r["started_at"], r["restarts"]) for r in rows if r["alloc"].split("/")[0] == "web"]
            for m, rows in snap.items() if any(r["alloc"].split("/")[0] == "web" for r in rows)}


def nca(*args, machine="m1", stdin=None):
    r = subprocess.run(["docker", "exec", "-i", live.container(machine), "nca", *args], input=stdin, capture_output=True,
                       text=True, timeout=180)
    return r.returncode, r.stdout, r.stderr


def events_after(cursor):
    out = []
    while True:
        rc, so, se = nca("--json", "events", "--cursor", str(cursor), "--limit", "500")
        if rc:
            raise RuntimeError(f"nca events: {se}")
        items = json.loads(so)["items"]
        out += items
        if len(items) < 500:
            return out
        cursor = items[-1]["id"]


def event_head():
    ev = events_after(0)
    return ev[-1]["id"] if ev else 0


def ev_machine(e):
    return e.get("machine_id") or (e.get("data") or {}).get("machine_id")


def joined_event(machine, after, timeout=90):
    """The machine.joined event of ``machine`` committed after event id ``after``, or None."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        for e in events_after(after):
            addr = ((e.get("data") or {}).get("address") or "").split(":")[0]
            if e["type"] == "machine.joined" and (ev_machine(e) == mid(machine) or addr == live.ip_of(machine)):
                return e
        time.sleep(1)
    return None


def join(machine, role="worker"):
    """Invite on m1 and join ``machine``. The token goes from one process to the other and is never stored."""
    rc, so, se = nca("--json", "machine", "invite", "--role", role)
    if rc:
        return {"exit": rc, "stderr": se.strip()[:200], "step": "invite"}
    token = json.loads(so)["value"]
    rc, so, se = nca("--json", "join", "--peer", f"{live.ip_of('m1')}:7400", "--token-stdin", "--advertise",
                     f"{live.ip_of(machine)}:7400", machine=machine, stdin=token + "\n")
    return {"exit": rc, "stderr": se.strip()[:200], "step": "join"}


# ---------------------------------------------------------------------------------------------- the samplers

def start_samplers():
    src = open(os.path.join(HERE, "sampler.sh")).read()
    for m in ALL:
        live.mx(m, "sh", "-c", "cat > /tmp/e19-sampler.sh", input=src)
        subprocess.run(["docker", "exec", "-d", live.container(m), "sh", "/tmp/e19-sampler.sh"], check=True)


def stop_samplers():
    for m in ALL:
        live.mx(m, "sh", "-c", "kill $(cat /tmp/e19.pid) $(cat /tmp/e19-ev.pid)", check=False)


def parse_ps(text):
    """Complete samples: [(start, end, [(container id, state, name, alloc)])]."""
    blocks, rows = [], {}
    for line in text.splitlines():
        parts = line.split(" ", 1)
        if len(parts) < 2:
            continue
        t, rest = parts
        if rest.startswith("END "):
            try:
                blocks.append((float(t), float(rest[4:]), rows.pop(t, [])))
            except ValueError:
                pass
            continue
        f = rest.split("|", 3)
        if len(f) == 4:
            rows.setdefault(t, []).append((f[0], f[1], f[2], f[3].strip()))
    return sorted(blocks)


def parse_events(text):
    out = []
    for line in text.splitlines():
        if not line.startswith("{"):
            continue
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("Type") != "container":
            continue
        a = e.get("Actor", {}).get("Attributes", {})
        out.append({"t": e.get("timeNano", 0) / 1e9, "action": e.get("Action", "").split(":")[0], "id": e["Actor"]["ID"],
                    "alloc": a.get("nca.alloc", ""), "signal": a.get("signal"), "exit": a.get("exitCode"), "name": a.get("name")})
    return sorted(out, key=lambda x: x["t"])


def tail_infra_count(run_ids):
    """Per machine: containers of infra in the last complete sample (progress line only)."""
    def one(m):
        text = live.mx(m, "sh", "-c", "tail -n 60 /tmp/e19-ps.log", timeout=30, check=False)
        blocks = parse_ps(text)
        return sum(1 for r in blocks[-1][2] if is_infra(r[3], run_ids)) if blocks else None
    return parallel(one, ALL)


def is_infra(alloc, run_ids):
    return bool(alloc) and (bool(INFRA_TOKEN.search(alloc)) or any(r in alloc for r in run_ids))


# ---------------------------------------------------------------------------------------------- the API views

def infra_pods(c, machines):
    out = []
    for m in machines:
        try:
            for p in c.machines.pods(mid(m)):
                if p.job_id == "infra":
                    out.append({"pod": p.id, "machine": m, "run_id": p.run_id, "state": p.state, "ready": p.ready,
                                "app_id": p.app_id, "slot": p.slot})
        except Exception as e:  # a machine that has not joined
            out.append({"machine": m, "error": type(e).__name__})
    return out


def runs_view(c):
    return [{"id": r.id, "state": r.state, "event_id": r.event_id, "incarnation": r.job_incarnation, "attempt": r.attempt,
             "created": r.created_at.timestamp(), "started": r.started_at.timestamp() if r.started_at else None,
             "finished": r.finished_at.timestamp() if r.finished_at else None, "message": r.message, "reason": r.reason}
            for r in c.jobs.runs.list("infra")]


def docker_rows_of_pod(machine, run_ids):
    return [r for r in inspect_machine(machine) if is_infra(r["alloc"], run_ids)]


def apps_pods_view(c, app):
    try:
        return {"pods": [p.id for p in c.apps.pods(app)], "error": None}
    except NotFoundError as e:
        return {"pods": [], "error": f"NotFoundError: {e}"}


def main():
    os.makedirs(os.path.join(OUT, "raw"), exist_ok=True)
    c = Cluster(f"https://{live.ip_of('m1')}:7400", api_key=live.api_key())
    joined = ["m1", "m2", "m3"]
    RESULTS["meta"] = {"prefix": live.PREFIX, "nca_bin": os.environ.get("NCA_BIN", ""), "image": IMAGE,
                       "load_start": open("/proc/loadavg").read().strip(), "start_wall": time.time()}
    infra = Job("infra", image=IMAGE, command=["sleep", "600"], on=["machine.joined"], reserved_cpu=0.1, reserved_memory="32Mi")
    web = App("web", image=IMAGE, port=None, command=["sleep", "1000000"], reserved_cpu=0.1, reserved_memory="32Mi", scale=2)

    # ---- 1. deploy, samplers, web snapshot
    c.deploy(infra, web)
    note("deployed infra (Job on machine.joined, sleep 600) and web (App, scale 2)")
    live.wait_until("web ready", lambda: len(ps := c.apps.pods("web")) == 2 and all(p.ready for p in ps), 240, every=2)
    time.sleep(3)
    start_samplers()
    time.sleep(3)
    snap_start = snapshot()
    web_start = web_rows(snap_start)
    RESULTS["web_snapshots"] = {"start": web_start}
    web_pods0 = sorted(p.id for p in c.apps.pods("web"))
    RESULTS["web_pods0"] = web_pods0
    refresh_ids(c)
    note("samplers running", web_containers=web_start, web_pods=web_pods0, runs_before=runs_view(c),
         jobs_incarnation=c.jobs.get("infra").incarnation)
    save()

    # ---- 2. m4 joins and starts the run
    head0 = event_head()
    t_join4 = time.time()
    j4 = join("m4")
    note("m4 join returned", **j4, after_s=round(time.time() - t_join4, 1))
    if j4["exit"]:
        raise SystemExit("m4 did not join")
    joined.append("m4")
    refresh_ids(c)
    ev4 = joined_event("m4", head0)
    check("m4's machine.joined event is committed", ev4 is not None, event=ev4 and {"id": ev4["id"], "type": ev4["type"]})
    RESULTS["events"] = {"m4_joined": ev4}

    def run1():
        runs = [r for r in c.jobs.runs.list("infra") if ev4 and r.event_id == ev4["id"]]
        return runs[0] if runs and runs[0].state == "running" else None

    live.wait_until("run for m4's event is running", lambda: run1() is not None, 120, every=1)
    r1 = run1()
    live.wait_until("a pod of infra running", lambda: any(p.get("state") == "running" for p in infra_pods(c, joined)), 60, every=1)
    note("run 1 running", run=r1.id, event_id=r1.event_id, pods=infra_pods(c, joined))
    run_ids = {r1.id}

    # ---- 3. a second machine.joined while the run is going
    head1 = event_head()
    t_join6 = time.time()
    j6 = join("m6")
    note("m6 join returned", **j6, after_s=round(time.time() - t_join6, 1))
    joined.append("m6")
    refresh_ids(c)
    ev6 = joined_event("m6", head1)
    RESULTS["events"]["m6_joined"] = ev6
    check("m6's machine.joined event (the second one) is committed while run 1 is going", ev6 is not None and ev6["id"] > ev4["id"],
          event=ev6 and {"id": ev6["id"], "type": ev6["type"], "timestamp": ev6.get("timestamp")})
    time.sleep(3)
    runs_mid = runs_view(c)
    run_ids |= {r["id"] for r in runs_mid}
    note("runs after m6's event", runs=runs_mid)

    # ---- 4. precondition, then the removal
    pods_pre = infra_pods(c, joined)
    run1_now = c.jobs.runs.get(r1.id)
    pod_rows = [p for p in pods_pre if p.get("run_id") == r1.id]
    docker_pre = {p["machine"]: [(r["id"][:12], r["state"], r["name"], r["alloc"]) for r in docker_rows_of_pod(p["machine"], run_ids)] for p in pod_rows}
    apps_pods_infra = apps_pods_view(c, "infra")
    web_pre = web_rows(snapshot())
    check("precondition: run 1 is running and its pod is `running` in machines.pods", run1_now.state == "running" and len(pod_rows) == 1
          and pod_rows[0]["state"] == "running", run_state=run1_now.state, pods=pod_rows)
    check("precondition: `docker ps` of the pod's machine lists the run's container running",
          bool(docker_pre) and all(len(v) == 1 and v[0][1] == "running" for v in docker_pre.values()), docker=docker_pre)
    note("precondition", run=run1_now.id, run_state=run1_now.state, pods=pod_rows, docker=docker_pre,
         apps_pods_infra=apps_pods_infra, web=web_pre, load=open("/proc/loadavg").read().strip())
    RESULTS["web_snapshots"]["before_removal"] = web_pre
    rev0 = c.status().revision
    head_rm = event_head()
    save()

    # 4a: the record's call
    t_a = time.time()
    try:
        res_a = repr(c.apps.remove("infra"))
        exc_a = None
    except Exception as e:  # noqa: BLE001
        res_a, exc_a = None, f"{type(e).__name__}: {e}"
    t_a1 = time.time()
    rev_a = c.status().revision
    note("4a apps.remove('infra')", result=res_a, error=exc_a, took=round(t_a1 - t_a, 3), revision_before=rev0, revision_after=rev_a,
         run_state=c.jobs.runs.get(r1.id).state, job_still_listed=any(j.id == "infra" for j in c.jobs.list()))
    RESULTS["cases"]["apps_remove"] = {"result": res_a, "error": exc_a, "took": round(t_a1 - t_a, 3), "revision_before": rev0,
                                       "revision_after": rev_a}

    # 4b: the 1.2 removal of a job
    t_b = time.time()
    try:
        c.jobs.remove("infra")
        exc_b = None
    except Exception as e:  # noqa: BLE001
        exc_b = f"{type(e).__name__}: {e}"
    t_b1 = time.time()
    run_after_b = c.jobs.runs.get(r1.id)
    note("4b jobs.remove('infra')", error=exc_b, took=round(t_b1 - t_b, 3), run_state=run_after_b.state,
         pods=infra_pods(c, joined), runs=runs_view(c))
    accepted_first = exc_b is None
    check("RECORD: the removal while the run is going is accepted (jobs.remove; apps.remove names no app)", accepted_first,
          apps_remove=res_a, apps_remove_error=exc_a, jobs_remove_error=exc_b)
    RESULTS["cases"]["jobs_remove_first"] = {"error": exc_b, "t": t_b, "took": round(t_b1 - t_b, 3), "run_state_after": run_after_b.state}
    t_rm = t_b
    route = "direct"
    cancel_log = []
    if not accepted_first:
        route = "cancel-then-remove"
        # the second route: cancel what is unfinished (pending first), then remove
        unfinished = [r for r in c.jobs.runs.list("infra") if r.state in ("pending", "running", "unknown")]
        unfinished.sort(key=lambda r: (r.state == "running", r.id))
        for r in unfinished:
            t = time.time()
            c.jobs.runs.cancel(r.id)
            cancel_log.append({"run": r.id, "state_before": r.state, "event_id": r.event_id, "t": t})
        note("cancelled the unfinished runs", cancelled=cancel_log)
        deadline = time.time() + 90
        conflicts = 0
        while True:
            t_rm = time.time()
            try:
                c.jobs.remove("infra")
                break
            except ConflictError as e:
                conflicts += 1
                last = str(e)
                if time.time() > deadline:
                    check("second route: jobs.remove accepted within 90 s of the cancellations", False, conflicts=conflicts, last=last)
                    raise SystemExit("job could not be removed")
                time.sleep(1)
        check("second route: jobs.remove accepted within 90 s of the cancellations", True, conflicts=conflicts, took_after_cancel=round(t_rm - cancel_log[0]["t"], 1))
    note("job removed", route=route, t_rm=t_rm, job_listed=any(j.id == "infra" for j in c.jobs.list()), pods=infra_pods(c, joined),
         runs=runs_view(c))
    RESULTS["cases"]["removal"] = {"route": route, "t_rm": t_rm, "cancellations": cancel_log}
    run_ids |= {r["id"] for r in runs_view(c)}
    save()

    # ---- 5. the window: m5 joins at T_rm + 10 s
    end = t_rm + WINDOW
    j5_done = False
    ev5 = None
    head_before5 = event_head()
    last_print = 0
    while time.time() < end:
        now = time.time()
        if not j5_done and now >= t_rm + JOIN5_AT:
            t5 = time.time()
            j5 = join("m5")
            note("m5 join returned", **j5, started_after_removal=round(t5 - t_rm, 1), took=round(time.time() - t5, 1))
            RESULTS["cases"]["m5_join"] = {**j5, "started_after_removal": round(t5 - t_rm, 1)}
            joined.append("m5")
            refresh_ids(c)
            ev5 = joined_event("m5", head_before5, timeout=60)
            RESULTS["events"]["m5_joined"] = ev5
            j5_done = True
            note("m5 machine.joined", event=ev5 and {"id": ev5["id"], "timestamp": ev5.get("timestamp")})
        if now - last_print >= 10:
            last_print = now
            note("window", after_removal=round(now - t_rm, 1), infra_containers=tail_infra_count(run_ids))
        time.sleep(1)
    runs_end = runs_view(c)
    run_ids |= {r["id"] for r in runs_end}
    web_win = web_rows(snapshot())
    RESULTS["web_snapshots"]["window_end"] = web_win
    note("window ended", runs=runs_end, web=web_win, pods=infra_pods(c, joined), job_listed=any(j.id == "infra" for j in c.jobs.list()))
    save()

    # ---- 6. deploy infra again with the same id
    t_redeploy = time.time()
    c.deploy(infra)
    time.sleep(3)
    view = {"apps_pods": apps_pods_view(c, "infra"), "runs": runs_view(c), "machine_pods": infra_pods(c, joined),
            "job_incarnation": c.jobs.get("infra").incarnation}
    note("redeployed infra", **view)
    RESULTS["cases"]["redeploy"] = {"t": t_redeploy, **view}
    old_runs = [r for r in view["runs"] if r["created"] < t_redeploy]
    check("redeploy: apps.pods('infra') lists no pod", view["apps_pods"]["pods"] == [], view=view["apps_pods"])
    check("redeploy: no pod of the old infra is listed by machines.pods", not [p for p in view["machine_pods"] if "pod" in p], pods=view["machine_pods"])
    check("redeploy: jobs.runs.list('infra') lists nothing of the old infra (1.2 keeps run history across removal: see note)",
          old_runs == [], old_runs=[{k: r[k] for k in ("id", "state", "incarnation", "event_id")} for r in old_runs],
          new_incarnation=view["job_incarnation"])

    # fresh event: m5 leaves and joins again
    fresh = {"attempted": True}
    RESULTS["cases"]["fresh_event"] = fresh
    try:
        head_f = event_head()
        rc, so, se = nca("--json", "machine", "leave", machine="m5")
        fresh["leave"] = {"exit": rc, "stderr": se.strip()[:200]}
        note("m5 leave", **fresh["leave"])
        live.wait_until("m5 no longer in the machine list", lambda: mid("m5") not in [m.id for m in c.machines.list()], 150, every=3)
        rc, so, se = nca("uninstall", "--purge", machine="m5", stdin="y\n")
        fresh["uninstall"] = {"exit": rc, "stderr": se.strip()[:200]}
        rc, so, se = nca("install", machine="m5")
        fresh["install"] = {"exit": rc, "stderr": se.strip()[:200]}
        live.wait_until("m5 socket", lambda: live.mx("m5", "test", "-S", "/run/nca/nca.sock", check=True) is not None, 60, every=2)
        head_f2 = event_head()
        jf = join("m5")
        fresh["rejoin"] = jf
        evf = joined_event("m5", head_f2, timeout=60)
        fresh["event"] = evf and {"id": evf["id"], "timestamp": evf.get("timestamp")}
        if evf:
            live.wait_until("a run for the fresh event", lambda: any(r["event_id"] == evf["id"] for r in runs_view(c)), 60, every=1)
            fr = [r for r in runs_view(c) if r["event_id"] == evf["id"]][0]
            fresh["run"] = fr
            live.wait_until("fresh run running", lambda: any(r["event_id"] == evf["id"] and r["state"] == "running" for r in runs_view(c)), 90, every=1)
            fresh["pods"] = infra_pods(c, joined)
            run_ids |= {r["id"] for r in runs_view(c)}
            fresh["run_after"] = [r for r in runs_view(c) if r["event_id"] == evf["id"]][0]
        note("fresh event", **fresh)
    except Exception as e:  # noqa: BLE001
        fresh["error"] = f"{type(e).__name__}: {e}"
        note("fresh event: stopped", error=fresh["error"])
    time.sleep(5)
    t_end = time.time()
    snap_end = snapshot()
    RESULTS["web_snapshots"]["end"] = web_rows(snap_end)
    RESULTS["containers_end"] = {m: [(r["id"][:12], r["state"], r["alloc"]) for r in rows] for m, rows in snap_end.items()}
    RESULTS["web_pods_end"] = sorted(p.id for p in c.apps.pods("web"))
    RESULTS["run_ids"] = sorted(run_ids)
    RESULTS["times"] = {"t_rm": t_rm, "t_redeploy": t_redeploy, "t_end": t_end, "window_end": end}
    save()

    # ---- analysis from the samplers
    time.sleep(2)
    ps = parallel(lambda m: live.mx(m, "cat", "/tmp/e19-ps.log", timeout=120), ALL)
    ev = parallel(lambda m: live.mx(m, "cat", "/tmp/e19-events.log", timeout=120), ALL)
    stop_samplers()
    for m in ALL:
        with gzip.open(os.path.join(OUT, "raw", f"{m}-ps.log.gz"), "wt") as f:
            f.write(ps[m])
        with gzip.open(os.path.join(OUT, "raw", f"{m}-events.log.gz"), "wt") as f:
            f.write(ev[m])
    analyse(ps, ev, run_ids, t_rm, end, t_redeploy, ev5, web_start)
    save()
    failed = [x["check"] for x in RESULTS["checks"] if x["required"] and not x["ok"]]
    say(f"{len(RESULTS['checks'])} checks, {len(failed)} required failed")
    for name in failed:
        say(f"FAILED: {name}")
    raise SystemExit(1 if failed else 0)


def reanalyse(out):
    """Run the analysis again on the saved raw logs (no cluster needed): `check.py --reanalyse OUT_DIR`."""
    with open(os.path.join(out, "results.json")) as f:
        saved = json.load(f)
    RESULTS.update(saved)
    RESULTS["checks_of_the_run"] = RESULTS["checks"]
    RESULTS["checks"] = []
    ps, ev = {}, {}
    for m in ALL:
        with gzip.open(os.path.join(out, "raw", f"{m}-ps.log.gz"), "rt") as f:
            ps[m] = f.read()
        with gzip.open(os.path.join(out, "raw", f"{m}-events.log.gz"), "rt") as f:
            ev[m] = f.read()
    t = RESULTS["times"]
    analyse(ps, ev, set(RESULTS["run_ids"]), t["t_rm"], t["window_end"], t["t_redeploy"], RESULTS["events"].get("m5_joined"),
            RESULTS["web_snapshots"]["start"])
    with open(os.path.join(out, "reanalysis.json"), "w") as f:
        json.dump(RESULTS["checks"] + [{"samplers": RESULTS["samplers"], "old_container_events": RESULTS["old_container_events"]}], f, indent=1, default=jdefault)
    failed = [x["check"] for x in RESULTS["checks"] if x["required"] and not x["ok"]]
    say(f"reanalysis: {len(RESULTS['checks'])} checks, {len(failed)} required failed")
    raise SystemExit(1 if failed else 0)


def analyse(ps, ev, run_ids, t_rm, end, t_redeploy, ev5, web_start):
    blocks = {m: parse_ps(ps[m]) for m in ALL}
    per = {}
    for m, bl in blocks.items():
        around = [b for b in bl if b[1] >= t_rm - 5]
        entry = {"samples_total": len(bl), "samples_after_removal": sum(1 for b in bl if b[0] >= t_rm)}
        gaps = [b[0] for b, nxt in zip(bl, bl[1:]) if False]
        listed_before = [b for b in bl if b[0] < t_rm and any(is_infra(r[3], run_ids) for r in b[2])]
        entry["listed_infra_before_removal"] = bool(listed_before)
        after = [b for b in bl if b[0] >= t_rm]
        # Only the window [T_rm, end] counts: after it the check itself deploys infra again and starts a new run.
        after = [b for b in after if b[0] <= end]
        listing_after = [b for b in after if any(is_infra(r[3], run_ids) for r in b[2])]
        entry["samples_listing_infra_after_removal"] = len(listing_after)
        if listing_after:
            last = listing_after[-1]
            absent = next((b for b in after if b[0] > last[0] and not any(is_infra(r[3], run_ids) for r in b[2])), None)
            entry["last_listed_start_s"] = round(last[0] - t_rm, 2)
            entry["first_absent_end_s"] = round(absent[1] - t_rm, 2) if absent else None
        else:
            entry["last_listed_start_s"] = None
            entry["first_absent_end_s"] = 0.0 if after else None
        intervals = [b[0] - a[0] for a, b in zip(bl, bl[1:]) if b[0] >= t_rm - 5]
        entry["max_sample_gap_s"] = round(max(intervals), 2) if intervals else None
        per[m] = entry
    RESULTS["samplers"] = per
    gone = [e["first_absent_end_s"] for e in per.values()]
    gone_at = None if any(g is None for g in gone) else max(gone)
    RESULTS["gone_at_s"] = gone_at
    check(f"RECORD: no container of infra in any state on any machine within {GONE_WITHIN:.0f} s of the removal",
          gone_at is not None and gone_at <= GONE_WITHIN, gone_at_s=gone_at, per_machine=per)

    # containers first seen after the removal, within the window
    old_ids = {r[0] for bl in blocks.values() for b in bl if b[0] < t_rm for r in b[2] if is_infra(r[3], run_ids)}
    new_samples, new_creates = [], []
    for m, bl in blocks.items():
        for b in bl:
            if t_rm <= b[0] <= end:
                for r in b[2]:
                    if is_infra(r[3], run_ids) and r[0] not in old_ids:
                        new_samples.append({"machine": m, "id": r[0][:12], "state": r[1], "alloc": r[3], "t": round(b[0] - t_rm, 1)})
    for m, text in ev.items():
        for e in parse_events(text):
            if e["action"] == "create" and is_infra(e["alloc"], run_ids) and t_rm <= e["t"] <= end:
                new_creates.append({"machine": m, "id": e["id"][:12], "alloc": e["alloc"], "t": round(e["t"] - t_rm, 1)})
    RESULTS["new_in_window"] = {"old_container_ids": sorted(i[:12] for i in old_ids), "samples": new_samples[:20], "creates": new_creates[:20]}
    check(f"RECORD: no new container for infra in the {WINDOW:.0f} s after the removal (samples of every machine, docker create events)",
          not new_samples and not new_creates, new_in_samples=len(new_samples), new_create_events=len(new_creates),
          old_ids=sorted(i[:12] for i in old_ids))
    m5_ok = bool(ev5) and ev5.get("timestamp") is not None
    RESULTS["m5_event"] = ev5
    check("RECORD: m5's machine.joined event was committed inside the window (after the removal)", ev5 is not None,
          event=ev5 and {"id": ev5["id"], "timestamp": ev5.get("timestamp")})
    # docker events of the stop of the old containers
    stops = []
    for m, text in ev.items():
        for e in parse_events(text):
            if is_infra(e["alloc"], run_ids) and e["action"] in ("kill", "stop", "die", "destroy") and e["t"] >= t_rm - 120:
                stops.append({"machine": m, "id": e["id"][:12], "action": e["action"], "signal": e["signal"], "exit": e["exit"],
                              "after_removal_s": round(e["t"] - t_rm, 2)})
    RESULTS["old_container_events"] = stops

    # web: listed running in every sample from first to last
    web_ids = {}
    for m, rows in web_start.items():
        for r in rows:
            web_ids[r[0]] = m
    gaps = {}
    for cid12, m in web_ids.items():
        bl = [b for b in blocks[m]]
        bad = [b[0] for b in bl if not any(r[0].startswith(cid12) and r[1] == "running" for r in b[2])]
        gaps[cid12] = {"machine": m, "samples": len(bl), "samples_not_running": len(bad)}
    RESULTS["web_samples"] = gaps
    snaps = RESULTS["web_snapshots"]
    same = all(snaps[k] == snaps["start"] for k in snaps)
    check("web keeps its containers: same ids, StartedAt, restarts and state at every snapshot; running in every sample",
          same and all(g["samples_not_running"] == 0 for g in gaps.values()) and RESULTS["web_pods_end"] == RESULTS["web_pods0"],
          snapshots=list(snaps), per_container=gaps)


if __name__ == "__main__":
    if sys.argv[1] == "--reanalyse":
        OUT = sys.argv[2]
        reanalyse(OUT)
    main()
