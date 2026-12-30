"""Inside the disposable guest. Look for digest-confirmed clear and Basic forms.

Each search also looks for a second value that is known to be there, so that zero matches of the
first one mean something. Counts are [restricted secret, known value]."""
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import sys
import time

patterns = json.loads(Path("/fixture/patterns").read_text())


def matches(data):
    counts = []
    for group in patterns:
        count = 0
        for prefix, size, digest in group:
            prefix = prefix.encode()
            offset = data.find(prefix)
            while offset >= 0:
                count += sha256(data[offset:offset + size]).hexdigest() == digest
                offset = data.find(prefix, offset + 1)
        counts.append(count)
    return counts


def add(total, more, sign=1):
    return [a + sign * b for a, b in zip(total, more)]


def search(file, size):
    total, hits = 0, [0, 0]
    tail = b""
    while total < size:
        chunk = file.read(min(size - total, 1 << 20))
        if not chunk:
            break
        total += len(chunk)
        data = tail + chunk
        hits = add(add(hits, matches(data)), matches(tail), -1)
        tail = data[-max(row[1] for group in patterns for row in group):]
    return total, hits


def memory(pid="self"):
    """Every readable region of one process."""
    regions = total = skipped = 0
    hits = [0, 0]
    with open(f"/proc/{pid}/mem", "rb", buffering=0) as ram:
        for line in Path(f"/proc/{pid}/maps").read_text().splitlines():
            span, flags, *_ = line.split()
            if "r" not in flags or "[vvar" in line or "[vsyscall]" in line:
                continue
            start, end = [int(x, 16) for x in span.split("-")]
            ram.seek(start)
            try:
                size, count = search(ram, end - start)
            except OSError:
                size, count = 0, [0, 0]
            # A region can shrink while another process runs. Its own scan reads all of it.
            assert pid != "self" or size == end - start
            skipped += end - start - size
            regions += 1
            total += size
            hits = add(hits, count)
    return regions, total, skipped, *hits


def processes():
    """Memory and environment of every process, this one included."""
    number = 0
    ram, env = [0] * 5, [0] * 3
    for path in Path("/proc").iterdir():
        if not path.name.isdigit():
            continue
        try:
            if not (path / "maps").read_text():
                continue  # a kernel thread
            ram = add(ram, memory(path.name))
            fields = (path / "environ").read_bytes().split(b"\0")
        except (FileNotFoundError, ProcessLookupError):
            continue
        number += 1
        for field in fields:
            env = add(env, [bool(field), *matches(field)])
    return number, ram, env


def files():
    def failed(exc):
        raise exc

    number = total = 0
    hits = [0, 0]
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
                hits = add(hits, count)
                total += size
    return number, total, *hits


if __name__ == "__main__":
    env = [len(os.environb), 0, 0]
    for k, v in os.environb.items():
        env = add(env, [0, *matches(k + b"=" + v)])
    phase = sys.argv[1]
    if phase == "control":
        print(json.dumps([env, processes()]))
    else:
        Path("/fixture/request-" + phase).touch()
        result = Path("/fixture/counts-" + phase)
        deadline = time.monotonic() + 60
        while not result.exists():
            if time.monotonic() > deadline:
                raise TimeoutError()
            time.sleep(.1)
        print(json.dumps([env, files(), json.loads(result.read_text()), processes()]))
