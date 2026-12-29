"""Run once per fixture engine. Retain its root and credentials only."""
import errno
import json
import os
import sys

request = json.load(sys.stdin)
os.chdir(request["root"])
os.chroot(".")
os.chdir("/")
os.setgroups(request["groups"])
os.setgid(request["gid"])
os.setuid(request["uid"])
assert os.geteuid() != 0


def probe(path, offset, marker):
    try:
        # Report any open of the peer or database, including a wrong marker.
        # Never read the contents of the database.
        with open(path, "rb", buffering=0) as f:
            if marker is None:
                return "accessible"
            return "match" if os.pread(f.fileno(), len(marker), offset) == marker.encode() else "wrong"
    except OSError as error:
        return errno.errorcode[error.errno]


print(json.dumps({label: probe(*args) for label, args in request["paths"].items()}))
