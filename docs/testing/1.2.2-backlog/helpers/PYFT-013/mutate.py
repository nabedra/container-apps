#!/usr/bin/env python3
"""Negative control of PYFT-013: patch a COPY of the SDK so that every attempt of a write makes a new Idempotency-Key.
python3 mutate.py DIR/nabedra_container_apps

In ``Transport._call`` (``_transport.py``) the product makes one key before the attempt loop and sends it on every attempt. The
copy makes a new key at the top of each attempt, so a retry after a lost answer is a different request for the daemon.
"""
import sys
from pathlib import Path

path = Path(sys.argv[1]) / "_transport.py"
text = path.read_text(encoding="utf-8")
anchor = (
    "            self._check_usable()\n"
    "            now = time.monotonic()\n"
    "            if now >= call_deadline:\n"
    "                break\n"
    "            deadline = min(now + self.timeout, call_deadline)\n"
)
assert text.count(anchor) == 1, "anchor not found exactly once"
patch = "            key = uuid.uuid4().hex if write is not None else None  # CONTROL: a new key for every attempt\n"
head, tail = anchor.split("            now = time.monotonic()\n", 1)
path.write_text(text.replace(anchor, head + patch + "            now = time.monotonic()\n" + tail), encoding="utf-8")
print("patched", path)
