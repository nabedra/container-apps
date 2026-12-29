"""Inside the disposable guest. Look for digest-confirmed clear and Basic forms."""
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import sys
import time

patterns = json.loads(Path("/fixture/patterns").read_text())


def matches(data):
    count = 0
    for prefix, size, digest in patterns:
        prefix = prefix.encode()
        offset = data.find(prefix)
        while offset >= 0:
            count += sha256(data[offset:offset + size]).hexdigest() == digest
            offset = data.find(prefix, offset + 1)
    return count


def search(file, size):
    total = hits = 0
    tail = b""
    while total < size:
        chunk = file.read(min(size - total, 1 << 20))
        if not chunk:
            break
        total += len(chunk)
        data = tail + chunk
        hits += matches(data) - matches(tail)
        tail = data[-max(row[1] for row in patterns):]
    return total, hits


def memory():
    regions = total = hits = 0
    with open("/proc/self/mem", "rb", buffering=0) as ram:
        for line in Path("/proc/self/maps").read_text().splitlines():
            span, flags, *_ = line.split()
            if "r" not in flags or "[vvar" in line or "[vsyscall]" in line:
                continue
            start, end = [int(x, 16) for x in span.split("-")]
            ram.seek(start)
            size, count = search(ram, end - start)
            assert size == end - start
            regions += 1
            total += size
            hits += count
    return regions, total, hits


def files():
    def failed(exc):
        raise exc

    number = total = hits = 0
    for folder, dirs, names in os.walk("/", onerror=failed):
        if folder == "/":
            dirs[:] = [d for d in dirs if d not in ("dev", "proc", "sys")]
        for name in names:
            path = Path(folder, name)
            meta = path.lstat()
            if stat.S_ISREG(meta.st_mode):
                with path.open("rb") as file:
                    size, count = search(file, meta.st_size)
                number += 1
                hits += count
                total += size
    return number, total, hits


if __name__ == "__main__":
    env = [len(os.environb), sum(matches(k + b"=" + v) for k, v in os.environb.items())]
    if sys.argv[1] == "control":
        print(json.dumps(env))
    else:
        phase = sys.argv[1]
        Path("/fixture/request-" + phase).touch()
        result = Path("/fixture/counts-" + phase)
        deadline = time.monotonic() + 30
        while not result.exists():
            if time.monotonic() > deadline:
                raise TimeoutError()
            time.sleep(.1)
        print(json.dumps([env, files(), json.loads(result.read_text())]))
