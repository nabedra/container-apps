#!/usr/bin/env python3
"""Makes the negative control of PYCOR-018: a copy of the SDK whose ``apps.stop`` writes the whole spec it read earlier.

    python3 mutant.py SRC_DIR DEST_DIR      (SRC_DIR = sdk/python/src; DEST_DIR must not exist)

The copy is made with ``cp -rL`` semantics (``shutil.copytree`` with symlinks followed), never a link to the product
tree. The patch, in ``_apps.py`` and ``cluster.py`` of the copy only:

* ``AppCollection.get`` remembers the declaration it returned, per app id (what "client A read earlier" holds);
* ``Cluster`` gives its ``AppCollection`` a reference to itself;
* ``AppCollection.stop`` first deploys the remembered declaration (``cluster.deploy(declaration)``, the whole spec),
  then posts ``:stop`` as the product does.

So a client that read the app, saw another client change its env, and then stops it, puts the old env back.
"""

import shutil
import sys
from pathlib import Path


def replace_once(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert text.count(old) == 1, (path, old, text.count(old))
    path.write_text(text.replace(old, new), encoding="utf-8")


def main(src: str, dest: str) -> None:
    src_dir, dest_dir = Path(src), Path(dest)
    assert not dest_dir.exists(), dest
    shutil.copytree(src_dir, dest_dir, symlinks=False, ignore=shutil.ignore_patterns("__pycache__"))
    pkg = dest_dir / "nabedra_container_apps"
    apps = pkg / "_apps.py"
    replace_once(apps, '''        return spec_from_wire(self._transport, App, self._transport.request("GET", _path(app_id)), "App")
''', '''        declaration = spec_from_wire(self._transport, App, self._transport.request("GET", _path(app_id)), "App")
        self.__dict__.setdefault("_seen", {})[app_id] = declaration  # mutant: remember what was read
        return declaration
''')
    replace_once(apps, '''        """Stop all replicas while retaining the declaration and durable data."""
''', '''        """Stop all replicas while retaining the declaration and durable data."""
        earlier = self.__dict__.get("_seen", {}).get(app_id)  # mutant: write the whole spec read earlier
        if earlier is not None:
            self._cluster.deploy(earlier)
''')
    replace_once(pkg / "cluster.py", '''        self.apps = AppCollection(transport)
''', '''        self.apps = AppCollection(transport)
        self.apps._cluster = self  # mutant
''')


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
