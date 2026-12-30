"""One client of VROLL-003: 50 requests a second to one ingress machine, each on a new connection and with 2 s for all of it.
They go out on a schedule, so a slow or failed answer never holds up the next one. SIGTERM ends it, after the open requests.

    load.py OUT RUN INGRESS ADDRESS

One line for each request: name, due, sent, end, status, version, pod, reason. `reason` is `-` for a whole 200."""
import asyncio
import signal
import sys
import time

RATE, TIMEOUT, HOST = 50, 2, "roll.test"


async def exchange(address, name):
    reader, writer = await asyncio.open_connection(address, 80)
    try:
        writer.write(f"GET /visitor/{name} HTTP/1.1\r\nHost: {HOST}\r\nConnection: close\r\n\r\n".encode())
        await writer.drain()
        head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1").lower().split("\r\n")
        lengths = [int(line.split(":")[1]) for line in head[1:] if line.startswith("content-length:")]
        return int(head[0].split()[1]), await (reader.readexactly(lengths[0]) if lengths else reader.read())
    finally:
        writer.close()


async def request(out, address, name, due):
    sent, status, version, pod, reason = time.time(), 0, "-", "-", "-"
    try:
        status, body = await asyncio.wait_for(exchange(address, name), TIMEOUT)
        said = dict(part.split("=", 1) for part in body.decode("latin-1").split() if "=" in part)
        version, pod = said.get("version", "-"), said.get("pod", "-")
        if status != 200:
            reason = f"status_{status}"
        elif pod == "-":
            reason = "not_the_app"
    except (TimeoutError, asyncio.TimeoutError):
        status, reason = 0, "timeout"
    except asyncio.IncompleteReadError:
        status, reason = 0, "ended_early"
    except Exception as error:  # every request has its line, whatever ended it
        status, reason = 0, type(error).__name__
    out.write("\t".join([name, f"{due:.6f}", f"{sent:.6f}", f"{time.time():.6f}", str(status), version, pod, reason]) + "\n")


async def main():
    path, run, ingress, address = sys.argv[1:]
    stop, tasks = asyncio.Event(), set()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
    begin, number = time.time() + 0.2, 0
    with open(path, "w") as out:
        while not stop.is_set():
            due = begin + number / RATE
            await asyncio.sleep(max(0.0, due - time.time()))
            task = asyncio.create_task(request(out, address, f"{run}-{ingress}-{number}", due))
            tasks.add(task)
            task.add_done_callback(tasks.discard)
            number += 1
        if tasks:
            await asyncio.wait(tasks)


asyncio.run(main())
