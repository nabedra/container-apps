#!/usr/bin/env python3
"""FT-026 load generator: a fixed rate of requests to one ingress machine, every request logged.

  client.py --ip IP --root ROOT.pem --out requests.tsv [--stop-file F] [--https-rate 5] [--http-rate 1]

The HTTPS requests go to IP:443 for web.ft026.test (route https="internal"), at --https-rate per second; the HTTP
requests go to IP:80 for plain.ft026.test (route https=False), at --http-rate per second. Each request is its own TCP
connection (and TLS handshake, verified against the proxy's own root with the host name checked, no partial chains) and
is started on a fixed schedule, so a slow answer never delays the next request. GET / with `Connection: close`; the pod
answers 200 with one JSON line naming itself.

One line per request in the output, tab separated, written when the request ends:
  t_start     epoch seconds when the connection attempt began (3 decimals)
  kind        https | http
  seq         number of the request of its kind
  status      HTTP status, 0 when no answer was read
  pod         the pod's host name and address from the JSON body ("main-0@100.64.3.2"), empty if none
  latency_ms  from the connection attempt to the end of the body
  cert_sha256 SHA-256 of the DER of the leaf the server presented (https only)
  error       the exception, or the first 60 bytes of a body that is not the pod's JSON; empty when the request was fine

Runs until the stop file exists or SIGTERM. Standard library only.
"""
import argparse
import hashlib
import http.client
import json
import os
import signal
import socket
import ssl
import sys
import threading
import time

HTTPS_DOMAIN = "web.ft026.test"
HTTP_DOMAIN = "plain.ft026.test"
CONNECT_TIMEOUT = 5.0
IO_TIMEOUT = 10.0


def request(kind, seq, ip, ctx, out, lock):
    domain, port = (HTTPS_DOMAIN, 443) if kind == "https" else (HTTP_DOMAIN, 80)
    t_start = time.time()
    p0 = time.perf_counter()
    status, pod, fp, err = 0, "", "", ""
    sock = None
    try:
        sock = socket.create_connection((ip, port), timeout=CONNECT_TIMEOUT)
        if kind == "https":
            sock = ctx.wrap_socket(sock, server_hostname=domain)
            fp = hashlib.sha256(sock.getpeercert(binary_form=True)).hexdigest()
        sock.settimeout(IO_TIMEOUT)
        conn = http.client.HTTPConnection(domain, port, timeout=IO_TIMEOUT)
        conn.sock = sock
        conn.request("GET", f"/?seq={seq}", headers={"Host": domain, "Connection": "close"})
        resp = conn.getresponse()
        body = resp.read()
        status = resp.status
        try:
            info = json.loads(body.decode().splitlines()[0])
            pod = f"{info['pod']}@{info['addr']}"
        except Exception:
            err = "body " + repr(body[:60].decode("latin-1"))
        if status != 200 and not err:
            err = f"status {status}"
    except Exception as e:  # every failure is logged, none is retried
        err = f"{type(e).__name__}: {e}"[:160].replace("\t", " ").replace("\n", " ")
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
    latency = (time.perf_counter() - p0) * 1000
    line = f"{t_start:.3f}\t{kind}\t{seq}\t{status}\t{pod}\t{latency:.1f}\t{fp}\t{err}\n"
    with lock:
        out.write(line)


def schedule(kind, rate, ip, ctx, out, lock, stop, t0):
    interval = 1.0 / rate
    k = 0
    while not stop.is_set():
        due = t0 + k * interval
        delay = due - time.time()
        if delay > 0 and stop.wait(delay):
            break
        k += 1
        threading.Thread(target=request, args=(kind, k, ip, ctx, out, lock), daemon=True).start()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ip", required=True)
    ap.add_argument("--root", required=True, help="PEM of the proxy's local root, read from the ingress machine")
    ap.add_argument("--out", required=True)
    ap.add_argument("--stop-file")
    ap.add_argument("--https-rate", type=float, default=5.0)
    ap.add_argument("--http-rate", type=float, default=1.0)
    args = ap.parse_args()
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.load_verify_locations(cafile=args.root)
    ctx.verify_flags &= ~ssl.VERIFY_X509_PARTIAL_CHAIN
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    lock = threading.Lock()
    with open(args.out, "w", buffering=1) as out:
        out.write("t_start\tkind\tseq\tstatus\tpod\tlatency_ms\tcert_sha256\terror\n")
        t0 = time.time() + 0.5
        threads = [threading.Thread(target=schedule, args=("https", args.https_rate, args.ip, ctx, out, lock, stop, t0)),
                   threading.Thread(target=schedule, args=("http", args.http_rate, args.ip, ctx, out, lock, stop, t0))]
        for t in threads:
            t.start()
        while not stop.is_set():
            if args.stop_file and os.path.exists(args.stop_file):
                stop.set()
            time.sleep(0.2)
        for t in threads:
            t.join()
        time.sleep(IO_TIMEOUT + CONNECT_TIMEOUT + 1)  # let the last requests end and be written
    return 0


if __name__ == "__main__":
    sys.exit(main())
