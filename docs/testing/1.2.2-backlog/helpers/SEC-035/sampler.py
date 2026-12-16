#!/usr/bin/env python3
"""Runs inside a machine container. Polls lstat() of the given paths as fast as it can (about 5,000 times
a second) and writes one JSON line to OUT whenever a path appears, disappears or changes mode, owner,
group, inode or type. Times are epoch seconds (time.time()), the same clock as `strace -ttt`.
A second, independent view next to strace and inotify: it sees the mode the file really has, but it can
miss something that lives for less than one poll.

    sampler.py OUT PATH [PATH...]
"""
import json
import os
import signal
import stat
import sys
import time

out, paths = sys.argv[1], sys.argv[2:]
stop = False


def _stop(*_):
    global stop
    stop = True


signal.signal(signal.SIGTERM, _stop)
signal.signal(signal.SIGINT, _stop)
last = {}
with open(out, "w") as f:
    f.write(json.dumps({"start": time.time(), "paths": paths}) + "\n")
    f.flush()
    polls = 0
    while not stop:
        polls += 1
        for p in paths:
            try:
                st = os.lstat(p)
                sig = {"mode": oct(st.st_mode & 0o7777), "type": stat.filemode(st.st_mode)[0], "uid": st.st_uid,
                       "gid": st.st_gid, "ino": st.st_ino}
            except FileNotFoundError:
                sig = {"absent": True}
            except OSError as e:
                sig = {"error": str(e)}
            if last.get(p) != sig:
                last[p] = sig
                f.write(json.dumps({"t": round(time.time(), 6), "path": p, **sig}) + "\n")
                f.flush()
        time.sleep(0.0001)
    f.write(json.dumps({"end": time.time(), "polls": polls}) + "\n")
