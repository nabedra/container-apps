"""EDGE-032: deploy the writer app and print its pod. Run in the client container: python3 - APP IMAGE < deploy.py"""
import json
import sys

from nabedra_container_apps import App, Cluster

app_id, image = sys.argv[1:3]
with Cluster.from_env() as cluster:
    app = App(app_id, image=image, port=None, reserved_cpu=0.2, reserved_memory="128Mi", max_memory="512Mi", stop_timeout="1s")
    cluster.deploy(app).wait_ready(timeout="120s")
    pods = cluster.apps.pods(app_id)
    print(json.dumps([{"id": p.id, "machine_id": p.machine_id, "state": str(p.state), "ready": p.ready} for p in pods]))
