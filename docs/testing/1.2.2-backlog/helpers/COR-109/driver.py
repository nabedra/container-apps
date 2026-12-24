#!/usr/bin/env python3
"""COR-109 driver. Runs in the client container (Python 3.11, the SDK under test on PYTHONPATH).

    driver.py SUBNET STEP [ARGS]      env: NCA_API_KEY (never printed), NCA_FIXTURE_IMAGE

Steps (the host script calls them in this order; each prints one JSON line to stdout):
    setup                 the secret the webhooks sign with; prints the event head
    round SEED OUT        one seed: deploy its webhook (4 subscribed types, receiver /sNN), make real events
                          with apps until the log holds 500 events after the webhook's start, wait for them to
                          be delivered, write the events, the delivery list and the plan to OUT
    finish SEED           remove the seed's webhook
    live OUT              the live part: a webhook on pod.ready, an app with 3 pods, what the receiver gets
All API access is the SDK (deploy, apps.*, webhooks.*, Deployment.wait_ready) or the SDK transport for raw
list reads (events, deliveries, pods).
"""
import json
import os
import secrets
import sys
import threading
import time
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import plan as P  # noqa: E402
from nabedra_container_apps import App, Cluster, Secret, Webhook  # noqa: E402

SUBNET = sys.argv[1]
STEP = sys.argv[2]
KEY = os.environ["NCA_API_KEY"]
IMAGE = os.environ["NCA_FIXTURE_IMAGE"]
RECEIVER = f"https://{SUBNET}.30:9500"
SECRET_ID = "c109-key"
RX = "/tmp/hooks/rx.jsonl"
CMD = ["sh", "-c", "trap 'exit 0' TERM; while :; do sleep 1; done"]    # stops at once on SIGTERM


def ep(machine):
    return f"https://{SUBNET}.1{machine[1:]}:7400"


def cluster(machine="m1"):
    return Cluster(ep(machine), api_key=KEY)


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def events_after(c, after):
    """Every event with id > after, by the raw list route."""
    return c._transport.paginate("/v3/events", query={"cursor": after} if after else None)


def head(c, after=0):
    return max([e["id"] for e in events_after(c, after)] + [after])


def out(obj):
    print(json.dumps(obj), flush=True)


def app_decl(app, v, scale=1):
    return App(app, image=IMAGE, port=None, command=CMD, scale=scale, stop_timeout="1s", env={"V": str(v)})


def wait_state(c, app, state, timeout=90):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if c.apps.status(app).state == state:
            return
        time.sleep(0.2)
    raise RuntimeError(f"{app} not {state} after {timeout} s")


def cycle(c, app, variant, pause):
    """One app's life: deploy, wait ready, then an update, a stop and a start (in the seeded order), remove. 21 events."""
    c.deploy(app_decl(app, 1)).wait_ready(timeout="90s")
    time.sleep(pause)
    if variant == "update-first":
        c.deploy(app_decl(app, 2)).wait_ready(timeout="90s")
        time.sleep(pause)
        c.apps.stop(app)
        wait_state(c, app, "stopped")
        time.sleep(pause)
        c.apps.start(app)
        wait_state(c, app, "ready")
    else:
        c.apps.stop(app)
        wait_state(c, app, "stopped")
        time.sleep(pause)
        c.apps.start(app)
        wait_state(c, app, "ready")
        time.sleep(pause)
        c.deploy(app_decl(app, 2)).wait_ready(timeout="90s")
    time.sleep(pause)
    c.apps.remove(app)


