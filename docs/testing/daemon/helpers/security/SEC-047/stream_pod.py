#!/usr/bin/env python3
"""Probe one ordinary TCP application path once per second; emit metadata only."""
import json
import signal
import socket
import sys
import time

target, port, tag, duration = sys.argv[1], int(sys.argv[2]), sys.argv[3], float(sys.argv[4])
running = True


def stop(*_):
    global running
    running = False


signal.signal(signal.SIGTERM, stop)
signal.signal(signal.SIGINT, stop)
start = time.monotonic()
deadline = start + duration
next_tick = start
sequence = 0
while running and time.monotonic() < deadline:
    sequence += 1
    next_tick += 1
    marker = f"SEC047-{tag}-{sequence:08d}\n".encode()
    record = {"monotonic_ns": time.monotonic_ns(), "utc_ns": time.time_ns(), "sequence": sequence}
    try:
        with socket.create_connection((target, port), timeout=0.8) as conn:
            conn.settimeout(0.8)
            conn.sendall(marker)
            data = b""
            while len(data) < len(marker):
                part = conn.recv(len(marker) - len(data))
                if not part:
                    break
                data += part
            record["delivered"] = data == marker
    except OSError as error:
        record.update(delivered=False, error=type(error).__name__)
    record["completed_monotonic_ns"] = time.monotonic_ns()
    print(json.dumps(record, separators=(",", ":")), flush=True)
    time.sleep(max(0, next_tick - time.monotonic()))
