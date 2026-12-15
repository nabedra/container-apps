#!/usr/bin/env python3
"""COR-073 pod program: a receiver (TCP and UDP on port 8080) and a sender, both in one file.

``pod.py serve``                       the container's command: HTTP 200 for health checks, a TCP stream
                                       receiver (SHA-256 and time) and a UDP receiver (content check).
``pod.py mtu``                         MTU of every interface of this pod's network namespace, as JSON.
``pod.py tcp HOST ID NBYTES``          send NBYTES of random data (generated and hashed before the clock
                                       starts), print the sender's view as JSON.
``pod.py udp HOST TAG COUNT [PLUS]``   COUNT datagrams of (pod MTU - 28 + PLUS) bytes with IP_PMTUDISC_DO.
``pod.py report TAG``                  ask the local receiver what it got under TAG (JSON).

Standard library only. The program has no knowledge of any other pod: HOST is a name or address.
"""
import errno
import hashlib
import json
import os
import socket
import struct
import sys
import threading
import time

PORT = 8080
IP_MTU_DISCOVER = 10   # <linux/in.h>
IP_PMTUDISC_DO = 2     # set DF, never fragment locally, report EMSGSIZE
IP_MTU = 14
MAGIC = b"NCA073"
CHUNK = 1 << 20

UDP = {}               # tag -> {seq: (length, content_ok)}
UDP_LOCK = threading.Lock()


def pattern(tag, seq, size):
    """Deterministic pseudo-random bytes for datagram (tag, seq): the receiver recomputes them."""
    out = bytearray()
    block = 0
    while len(out) < size:
        out += hashlib.sha256(b"%s/%d/%d" % (tag, seq, block)).digest()
        block += 1
    return bytes(out[:size])


def datagram(tag, seq, size):
    head = MAGIC + tag + struct.pack(">I", seq)       # 6 + 4 + 4 = 14 bytes
    return head + pattern(tag, seq, size - len(head))


def udp_server():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 << 20)
    s.bind(("0.0.0.0", PORT))
    while True:
        data, _ = s.recvfrom(65535)
        if len(data) < 14 or data[:6] != MAGIC:
            continue
        tag = data[6:10]
        seq = struct.unpack(">I", data[10:14])[0]
        ok = data == datagram(tag, seq, len(data))
        with UDP_LOCK:
            UDP.setdefault(tag.decode(), {})[seq] = (len(data), ok)


def readline(conn, limit=256):
    buf = b""
    while b"\n" not in buf and len(buf) < limit:
        piece = conn.recv(1)
        if not piece:
            break
        buf += piece
    return buf


def handle(conn):
    try:
        conn.settimeout(120)
        first = conn.recv(4, socket.MSG_PEEK)
        if first == b"GET ":
            conn.recv(4096)
            conn.sendall(b"HTTP/1.0 200 OK\r\nContent-Length: 2\r\n\r\nok")
            return
        words = readline(conn).split()
        if words and words[0] == b"STREAM":
            ident, nbytes = words[1].decode(), int(words[2])
            h = hashlib.sha256()
            got = 0
            t0 = time.monotonic()
            while got < nbytes:
                piece = conn.recv(min(1 << 20, nbytes - got))
                if not piece:
                    break
                h.update(piece)
                got += len(piece)
            t1 = time.monotonic()
            conn.sendall(json.dumps({"id": ident, "bytes": got, "sha256": h.hexdigest(),
                                     "seconds": round(t1 - t0, 3)}).encode() + b"\n")
        elif words and words[0] == b"REPORT":
            tag = words[1].decode()
            with UDP_LOCK:
                rows = dict(UDP.get(tag, {}))
            conn.sendall(json.dumps({"tag": tag, "received": len(rows),
                                     "content_ok": sum(1 for _, ok in rows.values() if ok),
                                     "lengths": sorted({n for n, _ in rows.values()}),
                                     "seqs": sorted(rows)}).encode() + b"\n")
    except Exception as exc:  # a broken client must not stop the receiver
        print("handler:", repr(exc), flush=True)
    finally:
        conn.close()


