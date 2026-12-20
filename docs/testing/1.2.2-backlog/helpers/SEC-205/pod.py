#!/usr/bin/env python3
"""SEC-205: the one program every pod of the check runs (standard library only, python:3.11-alpine).

  pod.py serve
      Listens on TCP and UDP on three ports: the app's primary port (PORT), its metrics port (METRICS_PORT, when set) and an
      "other" port (9100). Every TCP connection is answered with an HTTP/1.0 200 whose body is one line
      "R <app> <pod> <kind> <path>" (kind is primary, metrics or other: the listener that answered), so a plain probe, a
      daemon health check and a request through the ingress all work. Every UDP datagram is answered with
      "R <app> <pod> <kind> <datagram>". Nothing is logged: the check counts packets with tcpdump in the pod's namespace.
      The boot sweep of a new pod is /opt/boot.sh (a shell script started before this process, see there); this process
      adds the lines "py UPTIME WALLCLOCK" (its first line of code) and "listening UPTIME" (listeners up) to /tmp/boot.tsv.

  pod.py probe
      (mode "until" also takes "armed": a file made when every case has had its first attempt, so the caller knows the
      probes were running, and failing, before it acts.)
      Reads one JSON document on stdin {"mode": "once"|"until", "cases": [...], ...}, runs every case in its own thread,
      and prints one JSON list on stdout. A case is {"id", "proto": "tcp"|"udp"|"dns", "ip", "port", "nonce"} (dns: "name").
      mode "once": one attempt per case, TCP connect deadline "timeout" seconds (default 3), then the answer line.
        TCP result: outcome ok (connected and answered; "reply" holds the line), reset (ECONNREFUSED), timeout, unreach
        (EHOSTUNREACH / ENETUNREACH / ECONNRESET after connect...), noreply (connected, no answer), error; "ms".
        UDP result: ok (the echo of the datagram came back), icmp (an ICMP error came back: errno), noanswer.
        DNS result: addresses (list), or error.
      mode "until": every "interval" seconds a fresh attempt per case until it succeeds or "deadline" seconds have passed:
        {"first_ok": epoch or null, "attempts": n, "fails_before": n, "first_fail": epoch}.

  pod.py cat FILE      prints a file (the boot log).
"""
import json
import os
import socket
import sys
import threading
import time

T0 = time.time()
UP0 = open("/proc/uptime").read().split()[0]
APP = os.environ.get("APP", "?")
HOST = socket.gethostname()
PORT = int(os.environ.get("PORT", "8080"))
METRICS = int(os.environ.get("METRICS_PORT", "0") or 0)
OTHER = 9100
LOCK = threading.Lock()


def jl(path, obj):
    with LOCK:
        with open(path, "a") as f:
            f.write(json.dumps(obj) + "\n")


# ------------------------------------------------------------------------------------------------ the attempts

def tcp_attempt(ip, port, nonce, timeout):
    """One TCP attempt: connect, ask, read the answer line. Returns a dict."""
    t0 = time.time()
    r = {"t": round(t0, 4)}
    try:
        s = socket.create_connection((ip, port), timeout=timeout)
    except ConnectionRefusedError:
        r["outcome"] = "reset"
    except socket.timeout:
        r["outcome"] = "timeout"
    except OSError as e:
        r["outcome"] = "unreach" if e.errno in (113, 101) else "error"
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
            line = body.decode("ascii", "replace").strip()
            if line.startswith("R "):
                r["outcome"], r["reply"] = "ok", line[:120]
            else:
                r["outcome"] = "noreply"
        except OSError as e:
            r["outcome"] = "noreply"
            r["errno"] = e.errno
        finally:
            s.close()
    r["ms"] = round((time.time() - t0) * 1000, 1)
    return r


def udp_attempt(ip, port, nonce, timeout):
    t0 = time.time()
    r = {"t": round(t0, 4)}
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.settimeout(timeout)
        s.connect((ip, port))
        s.send(nonce.encode())
        data = s.recv(2048)
        line = data.decode("ascii", "replace").strip()
        r["outcome"], r["reply"] = ("ok" if line.endswith(nonce) else "noanswer"), line[:120]
    except socket.timeout:
        r["outcome"] = "noanswer"
    except OSError as e:
        r["outcome"], r["errno"] = "icmp", e.errno
    finally:
        s.close()
    r["ms"] = round((time.time() - t0) * 1000, 1)
    return r


