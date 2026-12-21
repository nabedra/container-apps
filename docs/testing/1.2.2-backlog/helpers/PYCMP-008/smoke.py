"""Runs inside a venv (python -I -B smoke.py): Cluster(url, api_key=key).status() against the live cluster.

The endpoint and the key come from NCA_ENDPOINT and NCA_API_KEY. Prints only counts and ids of the cluster, never the key.
"""

import json
import os

import nabedra_container_apps as nca

cluster = nca.Cluster(os.environ["NCA_ENDPOINT"], api_key=os.environ["NCA_API_KEY"])
try:
    status = cluster.status()
finally:
    cluster.close()
print(json.dumps({
    "type": type(status).__name__,
    "name": status.name,
    "revision": status.revision,
    "leader_id": status.leader_id,
    "voters": len(status.voter_ids),
    "quorum_available": status.quorum_available,
    "machine_count": status.machine_count,
}))
