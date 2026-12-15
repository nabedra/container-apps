#!/usr/bin/env python3
"""COR-077 pod program, delivered into every pod with ``files``. Standard library only.

``pod.py serve``    the container's command. Listens on TCP 80, 5432, 40000 and UDP 5353. Every request
                    (one line of text, the nonce) is answered with one JSON line that names this pod:
                    app, slot, hostname (the container id), its own address, the address the request came
                    to, the address and port it came from, protocol, port and the nonce. It also writes
                    /tmp/self.json (a loopback probe of its own four listeners, written once) and, for
                    the first EAGER_SECONDS after its start, probes every other pod the app's own name
                    resolves to, on all four ports, one attempt each, and logs each attempt in
                    /tmp/eager.jsonl (this is the "from the moment it is running" observation).
``pod.py probe``    reads one JSON object on stdin {set, src_slot, timeout, targets:[{slot, ip}]} and
                    probes every target on all four ports with ONE attempt each and a fixed timeout, all in
                    parallel, and prints one JSON line per attempt (raw reply, error text, times). It does
                    not judge the replies.
"""
import json
import os
import socket
import sys
import threading
import time

T0_WALL = time.time()
T0 = time.monotonic()
TCP_PORTS = (80, 5432, 40000)
UDP_PORTS = (5353,)
PORTS = [("tcp", p) for p in TCP_PORTS] + [("udp", p) for p in UDP_PORTS]
APP = os.environ.get("APP", "same")
SLOT = os.environ.get("NCA_SLOT", "?")
HOST = socket.gethostname()
EAGER_SECONDS = 45.0
EAGER_TIMEOUT = 1.0
LOCK = threading.Lock()
EAGER_SERVED = 0


def own_ip():
    try:
        return socket.gethostbyname(HOST)
    except OSError:
        return None


OWN = own_ip()


def answer(nonce, proto, port, local, peer):
    return json.dumps({"app": APP, "slot": SLOT, "host": HOST, "ip": OWN, "to": local, "peer": peer,
                       "proto": proto, "port": port, "echo": nonce}, separators=(",", ":")) + "\n"


def served(rec):
    # eager (E:) requests are only counted: there are thousands of them
    global EAGER_SERVED
    if rec["echo"].startswith("E:"):
        with LOCK:
            EAGER_SERVED += 1
        return
    with LOCK:
        with open("/tmp/served.jsonl", "a") as f:
            f.write(json.dumps({"t": time.time(), **rec}, separators=(",", ":")) + "\n")


def tcp_conn(conn, port):
    try:
        conn.settimeout(3)
        buf = b""
        while b"\n" not in buf and len(buf) < 512:
            chunk = conn.recv(512)
            if not chunk:
                break
            buf += chunk
        nonce = buf.split(b"\n")[0].decode("latin-1")
        local, peer = conn.getsockname()[0], list(conn.getpeername())
        conn.sendall(answer(nonce, "tcp", port, local, peer).encode())
        served({"proto": "tcp", "port": port, "peer": peer, "echo": nonce})
    except OSError:
        pass
    finally:
        conn.close()


def tcp_server(port):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("0.0.0.0", port))
    s.listen(256)
    while True:
        conn, _ = s.accept()
        threading.Thread(target=tcp_conn, args=(conn, port), daemon=True).start()


def udp_server(port):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("0.0.0.0", port))
    while True:
        data, peer = s.recvfrom(1024)
        nonce = data.split(b"\n")[0].decode("latin-1")
        s.sendto(answer(nonce, "udp", port, OWN, list(peer)).encode(), peer)
        served({"proto": "udp", "port": port, "peer": list(peer), "echo": nonce})


def attempt(ip, proto, port, nonce, timeout):
    """One attempt, one deadline. Returns (raw reply or None, error text or None, seconds)."""
    t = time.monotonic()
    deadline = t + timeout
    s = None
    try:
        if proto == "tcp":
            s = socket.create_connection((ip, port), timeout=timeout)
            s.settimeout(max(0.01, deadline - time.monotonic()))
            s.sendall((nonce + "\n").encode())
            buf = b""
            while b"\n" not in buf:
                s.settimeout(max(0.01, deadline - time.monotonic()))
                chunk = s.recv(1024)
                if not chunk:
                    return buf.decode("latin-1") or None, "closed" if not buf else None, time.monotonic() - t
                buf += chunk
            return buf.decode("latin-1"), None, time.monotonic() - t
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(timeout)
        s.connect((ip, port))
        s.send((nonce + "\n").encode())
        data = s.recv(1024)
        return data.decode("latin-1"), None, time.monotonic() - t
    except OSError as e:
        return None, f"{type(e).__name__}: {e}"[:120], time.monotonic() - t
    finally:
        if s is not None:
            s.close()