def rx_rows(path):
    rows = []
    try:
        with open(RX, encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r["path"] == path:
                    rows.append(r)
    except FileNotFoundError:
        pass
    return rows


def step_setup():
    with cluster() as c:
        c.secrets.set(SECRET_ID, secrets.token_hex(16))
        out({"step": "setup", "head": head(c), "at": now_iso()})


def step_round(seed, outpath):
    pl = P.plan(seed)
    hook = P.wid(seed)
    types = pl["events"]
    clients = {m: cluster(m) for m in P.CONTROLLERS}
    c0 = clients["m1"]
    leader = c0.status().leader_id
    # Quiet before the webhook starts: no app, and the event head unchanged for 4 s.
    stable_since, last = time.time(), head(c0)
    t0 = time.time()
    while time.time() - stable_since < 4 and time.time() - t0 < 120:
        time.sleep(0.5)
        h = head(c0, last)
        if h != last or c0.apps.list():
            stable_since, last = time.time(), h
    h0 = head(c0, last)
    t_deploy = time.time_ns()
    clients[pl["hook_entry"]].deploy(Webhook(hook, url=f"{RECEIVER}/s{seed:02d}", events=types, secret=Secret(SECRET_ID)))
    t_deployed = time.time_ns()
    h_after_deploy = head(c0, h0)

    lock = threading.Lock()
    st = {"count": 0, "active": 0, "stop": False, "cycles": [0] * pl["workers"], "errors": [], "last": h_after_deploy}

    def monitor():
        while not st["stop"]:
            try:
                st["last"] = head(c0, st["last"])
                st["count"] = st["last"] - h0
            except Exception as e:  # noqa: BLE001
                st["errors"].append(f"monitor: {type(e).__name__}: {str(e)[:200]}")
            time.sleep(0.5)

    def worker(w):
        time.sleep(pl["start"][w])
        c = clients[pl["entry"][w]]
        app = f"c109-s{seed:02d}-w{w:02d}"
        while True:
            with lock:
                if st["count"] + P.CYCLE_EVENTS * (st["active"] + 1) > P.TARGET_EVENTS:
                    return
                st["active"] += 1
            try:
                cycle(c, app, pl["variant"][w], pl["pause"][w])
                st["cycles"][w] += 1
            except Exception as e:  # noqa: BLE001
                st["errors"].append(f"worker {w}: {type(e).__name__}: {str(e)[:300]}")
                try:
                    c.apps.remove(app)
                except Exception:  # noqa: BLE001
                    pass
            finally:
                with lock:
                    st["active"] -= 1

    mon = threading.Thread(target=monitor)
    mon.start()
    t_events = time.time_ns()
    ws = [threading.Thread(target=worker, args=(w,)) for w in range(pl["workers"])]
    for t in ws:
        t.start()
    for t in ws:
        t.join()
    # Top up with apps of no pod (two events each: created, deleted) until the log holds the 500.
    topups = 0
    while True:
        st["last"] = head(c0, st["last"])
        st["count"] = st["last"] - h0
        if st["count"] >= P.TARGET_EVENTS or topups > 200:
            break
        name = f"c109-s{seed:02d}-top"
        try:
            c0.deploy(app_decl(name, 1, scale=0))
            c0.apps.remove(name)
        except Exception as e:  # noqa: BLE001
            st["errors"].append(f"topup: {type(e).__name__}: {str(e)[:200]}")
        topups += 1
    st["stop"] = True
    mon.join()
    t_events_end = time.time_ns()

    # Settle: no app left, the head unchanged for 4 s.
    stable_since, last = time.time(), head(c0, h0)
    t0 = time.time()
    while time.time() - stable_since < 4 and time.time() - t0 < 120:
        time.sleep(0.5)
        h = head(c0, last)
        if h != last or c0.apps.list():
            stable_since, last = time.time(), h
    # Wait until every matching event reached the receiver, then 3 s more to see anything extra.
    deadline = time.time() + 120
    delivered_all = False
    while True:
        events = events_after(c0, h0)
        want = {e["id"] for e in events if e["type"] in types}
        got = {json.loads(r["body"])["id"] for r in rx_rows(f"/s{seed:02d}") if r["body"].startswith("{")}
        if want <= got:
            delivered_all = True
            break
        if time.time() > deadline:
            break
        time.sleep(0.5)
    time.sleep(3)
    events = events_after(c0, h0)
    deliveries = c0._transport.paginate(f"/v3/webhooks/{hook}/deliveries")
    doc = {"seed": seed, "webhook": hook, "plan": pl, "leader_id": leader, "h0": h0, "head_after_deploy": h_after_deploy,
           "events": events, "deliveries": deliveries, "delivered_all_seen": delivered_all,
           "cycles_per_worker": st["cycles"], "topup_pairs": topups, "errors": st["errors"],
           "t_deploy_ns": t_deploy, "t_deployed_ns": t_deployed, "t_events_ns": t_events, "t_events_end_ns": t_events_end,
           "t_end_ns": time.time_ns()}
    with open(outpath, "w", encoding="utf-8") as f:
        json.dump(doc, f)
    for c in clients.values():
        c.close()
    out({"step": "round", "seed": seed, "events": len(events), "h0": h0, "delivered_all": delivered_all,
         "errors": len(st["errors"]), "topups": topups})


def step_finish(seed):
    with cluster() as c:
        c.webhooks.remove(P.wid(seed))
        out({"step": "finish", "seed": seed, "webhooks_left": [w.id for w in c.webhooks.list()]})


def step_live(outpath):
    hook, app = "c109-live", "c109-live-app"
    with cluster("m2") as c:
        h0 = head(c)
        c.deploy(Webhook(hook, url=f"{RECEIVER}/live", events=["pod.ready"], secret=Secret(SECRET_ID)))
        h1 = head(c, h0)
        c.deploy(app_decl(app, 1, scale=3)).wait_ready(timeout="120s")
        pods = c._transport.paginate(f"/v3/apps/{app}/pods")
        deadline = time.time() + 60
        while True:
            events = events_after(c, h0)
            want = {e["id"] for e in events if e["type"] == "pod.ready"}
            got = {json.loads(r["body"])["id"] for r in rx_rows("/live")}
            if want and want <= got:
                break
            if time.time() > deadline:
                break
            time.sleep(0.5)
        time.sleep(3)
        events = events_after(c, h0)
        deliveries = c._transport.paginate(f"/v3/webhooks/{hook}/deliveries")
        pods_end = c._transport.paginate(f"/v3/apps/{app}/pods")
        c.apps.remove(app)
        time.sleep(3)
        c.webhooks.remove(hook)
        with open(outpath, "w", encoding="utf-8") as f:
            json.dump({"webhook": hook, "app": app, "h0": h0, "head_after_deploy": h1, "events": events, "deliveries": deliveries,
                       "pods": pods, "pods_end": pods_end}, f)
        out({"step": "live", "events": len(events), "pod_ready": sum(1 for e in events if e["type"] == "pod.ready")})


if STEP == "setup":
    step_setup()
elif STEP == "round":
    step_round(int(sys.argv[3]), sys.argv[4])
elif STEP == "finish":
    step_finish(int(sys.argv[3]))
elif STEP == "live":
    step_live(sys.argv[3])
else:
    raise SystemExit(f"unknown step {STEP}")
