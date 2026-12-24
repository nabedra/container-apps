"""Rewrites what keys.bt saw, in place, as the lines the search.py of 1.2.4 reads: for each key a `set` of
that link and the key as base64. An all-zero key removes one and is left out."""
import base64
import struct
import sys

path = sys.argv[1]
out, number = [], 0
for line in open(path, errors="replace"):
    f = line.split()
    if len(f) == 7 and f[0] == "K":
        key = struct.pack("<4Q", *map(int, f[3:]))
        if any(key):
            number += 1
            out += [f"E {number} set {f[2]}", f"R {number} {base64.b64encode(key).decode()}"]
    else:
        out.append(line.rstrip("\n"))
open(path, "w").write("\n".join(out) + "\n")
