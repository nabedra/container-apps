#!/usr/bin/env python3
"""PYFT-007 negative control: patch a COPY of the SDK source (made with ``cp -rL`` by ``run.sh``) so that it ignores ``timeout``.

    python3 mutate.py COPY/src

Two lines of the copy change: ``timeout_seconds`` (used by ``Deployment.wait_ready`` and ``jobs.runs.wait``) always returns ``None`` (no
deadline), and ``machines.drain`` sends no deadline to the daemon and keeps none itself. The product tree is never touched. Prints the tree
sha256 (relative names and bytes of every ``*.py``) of the copy.
"""
import hashlib
import os
import sys

EDITS = (
    ("nabedra_container_apps/_common.py",
     '    return parse_timeout(value, path=path)\n\n\ndef timestamp_ms',
     '    return None  # mutant: the timeout is ignored\n\n\ndef timestamp_ms'),
    ("nabedra_container_apps/_machines.py",
     '        timeout_ms = None if timeout is None else duration_ms(timeout, "timeout")\n',
     '        timeout_ms = None  # mutant: the timeout is ignored\n'),
)


def tree_sha(root: str) -> str:
    digest = hashlib.sha256()
    for base, dirs, files in sorted(os.walk(root)):
        dirs[:] = sorted(d for d in dirs if d != "__pycache__")
        for name in sorted(files):
            if name.endswith(".py"):
                path = os.path.join(base, name)
                digest.update(os.path.relpath(path, root).encode())
                digest.update(open(path, "rb").read())
    return digest.hexdigest()


def main() -> int:
    root = sys.argv[1]
    for rel, old, new in EDITS:
        path = os.path.join(root, rel)
        text = open(path, encoding="utf-8").read()
        assert text.count(old) == 1, (rel, text.count(old))
        open(path, "w", encoding="utf-8").write(text.replace(old, new))
    print(tree_sha(root))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
