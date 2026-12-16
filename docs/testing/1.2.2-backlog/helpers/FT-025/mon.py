#!/usr/bin/env python3
"""FT-025 monitor, one light process in the WSL host: `mon.py OUT_DIR`. Writes
  stall.log   one line "<epoch> <overshoot ms>" for every sleep of 50 ms that took 200 ms or more longer (a stall of the
              laptop or of the WSL machine), and a line "# start" / "# alive" every 60 s so a gap in the log is a gap in the watch
  load.log    "<epoch> <load1> <load5> <load15> <running/total> <MemAvailable kB>" every 15 s
Standard library only; it reads /proc and sleeps."""
import os
import sys
import threading
import time

OUT = sys.argv[1]
os.makedirs(OUT, exist_ok=True)


def load():
    with open(os.path.join(OUT, "load.log"), "a") as f:
        while True:
            try:
                la = open("/proc/loadavg").read().split()
                mem = [l for l in open("/proc/meminfo") if l.startswith("MemAvailable")][0].split()[1]
                f.write(f"{time.time():.3f} {la[0]} {la[1]} {la[2]} {la[3]} {mem}\n")
                f.flush()
            except Exception as e:  # noqa: BLE001
                f.write(f"# {e}\n")
            time.sleep(15)


threading.Thread(target=load, daemon=True).start()
with open(os.path.join(OUT, "stall.log"), "a") as f:
    f.write(f"# start {time.time():.3f}\n")
    f.flush()
    last_alive = time.time()
    while True:
        t0 = time.monotonic()
        w0 = time.time()
        time.sleep(0.05)
        over = (time.monotonic() - t0 - 0.05) * 1000
        if over >= 200:
            f.write(f"{w0:.3f} {over:.0f}\n")
            f.flush()
        if time.time() - last_alive >= 60:
            f.write(f"# alive {time.time():.3f}\n")
            f.flush()
            last_alive = time.time()
