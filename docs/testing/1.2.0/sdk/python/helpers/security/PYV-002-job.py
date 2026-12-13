#!/usr/bin/env python3
"""The container side of PYV-002's infrastructure job: the SDK from_env() with the injected pair.

Baked into the job image as /job.py next to the installed candidate wheel. It prints one line with
the cluster ID the SDK sees in the status and in the handshake (never a key) and exits.
A `capacity.needed` responder attempt may read the cluster status; a `volume.*` attempt may not
(the daemon answers 403 "outside responder attempt scope"), so this probe subscribes to the former.
"""

import json
import os
import sys

import nabedra_container_apps as sdk
from nabedra_container_apps import Cluster

names = sorted(name for name in os.environ if name.startswith("NCA_"))
with Cluster.from_env() as client:
    status = client.status()
    info = client._transport.server_info
    event = json.loads(os.environ["NCA_EVENT"])
    print("P302JOB " + json.dumps({
        "python": sys.version.split()[0], "sdk": sdk.__version__, "nca_env": names, "endpoint": client.endpoint,
        "cluster_id": status.id, "api_version": info["api_version"], "daemon_version": info["daemon_version"],
        "handshake_cluster_id": info["cluster_id"], "event_type": event.get("type"),
    }), flush=True)
