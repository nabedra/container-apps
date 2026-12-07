#!/usr/bin/env python3
"""Send a finite list of ordinary fixture exchanges from a workload container."""

import errno
import hashlib
import json
import socket
import sys
import time
import urllib.request


def call(kind, target, port=0, callback=False, timeout=2):
    note = b"callback\n" if callback else b"hello\n"
    if kind == "http":
        with urllib.request.urlopen(f"http://{target}:{port}/", timeout=timeout) as answer:
            return {"status": answer.status, **json.load(answer)}
    if kind == "tcp":
        with socket.create_connection((target, port), timeout=timeout) as connection:
            connection.settimeout(timeout)
            connection.sendall(note)
            return json.loads(connection.makefile("rb").readline())
    if kind == "udp":
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as connection:
            connection.settimeout(timeout)
            connection.sendto(note, (target, port))
            return json.loads(connection.recvfrom(1024)[0])
    if kind == "dns":
        try:
            answers = socket.getaddrinfo(target, None, family=socket.AF_INET, type=socket.SOCK_STREAM)
        except socket.gaierror as error:
            if error.errno in (socket.EAI_NONAME, socket.EAI_NODATA):
                return {"addresses": []}
            raise
        return {"addresses": sorted({row[4][0] for row in answers})}
    if kind == "stream":
        data = bytes([0xA5]) * 1024**2
        checksum = hashlib.sha256()
        with socket.create_connection((target, port), timeout=5) as connection:
            connection.settimeout(5)
            started = time.monotonic()
            connection.sendall(b"hash 268435456\n")
            for _ in range(256):
                connection.sendall(data)
                checksum.update(data)
            remote = json.loads(connection.makefile("rb").readline())
            return {"transferred": remote["bytes"], "remote_sha256": remote["sha256"],
                    "local_sha256": checksum.hexdigest(), "elapsed_s": time.monotonic() - started}
    if kind == "mtu":
        with open("/sys/class/net/eth0/mtu", encoding="ascii") as size:
            mtu = int(size.read())
        payload = b"m" * (mtu - 28)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as connection:
            # Linux IPv4 IP_MTU_DISCOVER=10 and IP_PMTUDISC_DO=2.
            connection.setsockopt(socket.IPPROTO_IP, 10, 2)
            connection.settimeout(0.3)
            delivered = 0
            for _ in range(100):
                connection.sendto(payload, (target, port))
                try:
                    delivered += connection.recvfrom(65536)[0] == payload
                except TimeoutError:
                    continue
            oversized_errno = None
            try:
                connection.sendto(payload + b"m", (target, port))
            except OSError as error:
                oversized_errno = error.errno
            return {"mtu": mtu, "delivered": delivered, "sent": 100,
                    "oversized_errno": oversized_errno, "message_too_long": oversized_errno == errno.EMSGSIZE}
    raise ValueError(f"unknown exchange {kind!r}")


def main():
    operations = json.loads(sys.argv[1])
    results = []
    for operation in operations:
        interval = operation.pop("interval", 0)
        started = time.monotonic()
        try:
            reply = call(**operation)
        except (OSError, ValueError) as error:
            reply = {"error": type(error).__name__, "detail": str(error)}
        results.append({"operation": operation, "reply": reply, "elapsed_s": time.monotonic() - started,
                        "observed_monotonic_ns": time.monotonic_ns()})
        if interval:
            time.sleep(max(0, interval - (time.monotonic() - started)))
    print(json.dumps(results), flush=True)


if __name__ == "__main__":
    main()
