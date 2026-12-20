#!/usr/bin/env python3
"""The client process of the SIGKILL point of PYFT-012. Environment: PYFT12_ENDPOINT, PYFT12_KEY (the throw-away key of the
proxy, not a cluster key), PYFT12_APP, PYFT12_VERSION, PYFT12_RUN. It opens a Watch, deploys the app, then waits for the
deployment in one thread and follows the logs in another, and every 0.2 s prints the top frame of its threads, so that the
parent knows what each was doing when it killed the process. It never closes the client: the parent sends SIGKILL."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402
from nabedra_container_apps import Cluster  # noqa: E402

cluster = Cluster(os.environ["PYFT12_ENDPOINT"], api_key=os.environ["PYFT12_KEY"], timeout="30s")
app_id = os.environ["PYFT12_APP"]


def emit(tag: str, payload: object) -> None:
    print(tag, json.dumps(payload), flush=True)


def watch() -> None:
    for _ in cluster.watch(events=["pod.*", "app.*"]):
        pass


def wait(dep) -> None:
    dep.wait_ready(timeout="5m")


def follow() -> None:
    for _ in cluster.apps.logs(app_id, follow=True, tail=0):
        pass


threading.Thread(target=watch, name="w-watch", daemon=True).start()
time.sleep(0.5)
dep = cluster.deploy(common.make_app(app_id, os.environ["PYFT12_VERSION"], os.environ["PYFT12_RUN"]))
emit("DEPLOYED", {"id": dep.id, "revision": dep.revision, "action": dep.action})
threading.Thread(target=wait, args=(dep,), name="w-wait", daemon=True).start()
threading.Thread(target=follow, name="w-follow", daemon=True).start()
while True:
    emit("FRAMES", {"t": time.time(), "frames": common.thread_frames()})
    time.sleep(0.2)
