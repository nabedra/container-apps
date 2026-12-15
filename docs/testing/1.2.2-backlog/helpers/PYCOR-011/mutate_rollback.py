#!/usr/bin/env python3
"""Negative control for PYCOR-011: patch a COPY of the package (never the clone) so that
``apps.rollback`` returns the requested revision instead of the answer's.

    python3 mutate_rollback.py <copy of nabedra_container_apps>
"""
import sys
from pathlib import Path

target = Path(sys.argv[1]) / "_apps.py"
text = target.read_text(encoding="utf-8")
old = '''            if_match=if_version,
        )
        return written_result(lambda: Deployment._from_wire(data, self._transport))
'''
new = '''            if_match=if_version,
        )
        data = {**data, "revision": revision}
        return written_result(lambda: Deployment._from_wire(data, self._transport))
'''
if text.count(old) != 1:
    sys.exit(f"anchor found {text.count(old)} times in {target}")
target.write_text(text.replace(old, new), encoding="utf-8")
print(f"patched {target}")
