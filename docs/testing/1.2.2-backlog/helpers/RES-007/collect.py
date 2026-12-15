#!/usr/bin/env python3
"""RES-007 on a live cluster, collection step: an app's removal leaves no network orphans.

Runs on the WSL host against a cluster made by ``~/nca123/bin/live`` (see run.sh).

Apps (1.2 reading: a Connection is the ``connects_to`` entry of the source app):

* ``ra``: the record's app. ``scale`` 3, one pod per machine (every pod reserves 1 CPU, a machine has 1.75, so no
  machine holds two of the four pods of this run), SIGTERM handled (the process exits at once), a plain-HTTP route
  ``res007.test`` answering 200, port 8080. Never redeployed.
* ``rb``: the second app, ``scale`` 1, which therefore sits on the one machine ``ra`` does not use, with
  ``connects_to=("ra",)``. "Remove the Connection" is the redeploy of ``rb`` without that entry, so ``ra``'s pods are
  not touched by either removal.

Steps: dumps of all four machines (``base``), deploy, precondition checks, pollers (once per second on every machine:
DNS, firewall, routes, neighbours, forwarding table, WireGuard peers, proxy configuration, and the machine's
containers), dump ``before``, removal of the Connection, dump ``mid``, ``apps.remove("ra")``, dump ``after`` 105 s later,
removal of ``rb``, dump ``final`` 45 s later. Nothing is judged here; ``analyze.py`` reads the files.

Usage: collect.py OUT_DIR   (needs PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX)
"""
import concurrent.futures
import dataclasses
import datetime
import json
import os
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster, Route  # noqa: E402

OUT = sys.argv[1]
MACHINES = ["m1", "m2", "m3", "m4"]
INGRESS = ["m1", "m2"]
IMG = f"{live.SUBNET}.29:5000/live/busybox:stable"
DOMAIN = "res007.test"
SCRIPT = open(os.path.join(HERE, "machine.sh")).read()
GAP_AFTER_CONNECTION = 45  # seconds between the Connection's removal and the app's removal
POLL_AFTER_REMOVAL = 105   # the overlay bound is 90 s; the poll runs 15 s longer
FINAL_WAIT = 45            # after the removal of rb
if os.environ.get("RES007_SHORT"):  # a rehearsal of the tooling only, never used as evidence
    GAP_AFTER_CONNECTION, POLL_AFTER_REMOVAL, FINAL_WAIT = 20, 25, 15
RAW = {"timeline": {}, "calls": {}, "events": [], "loadavg": {}}
T0 = time.time()
CLUSTER = None

# The process handles SIGTERM and exits at once; httpd serves /index.html (200) on 8080.
CMD = ('mkdir -p /www; echo ok > /www/index.html; trap \'kill $pid; exit 0\' TERM; '
       'httpd -f -p 8080 -h /www & pid=$!; wait $pid')


def say(text):
    print(f"[{time.time() - T0:7.1f}s] {text}", flush=True)


def jdefault(value):
    if isinstance(value, (datetime.datetime, datetime.date)):
        return value.isoformat()
    return str(value)


def save():
    with open(os.path.join(OUT, "raw.json"), "w") as f:
        json.dump(RAW, f, indent=1, sort_keys=True, default=jdefault)


def mark(name):
    RAW["timeline"][name] = time.time()
    RAW["loadavg"][name] = open("/proc/loadavg").read().strip()
    say(f"{name} (loadavg {RAW['loadavg'][name]})")
    save()


def ra():
    return App("ra", image=IMG, port=8080, health="/", scale=3, command=["sh", "-c", CMD],
               routes=[Route(DOMAIN, https=False)], reserved_cpu=1.0, reserved_memory="64Mi")


def rb(connected):
    return App("rb", image=IMG, port=8080, health="/", scale=1, command=["sh", "-c", CMD],
               connects_to=("ra",) if connected else (), reserved_cpu=1.0, reserved_memory="64Mi")


