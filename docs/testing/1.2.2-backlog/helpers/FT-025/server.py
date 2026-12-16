#!/usr/bin/env python3
"""FT-025 server pod: a TCP and a UDP echo on port 9000 that appends its own name to every line it echoes
("<payload>|<name>"), so a client knows which app really answered. Standard library only."""
import os
import socket
import sys
import threading

NAME = sys.argv[1]
PORT = 9000


def tcp_conn(conn):
    with conn:
        buf = b""
        while True:
            data = conn.recv(4096)
            if not data:
                return
            buf += data
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                try:
                    conn.sendall(line + b"|" + NAME.encode() + b"\n")
                except OSError:
                    return


def tcp_main():
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("0.0.0.0", PORT))
    s.listen(128)
    while True:
        c, _ = s.accept()
        threading.Thread(target=tcp_conn, args=(c,), daemon=True).start()


def udp_main():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("0.0.0.0", PORT))
    while True:
        data, addr = s.recvfrom(4096)
        try:
            s.sendto(data.rstrip(b"\n") + b"|" + NAME.encode() + b"\n", addr)
        except OSError:
            pass


threading.Thread(target=udp_main, daemon=True).start()
print(f"server {NAME} up", flush=True)
tcp_main()
