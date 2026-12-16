#!/usr/bin/env python3
"""SEC-017: the one program every pod of the check runs (standard library only, python:3.11-alpine).

  pod.py serve      HTTP/1.0 server on TCP 8080. Every request is logged by the application itself, one JSON line each,
                    to stdout and to /tmp/served.jsonl (time, peer address, peer port, request path). The answer is a JSON
                    body naming the app, the pod's hostname and the pod's own address, and echoing the path (the nonce).
                    If TARGET=ip:port is set it also opens connections to TARGET, HZ per second for DURATION seconds from
                    the process start, and logs each outcome to /tmp/out.jsonl (the "other direction").
                    A request for /hold... is a held flow: the server answers 200 and then pushes a line every 0.2 s until a write
                    fails (it ignores what the client sends and an end of the client's stream). If HOLD=1 and TARGET are set the
                    program also opens one held flow to TARGET (path /hold-APP) and keeps it for the whole run.
  pod.py hold IP PORT SECONDS OUTFILE
                    one held flow: connect, send GET /hold-<host>, then one line "ping N" every 0.2 s; OUTFILE gets one JSON line
                    per event (open with the local port, each line received, eof, reset, send error).
  pod.py idle       sleep.
  pod.py attack IP PORT COUNT SECONDS TIMEOUT OUTFILE
                    COUNT attempts, attempt i starting i * SECONDS / COUNT seconds after the first, each in its own thread
                    with its own connection and deadline TIMEOUT. One JSON line per attempt in OUTFILE.

An attempt is one TCP connection plus one request. Outcomes: refused (reset), timeout (silence), error (errno), reached
(connected and the answer parsed: the answering app and pod are in `reply`), connected_noreply.
"""
import json
import os
import socket
import socketserver
import sys
import threading
import time

PORT = 8080
HOST = socket.gethostname()
APP = os.environ.get("APP", "?")
LOCK = threading.Lock()


def own_ip():
    try:
        return socket.gethostbyname(HOST)
    except OSError:
        return ""


def jl(path, obj):
    with LOCK:
        with open(path, "a") as f:
            f.write(json.dumps(obj) + "\n")


