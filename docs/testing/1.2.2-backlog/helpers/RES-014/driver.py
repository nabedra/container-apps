"""RES-014 driver, run in the client container: python3 - REGISTRY_HOST:PORT < driver.py
Everything it does is an ordinary SDK call. It talks to the host's run.sh through files in /signals.

Setup: app `steady` (scale 3, never touched again), app `stopapp` (scale 1, stopped), job `resjob` (manual).
Loop 30 times: one manual run of `resjob`, then one rollout of app `rollapp` (scale 3) to image rollapp:NN.
Then it writes /signals/last_update (epoch seconds of the moment the 30th rollout has exactly 3 ready pods),
waits for /signals/go2, reads the log of every run, starts `stopapp` and waits for its pod to be ready.
A thread lists the pods of every machine once a second into /signals/pods.jsonl.
"""
import json
import os
import sys
import threading
import time

from nabedra_container_apps import App, Cluster, Job

REG = sys.argv[1]
LOOPS = int(sys.argv[2]) if len(sys.argv) > 2 else 30  # 30 in the recorded run; smaller only to test the harness
SIG = "/signals"
STOP = threading.Event()


def now():
    return time.time()


def log(ev, **kw):
    print(json.dumps({"t": round(now(), 3), "ev": ev, **kw}), flush=True)


def touch(name, text=""):
    with open(f"{SIG}/{name}", "w") as f:
        f.write(text)


def wait_file(name, limit):
    end = now() + limit
    while not os.path.exists(f"{SIG}/{name}"):
        if now() > end:
            raise TimeoutError(name)
        time.sleep(1)


def sampler():
    with Cluster.from_env() as c, open(f"{SIG}/pods.jsonl", "w") as f:
        ids = [m.id for m in c.machines.list()]
        while not STOP.is_set():
            t0 = now()
            try:
                rec = {"t": t0, "pods": {mid: [{"id": p.id, "state": p.state, "ready": p.ready, "gen": p.generation,
                                                "image": p.image.split("/live/")[-1][:48]} for p in c.machines.pods(mid)] for mid in ids}}
            except Exception as e:  # noqa: BLE001
                rec = {"t": t0, "error": repr(e)[:200]}
            rec["dur"] = round(now() - t0, 3)
            f.write(json.dumps(rec) + "\n")
            f.flush()
            time.sleep(max(0.0, 1.0 - (now() - t0)))


def app(app_id, image, scale):
    return App(app_id, image=f"{REG}/live/{image}", port=None, scale=scale, reserved_cpu=0.1, reserved_memory="64Mi",
               max_memory="128Mi", stop_timeout="5s")


def pods_of(c, app_id):
    return [{"id": p.id, "machine": p.machine_id, "state": p.state, "ready": p.ready, "gen": p.generation} for p in c.apps.pods(app_id)]


def settle(c, app_id, n, limit=120):
    end = now() + limit
    while True:
        pods = pods_of(c, app_id)
        if len(pods) == n and all(p["ready"] for p in pods):
            return pods
        if now() > end:
            return pods
        time.sleep(1)


threading.Thread(target=sampler, daemon=True).start()
runs = []
with Cluster.from_env() as c:
    c.deploy(app("steady", "steady:1", 3)).wait_ready(timeout="180s")
    log("steady", pods=settle(c, "steady", 3))
    c.deploy(app("stopapp", "stopapp:1", 1)).wait_ready(timeout="180s")
    log("stopapp_ready", pods=pods_of(c, "stopapp"))
    c.apps.stop("stopapp")
    end = now() + 90
    while c.apps.pods("stopapp") and now() < end:
        time.sleep(1)
    log("stopapp_stopped", pods=pods_of(c, "stopapp"), status=str(c.apps.status("stopapp").state))
    c.deploy(Job("resjob", image=f"{REG}/live/job:1", command=["sh", "-c", "echo run-$(hostname) $(date +%s); echo end"],
                 reserved_cpu=0.1, reserved_memory="64Mi", max_memory="128Mi"))
    log("setup_done")
    touch("ready-for-loop")
    wait_file("go-loop", 600)
    for i in range(1, LOOPS + 1):
        rec = {"i": i}
        try:
            t0 = now()
            run = c.jobs.run("resjob")
            run = c.jobs.runs.wait(run.id, timeout="180s")
            a = run.attempts[-1] if run.attempts else {}
            rec.update(run=run.id, state=str(run.state), machine=a.get("machine_id"), exit=a.get("exit_code"), job_s=round(now() - t0, 2))
            runs.append(run.id)
            log("job_run", **rec)
        except Exception as e:  # noqa: BLE001
            log("job_run_error", i=i, error=repr(e)[:300])
        try:
            t0 = now()
            c.deploy(app("rollapp", f"rollapp:{i:02d}", 3)).wait_ready(timeout="240s")
            t_ready = now()
            pods = settle(c, "rollapp", 3)
            log("rollout", i=i, t_call=round(t0, 3), t_ready=round(t_ready, 3), t_settled=round(now(), 3), pods=pods)
        except Exception as e:  # noqa: BLE001
            log("rollout_error", i=i, error=repr(e)[:300])
    t_last = now()
    log("last_update", t=round(t_last, 3))
    touch("last_update", f"{t_last:.3f}")
    wait_file("go2", 1800)
    # Logs of the runs, after their containers are gone.
    logs = {}
    for rid in runs:
        try:
            with c.jobs.runs.logs(rid) as lines:
                logs[rid] = [m.message for m in lines]
        except Exception as e:  # noqa: BLE001
            logs[rid] = ["ERROR " + repr(e)[:200]]
    log("run_logs", logs=logs)
    t0 = now()
    c.apps.start("stopapp")
    end = now() + 180
    ready = False
    while now() < end:
        pods = pods_of(c, "stopapp")
        if pods and all(p["ready"] for p in pods):
            ready = True
            break
        time.sleep(1)
    log("stopapp_started", ready=ready, seconds=round(now() - t0, 2), pods=pods_of(c, "stopapp"))
    touch("driver_done")
STOP.set()
