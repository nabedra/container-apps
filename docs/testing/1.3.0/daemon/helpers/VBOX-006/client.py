"""A guest client that keeps the responses in memory across sleep and fork."""
import base64
from contextlib import closing
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import ssl
import sys
import time
from urllib.parse import urlsplit

bundle = "/etc/ssl/certs/ca-certificates.crt"
own = ssl.create_default_context(cafile=bundle)
addr = "11.55.0.1"


def handshake(ctx):
    with socket.create_connection((addr, 443), timeout=12) as tcp:
        with ctx.wrap_socket(tcp, server_hostname="exact.test"):
            return 1


def trust():
    local = handshake(own)
    other = ssl.create_default_context(cafile="/fixture/peer.crt")
    try:
        foreign = handshake(other)
    except ssl.SSLCertVerificationError:
        foreign = 0
    standin = bool(re.fullmatch(r"nca-secret-[0-9a-f]{64}", os.environ["ACCESS"]))
    print(json.dumps([local, foreign, int(standin)]))


def send(url):
    target = urlsplit(url)
    host = target.hostname
    port = 443 if target.scheme == "https" else 80
    assert host in ("exact.test", "second.test")
    value = os.environb[b"ACCESS"]
    auth = b"Bearer " + value
    if target.path == "/basic":
        auth = b"Basic " + base64.b64encode(b"id:" + value)
    tcp = socket.create_connection((addr, port), timeout=12)
    if port == 443:
        tcp = own.wrap_socket(tcp, server_hostname=host)
    with tcp, closing(http.client.HTTPConnection(host)) as conn:
        conn.sock = tcp
        conn.request("POST", target.path, body=value, headers={"Authorization": auth, "Connection": "close"})
        response = conn.getresponse()
        data = response.read()
        replies.append(response.headers.as_bytes() + data)
        if target.path == "/echo":
            assert data.startswith(b"Bearer ") and data == response.getheader("X-Echo").encode()
        else:
            assert data == b"ok"
        if target.path == "/redirect":
            assert response.status == 307
            location = response.getheader("Location")
            assert location == "https://second.test/follow"
            send(location)
        else:
            assert response.status == 200


if sys.argv[1] == "trust":
    trust()
else:
    # Only the second host needs local fixture trust. Use this process alone.
    own.load_verify_locations(cafile="/fixture/origin-ca.crt")
    replies = []
    for url in ["https://exact.test/echo", "https://exact.test/basic", "http://exact.test/plain",
                "https://second.test/second", "https://exact.test/redirect"]:
        send(url)
    Path("/fixture/responses").write_bytes(b"\n".join(replies))
    from scan import memory
    # Both stay in this process: a value the memory search has to find, and
    # one that exists nowhere else, so that a new process could not know it.
    known = Path("/fixture/known").read_bytes()
    identity = secrets.token_hex(16)
    print("received", len(replies), known.decode(), flush=True)
    for phase in ("used", "woken", "forked"):
        while not Path("/fixture/request-" + phase).exists():
            time.sleep(.1)
        tmp = Path("/fixture/counts.tmp")
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        tmp.write_text(json.dumps([[boot, os.getpid(), identity], memory()]))
        tmp.rename("/fixture/counts-" + phase)
    # The host still has to find this program running after the last search.
    signal.pause()
