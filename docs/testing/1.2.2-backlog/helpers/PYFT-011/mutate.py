#!/usr/bin/env python3
"""Negative control of PYFT-011: patch a COPY of the SDK so that the error raised when the budget runs out is the
last error seen. python3 mutate.py DIR/nabedra_container_apps

In ``Transport._call`` (``_transport.py``), where the retries have run out, the product decides the class from
all the attempts. The copy raises the error of the last attempt first: when the last attempt was answered
``unavailable``, that ``UnavailableError`` is raised, whatever the attempts before it were.
"""
import sys
from pathlib import Path

path = Path(sys.argv[1]) / "_transport.py"
text = path.read_text(encoding="utf-8")
anchor = '        if all(outcome == "unavailable" for outcome in outcomes) and last_error is not None:\n'
assert text.count(anchor) == 1, "anchor not found exactly once"
patch = (
    '        if outcomes[-1] == "unavailable" and last_error is not None:  # CONTROL: the last error seen decides\n'
    "            raise _exhausted(last_error)\n"
)
path.write_text(text.replace(anchor, patch + anchor), encoding="utf-8")
print("patched", path)
