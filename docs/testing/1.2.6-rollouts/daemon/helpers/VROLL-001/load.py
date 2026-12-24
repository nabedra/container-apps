"""The load of VROLL-001: RATE requests a second to each app on each ingress machine, sent on a schedule, so a
slow answer never slows the next request. Every second request goes over a kept connection. One line each, when
it ended: app, ingress, kept, reused, start, end, status, version, slot, reason. SIGTERM ends it, after the
requests that are under way.

    load.py OUT RATE APP=HOST ... -- NAME=ADDRESS ...
"""
import asyncio
import collections
import resource
import signal
import sys
import time

TIMEOUT = 5  # seconds; no answer by then is a failed request


async def exchange(reader, writer, host, kept):
    close = "" if kept else "Connection: close\r\n"
    writer.write(f"GET / HTTP/1.1\r\nHost: {host}\r\n{close}\r\n".encode())
    await writer.drain()
    head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1").split("\r\n")
    status = int(head[0].split()[1])
    headers = {k.strip().lower(): v.strip().lower() for k, _, v in (line.partition(":") for line in head[1:]) if k}
    if "content-length" in headers:
        body = await reader.readexactly(int(headers["content-length"]))
    elif headers.get("transfer-encoding") == "chunked":
        body = b""
        while size := int((await reader.readline()).split(b";")[0], 16):
            body += (await reader.readexactly(size + 2))[:-2]
        await reader.readuntil(b"\r\n")
    else:
        body = await reader.read()
        headers["connection"] = "close"
    return status, headers, body


async def request(out, app, host, name, address, kept, pool):
    start, status, version, slot, reason, reused, writer = time.time(), 0, "-", "-", "-", 0, None
    try:
        async with asyncio.timeout(TIMEOUT):
            if kept and pool:
                (reader, writer), reused = pool.popleft(), 1
            else:
                reader, writer = await asyncio.open_connection(address, 80)
            status, headers, body = await exchange(reader, writer, host, kept)
        fields = dict(part.split("=", 1) for part in body[:200].decode("ascii", "replace").split() if "=" in part)
        version, slot = fields.get("v", "-"), fields.get("slot", "-")
        if status != 200:
            reason = "status:" + " ".join(body[:80].decode("ascii", "replace").split()).replace(" ", "_")
        if kept and headers.get("connection") != "close":
            pool.append((reader, writer))
            writer = None
    except TimeoutError:
        status, reason = 0, "timeout"
    except asyncio.IncompleteReadError:
        status, reason = 0, "closed_without_answer"
    except Exception as error:
        status, reason = 0, type(error).__name__
    finally:
        if writer is not None:
            writer.close()
    out.write(f"{app}\t{name}\t{int(kept)}\t{reused}\t{start:.6f}\t{time.time():.6f}\t{status}\t{version}\t{slot}\t{reason}\n")


async def stream(out, rate, offset, target, stop, tasks):
    loop, pool, number = asyncio.get_running_loop(), collections.deque(), 0
    begin = loop.time() + offset
    while not stop.is_set():
        await asyncio.sleep(max(0.0, begin + number / rate - loop.time()))
        task = asyncio.create_task(request(out, *target, number % 2 == 1, pool))
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        number += 1


async def main():
    path, rate = sys.argv[1], float(sys.argv[2])
    cut = sys.argv.index("--")
    apps = [a.split("=", 1) for a in sys.argv[3:cut]]
    ingresses = [a.split("=", 1) for a in sys.argv[cut + 1:]]
    targets = [(app, host, name, address) for app, host in apps for name, address in ingresses]
    hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
    resource.setrlimit(resource.RLIMIT_NOFILE, (hard, hard))
    stop, tasks = asyncio.Event(), set()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
    with open(path, "w") as out:
        streams = [asyncio.create_task(stream(out, rate, i / (rate * len(targets)), t, stop, tasks))
                   for i, t in enumerate(targets)]
        while not stop.is_set():
            await asyncio.sleep(1)
            out.flush()
        await asyncio.gather(*streams)
        if tasks:
            await asyncio.wait(set(tasks))


asyncio.run(main())
