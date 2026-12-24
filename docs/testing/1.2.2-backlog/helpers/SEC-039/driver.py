#!/usr/bin/env python3
"""SEC-039 driver. Runs in the client container (Python 3.11, the SDK under test on PYTHONPATH).

    driver.py SUBNET STEP [ARGS]        env: NCA_API_KEY (never printed), NCA_FIXTURE_IMAGE

Steps (each prints one JSON line to stdout):
    setup HOOK:PATH ...     secret, the app (scale 0, so no pod), then the webhooks (they start at the event head)
    events [N]              the first N (default all 200) updates of the app, each through the controller the plan
                            names, in plan order
    wait HOOK ...           until every named webhook shows 200 delivered deliveries (or 300 s)
    test HOOK               webhooks.test(HOOK) once
    deliveries OUT HOOK ... the webhooks' delivery records (SDK) into OUT
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import plan as P  # noqa: E402
from nabedra_container_apps import App, Cluster, Secret, Webhook  # noqa: E402

SUBNET, STEP, ARGS = sys.argv[1], sys.argv[2], sys.argv[3:]
N = int(os.environ.get("SEC039_N", P.TOTAL))   # 200 in the counted runs
KEY = os.environ["NCA_API_KEY"]
IMAGE = os.environ["NCA_FIXTURE_IMAGE"]


def cluster(machine="m1"):
    return Cluster(f"https://{SUBNET}.1{machine[1:]}:7400", api_key=KEY)


def app(n):
    return App(P.APP, image=IMAGE, port=None, command=["sh", "-c", "sleep 3600"], scale=0, env={"N": str(n)})


def out(obj):
    print(json.dumps(obj), flush=True)


def head(c):
    return max((e["id"] for e in c._transport.paginate("/v3/events")), default=0)


if STEP == "setup":
    with cluster() as c:
        c.secrets.set(P.SECRET_ID, P.KEY)
        c.deploy(app(0))
        h0 = head(c)
        hooks = [a.split(":", 1) for a in ARGS]
        c.deploy(*[Webhook(h, url=f"https://{SUBNET}.30:{P.PORT}{p}", events=["app.updated"], secret=Secret(P.SECRET_ID))
                   for h, p in hooks])
        out({"step": "setup", "head_before_webhooks": h0, "head_after": head(c), "webhooks": [h for h, _ in hooks]})
elif STEP == "events":
    pl = P.plan()
    n = int(ARGS[0]) if ARGS else len(pl["calls"])
    cs = {m: cluster(m) for m in P.CONTROLLERS}
    rows = []
    t_start = time.time_ns()
    for call in pl["calls"][:n]:
        time.sleep(call["sleep"])
        t0 = time.time_ns()
        cs[call["controller"]].deploy(app(call["i"]))
        rows.append({"i": call["i"], "controller": call["controller"], "t_send_ns": t0, "t_answer_ns": time.time_ns()})
    for c in cs.values():
        c.close()
    out({"step": "events", "calls": len(rows), "t_start_ns": t_start, "t_end_ns": time.time_ns(), "rows": rows})
elif STEP == "wait":
    deadline = time.time() + 300
    with cluster() as c:
        while True:
            counts = {h: sum(1 for d in c.webhooks.deliveries(h, limit=500) if d.state == "delivered") for h in ARGS}
            if all(n >= N for n in counts.values()) or time.time() > deadline:
                out({"step": "wait", "delivered": counts, "ok": all(n >= N for n in counts.values())})
                break
            time.sleep(1)
elif STEP == "test":
    with cluster() as c:
        t0 = time.time_ns()
        r = c.webhooks.test(ARGS[0])
        out({"step": "test", "ok": r.ok, "message": r.message, "t_send_ns": t0, "t_answer_ns": time.time_ns()})
elif STEP == "deliveries":
    with cluster() as c:
        doc = {h: [{"id": d.id, "event_id": d.event_id, "attempts": d.attempts, "state": d.state,
                    "last_attempt_at": d.last_attempt_at.isoformat() if d.last_attempt_at else None, "message": d.message}
                   for d in c.webhooks.deliveries(h, limit=500)] for h in ARGS[1:]}
    with open(ARGS[0], "w", encoding="utf-8") as f:
        json.dump(doc, f, sort_keys=True)
    out({"step": "deliveries", "counts": {h: len(v) for h, v in doc.items()}})
else:
    raise SystemExit(f"unknown step {STEP}")