def dns_attempt(name):
    t0 = time.time()
    out = {"t": round(t0, 4)}

    def run():
        try:
            infos = socket.getaddrinfo(name, None, socket.AF_INET, socket.SOCK_STREAM)
            out["addresses"] = sorted({i[4][0] for i in infos})
        except socket.gaierror as e:
            out["addresses"] = []
            out["error"] = f"gaierror {e.errno}"
        except OSError as e:
            out["addresses"] = []
            out["error"] = repr(e)[:60]

    th = threading.Thread(target=run, daemon=True)
    th.start()
    th.join(12)
    if th.is_alive():
        out["addresses"], out["error"] = [], "no answer in 12 s"
    out["ms"] = round((time.time() - t0) * 1000, 1)
    return out


def attempt(case, timeout):
    if case["proto"] == "tcp":
        return tcp_attempt(case["ip"], case["port"], case["nonce"], timeout)
    if case["proto"] == "udp":
        return udp_attempt(case["ip"], case["port"], case["nonce"], timeout)
    return dns_attempt(case["name"])


def ok(r):
    return r.get("outcome") == "ok"


def probe():
    req = json.load(sys.stdin)
    cases = req["cases"]
    mode = req.get("mode", "once")
    results = [None] * len(cases)
    firsts = [0]  # cases whose first attempt has ended; the "armed" file is made when it is all of them
    gate = threading.Semaphore(int(req.get("parallel", 48)))

    def one(i):
        c = cases[i]
        if mode == "once":
            with gate:
                r = attempt(c, float(req.get("timeout", 3.0)))
            results[i] = {"id": c["id"], **r}
            return
        until = time.time() + float(req.get("deadline", 10))
        every = float(req.get("interval", 0.1))
        n = fails = 0
        first_fail = None
        while True:
            n += 1
            r = attempt(c, float(req.get("timeout", 0.4)))
            if n == 1:
                with LOCK:
                    firsts[0] += 1
                    if req.get("armed") and firsts[0] == len(cases):
                        open(req["armed"], "w").close()
            if ok(r):
                results[i] = {"id": c["id"], "first_ok": r["t"], "attempts": n, "fails_before": fails, "first_fail": first_fail,
                              "reply": r.get("reply")}
                return
            fails += 1
            first_fail = first_fail or r["t"]
            if time.time() >= until:
                results[i] = {"id": c["id"], "first_ok": None, "attempts": n, "fails_before": fails, "first_fail": first_fail,
                              "last": r.get("outcome")}
                return
            time.sleep(every)

    ths = [threading.Thread(target=one, args=(i,), daemon=True) for i in range(len(cases))]
    for th in ths:
        th.start()
    for th in ths:
        th.join()
    print(json.dumps(results), flush=True)


# ------------------------------------------------------------------------------------------------ the servers

def handle_tcp(conn, kind):
    try:
        conn.settimeout(2)
        path = ""
        try:
            buf = b""
            while b"\n" not in buf and len(buf) < 600:
                chunk = conn.recv(600)
                if not chunk:
                    break
                buf += chunk
            parts = buf.split(b"\n", 1)[0].decode("ascii", "replace").split()
            path = parts[1] if len(parts) > 1 else ""
            while b"\r\n\r\n" not in buf and len(buf) < 4000:  # drain the headers so the close is a FIN, not a reset
                chunk = conn.recv(1000)
                if not chunk:
                    break
                buf += chunk
        except OSError:
            pass
        body = f"R {APP} {HOST} {kind} {path[:60]}\n".encode()
        try:
            conn.sendall(b"HTTP/1.0 200 OK\r\nContent-Type: text/plain\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
        except OSError:
            pass
    finally:
        conn.close()


def tcp_server(port, kind):
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("0.0.0.0", port))
    s.listen(512)
    while True:
        conn, _ = s.accept()
        threading.Thread(target=handle_tcp, args=(conn, kind), daemon=True).start()


def udp_server(port, kind):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("0.0.0.0", port))
    while True:
        data, peer = s.recvfrom(2048)
        try:
            s.sendto(f"R {APP} {HOST} {kind} ".encode() + data[:200], peer)
        except OSError:
            pass


def up():
    return open("/proc/uptime").read().split()[0]


def serve():
    with open("/tmp/boot.tsv", "a") as f:
        f.write(f"py {UP0} {T0}\n")
    ports = [(PORT, "primary"), (OTHER, "other")] + ([(METRICS, "metrics")] if METRICS else [])
    for port, kind in ports:
        threading.Thread(target=tcp_server, args=(port, kind), daemon=True).start()
        threading.Thread(target=udp_server, args=(port, kind), daemon=True).start()
    with open("/tmp/boot.tsv", "a") as f:
        f.write(f"listening {up()}\n")
    time.sleep(10 ** 7)


if __name__ == "__main__":
    mode = sys.argv[1]
    if mode == "serve":
        serve()
    elif mode == "probe":
        probe()
    elif mode == "cat":
        sys.stdout.write(open(sys.argv[2]).read())
