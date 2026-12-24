#!/usr/bin/env python3
"""FT-202 host side: what each machine's inner Docker runs, once a second, and its container events.

Usage: sampler.py PREFIX OUT.jsonl STOP_FILE. Runs until STOP_FILE exists. A sample that equals
the machine's previous one is written as `same`.
"""

import json
import os
import subprocess
import sys
import threading
import time

PREFIX, OUT_PATH, STOP_FILE = sys.argv[1:4]
MACHINES = ["m1", "m2", "m3"]
FORMAT = '{{.ID}}\t{{.Label "nca.alloc"}}\t{{.Label "nca.generation"}}\t{{.State}}'
ACTIONS = {"create", "start", "die", "kill", "stop", "destroy", "oom"}
LOCK = threading.Lock()
OUT = open(OUT_PATH, "w")


def emit(kind, **fields):
    line = json.dumps({"k": kind, "t": round(time.time(), 3), **fields}, separators=(",", ":"))
    with LOCK:
        OUT.write(line + "\n")
        OUT.flush()


def stopped():
    return os.path.exists(STOP_FILE)


def sample(machine):
    last = None
    start = time.time()
    tick = 0
    while not stopped():
        asked = time.time()
        run = subprocess.run(
            ["docker", "exec", f"{PREFIX}-{machine}", "docker", "ps", "-a", "--no-trunc", "--filter",
             "label=nca.alloc", "--format", FORMAT],
            capture_output=True, text=True, timeout=60,
        )
        if run.returncode:
            emit("sample_error", m=machine, error=run.stderr.strip()[:200])
        else:
            rows = sorted(line.split("\t") for line in run.stdout.splitlines())
            for row in rows:
                row[0] = row[0][:16]
            if rows == last:
                emit("s", m=machine, at=round(asked, 3), same=1)
            else:
                emit("s", m=machine, at=round(asked, 3), c=rows)
                last = rows
        tick += 1
        delay = start + tick - time.time()
        if delay > 0:
            time.sleep(delay)
        else:
            tick = int(time.time() - start)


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
            emit("e", m=machine, at=event["timeNano"] / 1e9, action=event["Action"],
                 id=event["Actor"]["ID"][:16], alloc=attributes["nca.alloc"],
                 gen=attributes.get("nca.generation"), code=attributes.get("exitCode"))


def load():
    while not stopped():
        with open("/proc/loadavg") as file:
            emit("load", load=file.read().split()[:3])
        time.sleep(5)


threads = [threading.Thread(target=f, args=(m,)) for m in MACHINES for f in (sample, events)]
threads.append(threading.Thread(target=load))
for thread in threads:
    thread.start()
for thread in threads:
    thread.join()
OUT.close()
