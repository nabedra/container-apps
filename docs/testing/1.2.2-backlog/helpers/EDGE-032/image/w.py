"""Waits for /tmp/go, writes the EDGE-032 bytes to stdout with os.write (no buffering, no newline translation),
reports the sha256 and length of what it wrote on stderr, then waits."""
import hashlib
import os
import sys
import time

import gen

while not os.path.exists("/tmp/go"):
    time.sleep(0.2)
data = gen.written()
view = memoryview(data)
done = 0
while done < len(view):
    done += os.write(1, view[done:done + 1024 * 1024])
sys.stderr.write("WROTE %s %d\n" % (hashlib.sha256(data).hexdigest(), len(data)))
sys.stderr.flush()
time.sleep(3600)
