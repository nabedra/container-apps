"""rec020-expect.py SEED: print the SHA-256 that rec020-pod.py's data for SEED must have (64 blocks of 1 MiB)."""

import hashlib
import sys

seed = sys.argv[1]
h = hashlib.sha256()
for i in range(64):
    h.update(hashlib.shake_256(("%s:%d" % (seed, i)).encode()).digest(1 << 20))
print(h.hexdigest())
