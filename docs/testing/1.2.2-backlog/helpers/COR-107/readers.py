#!/usr/bin/env python3
"""COR-107: five SDK watches, one on each node, kept open over one seed. Runs in the client container.

    readers.py SUBNET C0 MARKER_APP OUTDIR DEADLINE_S      env: NCA_API_KEY (never printed), PYTHONPATH=/sdk/src

Prints ``READY`` once the five streams are open, writes each event a watch yields to ``OUTDIR/watch-mN.jsonl`` and ends
a watch when it has yielded the marker's ``app.created``. The last line it prints is a JSON summary.
"""
import json
import os
import sys
import threading
import time

from nabedra_container_apps import Cluster
from nabedra_container_apps.events import Watch

SUBNET, C0, MARKER, OUT, DEADLINE = sys.argv[1], int(sys.argv[2]), sys.argv[3], sys.argv[4], float(sys.argv[5])
NODES = ["m1", "m2", "m3", "m4", "m5"]
OPENS = {}
_open = Watch._open


def counted_open(self, **kwargs):
    OPENS[id(self)] = OPENS.get(id(self), 0) + 1
    return _open(self, **kwargs)


Watch._open = counted_open
os.makedirs(OUT, exist_ok=True)
clusters, watches, summary = {}, {}, {}
for m in NODES:
    clusters[m] = Cluster(f"https://{SUBNET}.1{m[1:]}:7400", api_key=os.environ["NCA_API_KEY"])
    watches[m] = clusters[m].watch(cursor=C0)
    if watches[m]._deferred is not None:
        raise watches[m]._deferred
print("READY", flush=True)


def read(m):
    row = summary[m] = {"events": 0, "reached_marker": False, "error": None}
    try:
        with open(f"{OUT}/watch-{m}.jsonl", "w") as f:
            for e in watches[m]:
                f.write(json.dumps({"id": e.id, "cursor": e.cursor, "type": e.type, "data": e.data, "app_id": e.app_id,
                                    "machine_id": e.machine_id, "timestamp": round(e.timestamp.timestamp() * 1000)},
                                   sort_keys=True) + "\n")
                f.flush()
                row["events"] += 1
                if e.type == "app.created" and e.app_id == MARKER:
                    row["reached_marker"] = True
                    break
    except Exception as error:  # noqa: BLE001
        row["error"] = f"{type(error).__name__}: {error}"[:300]


threads = {m: threading.Thread(target=read, args=(m,), daemon=True) for m in NODES}
for t in threads.values():
    t.start()
end = time.monotonic() + DEADLINE
for t in threads.values():
    t.join(max(0.0, end - time.monotonic()))
for m in NODES:
    if threads[m].is_alive():
        watches[m].close()
        threads[m].join(10)
for m in NODES:
    summary.setdefault(m, {})["stream_opens"] = OPENS.get(id(watches[m]), 0)
    clusters[m].close()
print(json.dumps(summary, sort_keys=True), flush=True)
