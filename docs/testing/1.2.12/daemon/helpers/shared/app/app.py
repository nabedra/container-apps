"""The app of the rollout checks: one program for every version. Each answer names, in headers and in its body, the
VERSION (the image's number when it is not set), the image's number, the pod (new at each start) and COLOR.

Variables say how it behaves. `Cluster.tell` changes them in a running pod, and then the seconds count from that.

  FAIL=500|close|hang   what a broken request gets: that status, a closed connection, or nothing for ever
  FAIL_SHARE=0.3        the part of the requests that break (1)
  FAIL_AFTER=40         good for so many seconds after it is ready (0)
  FAIL_FOR=20           and good again so many seconds later (never)
  EXIT_AFTER=3          exits with code 1 so many seconds after it is ready
  READY_AFTER=5         the ready check passes so many seconds after the start (0). It passes in every other case
  CACHE_CONTROL=...     that header on every answer
  MEMORY=64             holds so many MiB
  LOG=1                 one line for each request it got. Always on with FAIL

What the request can ask for, of any version: /slow/5 answers after 5 s, /status/404 with that status, /public with
`Cache-Control: public, max-age=60`.
"""
import asyncio
import json
import os
import random
import secrets
import signal
import socket
import time

NOW = "/tmp/now"  # what `Cluster.tell` writes
STARTED = time.time()
POD = f"{socket.gethostname()}.{secrets.token_hex(3)}"
with open("/image") as file:
    IMAGE = file.read().strip()
VERSION, COLOR = os.environ.get("VERSION", IMAGE), os.environ.get("COLOR", "-")
settings, since = dict(os.environ), None  # since: what FAIL_AFTER, FAIL_FOR and EXIT_AFTER count from
checks, ending, ballast = 0, False, b""


def number(name, default):
    return float(settings.get(name) or default)


def log(event, **more):
    print(json.dumps({"t": round(time.time(), 4), "e": event, "pod": POD, "version": VERSION, "image": IMAGE,
                      "color": COLOR, **more}), flush=True)


def broken():
    """What this request gets instead of its answer, else None."""
    what = settings.get("FAIL")
    if not what or since is None:
        return None
    age = time.time() - since - number("FAIL_AFTER", 0)
    if not 0 <= age < number("FAIL_FOR", "inf") or random.random() >= number("FAIL_SHARE", 1):
        return None
    return what


def health(probe):
    """NCA asks once for the start and once for readiness with the same address, so the second is ready."""
    global checks, since
    if time.time() - STARTED < number("READY_AFTER", 0):
        return 503
    if probe and checks < 2:
        checks += 1
        if checks == 2:
            since = time.time()
            log("ready")
    return 200


async def serve(reader, writer):
    try:
        while line := await reader.readline():
            method, target = line.decode("latin-1").split()[:2]
            headers = {}
            while (header := await reader.readline()) not in (b"\r\n", b""):
                name, _, value = header.decode("latin-1").partition(":")
                headers[name.strip().lower()] = value.strip()
            if length := int(headers.get("content-length", 0)):
                await reader.readexactly(length)
            path, _, query = target.partition("?")
            status, extra = 200, ""
            if path == "/health":
                status = health("probe=ready" in query)
            else:
                what = broken()
                if settings.get("LOG") or settings.get("FAIL"):
                    log("request", got=what or "answer", id=headers.get("x-check"), method=method)
                if what == "close":
                    return
                if what == "hang":
                    while await reader.read(65536):  # until the other side gives up
                        pass
                    return
                word, _, value = path[1:].partition("/")
                if what:
                    status = int(what)
                elif word == "slow":
                    await asyncio.sleep(float(value))
                elif word == "status":
                    status = int(value)
                cache = "public, max-age=60" if word == "public" else settings.get("CACHE_CONTROL")
                extra = f"Cache-Control: {cache}\r\n" if cache else ""
            body = f"version={VERSION} image={IMAGE} color={COLOR} pod={POD}\n"
            writer.write((f"HTTP/1.1 {status} X\r\nContent-Type: text/plain\r\nContent-Length: {len(body)}\r\n"
                          f"X-Version: {VERSION}\r\nX-Image: {IMAGE}\r\nX-Color: {COLOR}\r\nX-Pod: {POD}\r\n{extra}"
                          + ("Connection: close\r\n" if ending else "") + "\r\n"
                          + (body if method != "HEAD" else "")).encode())
            await writer.drain()
            if ending:
                return
    except (OSError, asyncio.IncompleteReadError, ValueError):
        pass
    finally:
        writer.close()


async def follow():
    """Takes over what `Cluster.tell` wrote, holds MEMORY and ends the program when EXIT_AFTER is over."""
    global settings, since, ballast
    seen = None
    while True:
        try:
            changed = os.stat(NOW).st_mtime_ns
        except FileNotFoundError:
            changed = None
        if changed and changed != seen:
            seen = changed
            with open(NOW) as file:
                settings = {**os.environ, **dict(line.rstrip("\n").split("=", 1) for line in file)}
            since = time.time()
            log("told", settings={k: v for k, v in settings.items() if os.environ.get(k) != v})
        if (size := int(number("MEMORY", 0)) << 20) != len(ballast):
            ballast = b"\1" * size
        if settings.get("EXIT_AFTER") and since is not None and time.time() - since >= number("EXIT_AFTER", 0):
            log("exit")
            os._exit(1)
        await asyncio.sleep(0.05)


async def main():
    server = await asyncio.start_server(serve, "0.0.0.0", int(os.environ.get("PORT", 8080)), backlog=1024)

    def end():
        """What it has gets its answer, and it takes nothing new."""
        global ending
        ending = True
        log("term")
        server.close()
        asyncio.get_running_loop().call_later(1, os._exit, 0)

    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, end)
    if os.path.exists(NOW):  # of the run before: a container that starts again behaves as it was deployed
        os.remove(NOW)
    log("start")
    await follow()


asyncio.run(main())
