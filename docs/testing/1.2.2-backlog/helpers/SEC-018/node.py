#!/usr/bin/env python3
"""SEC-018 pod program, standard library only (runs in python:3.11-slim-bookworm). One source for every role.

The pod's main process is started by the declaration as ``python3 -u -c "import os;exec(os.environ['SRC'])"``
with ROLE in the environment: ``recv`` (apps b: a TCP and a UDP server on port 8080) or ``idle`` (apps a and c).
The check starts the other roles with ``docker exec -d <container> python3 -c "import os;exec(os.environ['SRC'])"
ROLE ARGS...`` (the container's environment holds SRC):

  (Second attempt: a UDP stream whose ID starts with O is never answered by the receiver, with H it is answered
  once (seq 1), with Q the sender sends one datagram and the receiver then sends one per 100 ms to the sender.)
  send ID PROTO TARGET[,TARGET...] [stop_after_s]
        Connects to every target (TCP: retried every 0.25 s until it works, at most 40 s; UDP: one connected socket
        per target), then sends one message per 100 ms to each target, a thread per target, until the file
        /tmp/stop-ID exists or stop_after_s passed. A message is ``ID SEQ SEND_TS`` plus a newline. The socket is
        never closed before the stream ends, and never reopened. Log: /tmp/send-ID.log (one line per event).
  probe ID PROTO START_AT TARGET[,TARGET...]
        At START_AT (epoch seconds) makes three new attempts to every target, 0.3 s apart: TCP connect (timeout 6 s),
        UDP datagram from a new socket and a wait of 2 s for an answer or an ICMP error. Log: /tmp/probe-ID.log.

The receiver logs one line per message into /tmp/recv.log:  ``R ID SEQ SEND_TS RECV_TS PROTO PEER_IP``  (RECV_TS is
time.time() right after the read returned). A UDP datagram is answered with ``ack ID SEQ`` so the UDP flow is
established in the conntrack sense. Every role also runs a stall watcher: a ``time.sleep(0.05)`` that took more
than 0.15 s is logged as ``L STALL TS SECONDS`` (in recv.log or the role's log), which tells a scheduling stall of
the pod from a delay in the network.
"""
import collections
import errno
import os
import socket
import sys
import threading
import time

now = time.time


def stall_watch(log):
    def run():
        while True:
            t0 = time.monotonic()
            time.sleep(0.05)
            d = time.monotonic() - t0
            if d > 0.15:
                log(f"L STALL {now():.6f} {d:.3f}")
    threading.Thread(target=run, daemon=True).start()


class Log:
    """A line log whose callers never touch the disk: ``log(line)`` appends to a queue, and a thread writes the queue
    to the file every 0.25 s. The first harness wrote under a lock in the data path; a write blocked by the host's
    disk (dirty-page throttling) then held up every stream of the pod at once, which showed as gaps that were not the
    product's. A write of the flusher that takes more than 0.2 s is logged as ``L WSTALL TS SECONDS lines=N``."""

    def __init__(self, path):
        self.f = open(path, "a", buffering=1)
        self.q = collections.deque()
        self.lock = threading.Lock()
        threading.Thread(target=self.loop, daemon=True).start()

    def __call__(self, line):
        self.q.append(line)

    def flush(self):
        with self.lock:
            lines = []
            while self.q:
                lines.append(self.q.popleft())
            if lines:
                t0 = time.monotonic()
                self.f.write("\n".join(lines) + "\n")
                self.f.flush()
                d = time.monotonic() - t0
                if d > 0.2:
                    self.q.append(f"L WSTALL {now():.6f} {d:.3f} lines={len(lines)}")

    def loop(self):
        while True:
            time.sleep(0.25)
            self.flush()


def appender(path):
    return Log(path)


def role_recv():
    log = appender("/tmp/recv.log")
    stall_watch(log)
    port = 8080

    def tcp_conn(c, addr):
        c.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        f = c.makefile("rb")
        try:
            while True:
                line = f.readline()
                if not line:
                    log(f"L TCP-EOF {now():.6f} {addr[0]}:{addr[1]}")
                    return
                t = now()
                p = line.split()
                if len(p) == 3:
                    log(f"R {p[0].decode()} {p[1].decode()} {p[2].decode()} {t:.6f} tcp {addr[0]}")
        except OSError as e:
            log(f"L TCP-ERR {now():.6f} {addr[0]}:{addr[1]} {e!r}")

    def tcp_server():
        s = socket.socket()
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("0.0.0.0", port))
        s.listen(128)
        while True:
            c, addr = s.accept()
            threading.Thread(target=tcp_conn, args=(c, addr), daemon=True).start()

    def udp_server():
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind(("0.0.0.0", port))

        def pump(tag, addr):
            # tag Q: after the first datagram the receiver is the only side that sends, one datagram per 100 ms
            n = 0
            stop = f"/tmp/stop-{tag}"
            nxt = time.monotonic()
            while n < 3000 and not os.path.exists(stop):
                n += 1
                try:
                    s.sendto(f"ack {tag} {n}".encode(), addr)
                except OSError as e:
                    if n < 5:
                        log(f"L PUMP-ERR {now():.6f} {tag} {addr[0]} {e!r}")
                nxt += 0.1
                d = nxt - time.monotonic()
                if d > 0:
                    time.sleep(d)
            log(f"L PUMP-END {now():.6f} {tag} {addr[0]} n={n}")

        while True:
            data, addr = s.recvfrom(2048)
            t = now()
            p = data.split()
            if len(p) == 3:
                log(f"R {p[0].decode()} {p[1].decode()} {p[2].decode()} {t:.6f} udp {addr[0]}")
                kind = p[0].decode()[:1]
                if kind == "O":
                    continue  # one-way flow: never answered, conntrack keeps it unreplied
                if kind == "H" and p[1] != b"1":
                    continue  # answered once, then silent
                if kind == "Q":
                    if p[1] == b"1":
                        threading.Thread(target=pump, args=(p[0].decode(), addr), daemon=True).start()
                    continue
                try:
                    s.sendto(f"ack {p[0].decode()} {p[1].decode()}".encode(), addr)
                except OSError as e:
                    log(f"L UDP-ACK-ERR {now():.6f} {addr[0]} {e!r}")

    threading.Thread(target=udp_server, daemon=True).start()
    tcp_server()


