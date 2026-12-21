#!/usr/bin/env python3
"""Side observation of COR-302 (not a sentence of the record): does a pushed sample outlive its app?

Deploys an app with an external total rule (target 100), pushes a global sample of 500, removes the app, deploys an
app of the same id again and watches the count for two leader periods. If the count rises to 5 the new app inherited
the sample of the old one. Usage: inherit.py APP_ID   (PYTHONPATH of the SDK, LIVE_PREFIX, LIVE_SUBNET_PREFIX).
"""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "shared"))
import live  # noqa: E402
from nabedra_container_apps import App, Autoscale, Cluster, Metric  # noqa: E402

app_id = sys.argv[1]
cl = Cluster(f"https://{live.ip_of('m2')}:7400", api_key=live.api_key(), timeout="10s")
IMG = f"{live.SUBNET}.29:5000/live/busybox:stable"


def decl():
    return App(app_id, image=IMG, port=None, command=["sh", "-c", 'trap "exit 0" TERM; sleep 1000000 & wait'],
               requires={"cor302": "ext"}, reserved_cpu=0.01, reserved_memory="8Mi", max_memory="24Mi",
               scale=Autoscale(min=1, max=64, rules=[Metric.custom(name="q", target=100, source="external",
                                                                  aggregation="total", max_age="10m")],
                               scale_up_cooldown="1s", scale_down_cooldown="1s"))


def count():
    return cl.apps.status(app_id).desired_pods


cl.deploy(decl()).wait_ready(timeout="3m")
print("first app: count", count())
cl.apps.metrics_push(app_id, "q", 500.0)
t = time.time()
while count() != 5 and time.time() - t < 60:
    time.sleep(1)
print("after the push: count", count())
cl.apps.remove(app_id)
time.sleep(10)
cl.deploy(decl()).wait_ready(timeout="3m")
print("second app of the same id, no push: count at start", count())
t = time.time()
seen = []
while time.time() - t < 40:
    c = count()
    if not seen or seen[-1][1] != c:
        seen.append((round(time.time() - t, 1), c))
    time.sleep(1)
print("counts over 40 s:", seen, "custom:", cl.apps.metrics(app_id).custom)
cl.apps.remove(app_id)
