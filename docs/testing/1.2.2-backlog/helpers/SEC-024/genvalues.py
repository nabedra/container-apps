#!/usr/bin/env python3
"""Writes the two secret values to the file given as argument (mode 600, outside any repository):
db = base64 of 48 random bytes (64 characters, no padding) that holds both + and /;
db-pad = base64 of 47 random bytes (64 characters, one = of padding) that holds +.
Prints only lengths."""
import base64, json, os, sys
def draw(n, need):
    while True:
        v = base64.b64encode(os.urandom(n)).decode()
        if all(c in v for c in need):
            return v
v = {"db": draw(48, "+/"), "db-pad": draw(47, "+")}
fd = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f:
    json.dump(v, f)
print({k: len(x) for k, x in v.items()})
