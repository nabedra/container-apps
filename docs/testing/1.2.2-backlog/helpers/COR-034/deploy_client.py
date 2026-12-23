#!/usr/bin/env python3
"""The deploying client of COR-034, part B. It is its own process: it makes ONE ``cluster.deploy(web, worker)`` call,
prints one JSON line with the times of the call and of its return, closes the client and exits. It reads, polls and
asks for nothing afterwards. ``NCA_ENDPOINT`` and ``NCA_API_KEY`` come from the environment (never printed).

Usage: deploy_client.py SPEC_JSON     SPEC_JSON = {"web": {App keyword arguments}, "worker": {...}}
"""
import json
import sys
import time

from nabedra_container_apps import App, Cluster

spec = json.loads(sys.argv[1])
cluster = Cluster.from_env()
web = App("web", **spec["web"])
worker = App("worker", **spec["worker"])
t_call = time.time()
d = cluster.deploy(web, worker)
t_return = time.time()
cluster.close()
t_closed = time.time()
print(json.dumps({"t_call": t_call, "t_return": t_return, "t_closed": t_closed, "deployment": d.id, "revision": d.revision,
                  "action": d.action, "changes": len(d.changes)}), flush=True)
