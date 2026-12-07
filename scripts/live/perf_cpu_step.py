"""Use 20 or 200 millicores, measured in process time over 100 ms periods."""

import time
from pathlib import Path


control = Path("/tmp/perf-load")
while True:
    start = time.monotonic()
    high = control.exists()
    target_ns = time.process_time_ns() + (20_000_000 if high else 2_000_000)
    while time.process_time_ns() < target_ns:
        pass
    time.sleep(max(0, .1 - (time.monotonic() - start)))
