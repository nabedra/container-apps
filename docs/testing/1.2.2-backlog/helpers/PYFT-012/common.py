"""Shared by check.py and child.py (PYFT-012): the app, and the sample of thread frames."""

from __future__ import annotations

import os
import sys
import threading
import traceback
from pathlib import Path

from nabedra_container_apps import App

SUBNET = os.environ.get("LIVE_SUBNET_PREFIX", "172.31.253")
IMAGE = f"{SUBNET}.29:5000/live/busybox:stable"
# The container answers its health check only after 20 s: it prints one line, sleeps 20 s, then starts the web server.
# The start check runs every 2 s until it passes once (docs/api/v3.md "Health checks"): no failure restarts the pod.
START = "echo boot; sleep 20; mkdir -p /www; echo ok > /www/index.html; exec httpd -f -p 8080 -h /www"
PODS = 3

# A thread is blocked when its top Python frame is one of these: the wait for the socket of a request or a stream
# (``_transport._ready``, a ``poll`` on the socket) or the sleep between two polls of ``wait_ready`` (``_common.pause``).
BLOCKED = {("_transport.py", "_ready"), ("_common.py", "pause")}


def make_app(app_id: str, version: str, run: str) -> App:
    return App(app_id, image=IMAGE, port=8080, health="/", command=["sh", "-c", START], reserved_cpu=0.05,
               reserved_memory="32Mi", stop_timeout="1s", scale=PODS, env={"V": version}, labels={"pyft12": run})


def thread_frames(prefix: str = "w-") -> dict[str, dict]:
    """Top Python frame of every live thread whose name starts with ``prefix``."""
    frames = sys._current_frames()
    out = {}
    for thread in threading.enumerate():
        if thread.name.startswith(prefix) and thread.ident in frames:
            top = traceback.extract_stack(frames[thread.ident])[-1]
            name = Path(top.filename).name
            out[thread.name] = {"file": name, "line": top.lineno, "func": top.name,
                                "blocked": (name, top.name) in BLOCKED}
    return out
