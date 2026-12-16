#!/usr/bin/env python3
"""Searches the memory of one process (every readable mapping, /proc/PID/mem) for needles.

    memscan.py PID        needles on stdin as JSON {name: base64}; answers JSON {"found": {name: count}, "bytes": n, "regions": r}

Run as root on the host that runs the process. A needle is counted once per position. Needles never leave this process:
they come in on stdin and only their names go out.
"""
import base64
import json
import re
import sys

pid = int(sys.argv[1])
needles = {k: base64.b64decode(v) for k, v in json.load(sys.stdin).items()}
overlap = max(len(n) for n in needles.values()) - 1
CHUNK = 32 << 20
found = {}
seen = set()
total = regions = 0
with open(f"/proc/{pid}/maps") as maps, open(f"/proc/{pid}/mem", "rb", 0) as mem:
    for line in maps:
        m = re.match(r"([0-9a-f]+)-([0-9a-f]+) (\S+) ", line)
        if not m or "r" not in m.group(3):
            continue
        if line.rstrip().endswith(("[vvar]", "[vsyscall]", "[vdso]")):
            continue
        start, end = int(m.group(1), 16), int(m.group(2), 16)
        pos = start
        tail = b""
        regions += 1
        while pos < end:
            n = min(CHUNK, end - pos)
            try:
                mem.seek(pos)
                data = mem.read(n)
            except (OSError, ValueError, OverflowError):
                break
            if not data:
                break
            total += len(data)
            buf = tail + data
            base = pos - len(tail)
            for name, nd in needles.items():
                i = buf.find(nd)
                while i >= 0:
                    key = (name, base + i)
                    if key not in seen:
                        seen.add(key)
                        found[name] = found.get(name, 0) + 1
                    i = buf.find(nd, i + 1)
            tail = buf[-overlap:] if overlap > 0 else b""
            pos += len(data)
print(json.dumps({"found": found, "bytes": total, "regions": regions}))
