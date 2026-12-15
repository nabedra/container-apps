"""RES-015 writer. Waits for /tmp/go, then writes numbered 100-byte lines to stdout as fast as the
pipe takes them: 12 digits, a space, 86 'x' and LF, numbers 1..LINES (default 10,737,419 lines,
1,073,741,900 bytes, which is 1 GiB plus 76 bytes). Its own count is kept in /tmp/written, not in
the log: "<lines> <bytes> <running|done>". SIGUSR1 ends the writing early (at a whole line). After
that the process stays up so the pod keeps running and its log can be read."""
import os
import signal
import time

TARGET = int(os.environ.get("LINES", "10737419"))
COUNT = "/tmp/written"
stop = False


def on_stop(*_):
    global stop
    stop = True


def save(n, state):
    tmp = COUNT + ".tmp"
    with open(tmp, "w") as f:
        f.write(f"{n} {n * 100} {state}\n")
        f.flush()
        os.fsync(f.fileno())
    os.rename(tmp, COUNT)


signal.signal(signal.SIGUSR1, on_stop)
save(0, "waiting")
while not os.path.exists("/tmp/go"):
    time.sleep(0.1)
save(0, "running")
PAD = "x" * 86
n = 0
chunk = 1000
while n < TARGET and not stop:
    m = min(chunk, TARGET - n)
    view = memoryview("".join(f"{i:012d} {PAD}\n" for i in range(n + 1, n + m + 1)).encode())
    while view:
        view = view[os.write(1, view):]
    n += m
    if n % 100000 == 0:
        save(n, "running")
save(n, "done")
while True:
    time.sleep(3600)
