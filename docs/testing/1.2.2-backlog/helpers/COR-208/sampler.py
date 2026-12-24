#!/usr/bin/env python3
"""COR-208: ``apps.status("web")`` every 100 ms into a JSON-lines file, in a process of its own (so that the request
generators of run.py cannot delay it). Usage: sampler.py FILE   (stops on SIGTERM). One line per read:
{"t": start, "t1": end, "ready", "gen", "desired", "state"} or {"t", "t1", "error"}. The key is never written."""
import json
import os
import signal
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import Cluster  # noqa: E402

STOP = []
signal.signal(signal.SIGTERM, lambda *a: STOP.append(1))
out = open(sys.argv[1], "w", buffering=1)
cl = Cluster(f"https://{live.ip_of('m4')}:7400", api_key=live.api_key(), timeout="8s")
nxt = time.monotonic()
while not STOP:
    rec = {"t": time.time()}
    try:
        st = cl.apps.status("web")
        rec.update(ready=st.ready_pods, gen=st.generation, desired=st.desired_pods, state=st.state)
    except Exception as e:  # noqa: BLE001
        rec["error"] = f"{type(e).__name__}: {str(e)[:120]}"
    rec["t1"] = time.time()
    out.write(json.dumps(rec) + "\n")
    nxt += 0.1
    d = nxt - time.monotonic()
    if d > 0:
        time.sleep(d)
    else:
        nxt = time.monotonic()
