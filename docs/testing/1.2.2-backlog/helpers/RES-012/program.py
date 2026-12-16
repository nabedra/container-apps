"""RES-012 test program. Runs in the container (python:3.14-slim-trixie, CPython 3.14).

Every second it appends one 16 MiB block to a list. A block is made with ``b"\xa5" * N``, which CPython
fills with memset, so every page of it is written (resident), not only reserved. It prints the process's
resident size (/proc/self/statm), its own view of the container's cgroup (memory.current, memory.max,
memory.swap.max, memory.peak) and the total it holds, one line per second, flushed.

Safety stop: when it holds 256 MiB it frees everything and sleeps for good, so that it can never take more
than 256 MiB from the machine, whatever limit the container has.
"""
import os
import sys
import time

MIB = 1 << 20
STEP = 16 * MIB
STOP_AT = 256 * MIB
PAGE = os.sysconf("SC_PAGE_SIZE")


def rss():
    with open("/proc/self/statm") as f:
        return int(f.read().split()[1]) * PAGE


def cg(name):
    try:
        with open("/sys/fs/cgroup/" + name) as f:
            return f.read().strip()
    except OSError:
        return "?"


def mib(value):
    return value if not value.isdigit() else f"{int(value) / MIB:.1f}MiB"


def line(tag, held):
    print(f"{tag} t={time.monotonic() - T0:.2f} held={held // MIB}MiB rss={rss() / MIB:.1f}MiB "
          f"cg_current={mib(cg('memory.current'))} cg_max={mib(cg('memory.max'))} "
          f"cg_swap_max={mib(cg('memory.swap.max'))} cg_peak={mib(cg('memory.peak'))}", flush=True)


T0 = time.monotonic()
print(f"python {sys.version.split()[0]} pid={os.getpid()} interpreter_rss_at_start={rss() / MIB:.1f}MiB", flush=True)
blocks = []
held = 0
n = 0
while held < STOP_AT:
    blocks.append(b"\xa5" * STEP)
    held += STEP
    line("alloc", held)
    n += 1
    delay = T0 + n - time.monotonic()
    if delay > 0:
        time.sleep(delay)
blocks.clear()
line("stopped-at-256MiB-freed", 0)
while True:
    time.sleep(3600)
