#!/usr/bin/env python3
"""Makes the negative control of PYCOR-039: a copy of the SDK whose ``Metric.to_dict`` leaves out ``max_age``.

    python3 mutant.py SRC_DIR DEST_DIR      (SRC_DIR = sdk/python/src; DEST_DIR must not exist)

The copy is made with ``shutil.copytree`` (links are followed, never a link to the product tree). The one patch, in
``specs.py`` of the copy only: the dictionary of a custom rule no longer has ``"max_age": <ms>``. The daemon then
fills its own default of 60 000 ms (``daemon/src/v2/validate/app.rs``).
"""

import shutil
import sys
from pathlib import Path


def main(src, dest):
    src_dir, dest_dir = Path(src), Path(dest)
    assert not dest_dir.exists(), dest
    shutil.copytree(src_dir, dest_dir, symlinks=False, ignore=shutil.ignore_patterns("__pycache__"))
    path = dest_dir / "nabedra_container_apps" / "specs.py"
    text = path.read_text(encoding="utf-8")
    old = '            "max_age": parse_duration_ms(self.max_age),\n'
    assert text.count(old) == 1, text.count(old)
    path.write_text(text.replace(old, ""), encoding="utf-8")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
