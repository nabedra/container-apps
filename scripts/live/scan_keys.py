"""scan_keys.py NEEDLES JOURNAL: reads a tar stream on stdin and prints "LABEL PATH" for every file (and the journal
file) that holds one of the needles (hex strings in NEEDLES, a JSON list of [label, hex]). Exit 3 on a tar read error or
when the stream held no file at all (a scan of nothing is not a pass)."""

import json
import sys
import tarfile

needles = [(label, bytes.fromhex(h)) for label, h in json.load(open(sys.argv[1]))]
files = 0


def hits(name, data):
    for label, needle in needles:
        if needle and needle in data:
            print(label, name)


try:
    with tarfile.open(fileobj=sys.stdin.buffer, mode="r|") as tar:
        for member in tar:
            if member.isfile():
                files += 1
                hits(member.name, tar.extractfile(member).read())
except Exception as error:
    print("scan error", error, file=sys.stderr)
    sys.exit(3)
if files == 0:
    print("scan error: the archive held no file", file=sys.stderr)
    sys.exit(3)
hits("journal", open(sys.argv[2], "rb").read())
