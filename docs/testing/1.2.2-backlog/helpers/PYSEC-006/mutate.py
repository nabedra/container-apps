#!/usr/bin/env python3
"""PYSEC-006 negative control: patch a COPY of the SDK so that the transport keeps the last request body.

    python3 mutate.py SRC_COPY_DIR        (SRC_COPY_DIR holds a copy of sdk/python/src made with cp -rL; never the product tree)

``Transport.exchange`` stores every non-empty request body in ``self._last_body``. A body of ``secrets.set`` is
``{"value": "<the value>"}``, so the value stays on the transport, one attribute below the Cluster.
"""
import sys
from pathlib import Path

path = Path(sys.argv[1]) / "nabedra_container_apps" / "_transport.py"
text = path.read_text(encoding="utf-8")
old = "        payload = self._encode_body(body)\n"
new = old + "        if payload is not None:\n            self._last_body = payload  # mutant: keeps the last request body on the transport\n"
assert text.count(old) == 1, text.count(old)
path.write_text(text.replace(old, new), encoding="utf-8")
