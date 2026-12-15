#!/usr/bin/env python3
"""COR-084: deploy the backend (server.py in the python:3.13 image, no package installed) as one app with two
routes: ws-http.cor084.test (https=False) and ws-int.cor084.test (https="internal").

Usage: deploy.py OUT_DIR   (PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX; the image
must be in the fixture registry as <subnet>.29:5000/live/python:cor084). The admin key is never printed."""
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster, Route  # noqa: E402

OUT = sys.argv[1]
IMG = f"{live.SUBNET}.29:5000/live/python:cor084"
D_HTTP, D_INT = "ws-http.cor084.test", "ws-int.cor084.test"

cluster = Cluster(f"https://{live.ip_of('m2')}:7400", api_key=live.api_key())
src = open(os.path.join(HERE, "server.py")).read()
app = App("web", image=IMG, port=8080, health="/health", scale=1, command=["python3", "-u", "-c", src],
          routes=[Route(D_HTTP, https=False), Route(D_INT, https="internal")], reserved_cpu=0.2, reserved_memory="96Mi")
t0 = time.monotonic()
d = cluster.deploy(app)
d.wait_ready(timeout="240s")
live.wait_until("web: pod ready", lambda: any(p.ready and p.state == "ready" for p in cluster.apps.pods("web")), 120, every=2)
pods = [{"id": p.id, "machine": getattr(p, "machine_id", None), "state": p.state, "ready": p.ready, "addresses": p.addresses}
        for p in cluster.apps.pods("web")]
info = {"image": IMG, "ready_after_s": round(time.monotonic() - t0, 1), "pods": pods, "domains": {"http": D_HTTP, "internal": D_INT}}
json.dump(info, open(os.path.join(OUT, "deploy.json"), "w"), indent=1, default=str)
print(json.dumps(info, default=str))
