"""Open host device nodes as root. Join the cgroup in the first argument before, unless it is "-"."""
import errno
import json
import os
import sys

procs, *paths = sys.argv[1:]
if procs != "-":
    with open(procs, "w") as f:
        f.write("0")


def attempt(path):
    try:
        os.close(os.open(path, os.O_RDONLY | os.O_NONBLOCK))
        return "opened"
    except OSError as error:
        return errno.errorcode[error.errno]


print(json.dumps({path: attempt(path) for path in paths}))
