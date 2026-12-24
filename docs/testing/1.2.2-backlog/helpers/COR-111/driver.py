#!/usr/bin/env python3
"""COR-111 driver. Runs in the client container (Python 3.11, the SDK under test on PYTHONPATH).

    driver.py SUBNET STEP [ARGS]      env: NCA_API_KEY (never printed), NCA_FIXTURE_IMAGE, COR111_SEEDS

Steps (each prints one JSON line to stdout):
    secret                 sets the secret the webhooks are signed with
    phase MODE OUT         MODE err or refuse: deploys the seeds' webhooks (they start at the event head), lets the
                           workers settle, then every seed thread makes its events (deploy and remove of apps with
                           scale 0, through its own controller), while a poller reads `webhooks.deliveries` of every
                           webhook, rotating over the three controllers. Waits until every webhook has delivered
                           every event that matches its filter (at most 180 s). Writes OUT (json), then removes the
                           phase's webhooks.
All API access is the SDK (deploy, apps.remove, webhooks.deliveries, webhooks.remove, status) or the SDK transport for the
event list.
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
CLIENT_IP = f"{SUBNET}.30"
SECRET_ID = "cor111-key"
SETTLE_S = 4.0
DEADLINE_S = 180
POLL_EVERY_S = 1.0           # each webhook is read once in this time; the reads of one pass are spread evenly over it


def ep(machine):
    return f"https://{SUBNET}.1{machine[1:]}:7400"


def cluster(machine="m1"):
    return Cluster(ep(machine), api_key=KEY)


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def events_all(c):
    return c._transport.paginate("/v3/events", query=None)


def head(c):
    return max((e["id"] for e in events_all(c)), default=0)


def out(obj):
    print(json.dumps(obj), flush=True)


def step_secret():
    with cluster() as c:
        c.secrets.set(SECRET_ID, secrets.token_hex(16))
    out({"step": "secret", "at": now_iso()})


def delivery_row(d):
    return {"event_id": d.event_id, "attempts": d.attempts, "state": d.state,
            "last_attempt_at": d.last_attempt_at.isoformat() if d.last_attempt_at else None, "message": d.message}


def step_phase(mode, path):
    plans = {s: P.plan(s) for s in P.SEEDS}
    ids = {s: P.wid(s, mode) for s in P.SEEDS}
    marks = {"mode": mode, "plans": plans}
    with cluster() as c0:
        marks["leader_id"] = c0.status().leader_id
        h0 = head(c0)
        marks["head_before"] = h0
        c0.deploy(*[Webhook(ids[s], url=P.url(CLIENT_IP, s, mode), events=plans[s]["events"], secret=Secret(SECRET_ID))
                    for s in P.SEEDS])
        marks["webhooks_deployed_ns"] = time.time_ns()
        time.sleep(SETTLE_S)

        actions, stop = [], threading.Event()
        samples = {s: [] for s in P.SEEDS}
        latest = {}              # seed -> the delivered event ids of the poller's last read of its webhook
        reads = []               # send time of every read of the poller
        lock = threading.Lock()
        t_start = time.time_ns()
        barrier = threading.Barrier(len(P.SEEDS))

        def seed_thread(s):
            pl = plans[s]
            barrier.wait()
            time.sleep(pl["start"])
            with cluster(pl["controller"]) as c:
                gaps = iter(pl["gaps"])
                for i in range(pl["apps"]):
                    name = f"cor111-s{s:02d}-{mode}-a{i + 1}"
                    for what in ("deploy", "remove"):
                        t0 = time.time_ns()
                        if what == "deploy":
                            c.deploy(App(name, image=IMAGE, port=None, command=["sh", "-c", "sleep 3600"], scale=0))
                        else:
                            c.apps.remove(name)
                        t1 = time.time_ns()
                        with lock:
                            actions.append({"seed": s, "what": what, "app": name, "controller": pl["controller"],
                                            "t_send_ns": t0, "t_answer_ns": t1})
                        time.sleep(next(gaps))

        def poller():
            cs = {m: cluster(m) for m in P.CONTROLLERS}
            k = 0
            step = POLL_EVERY_S / len(P.SEEDS)
            due = time.monotonic()
            try:
                while not stop.is_set():
                    for s in P.SEEDS:
                        due += step
                        time.sleep(max(0.0, due - time.monotonic()))
                        if stop.is_set():
                            break
                        reads.append(time.time_ns())
                        m = P.CONTROLLERS[k % 3]
                        k += 1
                        t0 = time.time_ns()
                        try:
                            rows = cs[m].webhooks.deliveries(ids[s], limit=500)
                        except Exception as e:  # noqa: BLE001
                            samples[s].append({"t_send_ns": t0, "t_answer_ns": time.time_ns(), "controller": m, "error": str(e)[:200]})
                            continue
                        t1 = time.time_ns()
                        latest[s] = sorted(d.event_id for d in rows if d.state == "delivered")
                        low = min((d.event_id for d in rows), default=None)
                        keep = [delivery_row(d) for d in rows if d.state != "delivered" or d.event_id == low]
                        samples[s].append({"t_send_ns": t0, "t_answer_ns": t1, "controller": m, "n_rows": len(rows), "rows": keep})
            finally:
                for x in cs.values():
                    x.close()

        threads = [threading.Thread(target=seed_thread, args=(s,)) for s in P.SEEDS]
        pt = threading.Thread(target=poller)
        pt.start()
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        marks["events_made_done_ns"] = time.time_ns()

        # wait until every webhook delivered every event that matches its filter, as the poller's reads show it
        deadline = time.time() + DEADLINE_S
        done = False
        while time.time() < deadline:
            events = [e for e in events_all(c0) if e["id"] > h0]
            bad = []
            for s in P.SEEDS:
                want = sorted(e["id"] for e in events if P.matches(plans[s]["events"], e["type"]))
                if latest.get(s) != want:
                    bad.append(s)
            if not bad:
                done = True
                break
            time.sleep(1.0)
        marks["all_delivered"] = done
        marks["seeds_not_delivered"] = [] if done else bad
        time.sleep(1.0)
        stop.set()
        pt.join()
        events = [e for e in events_all(c0) if e["id"] > h0]
        final = {}
        for s in P.SEEDS:
            final[s] = {m: [delivery_row(d) for d in cs_rows] for m, cs_rows in
                        {mm: _rows(mm, ids[s]) for mm in P.CONTROLLERS}.items()}
        marks["poll_reads"] = len(reads)
        marks["poll_span_s"] = round((reads[-1] - reads[0]) / 1e9, 3) if reads else None
        marks["poll_reads_per_webhook_per_s"] = (round((len(reads) - 1) / len(P.SEEDS) / marks["poll_span_s"], 3)
                                                 if len(reads) > 1 else None)
        marks["ended_ns"] = time.time_ns()
        marks["started_ns"] = t_start
        doc = {"marks": marks, "actions": actions, "samples": {str(s): v for s, v in samples.items()},
               "events": [{"id": e["id"], "type": e["type"]} for e in events], "final": {str(s): v for s, v in final.items()}}
        with open(path, "w", encoding="utf-8") as f:
            json.dump(doc, f)
        for s in P.SEEDS:
            c0.webhooks.remove(ids[s])
    out({"step": "phase", "mode": mode, "all_delivered": done, "events": len(events), "at": now_iso()})


def _rows(machine, wid):
    with cluster(machine) as c:
        return c.webhooks.deliveries(wid, limit=500)


if __name__ == "__main__":
    if STEP == "secret":
        step_secret()
    elif STEP == "phase":
        step_phase(sys.argv[3], sys.argv[4])
    else:
        raise SystemExit(f"unknown step {STEP}")
