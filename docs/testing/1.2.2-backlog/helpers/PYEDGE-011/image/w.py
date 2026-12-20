"""PYEDGE-011 writer. Waits for /tmp/go, then writes numbered 100-byte lines to stdout at a fixed rate:
12 digits, a space, 86 'x' and LF, numbers 1..LINES. RATE is lines per second on an absolute schedule
(2 MiB/s = 20,971.52 lines/s: line n is due at (n - 1) / RATE seconds after the start; a late writer
catches up, an early one waits); RATE=0 writes as fast as the pipe takes. The writer keeps its own
count in /tmp/written, not in the log: "<lines> <bytes> <running|done>", and appends "<epoch> <lines>"
to /tmp/progress about every 5 s. SIGUSR1 ends the writing early at a whole line. After the end the
process stays up so the pod keeps running and its log can be read."""
import os
import signal
import time

TARGET = int(os.environ.get("LINES", "5368710"))  # 536,871,000 bytes, the first whole line count above 512 MiB
RATE = float(os.environ.get("RATE", "20971.52"))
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
    time.sleep(0.05)
save(0, "running")
PAD = "x" * 86
n = 0
t0 = time.monotonic()
last_save = t0
progress = open("/tmp/progress", "a")
while n < TARGET and not stop:
    if RATE > 0:
        due = min(TARGET, int((time.monotonic() - t0) * RATE) + 1)  # line 1 is due at once
        if due <= n:
            time.sleep(0.002)
            continue
        m = min(due - n, 2000)
    else:
        m = min(1000, TARGET - n)
    view = memoryview("".join(f"{i:012d} {PAD}\n" for i in range(n + 1, n + m + 1)).encode())
    while view:
        view = view[os.write(1, view):]
    n += m
    now = time.monotonic()
    if now - last_save >= 5:
        last_save = now
        save(n, "running")
        progress.write(f"{time.time():.3f} {n}\n")
        progress.flush()
save(n, "done")
progress.write(f"{time.time():.3f} {n}\n")
progress.flush()
while True:
    time.sleep(3600)
