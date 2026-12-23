#!/usr/bin/env python3
"""The client of one FT-205 trial: runs in the client container with the SDK of the clone.

    python3 -u client.py '<json config>'     (NCA_API_KEY in the environment; commands on stdin, one JSON per line)

Config: endpoint, tag (the image tag to deploy), run_id (a running job run), watches (list of event-type lists or null).
It opens 5 log follows and 5 watches, prints {"ev": "ready"}, and then obeys:
  {"cmd": "deploy"}                   deploy the 4-pod app, then the batch, to ``tag``; start wait_ready on both receipts
  {"cmd": "close", "how": "close"}    cluster.close()
  {"cmd": "close", "how": "exc"}      leave a ``with cluster:`` block with an exception
  {"cmd": "lasts"}                    print the time of the last line or event of each stream (variant c)
  {"cmd": "finish"}                 (attached baseline) wait for both wait_ready, then cluster.close()
Every line it prints is one JSON object with the wall clock time ``t`` (seconds since the epoch).
"""
import json
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fixtures as fx  # noqa: E402

from nabedra_container_apps import Cluster  # noqa: E402

LOCK = threading.Lock()


def emit(**kw):
    kw["t"] = time.time()
    with LOCK:
        print(json.dumps(kw), flush=True)


cfg = json.loads(sys.argv[1])
cluster = Cluster(cfg["endpoint"], api_key=os.environ["NCA_API_KEY"])
counts = {}
last_item = {}   # stream key -> wall clock time of the last log line or event the client received
streams = []
threads = []


def follow_logs(k, kind, target):
    try:
        s = cluster.apps.logs(target, follow=True) if kind == "app" else cluster.jobs.runs.logs(target, follow=True)
    except Exception as e:  # noqa: BLE001
        emit(ev="stream_open_error", k=k, err=type(e).__name__, msg=str(e)[:200])
        return None
    streams.append(s)
    counts[k] = 0

    def run():
        try:
            for _ in s:
                counts[k] += 1
                last_item[k] = time.time()
        except Exception as e:  # noqa: BLE001
            emit(ev="stream_error", k=k, kind="log", err=type(e).__name__, msg=str(e)[:200], lines=counts[k])
        else:
            emit(ev="stream_end", k=k, kind="log", lines=counts[k])

    th = threading.Thread(target=run, daemon=True)
    th.start()
    threads.append(th)
    return s


def follow_watch(k, types):
    try:
        w = cluster.watch(events=types)
    except Exception as e:  # noqa: BLE001
        emit(ev="stream_open_error", k=k, err=type(e).__name__, msg=str(e)[:200])
        return None
    streams.append(w)

    def run():
        try:
            for e in w:
                last_item[k] = time.time()
                emit(ev="w", k=k, id=e.id, type=e.type)
        except Exception as e:  # noqa: BLE001
            emit(ev="stream_error", k=k, kind="watch", err=type(e).__name__, msg=str(e)[:200])
        else:
            emit(ev="stream_end", k=k, kind="watch")

    th = threading.Thread(target=run, daemon=True)
    th.start()
    threads.append(th)
    return w


def open_streams():
    targets = [("app", fx.A4), ("app", fx.BATCH[0]), ("app", "ft205-s1"), ("run", cfg["run_id"]), ("run", cfg["run_id"])]
    for i, (kind, target) in enumerate(targets):
        follow_logs(f"log{i}", kind, target)
    for i, types in enumerate(cfg["watches"]):
        follow_watch(f"watch{i}", types)


waiters = {}


def wait_for(which, deployment):
    t0 = time.time()
    try:
        status = deployment.wait_ready(timeout="10m")
        emit(ev="wait_ready_done", which=which, state=status.state, waited=round(time.time() - t0, 3))
    except Exception as e:  # noqa: BLE001
        emit(ev="wait_ready_error", which=which, err=type(e).__name__, msg=str(e)[:200], waited=round(time.time() - t0, 3))


def deploy():
    a4, batch = fx.rolled(cfg["tag"])
    t1 = time.time()
    d1 = cluster.deploy(a4)
    t2 = time.time()
    d2 = cluster.deploy(*batch)
    t3 = time.time()
    emit(ev="committed", dep_a4=d1.id, rev_a4=d1.revision, action_a4=d1.action, sent_a4=t1, got_a4=t2,
         dep_batch=d2.id, rev_batch=d2.revision, action_batch=d2.action, sent_batch=t2, got_batch=t3)
    for which, d in (("a4", d1), ("batch", d2)):
        th = threading.Thread(target=wait_for, args=(which, d), daemon=True)
        th.start()
        waiters[which] = th


open_streams()
emit(ev="ready", pid=os.getpid(), streams=len(streams), logs=len(counts), watches=len(cfg["watches"]))

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    cmd = json.loads(line)
    if cmd["cmd"] == "deploy":
        deploy()
    elif cmd["cmd"] == "close":
        t0 = time.time()
        if cmd["how"] == "close":
            cluster.close()
        else:
            try:
                with cluster:
                    raise RuntimeError("FT-205 trial exception")
            except RuntimeError:
                pass
        emit(ev="closed", how=cmd["how"], took=round(time.time() - t0, 3), lines=dict(counts))
        for th in list(waiters.values()) + threads:
            th.join(10)
        emit(ev="exit", alive=[th.name for th in threads + list(waiters.values()) if th.is_alive()])
        break
    elif cmd["cmd"] == "lasts":
        emit(ev="lasts", last=dict(last_item))
    elif cmd["cmd"] == "finish":
        for th in waiters.values():
            th.join(600)
        emit(ev="finishing", lines=dict(counts))
        t0 = time.time()
        cluster.close()
        emit(ev="closed", how="finish", took=round(time.time() - t0, 3), lines=dict(counts))
        for th in threads:
            th.join(10)
        emit(ev="exit")
        break
