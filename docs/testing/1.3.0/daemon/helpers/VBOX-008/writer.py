"""Run in the guest. The entire observation file is allocated before the first tick."""
import hashlib
import os
import time

if LABEL == "old1":
    with open("/original", "wb") as file:
        file.write(os.urandom(65536))
        file.flush()
        os.fsync(file.fileno())
    with open("/ticks", "wb") as file:
        file.write(bytes(32 * 2048))
        file.flush()
        os.fsync(file.fileno())
    os.sync()
with open("/ticks", "r+b", buffering=0) as file:
    count = len(file.read().rstrip(b"\0")) // 32
    file.seek(count * 32)
    start = time.monotonic()
    for i in range(2048 - count):
        time.sleep(max(0, start + i - time.monotonic()))
        line = f"{count+i+1:06} {time.time_ns():019} {LABEL}\n".encode()
        assert len(line) == file.write(line) == 32
        os.fsync(file.fileno())
