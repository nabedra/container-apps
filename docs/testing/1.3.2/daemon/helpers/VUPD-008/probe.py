"""probe.py DIR TSV: writes and syncs 64 bytes in DIR four times a second, outside every container, and keeps when and how long.
It measures the runner's disk and judges nothing. A sync that hangs is one line with its whole length."""
import os
import sys
import time

disk = os.open(os.path.join(sys.argv[1], "probe"), os.O_RDWR | os.O_CREAT, 0o600)
with open(sys.argv[2], "w", buffering=1) as out:
    out.write("began\tseconds\n")
    while True:
        at, start = time.time(), time.monotonic()
        os.pwrite(disk, os.urandom(64), 0)
        os.fsync(disk)
        took = time.monotonic() - start
        out.write(f"{at:.3f}\t{took:.4f}\n")
        time.sleep(max(0, .25 - took))
