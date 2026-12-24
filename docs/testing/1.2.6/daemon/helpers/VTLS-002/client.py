#!/usr/bin/env python3
"""The visitor of VTLS-002: new TLS connections at a steady rate to every ingress machine, for every domain.

  client.py --cafile root.pem --out handshakes.jsonl --target m1=10.0.0.11:443 ... --domain a.test ...

One line for each connection: when it started, whether chain, name and dates held, and what was presented.
`--rate` is per machine and domain. Standard library only. SIGTERM ends it.
"""
import argparse, json, os, signal, socket, ssl, sys, tempfile, threading, time

ap = argparse.ArgumentParser()
ap.add_argument("--cafile", required=True)
ap.add_argument("--out", required=True)
ap.add_argument("--target", action="append", required=True, help="name=address:port")
ap.add_argument("--domain", action="append", required=True)
ap.add_argument("--rate", type=float, default=5.0)
ap.add_argument("--timeout", type=float, default=4.0)
a = ap.parse_args()

verify = ssl.create_default_context(cafile=a.cafile)
# Chain, name and dates, as a browser does; not the pedantry of RFC 5280 that newer Pythons add.
verify.verify_flags &= ~getattr(ssl, "VERIFY_X509_STRICT", 0)
look = ssl.create_default_context()
look.check_hostname = False
look.verify_mode = ssl.CERT_NONE

out = open(a.out, "a", buffering=1)
lock = threading.Lock()
stop = threading.Event()
signal.signal(signal.SIGTERM, lambda *_: stop.set())
signal.signal(signal.SIGINT, lambda *_: stop.set())


def seconds(text):
    return ssl.cert_time_to_seconds(text)


def presented(address, port, domain):
    """What a machine presents, without judging it: for the record of a handshake that failed."""
    with socket.create_connection((address, port), timeout=a.timeout) as s:
        with look.wrap_socket(s, server_hostname=domain) as tls:
            pem = ssl.DER_cert_to_PEM_cert(tls.getpeercert(binary_form=True))
    with tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False) as f:
        f.write(pem)
    try:
        return ssl._ssl._test_decode_cert(f.name)
    finally:
        os.unlink(f.name)


def described(cert):
    return {"serial": int(cert["serialNumber"], 16), "not_before": seconds(cert["notBefore"]),
            "not_after": seconds(cert["notAfter"])}


def one(machine, address, port, domain, start):
    line = {"t": start, "machine": machine, "domain": domain, "ok": False}
    try:
        with socket.create_connection((address, port), timeout=a.timeout) as s:
            with verify.wrap_socket(s, server_hostname=domain) as tls:
                line.update(described(tls.getpeercert()), ok=True)
    except ssl.SSLCertVerificationError as e:
        line["error"] = "verify: " + e.verify_message
        try:
            line.update(described(presented(address, port, domain)))
        except Exception as again:
            line["looked"] = type(again).__name__
    except Exception as e:
        line["error"] = f"{type(e).__name__}: {e}"[:200]
    line["done"] = time.time()
    with lock:
        out.write(json.dumps(line) + "\n")


def steady(machine, address, port, domain):
    # A thread for each connection, so that one that hangs does not lower the rate of the others.
    due = time.time()
    while not stop.is_set():
        threading.Thread(target=one, args=(machine, address, port, domain, time.time()), daemon=True).start()
        due += 1 / a.rate
        if due < time.time() - 1:
            due = time.time()
        stop.wait(max(0.0, due - time.time()))


threads = []
for target in a.target:
    name, _, where = target.partition("=")
    address, _, port = where.rpartition(":")
    for domain in a.domain:
        threads.append(threading.Thread(target=steady, args=(name, address, int(port), domain), daemon=True))
for t in threads:
    t.start()
while not stop.is_set():
    time.sleep(0.2)
time.sleep(a.timeout + 0.5)
