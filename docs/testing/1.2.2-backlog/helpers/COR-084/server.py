#!/usr/bin/env python3
"""COR-084 backend, standard library only (runs in the python:3.13 image, no package installed).

Port 8080:
  GET /health   200 ok
  GET /ws       RFC 6455 echo: every text or binary message comes back as the same type and bytes;
                a close frame is answered and ends the connection. The server never sends a ping
                and never closes by itself.
  GET /sse      text/event-stream, chunked, 60 events, one per second (the schedule is absolute, so
                it does not drift): "id: <i>\\ndata: seq=<i> ts=<time.time() just before the write>\\n\\n"
  GET /chunked  text/plain, chunked, 60 chunks, one per second: "seq=<i> ts=<...>\\n"
Every connection is logged to stdout with its open and close time.
"""
import asyncio
import base64
import hashlib
import os
import struct
import time

GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
COUNT, PERIOD = 60, 1.0
NCONN = 0


def log(*a):
    print(f"{time.time():.3f}", *a, flush=True)


async def ws_session(r, w, cid):
    frames = nbytes = 0
    buf, kind = bytearray(), None
    while True:
        try:
            b1, b2 = await r.readexactly(2)
            fin, op = b1 >> 7, b1 & 15
            ln = b2 & 127
            if ln == 126:
                ln = struct.unpack(">H", await r.readexactly(2))[0]
            elif ln == 127:
                ln = struct.unpack(">Q", await r.readexactly(8))[0]
            mask = await r.readexactly(4) if b2 & 128 else None
            data = await r.readexactly(ln) if ln else b""
        except (asyncio.IncompleteReadError, ConnectionError) as exc:
            log(f"ws#{cid} peer closed the TCP connection without a close frame ({type(exc).__name__}) after {frames} messages")
            return
        if mask and data:
            n = len(data)
            m = (mask * (n // 4 + 1))[:n]
            data = (int.from_bytes(data, "big") ^ int.from_bytes(m, "big")).to_bytes(n, "big")
        if op == 8:
            w.write(bytes([0x88, len(data[:125])]) + data[:125])
            await w.drain()
            log(f"ws#{cid} close frame received and answered; {frames} messages echoed, {nbytes} bytes")
            return
        if op == 9:
            w.write(bytes([0x8A, len(data[:125])]) + data[:125])
            await w.drain()
            log(f"ws#{cid} ping received")
            continue
        if op == 10:
            continue
        if op in (1, 2):
            kind, buf = op, bytearray(data)
        elif op == 0:
            buf += data
        if not fin:
            continue
        msg = bytes(buf)
        n = len(msg)
        head = bytes([0x80 | kind])
        if n < 126:
            head += bytes([n])
        elif n < 65536:
            head += bytes([126]) + struct.pack(">H", n)
        else:
            head += bytes([127]) + struct.pack(">Q", n)
        w.write(head + msg)
        await w.drain()
        frames += 1
        nbytes += n
        if frames in (1, 1000, 1001) or frames % 250 == 0:
            log(f"ws#{cid} echoed {frames} messages")


async def stream(w, ctype, fmt, cid):
    w.write(f"HTTP/1.1 200 OK\r\nContent-Type: {ctype}\r\nCache-Control: no-cache\r\n"
            "Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n".encode())
    await w.drain()
    start = time.monotonic()
    for i in range(COUNT):
        delay = start + i * PERIOD - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        ts = time.time()
        body = fmt(i, ts).encode()
        w.write(f"{len(body):x}\r\n".encode() + body + b"\r\n")
        await w.drain()
    w.write(b"0\r\n\r\n")
    await w.drain()
    log(f"stream#{cid} done, {COUNT} writes in {time.monotonic() - start:.2f} s")


async def handle(r, w):
    global NCONN
    NCONN += 1
    cid = NCONN
    try:
        head = await r.readuntil(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        method, path, _ = lines[0].split(" ", 2)
        hdr = {}
        for ln in lines[1:]:
            if ":" in ln:
                k, v = ln.split(":", 1)
                hdr[k.strip().lower()] = v.strip()
        path = path.split("?")[0]
        if path == "/health":
            w.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
        elif path == "/ws":
            if "websocket" not in hdr.get("upgrade", "").lower() or "upgrade" not in hdr.get("connection", "").lower():
                w.write(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            else:
                acc = base64.b64encode(hashlib.sha1(hdr["sec-websocket-key"].encode() + GUID).digest()).decode()
                w.write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                         f"Sec-WebSocket-Accept: {acc}\r\n\r\n").encode())
                await w.drain()
                log(f"ws#{cid} opened (Host {hdr.get('host')}, Sec-WebSocket-Version {hdr.get('sec-websocket-version')})")
                await ws_session(r, w, cid)
        elif path == "/sse":
            await stream(w, "text/event-stream", lambda i, ts: f"id: {i}\ndata: seq={i} ts={ts:.6f}\n\n", cid)
        elif path == "/chunked":
            await stream(w, "text/plain", lambda i, ts: f"seq={i} ts={ts:.6f}\n", cid)
        else:
            w.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        await w.drain()
    except (asyncio.IncompleteReadError, ConnectionError) as exc:
        log(f"conn#{cid} ended: {type(exc).__name__}")
    finally:
        w.close()


async def main():
    port = int(os.environ.get("PORT", "8080"))
    srv = await asyncio.start_server(handle, "0.0.0.0", port)
    log(f"listening on {port}")
    async with srv:
        await srv.serve_forever()


asyncio.run(main())
