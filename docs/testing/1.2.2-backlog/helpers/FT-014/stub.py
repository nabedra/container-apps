#!/usr/bin/env python3
"""Stub registry for FT-014: a registry that stops answering. Standard library only.

    stub.py OUT_DIR PORT:MODE [PORT:MODE ...]

Modes, one per listening port:
  silent  Accepts the TCP connection and then sends nothing, whatever the client sends first (a TLS
          ClientHello or an HTTP request). It never closes: a connection ends only when the peer ends it.
  half    A plain-HTTP registry for exactly one image. It answers /v2/, the manifest of that image
          (a schema 2 manifest whose digest is written to OUT_DIR/manifest-digest.txt, so the image can be
          given by digest) and its config blob, and sends the first half of the layer blob. Then it sends
          nothing more and holds the connection. A TLS ClientHello is refused at once by closing the
          connection, as a plain-HTTP server does (the stall is meant to be in the layer).

Every connection is one JSON line in OUT_DIR/connections.jsonl, written when it ends and when the stub
stops: port, mode, peer address, open and close time (epoch seconds), duration, bytes received and sent, the
first bytes received (the request line or "tls-client-hello"), the requests answered, and who closed it
("peer-eof", "peer-reset", "stub-stopped"). An "open" line is written when a connection starts.
"""

import asyncio
import hashlib
import json
import os
import signal
import sys
import time

OUT = sys.argv[1]
PORTS = [(int(p.split(":")[0]), p.split(":")[1]) for p in sys.argv[2:]]
LAYER_SIZE = 8 * 1024 * 1024
REPO_CT = "application/vnd.docker.distribution.manifest.v2+json"

LOG = open(os.path.join(OUT, "connections.jsonl"), "a", buffering=1)
NEXT_ID = [0]
LIVE = {}  # id -> record of a connection still open


def emit(record):
    LOG.write(json.dumps(record, sort_keys=True) + "\n")


