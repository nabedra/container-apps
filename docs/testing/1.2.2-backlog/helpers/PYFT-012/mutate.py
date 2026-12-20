#!/usr/bin/env python3
"""The negative control of PYFT-012: patches a COPY of the SDK (python mutate.py COPY_SRC ORIGINAL_SRC) so that
``Cluster.close()`` also sends ``apps.stop`` for every app this Cluster deployed. Prints the diff against the original."""

import difflib
import sys
from pathlib import Path

copy, original = Path(sys.argv[1]), Path(sys.argv[2])
path = copy / "nabedra_container_apps" / "cluster.py"
text = path.read_text()
before = (original / "nabedra_container_apps" / "cluster.py").read_text()
assert text == before, "the copy is not the original"

EDITS = [
    ("        self._transport = Transport(endpoint, key, seconds)\n",
     "        self._transport = Transport(endpoint, key, seconds)\n        self._deployed: list[str] = []\n"),
    ('        if not resources:\n            raise invalid("resources", "pass at least one resource")\n        if isinstance(resources[0], Preview):',
     '        if not resources:\n            raise invalid("resources", "pass at least one resource")\n'
     "        for _resource in resources:\n"
     "            if isinstance(_resource, App) and _resource.id not in self._deployed:\n"
     "                self._deployed.append(_resource.id)\n"
     "        if isinstance(resources[0], Preview):"),
    ("        Rollouts in the cluster continue.\"\"\"\n        self._transport.close()\n",
     "        Rollouts in the cluster continue.\"\"\"\n"
     "        for app_id in list(self._deployed):\n"
     "            try:\n"
     "                self.apps.stop(app_id)\n"
     "            except Exception:\n"
     "                pass\n"
     "        self._transport.close()\n"),
]
for old, new in EDITS:
    assert text.count(old) == 1, old
    text = text.replace(old, new)
path.write_text(text)
sys.stdout.writelines(difflib.unified_diff(before.splitlines(True), text.splitlines(True), "cluster.py (original)", "cluster.py (mutant)"))
