"""The visitors of all apps of VROLL-005: requests in turn to both ingress machines, 4 GET to 1 POST in a random order, each
on a new connection and with 15 s for all of it. They go out on a schedule, so a slow answer never delays the next one.

    load.py OUT ADDRESS_OF_M1 ADDRESS_OF_M2         stdin, one JSON object in each line:
      {"app": NAME, "first": N, "rate": R}          R requests a second from now on, numbered from N. 0: none any more
      {"app": NAME, "first": N, "slow": S}          one GET through each ingress machine that asks for an answer after S s

One JSON line in OUT for each request, when it is over:
  app, i its number, g the ingress machine, m G or P, s sent, e over, st the status (0: no whole answer in time),
  v the version that answered, err why there is no answer. The order of GET and POST follows from the app's name.
"""
import asyncio
import json
import random
import sys
import time

TIMEOUT = 15
OUT, TARGETS = open(sys.argv[1], "a", buffering=1), sys.argv[2:4]
running, asked, count = {}, set(), {}


async def exchange(row, slow):
    reader, writer = await asyncio.open_connection(TARGETS[row["g"] - 1], 80)
    try:
        post = row["m"] == "P"
        writer.write((f"{'POST' if post else 'GET'} /?n={row['i']} HTTP/1.1\r\nHost: {row['app']}.test\r\n"
                      f"X-Load-Id: {row['i']}\r\nConnection: close\r\n"
                      + (f"X-Slow: {slow}\r\n" if slow else "") + ("Content-Length: 1\r\n\r\nx" if post else "\r\n")).encode())
        await writer.drain()
        head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1").split("\r\n")
        headers = {name.strip().lower(): value.strip() for name, _, value in (line.partition(":") for line in head[1:])}
        await (reader.readexactly(int(headers["content-length"])) if "content-length" in headers else reader.read())
        row.update(st=int(head[0].split()[1]), v=headers.get("x-version"))
    finally:
        writer.close()


async def one(app, first, ingress, method, slow=None):
    number = count[app] = count.get(app, first) + 1
    row = {"app": app, "i": number, "g": ingress, "m": method, "s": time.time(), "st": 0}
    try:
        async with asyncio.timeout(TIMEOUT):
            await exchange(row, slow)
    except (OSError, asyncio.IncompleteReadError, ValueError, TimeoutError) as error:
        row["err"] = type(error).__name__
    row["e"] = time.time()
    OUT.write(json.dumps(row, separators=(",", ":")) + "\n")


def send(*what):
    task = asyncio.create_task(one(*what))
    asked.add(task)
    task.add_done_callback(asked.discard)


async def visitors(app, first, rate):
    dice, blocks = random.Random(app), {1: [], 2: []}
    begin, k = time.monotonic(), 0
    while True:
        await asyncio.sleep(max(0.0, begin + k / rate - time.monotonic()))
        ingress = k % 2 + 1
        if not blocks[ingress]:
            blocks[ingress] = dice.sample("GGGGP", 5)
        send(app, first, ingress, blocks[ingress].pop())
        k += 1


async def main():
    lines = asyncio.StreamReader()
    await asyncio.get_running_loop().connect_read_pipe(lambda: asyncio.StreamReaderProtocol(lines), sys.stdin)
    while line := await lines.readline():
        order = json.loads(line)
        app, first = order["app"], order["first"]
        if "slow" in order:
            for ingress in (1, 2):
                send(app, first, ingress, "G", order["slow"])
            continue
        if app in running:
            running.pop(app).cancel()
        if order["rate"]:
            running[app] = asyncio.create_task(visitors(app, first, order["rate"]))
    for task in running.values():
        task.cancel()
    if asked:
        await asyncio.wait(asked)


asyncio.run(main())
