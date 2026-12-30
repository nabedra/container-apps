"""Try again and again to open device nodes as one user in one root, or watch them as root.

The first line on stdin is the request. The next one ends the loop and names the times to count apart, in seconds
of the system's monotonic clock. The answer is one line of JSON.
"""
from collections import Counter
import errno
import json
import os
import select
import sys
import time

stdin = open(0, "rb", buffering=0)
request = json.loads(stdin.readline())
clock = time.monotonic


def rounds():
    while not select.select([stdin], [], [], 0)[0]:
        yield clock()


def attempt(path):
    try:
        os.close(os.open(path, os.O_RDONLY | os.O_NONBLOCK))
        return "opened"
    except OSError as error:
        return errno.errorcode[error.errno]


def look(path):
    try:
        st = os.stat(path)
        return [oct(st.st_mode & 0o777), st.st_uid]
    except FileNotFoundError:
        return None


def witness(paths):
    """Every state of the paths, with the first and the last time it was seen."""
    states = []
    for now in rounds():
        state = [look(path) for path in paths]
        if states and states[-1][2] == state:
            states[-1][1] = now
        else:
            states.append([now, now, state])
    stdin.readline()
    return states


def user():
    os.chdir(request["root"])
    os.chroot(".")
    os.chdir("/")
    os.setgroups(request["groups"])
    os.setgid(request["gid"])
    os.setuid(request["uid"])
    assert os.geteuid() != 0
    print("ready", flush=True)
    seen, same = [], {}
    for start in rounds():
        got = {path: attempt(path) for path in request["paths"]}
        # The service's process list is public. The way through a process to its root must not be.
        try:
            with open(request["processes"]) as f:
                pids = f.read().split()
        except OSError:
            pids = []
        for pid in pids:
            got["through its process"] = attempt(f"/proc/{pid}/root/dev/kvm")
        if request["list"]:
            got["/dev lists"] = " ".join(sorted(os.listdir("/dev")))
        key = json.dumps(got)
        seen.append((start, clock(), same.setdefault(key, got)))
    times = json.loads(stdin.readline())

    def count(some):
        table = {}
        for got in some:
            for path, result in got.items():
                table.setdefault(path, Counter())[result] += 1
        return dict(rounds=len(some), results=table)

    return dict(all=count([got for *_, got in seen]),
                inside=count([got for start, end, got in seen if any(a <= start and end <= b for a, b in times)]))


if "witness" in request:
    print("ready", flush=True)
    answer = witness(request["witness"])
else:
    answer = user()
print(json.dumps(answer), flush=True)
