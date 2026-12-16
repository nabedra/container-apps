#!/usr/bin/env python3
"""Runs inside a machine container. Polls a directory about 3000 times a second and writes one JSON
line to OUT for the first sight of every name and for every change of its mode, size or inode.
Stops on SIGTERM or SIGINT. A second, independent view next to strace: it sees the mode the file has
in the file system, not the mode the program asked for, but it can miss a file that lives for less
than a poll.

    sampler.py DIR OUT
"""
import json
import os
import signal
import sys
import time

d, out = sys.argv[1], sys.argv[2]
stop = False


def _stop(*_):
    global stop
    stop = True


signal.signal(signal.SIGTERM, _stop)
signal.signal(signal.SIGINT, _stop)
seen = {}
t0 = time.time()
with open(out, "w") as f:
    f.write(json.dumps({"start": t0, "dir": d}) + "\n")
    f.flush()
    polls = 0
    while not stop:
        polls += 1
        try:
            with os.scandir(d) as it:
                for e in it:
                    try:
                        st = e.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    sig = (st.st_mode & 0o7777, st.st_size, st.st_ino)
                    if seen.get(e.name) != sig:
                        seen[e.name] = sig
                        f.write(json.dumps({"t": round(time.time() - t0, 4), "name": e.name,
                                            "mode": oct(sig[0]), "size": sig[1], "ino": sig[2]}) + "\n")
                        f.flush()
        except FileNotFoundError:
            pass
        time.sleep(0.0002)
    f.write(json.dumps({"end": time.time(), "polls": polls}) + "\n")
