#!/usr/bin/env python3
"""Negative control of PYEDGE-011: patch a COPY of the SDK so that a stream reads the whole body before it splits it into lines.

    python3 mutate.py DEST_DIR      # DEST_DIR is made by this script: a copy (cp -rL semantics) of sdk/python/src, patched

In ``Stream.__next__`` (``_transport.py``) the one read step ``more = self._reader.read_into(pending, deadline)`` appends what has arrived of
the body to ``pending`` (from 1.2.2 at ``2b0f1eaa``; the first attempt patched ``data = self._reader.read(deadline)``, a step that no longer
exists); the copy repeats that step until the body ends, so the first record is yielded only after the last byte arrived and the memory is the
size of the body (and its decoded text). The checks on the line length (``MAX_LINE``) are left as they are: they now run after the body is
in memory.
The product tree is never touched: the copy is made with shutil.copytree (symlinks followed), and the patch is applied to the copy only.
"""
import shutil
import sys
from pathlib import Path

root = Path(__file__).resolve().parents[5]
src = root / "sdk" / "python" / "src"
dest = Path(sys.argv[1]).resolve()
assert dest != src and not str(dest).startswith(str(src)), "the copy must be outside the product tree"
if dest.exists():
    shutil.rmtree(dest)
shutil.copytree(src, dest, symlinks=False, ignore=shutil.ignore_patterns("__pycache__"))
path = dest / "nabedra_container_apps" / "_transport.py"
text = path.read_text(encoding="utf-8")
old = "                    more = self._reader.read_into(pending, deadline)\n"
new = ("                    more = True  # CONTROL: the whole body first\n"
       "                    while more:\n"
       "                        more = self._reader.read_into(pending, None if self._idle is None else time.monotonic() + self._idle)\n")
assert text.count(old) == 1, text.count(old)
path.write_text(text.replace(old, new), encoding="utf-8")
print("patched", path)
