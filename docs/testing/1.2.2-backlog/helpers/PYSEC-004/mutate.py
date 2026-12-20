#!/usr/bin/env python3
"""PYSEC-004 negative control: patch a COPY of the SDK so that a TransportError carries the request head it failed to deliver.

    python3 mutate.py SITE_PACKAGES_DIR      (the directory that holds the copy of nabedra_container_apps; never the product tree)

``Transport._head`` keeps the head it builds (request line, ``Authorization: Bearer <key>``, the other headers) and the
``TransportError`` raised when no answer arrived after all attempts puts it in its message.
"""
import sys
from pathlib import Path

path = Path(sys.argv[1]) / "nabedra_container_apps" / "_transport.py"
text = path.read_text(encoding="utf-8")


def swap(old: str, new: str) -> None:
    global text
    assert text.count(old) == 1, (text.count(old), old)
    text = text.replace(old, new)


swap('        return ("\\r\\n".join(lines) + "\\r\\n\\r\\n").encode("latin-1")\n',
     '        self._mutant_head = "\\r\\n".join(lines)  # mutant: keeps the request head\n'
     '        return ("\\r\\n".join(lines) + "\\r\\n\\r\\n").encode("latin-1")\n')
swap('f"{method} {path}: no answer from {self.endpoint} after {count} attempt(s): {last_detail}",',
     'f"{method} {path}: no answer from {self.endpoint} after {count} attempt(s): {last_detail} | request head: {getattr(self, \'_mutant_head\', \'\')}",  # mutant')
path.write_text(text, encoding="utf-8")
