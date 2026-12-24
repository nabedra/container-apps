#!/usr/bin/env python3
"""SEC-020: a TCP connection attempt to PORT of every target, once a second per target, from another machine.

Usage: probe.py LOGFILE DURATION_SECONDS STOPFILE PORT TARGET...
DURATION 0 means until STOPFILE exists. One thread per target, so a target that drops packets (the attempt times out
after 0.8 s) does not delay the others. Each attempt is one line: `<unix time> <target> <result> <milliseconds>`
with result `open` (the connection was made), `refused` (reset), `timeout` (no answer in 0.8 s) or `error:<errno>`.
Standard library only; the probe sends no data.
"""
import os
import socket
import sys
import threading
import time


def main():
    log, duration, stop, port = sys.argv[1], float(sys.argv[2]), sys.argv[3], int(sys.argv[4])
    targets = sys.argv[5:]
    lock = threading.Lock()
    out = open(log, "a", buffering=1)
    end = time.monotonic() + duration if duration > 0 else None

    def one(ip):
        nxt = time.monotonic()
        while not os.path.exists(stop) and not (end and time.monotonic() >= end):
            s = socket.socket()
            s.settimeout(0.8)
            t0 = time.monotonic()
            try:
                s.connect((ip, port))
                result = "open"
            except ConnectionRefusedError:
                result = "refused"
            except socket.timeout:
                result = "timeout"
            except OSError as e:
                result = f"error:{e.errno}"
            finally:
                s.close()
            with lock:
                out.write(f"{time.time():.3f} {ip} {result} {int((time.monotonic() - t0) * 1000)}\n")
            nxt += 1.0
            wait = nxt - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            else:
                nxt = time.monotonic()

    threads = [threading.Thread(target=one, args=(t,)) for t in targets]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    with lock:
        out.write(f"{time.time():.3f} - end -\n")


if __name__ == "__main__":
    main()
