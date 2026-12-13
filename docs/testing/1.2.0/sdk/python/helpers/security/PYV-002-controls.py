#!/usr/bin/env python3
"""Build the two PYV-002 negative-control variants as patched copies of the installed package.

    python3 PYV-002-controls.py INSTALLED_PACKAGE_DIR OUT_DIR

INSTALLED_PACKAGE_DIR is the `nabedra_container_apps` directory of the venv under test. Two copies
are written, `OUT_DIR/san/nabedra_container_apps` (host name and IP SAN verification disabled) and
`OUT_DIR/v3/nabedra_container_apps` (the first-call cluster identity and v3 compatibility check
skipped). They are test fixtures: put one of them first on PYTHONPATH of a client process. The unified
diff of each patch is printed and written to OUT_DIR/<name>.diff. Nothing here belongs to the product.
"""

import difflib
from pathlib import Path
import shutil
import sys

PATCHES = {
    "san": {
        "_key.py": (
            "    ctx.check_hostname = True\n",
            "    ctx.check_hostname = False  # CONTROL: name and SAN verification disabled\n",
        ),
    },
    "v3": {
        "_transport.py": (
            "    def _ensure_handshake(self, call_deadline: float) -> None:\n",
            "    def _ensure_handshake(self, call_deadline: float) -> None:\n"
            "        return  # CONTROL: no /v3/info, no cluster ID or API version check\n",
        ),
    },
}


def main(source, out):
    source, out = Path(source), Path(out)
    for name, edits in PATCHES.items():
        target = out / name / "nabedra_container_apps"
        if target.exists():
            shutil.rmtree(target)
        shutil.copytree(source, target, ignore=shutil.ignore_patterns("__pycache__"))
        diff = []
        for filename, (old, new) in edits.items():
            path = target / filename
            text = path.read_text()
            assert text.count(old) == 1, (name, filename, text.count(old))
            path.write_text(text.replace(old, new))
            diff += difflib.unified_diff(text.splitlines(True), path.read_text().splitlines(True),
                                         f"a/{filename}", f"b/{filename}")
        (out / f"{name}.diff").write_text("".join(diff))
        print(f"== {name}\n{''.join(diff)}")


if __name__ == "__main__":
    main(*sys.argv[1:3])
