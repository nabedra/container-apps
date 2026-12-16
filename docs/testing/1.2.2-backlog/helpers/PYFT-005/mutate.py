#!/usr/bin/env python3
"""Patches a COPY of the SDK's _transport.py for the PYFT-005 negative control: a pooled connection is taken
without the check that it is dead, and a call has one attempt (no new connection after a failure).
Usage: mutate.py <copy>/nabedra_container_apps/_transport.py   (the same two edits as in run.sh)."""

import sys

path = sys.argv[1]
text = open(path, encoding="utf-8").read()
for old, new in (
    ("            if conn.stale():\n                conn.close()\n                continue\n",
     "            if False:  # mutant: a dead connection is taken as it is\n                conn.close()\n                continue\n"),
    ("MAX_ATTEMPTS = 5\n", "MAX_ATTEMPTS = 1  # mutant: no second attempt on a new connection\n"),
):
    assert text.count(old) == 1, old
    text = text.replace(old, new)
open(path, "w", encoding="utf-8").write(text)
