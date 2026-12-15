"""COR-062 fixture process. Two modes, chosen by the first argument.

tick  One numbered line every 100 ms, alternating stdout (odd numbers) and stderr (even numbers):

          L<n:07d> <out|err> T<kernel time of the write, ns since the epoch> S<scheduled time, ns>

      T is read from CLOCK_REALTIME immediately before the write(2). S is the schedule: the start time plus n * 100 ms,
      so the writer does not drift. After line 20, once, one line of exactly 16384 bytes of content on stdout:

          BIG T<ns> <digits and letters up to 16384 bytes>   (then one LF, so 16385 bytes are written)

long  After 2 s, seven lines on stdout whose content is 16383, 16385, 32768, 65535, 65536, 65537 and 100000 bytes
      (each ``LONG<length> `` then the pattern, then one LF), then it sleeps.

SIGTERM ends the process at once (exit status 0).
"""
import os
import signal
import sys
import time

signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
STEP_NS = 100_000_000
PATTERN = "0123456789abcdef"


def pattern(n):
    return (PATTERN * (n // len(PATTERN) + 1))[:n]


def content(prefix, size):
    return prefix + pattern(size - len(prefix))


def tick():
    base_mono = time.monotonic_ns()
    base_real = time.time_ns()
    n = 0
    while True:
        n += 1
        wait = base_mono + n * STEP_NS - time.monotonic_ns()
        if wait > 0:
            time.sleep(wait / 1e9)
        now = time.time_ns()
        out = n % 2 == 1
        line = "L%07d %s T%d S%d\n" % (n, "out" if out else "err", now, base_real + n * STEP_NS)
        os.write(1 if out else 2, line.encode())
        if n == 20:
            os.write(1, (content("BIG T%d " % time.time_ns(), 16384) + "\n").encode())


def long_lines():
    time.sleep(2)
    for size in (16383, 16385, 32768, 65535, 65536, 65537, 100000):
        os.write(1, (content("LONG%d " % size, size) + "\n").encode())
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    (long_lines if sys.argv[1:] == ["long"] else tick)()