def mx(m, *cmd, timeout=60):
    try:
        r = subprocess.run(["docker", "exec", live.container(m), *cmd], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    return r.returncode, r.stdout, r.stderr


def inner(m, *cmd, timeout=60):
    return mx(m, "docker", *cmd, timeout=timeout)


def machine_dump(m, mode="dump"):
    r = subprocess.run(["docker", "exec", "-i", live.container(m), "bash", "-c", SCRIPT, "machine.sh", mode],
                       capture_output=True, text=True, timeout=120)
    return r.stdout + (("\n@@STDERR\n" + r.stderr) if r.stderr.strip() else "")


def dump_all(phase):
    os.makedirs(os.path.join(OUT, phase), exist_ok=True)
    with concurrent.futures.ThreadPoolExecutor(4) as ex:
        res = list(ex.map(machine_dump, MACHINES))
    for m, text in zip(MACHINES, res):
        with open(os.path.join(OUT, phase, f"{m}.txt"), "w") as f:
            f.write(text)
    mark(f"dump_{phase}")


def machine_of(machine_id):
    return f"m{int(machine_id)}"


def pods(app_id):
    return [dataclasses.asdict(p) for p in CLUSTER.apps.pods(app_id)]


def alloc_containers(m):
    rc, out, err = inner(m, "ps", "-a", "--no-trunc", "--filter", "label=nca.alloc", "--format",
                         '{{.ID}}\t{{.State}}\t{{.Label "nca.alloc"}}')
    rows = []
    for line in out.splitlines():
        cid, state, alloc = (line.split("\t") + ["", ""])[:3]
        rows.append({"machine": m, "id": cid, "state": state, "alloc": alloc, "app": alloc.split("/")[0]})
    return rows


def containers(app=None):
    with concurrent.futures.ThreadPoolExecutor(4) as ex:
        rows = [r for part in ex.map(alloc_containers, MACHINES) for r in part]
    return [r for r in rows if app is None or r["app"] == app]


def route_answer(ingress):
    rc, out, err = mx(ingress, "curl", "-sS", "-m", "5", "-w", "\n%{http_code}", "-H", f"Host: {DOMAIN}", "http://127.0.0.1/")
    body, _, code = out.rpartition("\n")
    return {"ingress": ingress, "rc": rc, "status": int(code) if code.isdigit() else None, "body": body.strip()[:100],
            "stderr": err.strip()[:200]}


def connection_test(label, url="http://ra.internal:8080/"):
    """rb's container fetches ra (by name, or by a pod address): the connection is used (allowed before, refused after its removal)."""
    rows = containers("rb")
    assert len(rows) == 1, rows
    r = rows[0]
    t = time.time()
    rc, out, err = inner(r["machine"], "exec", r["id"], "wget", "-q", "-T", "5", "-O", "-", url)
    res = {"label": label, "url": url, "t": t, "machine": r["machine"], "rc": rc, "stdout": out.strip()[:100], "stderr": err.strip()[:200],
           "took_s": round(time.time() - t, 2)}
    RAW.setdefault("connection_tests", []).append(res)
    say(f"connection test {label}: rc={rc} out={res['stdout']!r} err={res['stderr']!r}")
    return res


def start_pollers():
    procs = []
    os.makedirs(os.path.join(OUT, "poll"), exist_ok=True)
    for m in MACHINES:
        mx(m, "rm", "-f", "/tmp/res007.stop")
        for mode, name in (("poll", "net"), ("ps", "ps")):
            f = open(os.path.join(OUT, "poll", f"{m}.{name}.log"), "w")
            p = subprocess.Popen(["docker", "exec", "-i", live.container(m), "bash", "-c", SCRIPT, "machine.sh", mode],
                                 stdout=f, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
            procs.append((m, name, p, f))
    return procs


def stop_pollers(procs):
    for m in MACHINES:
        mx(m, "touch", "/tmp/res007.stop")
    for m, name, p, f in procs:
        try:
            p.wait(timeout=15)
        except subprocess.TimeoutExpired:
            p.kill()
        f.close()


def main():
    global CLUSTER
    os.makedirs(OUT, exist_ok=True)
    CLUSTER = Cluster(f"https://{live.ip_of('m2')}:7400", api_key=live.api_key())
    RAW["meta"] = {"prefix": live.PREFIX, "image": IMG, "nca_bin": os.environ.get("NCA_BIN", ""),
                   "gap_after_connection_s": GAP_AFTER_CONNECTION, "poll_after_removal_s": POLL_AFTER_REMOVAL}
    mark("start")
    dump_all("base")

    # Events of the whole run, with the time each one arrived.
    watch = CLUSTER.watch()

    def watcher():
        try:
            for e in watch:
                RAW["events"].append({"recv": time.time(), "id": e.id, "type": e.type, "timestamp": e.timestamp.timestamp(),
                                      "app_id": e.app_id, "machine_id": e.machine_id, "data": e.data})
        except Exception as exc:  # closed at the end
            RAW["events"].append({"recv": time.time(), "type": "watch.ended", "error": repr(exc)[:200]})

    threading.Thread(target=watcher, daemon=True).start()

    # 1. deploy both apps
    mark("deploy_call")
    d = CLUSTER.deploy(ra(), rb(True))
    RAW["calls"]["deploy"] = {"id": d.id, "revision": d.revision, "action": d.action,
                              "changes": [(c.action, c.kind, c.resource_id, c.requires_rollout) for c in d.changes]}
    d.wait_ready(timeout="240s")
    mark("deploy_ready")
    live.wait_until("ra: 3 ready pods", lambda: sum(1 for p in CLUSTER.apps.pods("ra") if p.ready) == 3, 120, every=2)
    live.wait_until("rb: 1 ready pod", lambda: sum(1 for p in CLUSTER.apps.pods("rb") if p.ready) == 1, 120, every=2)
    time.sleep(30)
    RAW["pods_before"] = {"ra": pods("ra"), "rb": pods("rb")}
    RAW["sources_of_ra"] = [dataclasses.asdict(s) for s in CLUSTER.apps.sources("ra")]
    RAW["rb_spec_before"] = CLUSTER.apps.get("rb").to_dict()
    RAW["route_before"] = [route_answer(i) for i in INGRESS]
    ra_address = RAW["pods_before"]["ra"][0]["addresses"][0]
    connection_test("before")
    connection_test("before_by_address", f"http://{ra_address}:8080/")
    mark("precondition_done")

    # 2. pollers, then the snapshot "before"
    procs = start_pollers()
    mark("pollers_started")
    time.sleep(6)
    dump_all("before")
    time.sleep(3)

    # 3. remove the Connection: rb is deployed again without connects_to (ra is not touched)
    mark("connection_removal_call")
    t0 = time.time()
    d = CLUSTER.deploy(rb(False))
    t1 = time.time()
    RAW["calls"]["connection_removal"] = {"t_call": t0, "t_return": t1, "id": d.id, "revision": d.revision, "action": d.action,
                                          "changes": [(c.action, c.kind, c.resource_id, c.requires_rollout) for c in d.changes]}
    say(f"connection removal returned after {t1 - t0:.3f}s revision {d.revision} action {d.action}")
    time.sleep(12)
    connection_test("after_removal")
    connection_test("after_removal_by_address", f"http://{ra_address}:8080/")
    time.sleep(max(0, GAP_AFTER_CONNECTION - 5 - (time.time() - t1)))
    RAW["pods_mid"] = {"ra": pods("ra"), "rb": pods("rb")}
    RAW["rb_spec_mid"] = CLUSTER.apps.get("rb").to_dict()
    RAW["route_mid"] = [route_answer(i) for i in INGRESS]
    dump_all("mid")
    time.sleep(max(0, GAP_AFTER_CONNECTION - (time.time() - t1)))

    # 4. remove ra
    mark("app_removal_call")
    t0 = time.time()
    changes = CLUSTER.apps.remove("ra")
    t1 = time.time()
    RAW["calls"]["app_removal"] = {"t_call": t0, "t_return": t1,
                                   "changes": [(c.action, c.kind, c.resource_id, c.requires_rollout) for c in changes]}
    say(f"app removal returned after {t1 - t0:.3f}s, {len(changes)} changes")
    time.sleep(2)
    RAW["route_after_2s"] = [route_answer(i) for i in INGRESS]
    time.sleep(max(0, POLL_AFTER_REMOVAL - (time.time() - t1)))
    RAW["containers_after"] = containers()
    dump_all("after")
    stop_pollers(procs)
    mark("pollers_stopped")

    # 5. remove rb as well, so the machines can be compared with their state before the first deploy
    mark("rb_removal_call")
    t0 = time.time()
    changes = CLUSTER.apps.remove("rb")
    RAW["calls"]["rb_removal"] = {"t_call": t0, "t_return": time.time(),
                                  "changes": [(c.action, c.kind, c.resource_id, c.requires_rollout) for c in changes]}
    time.sleep(FINAL_WAIT)
    RAW["containers_final"] = containers()
    dump_all("final")
    watch.close()
    time.sleep(1)
    mark("end")


if __name__ == "__main__":
    main()
