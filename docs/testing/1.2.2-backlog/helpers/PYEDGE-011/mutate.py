#!/usr/bin/env python3
"""Negative control of PYEDGE-011: patch a COPY of the SDK so that a stream reads the whole body before it splits it into lines.

    python3 mutate.py DEST_DIR      # DEST_DIR is made by this script: a copy (cp -rL semantics) of sdk/python/src, patched

In ``Stream.__next__`` (``_transport.py``) the one read step ``data = self._reader.read(deadline)`` returns the next piece of the body; the copy
reads pieces until the body ends and joins them, so the first record is yielded only after the last byte arrived and the memory is the size of
the body (and its join). The checks on the line length (``MAX_LINE``) are left as they are: they now run after the body is in memory.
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
old = "                    data = self._reader.read(deadline)\n"
new = ('                    data = b"".join(iter(lambda: self._reader.read(None if self._idle is None else time.monotonic() + self._idle), b""))'
       "  # CONTROL: the whole body first\n")
assert text.count(old) == 1, text.count(old)
path.write_text(text.replace(old, new), encoding="utf-8")
print("patched", path)
