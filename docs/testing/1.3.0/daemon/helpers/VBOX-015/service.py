"""Runs inside the guest, accepting exactly one connection."""

import hashlib
import json
import os
from pathlib import Path
import socket
import threading


Gi = 1 << 30
original = Path("/fixture/original")
extra = Path("/fixture/extended")
marker = os.urandom(32)
tail = os.urandom(4096)
offset = 20 * Gi + 4096
written = None


def grow():
    global written
    try:
        with extra.open("xb") as file:
            # A sparse seek would also work on the old volume. Reserve every block.
            os.posix_fallocate(file.fileno(), 0, offset + len(tail))
            file.seek(offset)
            file.write(tail)
            file.flush()
            os.fsync(file.fileno())
        written = extra.stat().st_blocks * 512
    except OSError as exc:
        written = -exc.errno


def sample(seq):
    root = os.statvfs("/")
    capacity = root.f_blocks * root.f_frsize
    result = dict(seq=seq, pid=os.getpid(), marker=hashlib.sha256(marker).hexdigest(),
                  boot=Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                  online=Path("/sys/devices/system/cpu/online").read_text().strip(),
                  memory_kib=int(Path("/proc/meminfo").read_text().split()[1]),
                  disk=int(Path("/sys/class/block/vda/size").read_text()) * 512,
                  fs=capacity, reserved=written)
    if seq in ("before", "after", "refused"):
        result.update(size=original.stat().st_size,
                      sha256=hashlib.sha256(original.read_bytes()).hexdigest())
    if written and written > 0:
        with extra.open("rb") as file:
            file.seek(offset)
            result.update(offset=offset, readback=file.read() == tail)
    return result


with original.open("xb") as file:
    file.write(os.urandom(16 << 20))
    file.flush()
    os.fsync(file.fileno())
    with socket.create_server(("127.0.0.1", 8090)) as server:
        print("ready", flush=True)
        client, _ = server.accept()
    with client, client.makefile("rb") as stream:
        started = False
        for line in stream:
            reply = sample(line.decode().strip())
            if not started and reply["fs"] > 20 * Gi + 8192:
                started = True
                threading.Thread(target=grow).start()
            client.sendall(json.dumps(reply).encode() + b"\n")
