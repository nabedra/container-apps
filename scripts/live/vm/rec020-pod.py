"""The pod of REC-020: writes 64 MiB of seeded random data into /data once, with fsync, plus its SHA-256.

The seed is "<hostname>:<nonce>" (the hostname is the slot's instance name, `main-0`; the nonce is
random and made on the first write). Block i of 64 is shake_256("<seed>:<i>") of 1 MiB, so the harness
can compute the expected SHA-256 from the seed alone, in another process. The marker that the data is
complete is data.sha, written last. A pod that finds data.sha leaves the volume alone: a volume that was
recreated empty makes the pod write new data with a new nonce, which the harness sees as a different
digest, a different inode and a different seed.
"""

import hashlib
import os
import socket

D = "/data"
BLOCK = 1 << 20
BLOCKS = 64


def fsync_path(path, flags=os.O_RDONLY):
    fd = os.open(path, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


if not os.path.exists(D + "/data.sha"):
    seed = "%s:%s" % (socket.gethostname(), os.urandom(8).hex())
    with open(D + "/data.seed", "w") as f:
        f.write(seed + "\n")
        f.flush()
        os.fsync(f.fileno())
    h = hashlib.sha256()
    with open(D + "/data.bin", "wb") as f:
        for i in range(BLOCKS):
            blk = hashlib.shake_256(("%s:%d" % (seed, i)).encode()).digest(BLOCK)
            h.update(blk)
            f.write(blk)
        f.flush()
        os.fsync(f.fileno())
    with open(D + "/data.sha", "w") as f:
        f.write("%s  data.bin\n" % h.hexdigest())
        f.flush()
        os.fsync(f.fileno())
    fsync_path(D)
os.makedirs("/www", exist_ok=True)
with open("/www/index.html", "w") as f:
    f.write("ok\n")
os.execvp("python3", ["python3", "-m", "http.server", "8080", "--directory", "/www"])
