"""The one thing the user does: deploy an app with routes. `deploy.py ENDPOINT IMAGE DOMAIN...`, key in /key.

A string route is HTTPS at the root. Prints `ANSWERED <unix seconds>` when the deploy has answered."""
import sys
import time

from nabedra_container_apps import App, Cluster

endpoint, image, domains = sys.argv[1], sys.argv[2], sys.argv[3:]
with open("/key") as key:
    cluster = Cluster(endpoint, api_key=key.read().strip(), timeout="30s")
cluster.deploy(App(
    "web", image=image, port=8080, routes=list(domains),
    command=["sh", "-c", "echo ok > /tmp/index.html; exec httpd -f -p 8080 -h /tmp"],
    reserved_cpu=0.05, reserved_memory="32Mi", max_memory="64Mi", stop_timeout="1s",
))
print("ANSWERED %.3f" % time.time(), flush=True)
