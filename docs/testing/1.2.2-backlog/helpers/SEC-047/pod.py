#!/usr/bin/env python3
"""The program of the SEC-047 pods (one image, python 3.11): a server and a client of plain TCP and UDP.

    python3 -u -c <this file> server PORT
    python3 -u -c <this file> client TAG PORT IP[,IP...]

The server listens on TCP and UDP PORT. Every line (TCP) or datagram (UDP) it receives is answered with the same bytes
and logged as one JSON line on stdout: {"t": receipt time (ns, wall clock), "p": "tcp" or "udp", "src": peer address,
"s": the sender's tag, "n": its sequence number, "c": connection number, "i": index of the line in the connection}.
A TCP line with "i" 0 is the first data of a new connection ("new"), one with "i" > 0 travelled on a connection that was
already established ("est"). Nothing but metadata is logged.

The client (TAG `w` or `h`) sends to every IP, three flows each, every 0.5 s:
  - `n` TCP: a new connection, one line, read the answer, close;
  - `e` TCP: one connection that stays open, a line every 0.5 s (a new connection after 3 failures in a row);
  - `u` UDP: one datagram, wait up to 0.4 s for the answer.
Every attempt is one short JSON line on stdout: {"t": start (ns), "d": the target address, "k": n, e or u,
"ok": 1 or 0, "g": connection generation (e)}. The two programs share nothing but the clock of the host.
"""
import json
import socket
import sys
import threading
import time

LOCK = threading.Lock()


def emit(obj):
    line = json.dumps(obj, separators=(",", ":"))
    with LOCK:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


def server(port):
    counter = [0]

    def tcp_conn(conn, peer, cid):
        conn.settimeout(30)
        buf = b""
        index = 0
        try:
            while True:
                data = conn.recv(4096)
                if not data:
                    return
                buf += data
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    now = time.time_ns()
                    try:
                        msg = json.loads(line)
                    except ValueError:
                        msg = {}
                    emit({"t": now, "p": "tcp", "src": peer[0], "s": msg.get("s"), "n": msg.get("n"), "c": cid, "i": index})
                    index += 1
                    conn.sendall(line + b"\n")
        except OSError:
            return
        finally:
            conn.close()

    def tcp_loop():
        srv = socket.socket()
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("0.0.0.0", port))
        srv.listen(256)
        while True:
            conn, peer = srv.accept()
            counter[0] += 1
            threading.Thread(target=tcp_conn, args=(conn, peer, counter[0]), daemon=True).start()

    def udp_loop():
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind(("0.0.0.0", port))
        while True:
            data, peer = sock.recvfrom(4096)
            now = time.time_ns()
            try:
                msg = json.loads(data)
            except ValueError:
                msg = {}
            emit({"t": now, "p": "udp", "src": peer[0], "s": msg.get("s"), "n": msg.get("n"), "c": 0, "i": 0})
            try:
                sock.sendto(data, peer)
            except OSError:
                pass

    threading.Thread(target=udp_loop, daemon=True).start()
    emit({"t": time.time_ns(), "up": 1, "port": port})
    tcp_loop()


def client(tag, port, targets):
    def tcp_new(ip):
        n = 0
        while True:
            start = time.time()
            n += 1
            ok = 0
            try:
                with socket.create_connection((ip, port), timeout=1.0) as s:
                    s.settimeout(1.0)
                    msg = (json.dumps({"s": tag, "n": n}) + "\n").encode()
                    s.sendall(msg)
                    got = b""
                    while not got.endswith(b"\n"):
                        part = s.recv(4096)
                        if not part:
                            break
                        got += part
                    ok = int(got == msg)
            except OSError:
                pass
            emit({"t": int(start * 1e9), "d": ip, "k": "n", "ok": ok})
            time.sleep(max(0.0, 0.5 - (time.time() - start)))

    def tcp_est(ip):
        n = 0
        gen = 0
        sock = None
        fails = 0
        while True:
            start = time.time()
            n += 1
            ok = 0
            try:
                if sock is None:
                    sock = socket.create_connection((ip, port), timeout=1.0)
                    sock.settimeout(1.0)
                    gen += 1
                msg = (json.dumps({"s": tag, "n": n}) + "\n").encode()
                sock.sendall(msg)
                got = b""
                while not got.endswith(b"\n"):
                    part = sock.recv(4096)
                    if not part:
                        raise OSError("closed")
                    got += part
                ok = int(got == msg)
            except OSError:
                pass
            if ok:
                fails = 0
            else:
                fails += 1
                if fails >= 3 and sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
                    sock = None
                    fails = 0
            emit({"t": int(start * 1e9), "d": ip, "k": "e", "ok": ok, "g": gen})
            time.sleep(max(0.0, 0.5 - (time.time() - start)))

    def udp(ip):
        n = 0
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(0.4)
        while True:
            start = time.time()
            n += 1
            ok = 0
            msg = json.dumps({"s": tag, "n": n}).encode()
            try:
                sock.sendto(msg, (ip, port))
                got, _ = sock.recvfrom(4096)
                ok = int(got == msg)
            except OSError:
                pass
            emit({"t": int(start * 1e9), "d": ip, "k": "u", "ok": ok})
            time.sleep(max(0.0, 0.5 - (time.time() - start)))

    for ip in targets:
        for fn in (tcp_new, tcp_est, udp):
            threading.Thread(target=fn, args=(ip,), daemon=True).start()
    emit({"t": time.time_ns(), "up": 1, "tag": tag, "targets": targets})
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    role = sys.argv[1]
    if role == "server":
        server(int(sys.argv[2]))
    else:
        client(sys.argv[2], int(sys.argv[3]), sys.argv[4].split(","))
