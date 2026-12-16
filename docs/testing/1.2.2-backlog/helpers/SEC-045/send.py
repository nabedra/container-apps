#!/usr/bin/env python3
"""SEC-045 sender, standard library only. Runs inside a pod (docker exec) for the whole test.

  send.py MODE HOST PORT RATE MARKERFILE LOGFILE STOPFILE MAXSECONDS

MODE tcp   one new connection per message (each in its own thread, so a blocked connection does not slow the rate),
           ``<marker>|<seq>|<padding>\\n``, then waits for ``ACK <seq>`` (the answer carries the marker too)
MODE udp   one datagram per message, same text
MARKERFILE the marker is read from this file for every message, so the driver changes it between the phases
LOGFILE    one line per message: ``seq t_send t_done ok reason`` (UDP: ok means the kernel took it; TCP: ok means the ACK came)
The sender ends after the first message that starts when STOPFILE exists, or after MAXSECONDS.
"""
import os
import random
import socket
import string
import sys
import threading
import time


def main():
    mode, host, port, rate, markerfile, logfile, stop, maxs = sys.argv[1:9]
    port, rate, maxs = int(port), float(rate), float(maxs)
    log = open(logfile, "a", buffering=1)
    lock = threading.Lock()
    sem = threading.Semaphore(96)

    def put(seq, t0, t1, ok, why):
        with lock:
            log.write(f"{seq} {t0:.4f} {t1:.4f} {int(ok)} {why}\n")

    def marker():
        try:
            return open(markerfile).read().strip() or "NOMARKER"
        except OSError:
            return "NOMARKER"

    def one_tcp(seq, text, t0):
        try:
            s = socket.create_connection((host, port), timeout=3)
            try:
                s.settimeout(3)
                s.sendall(text)
                buf = b""
                while b"\n" not in buf:
                    chunk = s.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
            finally:
                s.close()
            ok = f"ACK {seq} ".encode() in buf
            put(seq, t0, time.time(), ok, "" if ok else "bad answer")
        except OSError as e:
            put(seq, t0, time.time(), False, type(e).__name__)
        finally:
            sem.release()

    usock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM) if mode == "udp" else None
    start = time.monotonic()
    nxt = start
    seq = 0
    while time.monotonic() - start < maxs and not os.path.exists(stop):
        seq += 1
        pad = "".join(random.choices(string.ascii_letters + string.digits, k=random.randint(48, 160)))
        text = f"{marker()}|{seq}|{pad}\n".encode()
        t0 = time.time()
        if mode == "udp":
            try:
                usock.sendto(text, (host, port))
                put(seq, t0, t0, True, "")
            except OSError as e:
                put(seq, t0, t0, False, type(e).__name__)
        else:
            if sem.acquire(timeout=1):
                threading.Thread(target=one_tcp, args=(seq, text, t0), daemon=True).start()
            else:
                put(seq, t0, t0, False, "no thread")
        nxt += 1.0 / rate
        delay = nxt - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        elif delay < -1.0:
            nxt = time.monotonic()
    time.sleep(4)   # let the last connections finish
    log.close()


if __name__ == "__main__":
    main()
