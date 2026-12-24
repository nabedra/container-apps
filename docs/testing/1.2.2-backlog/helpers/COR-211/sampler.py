#!/usr/bin/env python3
"""COR-211: the runtime's own record. Container events of each machine's Docker, and the
`ready200` line of every pod container's log with its Docker timestamp.

Usage: sampler.py PREFIX OUT.jsonl STOP_FILE. Runs until STOP_FILE exists. Times are epoch
seconds; the machines are containers on this kernel, so they share the driver's clock.
"""

import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime

PREFIX, OUT_PATH, STOP_FILE = sys.argv[1:4]
MACHINES = ["m1", "m2", "m3"]
ACTIONS = {"create", "start", "die", "kill", "stop", "destroy", "oom"}
LOCK = threading.Lock()
OUT = open(OUT_PATH, "w")
FOLLOWERS = []


def emit(kind, **fields):
    line = json.dumps({"k": kind, **fields}, separators=(",", ":"))
    with LOCK:
        OUT.write(line + "\n")
        OUT.flush()


def stopped():
    return os.path.exists(STOP_FILE)


def epoch(stamp):
    head, _, rest = stamp.rstrip("Z").partition(".")
    return datetime.fromisoformat(head + "+00:00").timestamp() + float("0." + (rest or "0"))


def follow(machine, container):
    """Every `ready200` line of the container, earlier starts included (deduplicated later)."""
    process = subprocess.Popen(
        ["docker", "exec", f"{PREFIX}-{machine}", "docker", "logs", "-f", "-t", container],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    FOLLOWERS.append(process)
    for line in process.stdout:
        stamp, _, text = line.partition(" ")
        if text.strip() == "ready200":
            emit("ready", m=machine, id=container[:16], t=round(epoch(stamp), 6))


def events(machine):
    process = subprocess.Popen(
        ["docker", "exec", f"{PREFIX}-{machine}", "docker", "events", "--filter", "type=container",
         "--format", "{{json .}}"],
        stdout=subprocess.PIPE, text=True,
    )

    def stopper():
        while not stopped():
            time.sleep(1)
        process.kill()

    threading.Thread(target=stopper, daemon=True).start()
    for line in process.stdout:
        event = json.loads(line)
        attributes = event.get("Actor", {}).get("Attributes", {})
        if event.get("Action") in ACTIONS and "nca.alloc" in attributes:
            container = event["Actor"]["ID"]
            emit("e", m=machine, t=round(event["timeNano"] / 1e9, 6), action=event["Action"],
                 id=container[:16], alloc=attributes["nca.alloc"],
                 gen=int(attributes.get("nca.generation") or 0), code=attributes.get("exitCode"))
            if event["Action"] == "start":
                threading.Thread(target=follow, args=(machine, container), daemon=True).start()


def load():
    while not stopped():
        with open("/proc/loadavg") as file:
            emit("load", t=round(time.time(), 3), load=file.read().split()[:3])
        time.sleep(5)


threads = [threading.Thread(target=events, args=(m,)) for m in MACHINES]
threads.append(threading.Thread(target=load))
for thread in threads:
    thread.start()
for thread in threads:
    thread.join()
for process in FOLLOWERS:
    process.kill()
time.sleep(1)
with LOCK:
    OUT.close()
    os._exit(0)
