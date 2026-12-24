#!/usr/bin/env python3
"""RES-202: what each machine's inner Docker holds, every 100 ms, and its container events.

Usage (as root, to reach the Docker socket inside a machine container):
    sudo python3 sampler.py PREFIX OUT.jsonl STOP_FILE MACHINE...
Runs until STOP_FILE exists. A container sample equal to the machine's previous one is written as `same`.
The list is read over the machine's Docker socket (/proc/<pid>/root/run/docker.sock), one kept connection
per machine; the events come from `docker events` in the machine.
"""

import http.client
import json
import os
import socket
import subprocess
import sys
import threading
import time

PREFIX, OUT_PATH, STOP_FILE, *MACHINES = sys.argv[1:]
PERIOD = 0.1
ACTIONS = {"create", "start", "die", "kill", "stop", "destroy", "oom"}
QUERY = "/containers/json?all=1&filters=%7B%22label%22%3A%5B%22nca.alloc%22%5D%7D"
LOCK = threading.Lock()
OUT = open(OUT_PATH, "w")


def emit(kind, **fields):
    line = json.dumps({"k": kind, **fields}, separators=(",", ":"))
    with LOCK:
        OUT.write(line + "\n")


def stopped():
    return os.path.exists(STOP_FILE)


class Unix(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=30)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(30)
        self.sock.connect(self.path)


def sample(machine):
    pid = subprocess.run(["docker", "inspect", "-f", "{{.State.Pid}}", f"{PREFIX}-{machine}"],
                         capture_output=True, text=True, check=True).stdout.strip()
    path = f"/proc/{pid}/root/run/docker.sock"
    connection = Unix(path)
    last = None
    start = time.time()
    tick = 0
    while not stopped():
        asked = time.time()
        try:
            connection.request("GET", QUERY)
            answer = connection.getresponse()
            body = json.loads(answer.read())
            rows = sorted([c["Id"][:16], c["Labels"].get("nca.alloc", ""), c["Labels"].get("nca.generation", ""), c["State"]]
                          for c in body)
            if rows == last:
                emit("s", m=machine, at=round(asked, 3), same=1)
            else:
                emit("s", m=machine, at=round(asked, 3), c=rows)
                last = rows
        except Exception as error:  # counted by the analysis
            emit("sample_error", m=machine, at=round(asked, 3), error=f"{type(error).__name__}: {error}"[:200])
            connection.close()
            connection = Unix(path)
        tick += 1
        delay = start + tick * PERIOD - time.time()
        if delay > 0:
            time.sleep(delay)
        else:
            tick = int((time.time() - start) / PERIOD)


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
    emit("events_from", m=machine, at=round(time.time(), 3))
    for line in process.stdout:
        event = json.loads(line)
        attributes = event.get("Actor", {}).get("Attributes", {})
        if event.get("Action") in ACTIONS and "nca.alloc" in attributes:
            emit("e", m=machine, at=event["timeNano"] / 1e9, action=event["Action"], id=event["Actor"]["ID"][:16],
                 alloc=attributes["nca.alloc"], gen=attributes.get("nca.generation"), code=attributes.get("exitCode"))


def load():
    while not stopped():
        with open("/proc/loadavg") as file:
            emit("load", at=round(time.time(), 3), load=file.read().split()[:3])
        with LOCK:
            OUT.flush()
        time.sleep(5)


threads = [threading.Thread(target=f, args=(m,)) for m in MACHINES for f in (sample, events)]
threads.append(threading.Thread(target=load))
for thread in threads:
    thread.start()
for thread in threads:
    thread.join()
OUT.close()
