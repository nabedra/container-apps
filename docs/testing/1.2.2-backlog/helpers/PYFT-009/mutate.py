#!/usr/bin/env python3
"""PYFT-009 negative control: patch a COPY of the SDK (never the product tree).

    python3 mutate.py SRC_DIR M1|M2

M1: a reconnect asks for the cursor the watch started with (the original cursor C) instead of the cursor of the last event it
    yielded. The SDK's own drop of an id it has already yielded stays.
M2: M1, and the drop of an id that was already yielded is gone: the failure the record names, repeated events.
SRC_DIR is a copy made with cp -rL; the script refuses a path that is a symlink or holds symlinks.
"""
import sys
from pathlib import Path

root, variant = Path(sys.argv[1]), sys.argv[2]
assert variant in ("M1", "M2")
events = root / "nabedra_container_apps" / "events.py"
assert not root.is_symlink() and not events.is_symlink() and not any(p.is_symlink() for p in root.rglob("*")), "refusing symlinks"
text = events.read_text(encoding="utf-8")


def once(old, new):
    global text
    assert text.count(old) == 1, f"patch point not found once: {old[:40]!r}"
    text = text.replace(old, new)


once("        self._last: int | None = cursor\n", "        self._last: int | None = cursor\n        self._first: int | None = cursor  # MUTANT: the cursor the watch started with\n")
once('            query.append(("cursor", self._last))', '            query.append(("cursor", self._first if self._first is not None else self._last))  # MUTANT')
if variant == "M2":
    once("if self._last is not None and event_or_error.id <= self._last:", "if False:  # MUTANT: no drop of an id already yielded")
events.write_text(text, encoding="utf-8")
print(f"patched {events} as {variant}")