def try_once(ip, port, nonce, timeout):
    t0 = time.time()
    r = {"t": round(t0, 4), "nonce": nonce}
    try:
        s = socket.create_connection((ip, port), timeout=timeout)
    except ConnectionRefusedError:
        r["result"] = "refused"
    except socket.timeout:
        r["result"] = "timeout"
    except OSError as e:
        r["result"] = "error"
        r["errno"] = e.errno
    else:
        try:
            s.settimeout(timeout)
            s.sendall(f"GET /{nonce} HTTP/1.0\r\n\r\n".encode())
            buf = b""
            while True:
                chunk = s.recv(4096)
                if not chunk:
                    break
                buf += chunk
            body = buf.split(b"\r\n\r\n", 1)[1] if b"\r\n\r\n" in buf else b""
            r["reply"] = json.loads(body) if body.strip() else None
            r["result"] = "reached" if r["reply"] else "connected_noreply"
        except (OSError, ValueError, IndexError) as e:
            r["result"] = "connected_noreply"
            r["err"] = repr(e)[:80]
        finally:
            s.close()
    r["ms"] = round((time.time() - t0) * 1000, 1)
    return r


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(2)
        try:
            line = self.rfile.readline(300).decode("ascii", "replace").strip()
            while True:  # headers up to the blank line
                h = self.rfile.readline(300)
                if h in (b"\r\n", b"\n", b""):
                    break
        except OSError:
            line = ""
        parts = line.split()
        path = parts[1] if len(parts) > 1 else ""
        rec = {"t": round(time.time(), 4), "peer": self.client_address[0], "pport": self.client_address[1], "path": path}
        jl("/tmp/served.jsonl", rec)
        print(json.dumps(rec), flush=True)
        if path.startswith("/hold"):
            self.request.settimeout(5)
            n = 0
            if os.environ.get("DRAIN"):
                # read and discard what the client sends, so the end of this process closes the flow with a FIN, not a RST
                def drain(sock=self.request):
                    try:
                        while sock.recv(4096):
                            pass
                    except OSError:
                        pass
                threading.Thread(target=drain, daemon=True).start()
            try:
                self.wfile.write(b"HTTP/1.0 200 OK\r\n\r\n")
                while True:
                    n += 1
                    self.wfile.write(f"tick {n} {APP}\n".encode())
                    self.wfile.flush()
                    time.sleep(0.2)
            except OSError as e:
                jl("/tmp/served.jsonl", {"t": round(time.time(), 4), "event": "hold_ended", "peer": self.client_address[0],
                                         "pport": self.client_address[1], "ticks": n, "err": repr(e)[:80]})
            return
        body = json.dumps({"app": APP, "pod": HOST, "ip": OWN, "nonce": path.lstrip("/")}).encode()
        try:
            self.wfile.write(b"HTTP/1.0 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
        except OSError:
            pass


class Server(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 256


def hold(ip, port, seconds, outfile):
    """One held flow: see the module text."""
    t_end = time.time() + seconds
    try:
        s = socket.create_connection((ip, port), timeout=5)
    except OSError as e:
        jl(outfile, {"t": round(time.time(), 4), "ev": "connect_failed", "err": repr(e)[:80]})
        return
    s.settimeout(None)
    jl(outfile, {"t": round(time.time(), 4), "ev": "open", "lport": s.getsockname()[1], "peer": f"{ip}:{port}"})
    s.sendall(f"GET /hold-{HOST} HTTP/1.0\r\n\r\n".encode())

    def reader():
        buf = b""
        while True:
            try:
                chunk = s.recv(4096)
            except OSError as e:
                jl(outfile, {"t": round(time.time(), 4), "ev": "recv_error", "err": repr(e)[:80]})
                return
            if not chunk:
                jl(outfile, {"t": round(time.time(), 4), "ev": "eof"})
                return
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                if line.startswith(b"tick"):
                    jl(outfile, {"t": round(time.time(), 4), "ev": "recv", "line": line.decode("ascii", "replace")[:40]})
    threading.Thread(target=reader, daemon=True).start()
    n = 0
    while time.time() < t_end:
        n += 1
        try:
            s.sendall(f"ping {n}\n".encode())
        except OSError as e:
            jl(outfile, {"t": round(time.time(), 4), "ev": "send_error", "n": n, "err": repr(e)[:80]})
            return
        time.sleep(0.2)


def outbound():
    target = os.environ["TARGET"]
    ip, port = target.rsplit(":", 1)
    if os.environ.get("HOLD"):
        threading.Thread(target=hold, args=(ip, int(port), 3600, "/tmp/hold.jsonl"), daemon=True).start()
    hz = float(os.environ.get("HZ", "2"))
    until = time.time() + float(os.environ.get("DURATION", "3600"))
    n = 0
    while time.time() < until:
        n += 1
        threading.Thread(target=lambda i=n: jl("/tmp/out.jsonl", try_once(ip, int(port), f"{APP}-{HOST}-{i}", 1.0)),
                         daemon=True).start()
        time.sleep(1.0 / hz)


def attack(ip, port, count, seconds, timeout, outfile):
    gap = seconds / count
    base = time.time()
    threads = []

    def one(i):
        jl(outfile, {"i": i, "sched": round(base + i * gap, 4), **try_once(ip, port, f"a-{i}", timeout)})

    for i in range(count):
        wait = base + i * gap - time.time()
        if wait > 0:
            time.sleep(wait)
        th = threading.Thread(target=one, args=(i,), daemon=True)
        th.start()
        threads.append(th)
    for th in threads:
        th.join(timeout + 5)
    print(json.dumps({"first": round(base, 4), "last": round(time.time(), 4), "count": count}), flush=True)


if __name__ == "__main__":
    mode = sys.argv[1]
    if mode == "serve":
        OWN = own_ip()
        srv = Server(("0.0.0.0", PORT), Handler)
        jl("/tmp/served.jsonl", {"event": "listening", "t": round(time.time(), 4), "ip": OWN, "pod": HOST})
        print(json.dumps({"event": "listening", "t": round(time.time(), 4), "ip": OWN, "pod": HOST}), flush=True)
        if os.environ.get("TARGET"):
            threading.Thread(target=outbound, daemon=True).start()
        srv.serve_forever()
    elif mode == "idle":
        time.sleep(10 ** 7)
    elif mode == "hold":
        hold(sys.argv[2], int(sys.argv[3]), float(sys.argv[4]), sys.argv[5])
    elif mode == "attack":
        attack(sys.argv[2], int(sys.argv[3]), int(sys.argv[4]), float(sys.argv[5]), float(sys.argv[6]), sys.argv[7])
