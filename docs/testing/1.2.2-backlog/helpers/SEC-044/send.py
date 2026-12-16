#!/usr/bin/env python3
"""SEC-044 sender, standard library only. It runs inside a pod (docker exec) or in a machine's network namespace
(nsenter), and prints one JSON summary on stdout when it ends.

  send.py MODE HOST PORT MARKER RATE STOPFILE MAXSECONDS [HOSTHEADER]

MODE tcp   one new connection per message, ``<marker>|<seq>|<padding>\\n``, then waits for ``ACK <seq>``
MODE udp   one datagram per message, same text
MODE http  one new connection per message, ``POST /sec044/<seq>`` with the text as body (Host: HOSTHEADER), waits for
           200 and ``ACK <seq>``
RATE       messages per second; the sender never sends faster, and a late message is sent at once (no catch-up burst)
STOPFILE   the sender ends after the first message that starts when this path exists, or after MAXSECONDS

``sent`` counts messages the sender handed to the network without an error; ``acked`` counts the ones the server
acknowledged (tcp and http); ``failed`` lists (seq, reason, seconds since start) of every message that did not. The
summary holds no marker text beyond the one it was given.
"""
import json
import os
import random
import socket
import string
import sys
import time


def main():
    mode, host, port, marker, rate, stop, maxs = sys.argv[1:8]
    hostheader = sys.argv[8] if len(sys.argv) > 8 else host
    port, rate, maxs = int(port), float(rate), float(maxs)
    t0 = time.monotonic()
    started_at = time.time()
    sent = acked = 0
    failed = []
    seq = 0
    usock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM) if mode == "udp" else None
    nxt = t0
    while time.monotonic() - t0 < maxs and not os.path.exists(stop):
        seq += 1
        pad = "".join(random.choices(string.ascii_letters + string.digits, k=random.randint(48, 160)))
        text = f"{marker}|{seq}|{pad}\n".encode()
        at = round(time.monotonic() - t0, 2)
        try:
            if mode == "udp":
                usock.sendto(text, (host, port))
                sent += 1
            else:
                s = socket.create_connection((host, port), timeout=3)
                try:
                    s.settimeout(3)
                    if mode == "tcp":
                        s.sendall(text)
                    else:
                        req = (f"POST /sec044/{seq} HTTP/1.1\r\nHost: {hostheader}\r\nContent-Length: {len(text)}\r\n"
                               f"Connection: close\r\n\r\n").encode() + text
                        s.sendall(req)
                    sent += 1
                    buf = b""
                    while True:
                        chunk = s.recv(65536)
                        if not chunk:
                            break
                        buf += chunk
                        if mode == "tcp" and b"\n" in buf:
                            break
                finally:
                    s.close()
                ok = (f"ACK {seq}".encode() in buf) and (mode == "tcp" or buf.startswith(b"HTTP/1.1 200"))
                if ok:
                    acked += 1
                else:
                    failed.append([seq, "bad answer: " + buf[:40].decode("latin-1"), at])
        except OSError as e:
            failed.append([seq, f"{type(e).__name__}: {e}", at])
        nxt += 1.0 / rate
        delay = nxt - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        elif delay < -1.0:
            nxt = time.monotonic()
    print(json.dumps({"mode": mode, "host": host, "port": port, "marker_len": len(marker), "rate": rate,
                      "attempted": seq, "sent": sent, "acked": acked, "failed": failed,
                      "started_at": started_at, "ended_at": time.time(),
                      "seconds": round(time.monotonic() - t0, 2)}))


if __name__ == "__main__":
    main()
