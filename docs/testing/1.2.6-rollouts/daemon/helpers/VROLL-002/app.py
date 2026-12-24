"""The app of VROLL-002: one program, every version of the row. MODE says how it behaves, VERSION which
deploy it is. The ready check (/health) passes in every mode: that is the point of the record.

  good      answers 200                              p10    500 to a tenth, at random (sentence 8)
  all500    (a) 500 to every request                 p30    (b) 500 to three in ten, at random
  close     (c) closes without an answer             exit   (d) exits 3 s after it got ready
  hang      (e) never answers                        late500 (f) good for 5 s after ready, then 500

A version that is bad writes one line for every request it gets, so that the check sees what reached it,
when, and through which ingress machine (the load names it in X-Load-Ingress).
"""
import asyncio
import json
import os
import random
import socket
import time

MODE = os.environ.get("MODE", "good")
VERSION = os.environ.get("VERSION", "0")
PORT = int(os.environ.get("PORT", "8080"))
POD = socket.gethostname()
QUIET = MODE in ("good", "p10")
startup_seen = False
ready_at = None


def log(event, **more):
    print(json.dumps({"t": round(time.time(), 4), "v": VERSION, "mode": MODE, "pod": POD, "e": event, **more}),
          flush=True)


def behaviour():
    """What this request gets: a status, "close" or "hang"."""
    if MODE == "all500":
        return 500
    if MODE == "p30":
        return 500 if random.random() < 0.3 else 200
    if MODE == "p10":
        return 500 if random.random() < 0.1 else 200
    if MODE == "close":
        return "close"
    if MODE == "hang":
        return "hang"
    if MODE == "late500" and ready_at is not None and time.time() - ready_at >= 5:
        return 500
    return 200


def die():
    log("exit")
    os._exit(1)


async def serve(reader, writer):
    global startup_seen, ready_at
    try:
        while True:
            line = await reader.readline()
            if not line:
                return
            method, path = line.split()[:2]
            headers = {}
            while True:
                header = await reader.readline()
                if header in (b"\r\n", b""):
                    break
                name, _, value = header.partition(b":")
                headers[name.strip().lower()] = value.strip().decode("ascii", "replace")
            if int(headers.get(b"content-length", 0)):
                await reader.readexactly(int(headers[b"content-length"]))
            if path.startswith(b"/health"):
                if b"probe=ready" in path and ready_at is None:
                    # NCA runs startup and readiness in order with the same HTTP path.
                    if not startup_seen:
                        startup_seen = True
                        log("startup")
                    else:
                        ready_at = time.time()
                        log("ready")
                        if MODE == "exit":
                            asyncio.get_running_loop().call_later(3, die)
                what = 200
            else:
                what = behaviour()
                if not QUIET:
                    log("req", w=what, g=headers.get(b"x-load-ingress"), m=method.decode(), i=headers.get(b"x-load-id"))
            if what == "close":
                return
            if what == "hang":
                while await reader.read(65536):  # until the other side gives up
                    pass
                return
            body = VERSION.encode()
            writer.write(b"HTTP/1.1 %d X\r\nContent-Type: text/plain\r\nX-Version: %s\r\nContent-Length: %d\r\n\r\n%s"
                         % (what, body, len(body), body if method != b"HEAD" else b""))
            await writer.drain()
    except (OSError, asyncio.IncompleteReadError, ValueError):
        pass
    finally:
        writer.close()


async def main():
    server = await asyncio.start_server(serve, "0.0.0.0", PORT, backlog=1024)
    log("start")
    async with server:
        await server.serve_forever()


asyncio.run(main())
