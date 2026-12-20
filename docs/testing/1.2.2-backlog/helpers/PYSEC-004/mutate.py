#!/usr/bin/env python3
"""PYSEC-004 negative control: patch a COPY of the SDK so that a TransportError carries the request head it failed to deliver.

    python3 mutate.py SITE_PACKAGES_DIR [head|head-unmasked]
        (the directory that holds the copy of nabedra_container_apps; never the product tree)

The ``TransportError`` raised when no answer arrived after all attempts puts the request head (request line,
``Authorization: Bearer <key>``, the other headers: ``Transport._head`` called again with the call's own arguments) in its
message. Nothing is stored: the head exists only in that message.

Mode ``head`` (control A, the record's own control, the first attempt's mutant) changes that one line.
Mode ``head-unmasked`` (control B, second attempt) also makes ``Transport.mask_error`` return a ``TransportError`` as it is,
a build in which no mask touches a ``TransportError``: the head then leaves the SDK as the mutant wrote it, as it did before
every error leaving a ``Cluster`` or a collection passed through the mask.
"""
import sys
from pathlib import Path

mode = sys.argv[2] if len(sys.argv) > 2 else "head"
assert mode in ("head", "head-unmasked"), mode
path = Path(sys.argv[1]) / "nabedra_container_apps" / "_transport.py"
text = path.read_text(encoding="utf-8")


def swap(old: str, new: str) -> None:
    global text
    assert text.count(old) == 1, (text.count(old), old)
    text = text.replace(old, new)


swap('f"{method} {path}: no answer from {self.endpoint} after {count} attempt(s): {last_detail}",',
     'f"{method} {path}: no answer from {self.endpoint} after {count} attempt(s): {last_detail} | request head: '
     '{self._head(method, target, payload, key, if_match, stream).decode(\'latin-1\')}",  # mutant')
if mode == "head-unmasked":
    swap('        message = self.mask(error.message, redact)\n',
         '        if isinstance(error, TransportError):  # mutant\n            return error\n        message = self.mask(error.message, redact)\n')
path.write_text(text, encoding="utf-8")
