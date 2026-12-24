#!/usr/bin/env python3
"""Every 5 s, for each machine container, pod and proxy of the cluster: the cgroup's CPU cap and
throttling counters and the listen-queue counters of its network namespace, with the host's load and
CPU pressure. Reads /sys and /proc only, so it starts no process in any container. Records, judges
nothing. Runs as root.

    probe.py TARGETS OUT      TARGETS: lines "machine name cgroup-directory"
"""
import json
import pathlib
import sys
import time

targets = [line.split() for line in open(sys.argv[1]) if len(line.split()) == 3]


def read(path):
    try:
        return pathlib.Path(path).read_text()
    except OSError:
        return ""


def first_pid(directory):
    """A process of this cgroup or of one below it."""
    for path in [pathlib.Path(directory, "cgroup.procs"), *pathlib.Path(directory).rglob("cgroup.procs")]:
        words = read(path).split()
        if words:
            return words[0]
    return None


def tcp_ext(pid):
    lines = [l.split() for l in read(f"/proc/{pid}/net/netstat").splitlines() if l.startswith("TcpExt:")]
    if len(lines) < 2:
        return {}
    values = dict(zip(lines[0][1:], lines[1][1:]))
    return {k: int(values[k]) for k in ("ListenOverflows", "ListenDrops", "TCPReqQFullDrop", "TCPTimeouts") if k in values}


with open(sys.argv[2], "a") as out:
    due = time.monotonic()
    while True:
        wall = round(time.time(), 3)
        load = read("/proc/loadavg").split()[:3]
        pressure = read("/proc/pressure/cpu").splitlines()
        out.write(json.dumps({"wall": wall, "host": True, "load": load, "cpu_pressure": pressure}) + "\n")
        for machine, name, directory in targets:
            stat = dict(l.split() for l in read(f"{directory}/cpu.stat").splitlines())
            entry = {"wall": wall, "machine": machine, "name": name, "cpu_max": read(f"{directory}/cpu.max").strip(),
                     **{k: int(v) for k, v in stat.items()
                        if k in ("usage_usec", "nr_periods", "nr_throttled", "throttled_usec")}}
            if not stat:
                entry["gone"] = True
            elif name.split("/")[0] == "web":
                pid = first_pid(directory)
                if pid:
                    entry["tcp"] = tcp_ext(pid)
            out.write(json.dumps(entry) + "\n")
        out.flush()
        due += 5
        time.sleep(max(0.0, due - time.monotonic()))
