"""100 GET and 20 POST requests a second, split evenly over the two ingress machines, on a schedule: a slow
answer never delays the next request. One JSON line for each request, when it is over:

  i  number   g  ingress machine (1, 2)   m  G or P   s  sent   e  over (time.time())
  a  response-head arrival               st status (0: incomplete answer)
  v  the version that answered           err why there is no complete answer

A request fails when it has no 200 with a version. It is never sent again by the load.
Connections are kept and reused like a browser's; one that was idle for 5 s is dropped first.
"""
import argparse
import asyncio
import json
import signal
import time

parser = argparse.ArgumentParser()
parser.add_argument("--targets", required=True, help="address[:port] of ingress 1 and 2, with a comma")
parser.add_argument("--host", required=True)
parser.add_argument("--out", required=True)
parser.add_argument("--get", type=float, default=100)
parser.add_argument("--post", type=float, default=20)
parser.add_argument("--timeout", type=float, default=10)
args = parser.parse_args()

TARGETS = [(t.split(":")[0], int(t.split(":")[1]) if ":" in t else 80) for t in args.targets.split(",")]
idle = [[] for _ in TARGETS]
open_requests = set()
out = open(args.out, "a", buffering=1 << 16)
stop = False


async def answer(reader, record):
    head = await reader.readuntil(b"\r\n\r\n")
    arrived = round(time.time(), 4)
    lines = head.decode("latin-1").split("\r\n")
    status = int(lines[0].split()[1])
    headers = {}
    for line in lines[1:]:
        name, _, value = line.partition(":")
        headers[name.strip().lower()] = value.strip()
    record.update(a=arrived, head_st=status, v=headers.get("x-version"))
    if "content-length" in headers:
        await reader.readexactly(int(headers["content-length"]))
    elif headers.get("transfer-encoding", "").lower() == "chunked":
        while True:
            size = int((await reader.readline()).split(b";")[0], 16)
            await reader.readexactly(size + 2)
            if not size:
                break
    else:
        await reader.read()
        headers["connection"] = "close"
    return status, headers


async def one(number, ingress, method):
    started = time.time()
    record = {"i": number, "g": ingress + 1, "m": method[0], "s": round(started, 4), "st": 0}
    writer = None
    try:
        async with asyncio.timeout(args.timeout):
            reader = None
            while idle[ingress]:
                reader, writer, since = idle[ingress].pop()
                if not reader.at_eof() and not writer.is_closing() and started - since < 5:
                    break
                writer.close()
                reader = writer = None
            if reader is None:
                reader, writer = await asyncio.open_connection(*TARGETS[ingress])
            body = b"x" if method == "POST" else b""
            length = b"Content-Length: 1\r\n" if body else b""
            writer.write(b"%s /?n=%d HTTP/1.1\r\nHost: %s\r\nX-Load-Id: %d\r\nX-Load-Ingress: %d\r\n%s\r\n%s"
                         % (method.encode(), number, args.host.encode(), number, ingress + 1, length, body))
            await writer.drain()
            status, headers = await answer(reader, record)
            record["st"] = status
            del record["head_st"]
            if headers.get("connection", "").lower() == "close":
                writer.close()
            else:
                idle[ingress].append((reader, writer, time.time()))
    except (OSError, asyncio.IncompleteReadError, ValueError, TimeoutError) as error:
        record["err"] = type(error).__name__
        if writer is not None:
            writer.close()
    record["e"] = round(time.time(), 4)
    out.write(json.dumps(record, separators=(",", ":")) + "\n")


async def schedule(method, rate, offset, numbers):
    begin, k = time.monotonic() + offset, 0
    while not stop:
        # Shift POSTs past one GET on alternate periods so a deterministic 1-in-10
        # sampler sees both methods. Keep 20 POST/s, divided evenly across ingress.
        offset_in_period = 0.02 * (k // len(TARGETS) % 2) if method == "POST" else 0
        wait = begin + k / rate + offset_in_period - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        task = asyncio.create_task(one(next(numbers), k % len(TARGETS), method))
        open_requests.add(task)
        task.add_done_callback(open_requests.discard)
        k += 1


async def flush():
    while True:
        await asyncio.sleep(0.1)
        out.flush()


def end():
    global stop
    stop = True


async def main():
    def count():
        n = 0
        while True:
            n += 1
            yield n

    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, end)
    numbers = count()
    flusher = asyncio.create_task(flush())
    await asyncio.gather(schedule("GET", args.get, 0, numbers), schedule("POST", args.post, 0.005, numbers))
    if open_requests:
        await asyncio.wait(open_requests, timeout=args.timeout + 1)
    flusher.cancel()
    out.close()


asyncio.run(main())