def good(raw, nonce, ip, proto, port):
    try:
        r = json.loads(raw)
    except (TypeError, ValueError):
        return False
    return r.get("echo") == nonce and r.get("ip") == ip and r.get("proto") == proto and r.get("port") == port


def self_check():
    out = {"t": time.time(), "host": HOST, "ip": OWN, "slot": SLOT, "ports": {}}
    for proto, port in PORTS:
        raw, err, dt = attempt("127.0.0.1", proto, port, f"L:{proto}{port}", 2.0)
        r = None
        try:
            r = json.loads(raw)
        except (TypeError, ValueError):
            pass
        out["ports"][f"{proto}/{port}"] = bool(r and r.get("echo") == f"L:{proto}{port}" and r.get("host") == HOST)
    out["ok"] = all(out["ports"].values())
    with open("/tmp/self.json", "w") as f:
        json.dump(out, f)


def eager():
    """From the start of the process: every cycle resolve the app's own name, probe every other address
    on four ports (one attempt, EAGER_TIMEOUT), log each attempt with the time since process start."""
    log = open("/tmp/eager.jsonl", "a", buffering=1)
    n = 0
    while time.monotonic() - T0 < EAGER_SECONDS:
        cycle = time.monotonic()
        try:
            peers = sorted({a[4][0] for a in socket.getaddrinfo(f"{APP}.internal", None, socket.AF_INET)})
            err = None
        except OSError as e:
            peers, err = [], f"{type(e).__name__}: {e}"[:80]
        peers = [p for p in peers if p != OWN]
        n += 1
        log.write(json.dumps({"k": "cycle", "dt": round(cycle - T0, 3), "peers": peers, "resolve_error": err}) + "\n")
        results = []

        def one(ip, proto, port):
            nonce = f"E:{SLOT}:{n}:{ip}:{proto}{port}"
            raw, e, took = attempt(ip, proto, port, nonce, EAGER_TIMEOUT)
            ok = raw is not None and good(raw, nonce, ip, proto, port)
            results.append({"k": "try", "dt": round(cycle - T0, 3), "peer": ip, "proto": proto, "port": port, "ok": ok,
                            "ms": round(took * 1000, 1), "err": e if not ok else None})

        threads = [threading.Thread(target=one, args=(ip, p, q)) for ip in peers for p, q in PORTS]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        for r in sorted(results, key=lambda r: (r["peer"], r["proto"], r["port"])):
            log.write(json.dumps(r, separators=(",", ":")) + "\n")
        time.sleep(0.25 if time.monotonic() - T0 < 10 else 1.0)
    log.write(json.dumps({"k": "end", "dt": round(time.monotonic() - T0, 3), "served_eager": EAGER_SERVED}) + "\n")
    log.close()


def serve():
    for p in TCP_PORTS:
        threading.Thread(target=tcp_server, args=(p,), daemon=True).start()
    for p in UDP_PORTS:
        threading.Thread(target=udp_server, args=(p,), daemon=True).start()
    with open("/tmp/start.json", "w") as f:
        json.dump({"t0_wall": T0_WALL, "host": HOST, "ip": OWN, "slot": SLOT}, f)
    time.sleep(0.3)
    self_check()
    eager()
    while True:
        time.sleep(3600)


def probe():
    req = json.load(sys.stdin)
    timeout = float(req["timeout"])
    out, lock = [], threading.Lock()

    def one(t, proto, port):
        nonce = f"S:{req['set']}:{req['src_slot']}>{t['slot']}:{proto}{port}"
        t_wall = time.time()
        raw, err, took = attempt(t["ip"], proto, port, nonce, timeout)
        row = {"set": req["set"], "src_slot": req["src_slot"], "dst_slot": t["slot"], "dst_ip": t["ip"], "proto": proto,
               "port": port, "nonce": nonce, "t": t_wall, "sec": round(took, 4), "raw": raw, "err": err}
        with lock:
            out.append(row)

    threads = [threading.Thread(target=one, args=(t, p, q)) for t in req["targets"] for p, q in PORTS]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    for row in sorted(out, key=lambda r: (r["dst_slot"], r["proto"], r["port"])):
        print(json.dumps(row, separators=(",", ":")))


if __name__ == "__main__":
    {"serve": serve, "probe": probe}[sys.argv[1]]()
