#!/usr/bin/env python3
"""Send ordinary authenticated peer pings from one isolated machine identity.

Run inside a Python container on that machine's host network, mounting a closed
fixture-only SQLite backup read-only at /fixture. Output is status/timing
metadata only; client credentials never leave the fixture or appear in logs.
"""
import http.client
import json
import os
import signal
import socket
import sqlite3
import ssl
import sys
import tempfile
import time

target = sys.argv[1]
duration = float(sys.argv[2])
fixture_dir = os.environ.get("NCA_PROBE_FIXTURE_DIR", "/fixture")
port = int(os.environ.get("NCA_PROBE_PORT", "7400"))
db = sqlite3.connect(f"file:{fixture_dir}/local.db?mode=ro&immutable=1", uri=True)
keys = dict(db.execute("SELECT key,value FROM identity WHERE key IN ('ca.pem','worker_ca.pem','cert.pem','key.pem')"))
if set(keys) != {"ca.pem", "worker_ca.pem", "cert.pem", "key.pem"}:
    raise SystemExit("fixture identity incomplete")
running = True


def stop(*_):
    global running
    running = False


signal.signal(signal.SIGTERM, stop)
signal.signal(signal.SIGINT, stop)
with tempfile.TemporaryDirectory(prefix="nca-peer-probe-") as temp:
    paths = {}
    for name, value in keys.items():
        path = os.path.join(temp, name)
        with open(path, "wb") as out:
            out.write(value.encode() if isinstance(value, str) else value)
        os.chmod(path, 0o600)
        paths[name] = path
    del keys
    # Voters and ordinary workers use distinct issuing CAs for server certs.
    context = ssl.create_default_context(cafile=paths["ca.pem"])
    context.load_verify_locations(cafile=paths["worker_ca.pem"])
    context.load_cert_chain(paths["cert.pem"], paths["key.pem"])
    connection = None
    generation = 0
    started = time.monotonic()
    deadline = started + duration
    next_tick = started
    while running and time.monotonic() < deadline:
        next_tick += 1
        record = {"monotonic_ns": time.monotonic_ns(), "utc_ns": time.time_ns()}
        try:
            if connection is None:
                raw = socket.create_connection((target, port), timeout=2)
                tls = context.wrap_socket(raw, server_hostname="nca-peer")
                connection = http.client.HTTPConnection("nca-peer", timeout=2)
                connection.sock = tls
                generation += 1
            connection.request("GET", "/peer/v1/ping")
            response = connection.getresponse()
            response.read()
            record.update(status=response.status, connection_generation=generation)
            if response.will_close:
                connection.close()
                connection = None
        except (OSError, ssl.SSLError, http.client.HTTPException) as error:
            record.update(transport_error=type(error).__name__, connection_generation=generation)
            if isinstance(error, ssl.SSLCertVerificationError):
                record["verify_code"] = error.verify_code
            if connection is not None:
                connection.close()
            connection = None
        record["completed_monotonic_ns"] = time.monotonic_ns()
        print(json.dumps(record, separators=(",", ":")), flush=True)
        time.sleep(max(0, next_tick - time.monotonic()))
    if connection is not None:
        connection.close()
