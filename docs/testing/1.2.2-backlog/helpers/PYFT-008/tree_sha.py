"""sha256 over the relative names and bytes of all *.py of a package directory, in sorted order: python3 tree_sha.py DIR"""
import hashlib
import sys
from pathlib import Path

root = Path(sys.argv[1])
h = hashlib.sha256()
for p in sorted(root.rglob("*.py")):
    h.update(str(p.relative_to(root)).encode())
    h.update(p.read_bytes())
print(h.hexdigest())