def role_idle():
    time.sleep(10 ** 9)


def role_send(argv):
    sid, proto, targets = argv[0], argv[1], argv[2].split(",")
    limit = float(argv[3]) if len(argv) > 3 else 3600.0
    log = appender(f"/tmp/send-{sid}.log")
    stall_watch(log)
    stop = f"/tmp/stop-{sid}"
    begin = time.monotonic()
    ready = threading.Barrier(len(targets) + 1)

    def one(target):
        # connect
        sock = None
        deadline = time.monotonic() + 40
        while sock is None:
            try:
                if proto == "tcp":
                    s = socket.socket()
                    s.settimeout(3)
                    s.connect((target, 8080))
                    s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    s.settimeout(2)
                else:
                    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                    s.connect((target, 8080))
                    s.settimeout(None)
                sock = s
                log(f"C OK {now():.6f} {target} local={s.getsockname()[1]}")
            except OSError as e:
                if time.monotonic() > deadline:
                    log(f"C FAIL {now():.6f} {target} {e!r}")
                    break
                time.sleep(0.25)
        try:
            ready.wait(60)
        except threading.BrokenBarrierError:
            pass
        if sock is None:
            return
        if proto == "udp":
            def reader():
                while True:
                    try:
                        d = sock.recv(2048)
                    except OSError as e:
                        log(f"K ERR {now():.6f} {target} {e!r}")
                        time.sleep(0.1)
                        continue
                    p = d.split()
                    if len(p) == 3:
                        log(f"K {p[1].decode()} {p[2].decode()} {now():.6f} {target}")
            threading.Thread(target=reader, daemon=True).start()
        seq = 0
        nxt = time.monotonic()
        while not os.path.exists(stop) and time.monotonic() - begin < limit:
            if sid[:1] == "Q" and proto == "udp" and seq >= 1:
                time.sleep(0.1)  # Q: one datagram, then the receiver is the only side that sends
                continue
            seq += 1
            ts = now()
            msg = f"{sid} {seq} {ts:.6f}\n".encode()
            try:
                sock.send(msg)
                log(f"S {seq} {target} {ts:.6f} {now():.6f}")
            except OSError as e:
                log(f"S-ERR {seq} {target} {ts:.6f} {now():.6f} {e!r}")
                if proto == "tcp":
                    return  # the connection is gone; never reconnect
            nxt += 0.1
            d = nxt - time.monotonic()
            if d > 0:
                time.sleep(d)
        log(f"END {now():.6f} {target} seq={seq}")

    threads = [threading.Thread(target=one, args=(t,), daemon=True) for t in targets]
    for t in threads:
        t.start()
    try:
        ready.wait(60)
    except threading.BrokenBarrierError:
        pass
    log(f"READY {now():.6f}")
    for t in threads:
        t.join()
    log.flush()


def role_probe(argv):
    sid, proto, start_at, targets = argv[0], argv[1], float(argv[2]), argv[3].split(",")
    log = appender(f"/tmp/probe-{sid}.log")
    while now() < start_at:
        time.sleep(0.01)
    for attempt in range(3):
        for target in targets:
            t0 = now()
            m0 = time.monotonic()
            if proto == "tcp":
                s = socket.socket()
                s.settimeout(6)
                try:
                    s.connect((target, 8080))
                    res = "CONNECTED"
                except OSError as e:
                    res = f"{type(e).__name__} errno={e.errno}({errno.errorcode.get(e.errno, '?')}) {e}"
                finally:
                    s.close()
            else:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.settimeout(2)
                try:
                    s.connect((target, 8080))
                    s.send(f"{sid} {attempt} {now():.6f}\n".encode())
                    d = s.recv(2048)
                    res = f"ANSWER {d!r}"
                except OSError as e:
                    res = f"{type(e).__name__} errno={e.errno}({errno.errorcode.get(e.errno, '?')}) {e}"
                finally:
                    s.close()
            log(f"P {attempt} {target} start={t0:.6f} elapsed={time.monotonic() - m0:.3f} {res}")
        time.sleep(0.3)
    log(f"DONE {now():.6f}")
    log.flush()


if __name__ == "__main__":
    role = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("ROLE", "recv")
    rest = sys.argv[2:]
    if role == "recv":
        role_recv()
    elif role == "idle":
        role_idle()
    elif role == "send":
        role_send(rest)
    elif role == "probe":
        role_probe(rest)