def serve():
    threading.Thread(target=udp_server, daemon=True).start()
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("0.0.0.0", PORT))
    s.listen(64)
    print("serving", PORT, flush=True)
    while True:
        conn, _ = s.accept()
        threading.Thread(target=handle, args=(conn,), daemon=True).start()


def interfaces():
    out = {}
    for name in sorted(os.listdir("/sys/class/net")):
        with open(f"/sys/class/net/{name}/mtu") as f:
            out[name] = int(f.read())
    return out


def pod_mtu():
    return interfaces()["eth0"]


def resolve(host):
    return socket.getaddrinfo(host, PORT, socket.AF_INET, socket.SOCK_STREAM)[0][4][0]


def tcp(host, ident, nbytes):
    addr = resolve(host)
    chunks, left = [], nbytes
    while left:
        chunks.append(os.urandom(min(CHUNK, left)))
        left -= len(chunks[-1])
    h = hashlib.sha256()
    for c in chunks:
        h.update(c)
    s = socket.create_connection((addr, PORT), timeout=120)
    s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    mss = s.getsockopt(socket.IPPROTO_TCP, socket.TCP_MAXSEG)
    s.settimeout(120)
    t0 = time.monotonic()
    s.sendall(b"STREAM %s %d\n" % (ident.encode(), nbytes))
    for c in chunks:
        s.sendall(c)
    reply = b""
    while not reply.endswith(b"\n"):
        piece = s.recv(4096)
        if not piece:
            break
        reply += piece
    t1 = time.monotonic()
    s.close()
    peer = json.loads(reply)
    print(json.dumps({"host": host, "address": addr, "id": ident, "bytes": nbytes,
                      "sender_sha256": h.hexdigest(), "receiver_sha256": peer["sha256"],
                      "receiver_bytes": peer["bytes"], "receiver_seconds": peer["seconds"],
                      "sender_seconds_first_byte_to_receiver_answer": round(t1 - t0, 3),
                      "mss": mss, "match": h.hexdigest() == peer["sha256"] and peer["bytes"] == nbytes}))


def udp(host, tag, count, plus):
    addr = resolve(host)
    mtu = pod_mtu()
    size = mtu - 28 + plus
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.IPPROTO_IP, IP_MTU_DISCOVER, IP_PMTUDISC_DO)
    s.connect((addr, PORT))
    sent, errors = 0, {}
    path_mtu_seen = []
    for seq in range(count):
        try:
            s.send(datagram(tag.encode(), seq, size))
            sent += 1
        except OSError as exc:
            key = f"{errno.errorcode.get(exc.errno, exc.errno)}: {exc.strerror}"
            errors[key] = errors.get(key, 0) + 1
        if seq in (0, 1, count - 1):
            try:
                path_mtu_seen.append(s.getsockopt(socket.IPPROTO_IP, IP_MTU))
            except OSError:
                path_mtu_seen.append(None)
        time.sleep(0.02)
    s.close()
    print(json.dumps({"host": host, "address": addr, "tag": tag, "pod_mtu": mtu, "payload": size, "count": count,
                      "sent_ok": sent, "send_errors": errors, "socket_path_mtu_after_send_0_1_last": path_mtu_seen}))


def report(tag):
    s = socket.create_connection(("127.0.0.1", PORT), timeout=10)
    s.sendall(b"REPORT %s\n" % tag.encode())
    buf = b""
    while not buf.endswith(b"\n"):
        piece = s.recv(65536)
        if not piece:
            break
        buf += piece
    print(buf.decode().strip())


if __name__ == "__main__":
    cmd = sys.argv[1]
    if cmd == "serve":
        serve()
    elif cmd == "mtu":
        print(json.dumps(interfaces()))
    elif cmd == "tcp":
        tcp(sys.argv[2], sys.argv[3], int(sys.argv[4]))
    elif cmd == "udp":
        udp(sys.argv[2], sys.argv[3], int(sys.argv[4]), int(sys.argv[5]) if len(sys.argv) > 5 else 0)
    elif cmd == "report":
        report(sys.argv[2])
    else:
        sys.exit("unknown command")
