#!/usr/bin/env python3
"""Negative control for PYEDGE-001: patch a COPY of the SDK source so that the client reconnects lazily after close().

    python3 mutate.py COPY_SRC ORIGINAL_SRC     prints the unified diff of the edit

`_transport.py`, `Transport.close`: after it has closed the idle connections and the streams, the closed flag is cleared
again. The client then closes what it holds, but the next call (and the next reconnect of a Watch) opens a new
connection. The edit must match exactly once. The original source is only read, to print the diff.
"""
import difflib
import os
import sys

copy, original = sys.argv[1], sys.argv[2]
EDITS = [
    ("nabedra_container_apps/_transport.py",
     "        for conn in idle:\n            conn.close()\n        for stream in streams:\n            stream.close()\n\n    def _check_usable",
     "        for conn in idle:\n            conn.close()\n        for stream in streams:\n            stream.close()\n"
     "        self._closed_event.clear()  # MUTANT: usable again, reconnects lazily\n\n    def _check_usable"),
]
for rel, old, new in EDITS:
    path = os.path.join(copy, rel)
    text = open(path).read()
    if text.count(old) != 1:
        sys.exit(f"{rel}: the text to replace occurs {text.count(old)} times")
    open(path, "w").write(text.replace(old, new))
    before = open(os.path.join(original, rel)).read().splitlines(keepends=True)
    after = open(path).read().splitlines(keepends=True)
    sys.stdout.writelines(difflib.unified_diff(before, after, f"a/{rel}", f"b/{rel}", n=3))
