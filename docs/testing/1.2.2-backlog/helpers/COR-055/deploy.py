"""COR-055 / COR-056: deploy health apps of the test image and print their pods as JSON.

Run in the client container:  live client m2 python3 - IMAGE ID:SCALE[:KEY=VAL,KEY=VAL] ... < deploy.py
Example: python3 - IMG hlive:2 hstub:1:IGNORE_TERM=1 hslow:2:HEALTH_DELAY=40 hnever:1:NEVER_PASS=1
All apps are declared with `health="/health"`, port 8080 and the default `stop_timeout` (30s). The call waits for
the pods to be ready, except for an app whose environment has NEVER_PASS or HEALTH_DELAY (it only waits for the
declaration to commit).
"""
import json
import sys

from nabedra_container_apps import App, Cluster

image = sys.argv[1]
apps, waits = [], True
for spec in sys.argv[2:]:
    parts = spec.split(":")
    env = dict(kv.split("=", 1) for kv in parts[2].split(",")) if len(parts) > 2 and parts[2] else {}
    if "NEVER_PASS" in env or "HEALTH_DELAY" in env:
        waits = False
    apps.append(App(parts[0], image=image, port=8080, health="/health", scale=int(parts[1]), env=env,
                    reserved_cpu=0.1, reserved_memory="128Mi", max_memory="256Mi"))
with Cluster.from_env() as cluster:
    deployment = cluster.deploy(*apps)
    if waits:
        deployment.wait_ready(timeout="180s")
    out = {}
    for a in apps:
        out[a.id] = [{"id": p.id, "slot": p.slot, "machine_id": p.machine_id, "state": str(p.state), "ready": p.ready,
                      "generation": p.generation, "addresses": p.addresses} for p in cluster.apps.pods(a.id)]
    print(json.dumps(out))
