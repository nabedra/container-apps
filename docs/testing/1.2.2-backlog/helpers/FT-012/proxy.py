#!/usr/bin/env python3
"""FT-012: a logging front for the fixture registry, run in a container on the cluster's network.

The machines pull from this proxy (host name ``ft012.registry.test`` -> this container, port 5000). Its mode is the
content of the file ``/ctl/mode``, polled every 0.1 s:

  pass     forward every request to the real registry (UPSTREAM_HOST:5000) and relay the answer
  503      answer every request with ``503 Service Unavailable`` (the body is a registry error document)
  hang     read the request, log it, and never answer (the client times out)
  refuse   close the listening socket: the kernel answers every connection attempt with a reset

Every HTTP request is one line of ``/ctl/requests.jsonl``: time, source address, method, path, mode, status. A TLS
hello (Docker tries https first for an insecure registry) is answered with a plain ``400`` and logged as ``tls_probe``.
A raw packet socket logs every TCP SYN to port 5000 (``syn``), so connection attempts are counted also when nothing
accepts them (refuse). Each mode change is a ``mode`` line. Standard library only.
"""

import asyncio
import json
import os
import socket
import struct
import threading
import time

UPSTREAM = (os.environ["UPSTREAM_HOST"], int(os.environ.get("UPSTREAM_PORT", "5000")))
CTL = "/ctl"
PORT = 5000
LOG = open(f"{CTL}/requests.jsonl", "a", buffering=1)
LOCK = threading.Lock()
STATE = {"mode": "pass"}
BODY_503 = b'{"errors":[{"code":"UNAVAILABLE","message":"ft012 test outage"}]}'


def log(**kw):
    kw["t"] = round(time.time(), 4)
    kw["mode"] = STATE["mode"]
    with LOCK:
        LOG.write(json.dumps(kw) + "\n")


def sniff():
    s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.ntohs(0x0003))
    while True:
        buf, _ = s.recvfrom(65535)
        if len(buf) < 54 or buf[12:14] != b"\x08\x00" or buf[23] != 6:
            continue
        tcp = 14 + (buf[14] & 0x0F) * 4
        _, dport = struct.unpack("!HH", buf[tcp:tcp + 4])
        flags = buf[tcp + 13]
        if dport == PORT and flags & 0x02 and not flags & 0x10:
            log(kind="syn", src=socket.inet_ntoa(buf[26:30]))


OPEN = set()


async def handle(reader, writer):
    OPEN.add(writer)
    peer = (writer.get_extra_info("peername") or ("?", 0))[0]
    try:
        head = await asyncio.wait_for(reader.read(65536), 30)
        if not head:
            return
        if head[0] == 0x16:
            log(kind="tls_probe", src=peer)
            writer.write(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await writer.drain()
            return
        while b"\r\n\r\n" not in head:
            more = await asyncio.wait_for(reader.read(65536), 30)
            if not more:
                return
            head += more
        raw, _, body = head.partition(b"\r\n\r\n")
        lines = raw.decode("latin-1").split("\r\n")
        method, path, _ = (lines[0].split(" ", 2) + ["", ""])[:3]
        ua = next((l.split(":", 1)[1].strip()[:40] for l in lines[1:] if l.lower().startswith("user-agent:")), "")
        mode = STATE["mode"]
        if mode == "503":
            writer.write(b"HTTP/1.1 503 Service Unavailable\r\nContent-Type: application/json\r\nContent-Length: %d\r\n"
                         b"Connection: close\r\n\r\n%s" % (len(BODY_503), BODY_503))
            await writer.drain()
            log(kind="req", src=peer, method=method, path=path, status=503, ua=ua)
        elif mode == "hang":
            log(kind="req", src=peer, method=method, path=path, status=None, ua=ua)
            while await reader.read(65536):
                pass
        else:  # pass: bodies are not forwarded (the machines only read)
            ur, uw = await asyncio.open_connection(*UPSTREAM)
            keep = [l for l in lines[1:] if l.split(":", 1)[0].lower() not in ("connection", "proxy-connection", "keep-alive")]
            uw.write(("\r\n".join([lines[0]] + keep + ["Connection: close", "", ""])).encode("latin-1"))
            await uw.drain()
            status, first = None, True
            while True:
                chunk = await ur.read(65536)
                if not chunk:
                    break
                if first:
                    first = False
                    try:
                        status = int(chunk.split(b" ", 2)[1])
                    except (IndexError, ValueError):
                        pass
                writer.write(chunk)
                await writer.drain()
            uw.close()
            log(kind="req", src=peer, method=method, path=path, status=status, ua=ua)
    except Exception as e:  # a client that goes away mid-request
        log(kind="error", src=peer, error=repr(e)[:120])
    finally:
        OPEN.discard(writer)
        try:
            writer.close()
        except Exception:
            pass


async def main():
    server = None
    sniffer = threading.Thread(target=sniff, daemon=True)
    sniffer.start()
    open(f"{CTL}/ready", "w").write("1")
    while True:
        try:
            want = open(f"{CTL}/mode").read().strip()
        except OSError:
            want = STATE["mode"]
        if want not in ("pass", "503", "hang", "refuse"):
            want = STATE["mode"]
        if want != STATE["mode"] or (server is None and want != "refuse") or (server is not None and want == "refuse"):
            old = STATE["mode"]
            STATE["mode"] = want
            if want == "refuse":
                if server is not None:
                    server.close()
                    server = None
                for w in list(OPEN):
                    w.transport.abort()
            elif server is None:
                server = await asyncio.start_server(handle, "0.0.0.0", PORT, reuse_address=True, backlog=128)
            if old != want:
                log(kind="mode", to=want, was=old)
        await asyncio.sleep(0.1)


asyncio.run(main())
