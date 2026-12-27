#!/usr/bin/python3
"""Local nca command fixtures. Never print the invitation, even on failure."""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import sys

legacy = os.environ["CLI"] == "old"
parser = argparse.ArgumentParser(allow_abbrev=False)
parser.add_argument("command", choices=["join"])
parser.add_argument("--peer", required=legacy)
parser.add_argument("--token-stdin", action="store_true", required=True)
args = parser.parse_args()
raw = sys.stdin.buffer.read()
if hashlib.sha256(raw).hexdigest() != os.environ["EXPECTED"]:
    sys.exit(2)
peer = "127.0.0.1:7400"
if legacy:
    if args.peer != peer:
        sys.exit(3)
else:
    # Current clients can use an embedded address or an explicit peer.
    envelope = json.loads(base64.urlsafe_b64decode(raw.strip()[5:] + b"==="))
    if envelope["peers"] != [peer] or args.peer not in (None, peer):
        sys.exit(4)
if "NCA_JOIN_TOKEN" in os.environ:
    sys.exit(5)
with Path("cli.log").open("a") as log:
    print(json.dumps(sys.argv[1:]), file=log)
