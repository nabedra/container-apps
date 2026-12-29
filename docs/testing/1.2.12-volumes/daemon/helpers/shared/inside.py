"""Runs in the machine. `api`: one JSON request a line for the daemon's socket. `logs`: what every container wrote, a JSON
line each. `mounts`: every 50 ms where each loop device or EBS disk is mounted: the machine, a container, or a copy. A line
for each change and one a second, with the time of the sample before."""
import glob
import http.client
import json
import os
import socket
import sys
import time


def out(value):
    sys.stdout.write(json.dumps(value) + "\n")
    sys.stdout.flush()


class Socket(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(self.timeout)
        self.sock.connect("/run/nca/nca.sock")


def api():
    for line in sys.stdin:
        q = json.loads(line)
        try:
            c = Socket("nca", timeout=q.get("timeout", 60))
            head = {"Content-Type": "application/json", "X-NCA-API-Version": "3"}
            if q["method"] != "GET":
                head["Idempotency-Key"] = q["key"]
            c.request(q["method"], q["path"], None if q.get("body") is None else json.dumps(q["body"]), head)
            r = c.getresponse()
            out({"status": r.status, "text": r.read().decode()})
            c.close()
        except (OSError, http.client.HTTPException) as e:
            out({"status": 0, "text": repr(e)})


def logs():
    known = {}  # container -> [name, file, bytes read, inode]
    root = "/var/lib/docker/containers"
    while True:
        for c in os.listdir(root) if os.path.isdir(root) else []:
            if c not in known:
                try:
                    name = json.load(open(f"{root}/{c}/config.v2.json"))["Name"].strip("/")
                    known[c] = [name, open(f"{root}/{c}/{c}-json.log", "rb"), 0]
                except (OSError, ValueError, KeyError):
                    pass  # it has not started yet
        for c, (name, f, at) in list(known.items()):
            for raw in f:
                if not raw.endswith(b"\n"):
                    f.seek(at)
                    break
                try:
                    e = json.loads(raw)
                    out({"c": c[:12], "name": name, "at": at, "time": e["time"], "line": e["log"].rstrip("\n")})
                except (ValueError, KeyError):
                    pass  # the zeros of a machine that was killed
                at += len(raw)
                known[c][2] = at
        time.sleep(0.3)


def mounts():
    last, said, before = None, 0, 0
    while True:
        began = time.time()
        seen, now = set(), {}
        for p in ["/proc/1"] + glob.glob("/proc/[0-9]*"):
            try:
                ns = os.readlink(p + "/ns/mnt")
                if ns in seen:
                    continue
                seen.add(ns)
                with open(p + "/mountinfo") as f:
                    for line in f:
                        dev, _, point = line.split(" ", 5)[2:5]
                        if dev.startswith("259:"):  # a disk on AWS goes by its ID, whatever its number is now
                            try:
                                dev = open(f"/sys/dev/block/{dev}/device/serial").read().strip()
                            except OSError:
                                continue  # a partition of the machine's own disk
                        if dev.startswith(("7:", "vol")):
                            # A container that is being made has for a moment a copy of every mount of the machine, at the same paths.
                            copy = point.startswith("/var/lib/nca/")
                            now.setdefault(dev, set()).add("machine" if p == "/proc/1" else "copy " + ns if copy else ns)
            except OSError:
                continue
        flat = {d: sorted(v) for d, v in sorted(now.items())}
        if flat != last or began - said >= 1:
            out({"t": began, "before": before, "on": flat})
            last, said = flat, began
        before = began
        time.sleep(max(0, 0.05 - (time.time() - began)))


{"api": api, "logs": logs, "mounts": mounts}[sys.argv[1]]()
