#!/usr/bin/env python3
"""COR-213 load: open loop at ``--rate`` requests per second to the route, alternating between the ingress machines.

Request ``i`` is due at ``t0 + i / rate`` and started then whatever happened to the earlier ones. Each is a new TCP
connection, ``GET /r?id=<i>``, one deadline of 5 s. One JSON line per request in ``--out``: send and end time (host
clock), status (0: no answer), the error, and the answering pod's ``boot``. Stops starting requests once
``--stopfile`` exists.
"""
import argparse
import asyncio
import json
import os
import time


async def one(ip, host, i, out):
    rec = {"i": i, "ingress": ip, "send": time.time(), "status": 0}
    writer = None

    async def exchange():
        nonlocal writer
        reader, writer = await asyncio.open_connection(ip, 80)
        writer.write(f"GET /r?id={i} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode())
        await writer.drain()
        head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1").split("\r\n")
        headers = {k.strip().lower(): v.strip() for k, _, v in (h.partition(":") for h in head[1:]) if k}
        body = (await reader.readexactly(int(headers["content-length"]))) if "content-length" in headers \
            else await reader.read()
        return int(head[0].split(" ")[1]), body

    try:
        rec["status"], body = await asyncio.wait_for(exchange(), 5.0)
        if rec["status"] == 200:
            got = json.loads(body)
            rec["boot"], rec["slot"] = got["boot"], got["slot"]
        else:
            rec["error"] = body[:80].decode("latin-1")
    except Exception as e:  # noqa: BLE001 - every outcome is recorded
        rec["status"] = 0
        rec["error"] = f"{type(e).__name__}: {e}"[:120]
    finally:
        rec["end"] = time.time()
        if writer is not None:
            writer.close()
        out.write(json.dumps(rec) + "\n")


async def main():
    p = argparse.ArgumentParser()
    p.add_argument("--ips", required=True)
    p.add_argument("--host", required=True)
    p.add_argument("--rate", type=float, required=True)
    p.add_argument("--stopfile", required=True)
    p.add_argument("--out", required=True)
    args = p.parse_args()
    ips = args.ips.split(",")
    tasks = []
    with open(args.out, "w") as out:
        t0 = time.time()
        i = 0
        while not os.path.exists(args.stopfile) and i / args.rate < 900:
            delay = t0 + i / args.rate - time.time()
            if delay > 0:
                await asyncio.sleep(delay)
            tasks.append(asyncio.ensure_future(one(ips[i % len(ips)], args.host, i, out)))
            i += 1
        t_stop = time.time()
        await asyncio.wait(tasks, timeout=8)
    print(json.dumps({"sent": i, "seconds": round(t_stop - t0, 3), "rate": round(i / (t_stop - t0), 2)}))


if __name__ == "__main__":
    asyncio.run(main())
