#!/usr/bin/env python3
"""Negative control of PYFT-001: patch a COPY of the SDK so that the client stays disconnected after the first failure.
python3 mutate.py DIR/nabedra_container_apps

In ``Transport._call`` (``_transport.py``), once any attempt of any call has failed (no complete answer, 503 or 504),
the transport remembers it, and every later attempt, of the same call and of every later call, raises
``TransportError`` without opening a connection. The copy never reconnects.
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
patch = (
    "            if outcomes:  # CONTROL: the first failed attempt disconnects the client for good\n"
    "                self._down = True\n"
    '            if getattr(self, "_down", False):  # CONTROL\n'
    '                raise TransportError("CONTROL: disconnected after an earlier failure")\n'
)
path.write_text(text.replace(anchor, anchor.split("            now = ")[0] + patch + "            now = " + anchor.split("            now = ")[1]), encoding="utf-8")
print("patched", path)