def build_image():
    layer = os.urandom(1024) * (LAYER_SIZE // 1024)
    layer_digest = "sha256:" + hashlib.sha256(layer).hexdigest()
    config = json.dumps({
        "architecture": "amd64", "os": "linux", "config": {}, "history": [],
        "rootfs": {"type": "layers", "diff_ids": [layer_digest]},
    }, sort_keys=True).encode()
    config_digest = "sha256:" + hashlib.sha256(config).hexdigest()
    manifest = json.dumps({
        "schemaVersion": 2, "mediaType": REPO_CT,
        "config": {"mediaType": "application/vnd.docker.container.image.v1+json", "size": len(config), "digest": config_digest},
        "layers": [{"mediaType": "application/vnd.docker.image.rootfs.diff.tar.gzip", "size": len(layer), "digest": layer_digest}],
    }, sort_keys=True).encode()
    return {"layer": layer, "layer_digest": layer_digest, "config": config, "config_digest": config_digest,
            "manifest": manifest, "manifest_digest": "sha256:" + hashlib.sha256(manifest).hexdigest()}


IMAGE = build_image()
with open(os.path.join(OUT, "manifest-digest.txt"), "w") as f:
    f.write(IMAGE["manifest_digest"] + "\n")


async def drain(reader, rec):
    """Read and discard until the peer ends the connection; say how it ended."""
    try:
        while True:
            data = await reader.read(65536)
            if not data:
                return "peer-eof"
            rec["bytes_in"] += len(data)
    except (ConnectionResetError, BrokenPipeError, OSError):
        return "peer-reset"


async def respond(writer, rec, status, headers, body=b"", head=False):
    lines = [f"HTTP/1.1 {status}"] + [f"{k}: {v}" for k, v in headers.items()]
    data = ("\r\n".join(lines) + "\r\n\r\n").encode()
    if not head:
        data += body
    writer.write(data)
    await writer.drain()
    rec["bytes_out"] += len(data)


async def http_half(reader, writer, rec):
    buf = b""
    while True:
        while b"\r\n\r\n" not in buf:
            data = await reader.read(65536)
            if not data:
                return "peer-eof"
            rec["bytes_in"] += len(data)
            buf += data
            if "first" not in rec:
                rec["first"] = buf[:60].split(b"\r\n")[0].decode("latin-1")
                if buf[:2] == b"\x16\x03":
                    rec["first"] = "tls-client-hello"
                    return "stub-refused-tls"
        head, _, buf = buf.partition(b"\r\n\r\n")
        request_line = head.split(b"\r\n")[0].decode("latin-1")
        method, path, _ = request_line.split(" ", 2)
        rec["requests"].append({"t": time.time(), "line": request_line})
        is_head = method == "HEAD"
        manifest = f"/manifests/{IMAGE['manifest_digest']}"
        if path in ("/v2/", "/v2"):
            await respond(writer, rec, "200 OK", {"Docker-Distribution-Api-Version": "registry/2.0", "Content-Type": "application/json", "Content-Length": "2"}, b"{}", is_head)
        elif path.endswith(manifest) and path.startswith("/v2/"):
            await respond(writer, rec, "200 OK", {"Content-Type": REPO_CT, "Docker-Content-Digest": IMAGE["manifest_digest"], "Content-Length": str(len(IMAGE["manifest"]))}, IMAGE["manifest"], is_head)
        elif path.endswith(f"/blobs/{IMAGE['config_digest']}"):
            await respond(writer, rec, "200 OK", {"Content-Type": "application/octet-stream", "Docker-Content-Digest": IMAGE["config_digest"], "Content-Length": str(len(IMAGE["config"]))}, IMAGE["config"], is_head)
        elif path.endswith(f"/blobs/{IMAGE['layer_digest']}"):
            if is_head:
                await respond(writer, rec, "200 OK", {"Content-Type": "application/octet-stream", "Content-Length": str(LAYER_SIZE)}, head=True)
                continue
            headers = {"Content-Type": "application/octet-stream", "Docker-Content-Digest": IMAGE["layer_digest"], "Content-Length": str(LAYER_SIZE)}
            await respond(writer, rec, "200 OK", headers, head=True)
            half = IMAGE["layer"][: LAYER_SIZE // 2]
            writer.write(half)
            await writer.drain()
            rec["bytes_out"] += len(half)
            rec["layer_half_sent_at"] = time.time()
            return await drain(reader, rec)  # stall: nothing more is sent
        else:
            await respond(writer, rec, "404 Not Found", {"Content-Type": "application/json", "Content-Length": "2"}, b"{}", is_head)


async def silent(reader, writer, rec):
    result = None
    try:
        while True:
            data = await reader.read(65536)
            if not data:
                result = "peer-eof"
                break
            if "first" not in rec:
                rec["first"] = "tls-client-hello" if data[:2] == b"\x16\x03" else data[:60].split(b"\r\n")[0].decode("latin-1")
            rec["bytes_in"] += len(data)
    except (ConnectionResetError, BrokenPipeError, OSError):
        result = "peer-reset"
    return result


def handler(port, mode):
    async def handle(reader, writer):
        NEXT_ID[0] += 1
        cid = NEXT_ID[0]
        peer = writer.get_extra_info("peername")
        rec = {"id": cid, "port": port, "mode": mode, "peer": f"{peer[0]}:{peer[1]}", "open": time.time(),
               "bytes_in": 0, "bytes_out": 0, "requests": []}
        LIVE[cid] = rec
        emit({"event": "open", "id": cid, "port": port, "peer": rec["peer"], "t": rec["open"]})
        try:
            closed_by = await (silent(reader, writer, rec) if mode == "silent" else http_half(reader, writer, rec))
        except (ConnectionResetError, BrokenPipeError, OSError):
            closed_by = "peer-reset"
        rec["close"] = time.time()
        rec["duration_s"] = round(rec["close"] - rec["open"], 3)
        rec["closed_by"] = closed_by
        rec["event"] = "closed"
        LIVE.pop(cid, None)
        emit(rec)
        try:
            writer.close()
        except OSError:
            pass
    return handle


async def main():
    servers = [await asyncio.start_server(handler(p, m), "0.0.0.0", p) for p, m in PORTS]
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    emit({"event": "start", "t": time.time(), "ports": PORTS, "manifest_digest": IMAGE["manifest_digest"]})
    await stop.wait()
    now = time.time()
    for rec in list(LIVE.values()):
        rec.update(event="closed", close=now, duration_s=round(now - rec["open"], 3), closed_by="stub-stopped")
        emit(rec)
    for s in servers:
        s.close()


asyncio.run(main())
