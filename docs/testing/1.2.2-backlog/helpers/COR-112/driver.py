#!/usr/bin/env python3
"""COR-112 driver. Runs in the client container (Python 3.11, the SDK under test on PYTHONPATH).

    driver.py SUBNET STEP [ARGS]      env: NCA_API_KEY (never printed), NCA_FIXTURE_IMAGE

Steps (the host script calls them in this order; each prints one JSON line to stdout):
    setup1               secret, the 20 webhooks answered 200; prints the event head before them
    pre                  per seed, `pre` times: deploy and remove an app with scale 0 (real events)
    wait-delivered       until the 200 webhooks have every real event matching their filter
    setup2               the 20 webhooks answered 503, the 20 pointing at a closed port, 3 extras
    snapshot OUT         API state: events, webhooks, deliveries of every webhook, secrets, apps, jobs, status
    test BASELINE OUT    the criteria: 20 seeds in parallel, three tests each, in the seeded order
    probe                deploy and remove one app with scale 0 (two real events after the baseline)
All API access is the SDK (webhooks.test, webhooks.deliveries, deploy) or the SDK transport for list reads.
"""
import json
import os
import secrets
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import plan as P  # noqa: E402
from nabedra_container_apps import App, Cluster, Secret, Webhook  # noqa: E402

SUBNET = sys.argv[1]
STEP = sys.argv[2]
KEY = os.environ["NCA_API_KEY"]
IMAGE = os.environ["NCA_FIXTURE_IMAGE"]
CLIENT_IP = f"{SUBNET}.30"
RECEIVER = f"https://{CLIENT_IP}:9500"
CLOSED = f"https://{CLIENT_IP}:9699"        # nothing listens on this port
SECRET_ID = "cor112-key"


def ep(machine):
    return f"https://{SUBNET}.1{machine[1:]}:7400"


def cluster(machine="m1"):
    return Cluster(ep(machine), api_key=KEY)


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def events_page(c, after):
    """Every event with id > after, by the raw list route (page mode)."""
    query = {"cursor": after} if after else None      # no cursor: from the oldest retained event
    return c._transport.paginate("/v3/events", query=query)


def head(c):
    items = events_page(c, None)
    return max((e["id"] for e in items), default=0)


def out(obj):
    print(json.dumps(obj), flush=True)


def seeded_webhooks(case):
    specs = []
    for s in P.SEEDS:
        pl = P.plan(s)
        url = {"ok": f"{RECEIVER}/s{s:02d}/ok", "busy": f"{RECEIVER}/s{s:02d}/busy", "dead": f"{CLOSED}/s{s:02d}/dead"}[case]
        specs.append(Webhook(P.wid(s, case), url=url, events=pl["events"], secret=Secret(SECRET_ID)))
    return specs


def step_setup1():
    with cluster() as c:
        c.secrets.set(SECRET_ID, secrets.token_hex(16))
        h0 = head(c)
        c.deploy(*seeded_webhooks("ok"))
        out({"step": "setup1", "head_before": h0, "at": now_iso()})


def one_app(c, name):
    c.deploy(App(name, image=IMAGE, port=None, command=["sh", "-c", "sleep 3600"], scale=0))
    c.apps.remove(name)


def step_pre():
    def work(seed):
        with cluster(P.plan(seed)["controller"][P.plan(seed)["order"][0]]) as c:
            for i in range(P.plan(seed)["pre"]):
                one_app(c, f"cor112-s{seed:02d}-p{i + 1}")
    with ThreadPoolExecutor(max_workers=20) as ex:
        list(ex.map(work, P.SEEDS))
    out({"step": "pre", "made": {s: P.plan(s)["pre"] for s in P.SEEDS}, "at": now_iso()})


def step_wait_delivered():
    with cluster() as c:
        deadline = time.time() + 120
        while True:
            events = events_page(c, None)
            bad = []
            for s in P.SEEDS:
                pl = P.plan(s)
                want = sorted(e["id"] for e in events if P.matches(pl["events"], e["type"]) and e["id"] > int(os.environ.get("H0", "0")))
                rows = c.webhooks.deliveries(P.wid(s, "ok"), limit=500)
                got = sorted(d.event_id for d in rows if d.state == "delivered")
                if got != want:
                    bad.append(s)
            if not bad:
                out({"step": "wait-delivered", "ok": True, "head": max((e["id"] for e in events), default=0)})
                return
            if time.time() > deadline:
                out({"step": "wait-delivered", "ok": False, "seeds_not_delivered": bad})
                return
            time.sleep(1)


def step_setup2():
    extras = [Webhook("cor112-x204", url=f"{RECEIVER}/x/x204", events=["app.*"], secret=Secret(SECRET_ID)),
              Webhook("cor112-x404", url=f"{RECEIVER}/x/x404", events=["app.*"], secret=Secret(SECRET_ID)),
              Webhook("cor112-x302", url=f"{RECEIVER}/x/x302", events=["app.*"], secret=Secret(SECRET_ID))]
    with cluster() as c:
        c.deploy(*seeded_webhooks("busy"), *seeded_webhooks("dead"), *extras)
        out({"step": "setup2", "at": now_iso()})


