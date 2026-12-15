#!/usr/bin/env python3
"""PYCOR-028 live step: record every event cluster.watch() yields, one JSON line each, to /tmp/hooks/watch.jsonl.

Runs in the client container (NCA_ENDPOINT and NCA_API_KEY in the environment). Started before the
webhook is registered and left running until the driver is finished.
"""

import json
import sys
from pathlib import Path

from nabedra_container_apps import Cluster

out = Path("/tmp/hooks/watch.jsonl")
out.parent.mkdir(parents=True, exist_ok=True)
with Cluster.from_env() as cluster, out.open("a", encoding="utf-8") as log:
    stream = cluster.watch()
    Path("/tmp/hooks/watch-ready").write_text("1")
    for event in stream:
        row = {"id": event.id, "cursor": event.cursor, "type": event.type, "timestamp": event.timestamp.isoformat(),
               "utcoffset_s": event.timestamp.utcoffset().total_seconds(), "cluster_id": event.cluster_id,
               "app_id": event.app_id, "machine_id": event.machine_id, "data": event.data,
               "job_id": event.job_id, "run_id": event.run_id}
        log.write(json.dumps(row) + "\n")
        log.flush()
        print(event.id, event.type, flush=True, file=sys.stderr)
