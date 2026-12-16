"""PYCOR-029, the pod side: baked into the job image as /job.py next to the installed SDK wheel.

Prints one line, `PYCOR029 {json}`, and exits 0. It never prints a key: it prints the names of the NCA_ variables (not their
values), the Event built by Event.from_env() field by field, and what Cluster.from_env() could do (the cluster id of
status(), counts, error classes and codes). Reads are made with the key the daemon injected, if there is one.
"""
import datetime
import json
import os
import sys

import nabedra_container_apps as nca
from nabedra_container_apps import Cluster, ContainerAppsError, Event

FIELDS = ("id", "cursor", "type", "timestamp", "cluster_id", "app_id", "machine_id", "data", "job_id", "run_id")


def fields(event):
    return {name: (getattr(event, name).isoformat() if isinstance(getattr(event, name), datetime.datetime) else getattr(event, name)) for name in FIELDS}


def attempt(call):
    try:
        return {"ok": call()}
    except ContainerAppsError as error:
        return {"error": type(error).__name__, "status": error.status, "code": error.code, "path": error.path, "message": str(error)[:200]}


out = {"python": sys.version.split()[0], "sdk": nca.__version__, "nca_env_names": sorted(n for n in os.environ if n.startswith("NCA_"))}
out["event"] = fields(Event.from_env())
out["event_wire_keys"] = sorted(json.loads(os.environ["NCA_EVENT"]))

try:
    cluster = Cluster.from_env()
except ContainerAppsError as error:
    out["cluster_from_env"] = {"error": type(error).__name__, "path": error.path, "message": str(error)[:200]}
else:
    with cluster:
        out["cluster_from_env"] = {"endpoint": cluster.endpoint}
        out["status_id"] = attempt(lambda: cluster.status().id)
        out["machines"] = attempt(lambda: len(cluster.machines.list()))
        out["resources"] = attempt(lambda: type(cluster.resources()).__name__)
        out["refused_apps_list"] = attempt(lambda: len(cluster.apps.list()))
        out["refused_secrets_list"] = attempt(lambda: len(cluster.secrets.list()))
        # Cluster.from_env() against Cluster(endpoint, api_key=key) built by hand from the same two variables
        with Cluster(os.environ["NCA_ENDPOINT"], api_key=os.environ["NCA_API_KEY"]) as twin:
            out["twin"] = {"endpoint_equal": twin.endpoint == cluster.endpoint, "status_id": attempt(lambda: twin.status().id)}
print("PYCOR029 " + json.dumps(out, sort_keys=True, default=str), flush=True)