def all_webhook_ids():
    ids = [P.wid(s, case) for s in P.SEEDS for case in P.CASES]
    return ids + ["cor112-x204", "cor112-x404", "cor112-x302"]


def step_snapshot(path):
    with cluster() as c:
        t = c._transport
        snap = {"at": now_iso(),
                "events": events_page(c, None),
                "webhooks": t.paginate("/v3/webhooks"),
                "secrets": t.paginate("/v3/secrets"),
                "apps": t.paginate("/v3/apps"),
                "jobs": t.paginate("/v3/jobs"),
                "status": t.request("GET", "/v3/cluster/status"),
                "deliveries": {w: t.paginate(f"/v3/webhooks/{w}/deliveries") for w in all_webhook_ids()}}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(snap, f, sort_keys=True)
    out({"step": "snapshot", "path": path, "events": len(snap["events"]), "webhooks": len(snap["webhooks"]),
         "head": max((e["id"] for e in snap["events"]), default=0)})


def step_test(baseline_path, outpath):
    base = json.load(open(baseline_path, encoding="utf-8"))
    base_head = max((e["id"] for e in base["events"]), default=0)
    with cluster("m1") as c0:
        leader = c0.status().leader_id
    rows = []
    lock = threading.Lock()
    barrier = threading.Barrier(len(P.SEEDS) + 1)      # 20 seed threads and the extras thread
    t_zero = {}

    def call(c_by, case_id, seed, case, machine, jit, case_index):
        time.sleep(jit)
        c = c_by[machine]
        t_send = time.time_ns()
        result, error = None, None
        try:
            r = c.webhooks.test(case_id)
            result = {"ok": r.ok, "message": r.message}
        except Exception as e:  # noqa: BLE001
            error = f"{type(e).__name__}: {str(e)[:300]}"
        t_recv = time.time_ns()
        # State read straight after the answer: newest events beyond the baseline, from this controller and from another one.
        after_same = [e["id"] for e in events_page(c, base_head)]
        other = [m for m in P.CONTROLLERS if m != machine][case_index % 2]
        after_other = [e["id"] for e in events_page(c_by[other], base_head)]
        dl = c.webhooks._transport.paginate(f"/v3/webhooks/{case_id}/deliveries")
        sdk_ids = [d.id for d in c.webhooks.deliveries(case_id)]
        row = {"seed": seed, "case": case, "webhook": case_id, "controller": machine,
               "controller_is_leader": f"{int(machine[1:]):016d}" == leader, "t_send_ns": t_send, "t_recv_ns": t_recv,
               "result": result, "error": error, "events_after_baseline_same": after_same,
               "events_after_baseline_other": after_other, "other_controller": other,
               "deliveries_equal_baseline": dl == base["deliveries"][case_id], "deliveries_count": len(dl), "sdk_delivery_ids": sdk_ids}
        with lock:
            rows.append(row)

    def seed_thread(seed):
        pl = P.plan(seed)
        c_by = {m: cluster(m) for m in P.CONTROLLERS}
        try:
            barrier.wait()
            time.sleep(pl["start"])
            for i, case in enumerate(pl["order"]):
                call(c_by, P.wid(seed, case), seed, case, pl["controller"][case], pl["jitter"][case], i)
        finally:
            for c in c_by.values():
                c.close()

    def extras_thread():
        c = cluster("m2")
        try:
            barrier.wait()
            time.sleep(0.5)
            for name in ("cor112-x204", "cor112-x404", "cor112-x302"):
                t_send = time.time_ns()
                try:
                    r = c.webhooks.test(name)
                    result, error = {"ok": r.ok, "message": r.message}, None
                except Exception as e:  # noqa: BLE001
                    result, error = None, f"{type(e).__name__}: {str(e)[:300]}"
                with lock:
                    rows.append({"seed": 0, "case": "extra", "webhook": name, "controller": "m2", "t_send_ns": t_send,
                                 "t_recv_ns": time.time_ns(), "result": result, "error": error,
                                 "events_after_baseline_same": [e["id"] for e in events_page(c, base_head)]})
        finally:
            c.close()

    threads = [threading.Thread(target=seed_thread, args=(s,)) for s in P.SEEDS] + [threading.Thread(target=extras_thread)]
    started = time.time_ns()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    rows.sort(key=lambda r: r["t_send_ns"])
    doc = {"leader_id": leader, "baseline_head": base_head, "started_ns": started, "ended_ns": time.time_ns(),
           "plans": [P.plan(s) for s in P.SEEDS], "rows": rows}
    with open(outpath, "w", encoding="utf-8") as f:
        json.dump(doc, f)
    out({"step": "test", "calls": len(rows), "path": outpath, "ended_ns": doc["ended_ns"]})


def step_probe():
    with cluster() as c:
        one_app(c, "cor112-probe")
        out({"step": "probe", "at": now_iso()})


if STEP == "setup1":
    step_setup1()
elif STEP == "pre":
    step_pre()
elif STEP == "wait-delivered":
    step_wait_delivered()
elif STEP == "setup2":
    step_setup2()
elif STEP == "snapshot":
    step_snapshot(sys.argv[3])
elif STEP == "test":
    step_test(sys.argv[3], sys.argv[4])
elif STEP == "probe":
    step_probe()
else:
    raise SystemExit(f"unknown step {STEP}")
