"""The app of VROLL-005: one program, every version of the record. MODE says how it behaves, VERSION which deploy it is.

  good     answers 200 at once                         exit    (b) and (l) ends as soon as it starts
  hang     (e) to (h) never answers                    all500  (i) to (k) and (m) 500 to every request
  slow1    one answer in a hundred after 4 s           slow10  one answer in ten after 4 s
  p10      500 to one request in ten

LISTEN is the port where it listens. (a) sets another one than the 8080 that it declares. /health passes in every mode, and in every
mode it names the version, so that the packets show whose address is whose. A request with X-Slow is answered after so
many seconds: that is the slow answer of (f). Each answer ends its connection, so each request opens one, and a refused
connection is one request.
"""
import asyncio
import json
import os
import random
import socket
import time
from pathlib import Path

MODE, VERSION, PORT = os.environ["MODE"], os.environ["VERSION"], int(os.environ.get("LISTEN", "8080"))
SLOW = 4.0
checks = 0


def log(event):
    print(json.dumps({"t": round(time.time(), 4), "v": VERSION, "pod": socket.gethostname(), "e": event}), flush=True)


async def visitor(headers):
    """The status that this request gets, or None for no answer at all."""
    if MODE == "hang":
        return None
    if MODE == "all500":
        return 500
    if "x-slow" in headers:
        await asyncio.sleep(float(headers["x-slow"]))
    elif MODE in ("slow1", "slow10") and random.random() < (0.01 if MODE == "slow1" else 0.1):
        await asyncio.sleep(SLOW)
    return 500 if MODE == "p10" and random.random() < 0.1 else 200


async def serve(reader, writer):
    global checks
    try:
        head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1").split("\r\n")
        headers = {name.strip().lower(): value.strip() for name, _, value in (line.partition(":") for line in head[1:])}
        if int(headers.get("content-length", 0)):
            await reader.readexactly(int(headers["content-length"]))
        path, status = head[0].split()[1], 200
        if path.startswith("/health"):
            if "probe=ready" in path:
                checks += 1  # NCA asks for its startup check and then for its ready check
                if checks == 2:
                    log("ready")
        else:
            status = await visitor(headers)
        if status is None:
            await reader.read()  # until the other side gives up
            return
        writer.write(b"HTTP/1.1 %d X\r\nX-Version: %s\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"
                     % (status, VERSION.encode()))
        await writer.drain()
    except (OSError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError):
        pass
    finally:
        writer.close()


def leave_a_file():
    """(l) and (m): the good version writes a file on its volume when it first starts, and never again."""
    mine = Path("/data") / VERSION
    if MODE == "good" and mine.parent.is_dir() and not mine.exists():
        mine.write_text(os.urandom(8).hex())


async def main():
    log("start")
    leave_a_file()
    if MODE == "exit":
        log("exit")
        raise SystemExit(3)
    async with await asyncio.start_server(serve, "0.0.0.0", PORT, backlog=1024) as server:
        await server.serve_forever()


asyncio.run(main())
