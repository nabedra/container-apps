#!/usr/bin/env python3
"""Peer RPCs with a worker's own certificate: a sender that holds the identity of one machine of the disposable cluster.

    python3 rpc.py SENDER_CONTAINER OUT.jsonl RECEIVER=IP[,RECEIVER=IP...] [SECONDS]

The certificate and key are read from the sender machine's `local.db` (`docker exec ... sqlite3 -readonly`) straight into
memory and handed to the TLS library through an anonymous in-memory file (`memfd`): they are never written to a file,
printed or logged. Only the cluster's two CA certificates (public) are used to verify the receivers.

For every receiver two flows send `GET /peer/v1/ping`, the lightest route a worker identity may call:
  - `keep`: one TLS connection that stays open and is used again for every request (an established session);
  - `new` : a new TLS connection for every request.
Each request is one JSON line: {"t0": start (ns, wall clock), "t1": end (ns), "r": receiver, "m": keep or new,
"st": HTTP status (0: no answer), "e": exception class if no answer, "g": connection generation (keep), "code": the
API error code of a refusal}. A request is "accepted" when the status is 200.
"""
import http.client
import json
import os
import signal
import ssl
import subprocess
import sys
import threading
import time

PORT = 7400
HEADERS = {"x-nca-daemon-version": "1.2.2", "X-NCA-API-Version": "3"}
RUN = True


def identity(container):
    """(cert PEM, key PEM, CA PEMs) of the machine in `container`, from its local.db. Nothing is printed."""
    out = {}
    for key in ("cert.pem", "key.pem", "ca.pem", "worker_ca.pem"):
        r = subprocess.run(["docker", "exec", container, "sqlite3", "-readonly", "/var/lib/nca/local.db",
                            f"select hex(value) from identity where key='{key}'"], capture_output=True, text=True, timeout=30)
        text = r.stdout.strip()
        if r.returncode or not text:
            raise SystemExit(f"identity row {key} missing on {container}")
        out[key] = bytes.fromhex(text)
    return out


def memfd_path(data):
    fd = os.memfd_create("sec047", 0)
    os.write(fd, data)
    return fd, f"/proc/self/fd/{fd}"


def context(ident):
    cfd, cpath = memfd_path(ident["cert.pem"])
    kfd, kpath = memfd_path(ident["key.pem"])
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.load_verify_locations(cadata=(ident["ca.pem"] + b"\n" + ident["worker_ca.pem"]).decode())
    ctx.load_cert_chain(cpath, kpath)
    os.close(cfd)
    os.close(kfd)
    return ctx


def short_code(body):
    try:
        js = json.loads(body)
        e = js.get("error", js)
        return e.get("code")
    except (ValueError, AttributeError):
        return None


def flow(ctx, receiver, ip, mode, out, lock, period):
    conn = None
    gen = 0
    while RUN:
        t0 = time.time_ns()
        rec = {"t0": t0, "r": receiver, "m": mode}
        try:
            if conn is None:
                conn = http.client.HTTPSConnection(ip, PORT, context=ctx, timeout=2)
                gen += 1
            conn.request("GET", "/peer/v1/ping", headers=HEADERS)
            resp = conn.getresponse()
            body = resp.read()
            rec["st"] = resp.status
            if resp.status >= 400:
                rec["code"] = short_code(body)
            if mode == "new" or resp.will_close:
                conn.close()
                conn = None
        except (OSError, ssl.SSLError, http.client.HTTPException) as e:
            rec["st"] = 0
            rec["e"] = type(e).__name__
            if conn is not None:
                try:
                    conn.close()
                except OSError:
                    pass
            conn = None
        rec["t1"] = time.time_ns()
        rec["g"] = gen
        with lock:
            out.write(json.dumps(rec, separators=(",", ":")) + "\n")
            out.flush()
        time.sleep(max(0.0, period - (time.time_ns() - t0) / 1e9))
    if conn is not None:
        conn.close()


def main():
    global RUN
    container, outpath, targets = sys.argv[1], sys.argv[2], sys.argv[3]
    seconds = float(sys.argv[4]) if len(sys.argv) > 4 else 86400.0
    ctx = context(identity(container))

    def stop(*_):
        global RUN
        RUN = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    lock = threading.Lock()
    threads = []
    with open(outpath, "a", buffering=1) as out:
        for item in targets.split(","):
            name, ip = item.split("=")
            threads.append(threading.Thread(target=flow, args=(ctx, name, ip, "keep", out, lock, 0.5), daemon=True))
            threads.append(threading.Thread(target=flow, args=(ctx, name, ip, "new", out, lock, 1.0), daemon=True))
        for t in threads:
            t.start()
        end = time.time() + seconds
        while RUN and time.time() < end:
            time.sleep(0.5)
        RUN = False
        for t in threads:
            t.join(timeout=5)


if __name__ == "__main__":
    main()
