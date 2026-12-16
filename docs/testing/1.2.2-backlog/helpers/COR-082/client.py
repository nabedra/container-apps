#!/usr/bin/env python3
"""COR-082 load client, standard library only; runs inside a client container (python:3.11-slim-bookworm).

One client sends to one ingress machine at a fixed rate (open loop): request ``i`` is due at ``t0 + i / rate``
(wall clock) and is started then, whatever happened to the earlier ones. A slow or failed answer therefore never
lowers the rate; a start that comes later than its due time (the process was busy) is recorded as ``lag`` and, when
it is behind, the missed starts follow at once (no due request is dropped).

Each request is a new TCP connection: ``GET /work?i=N`` with ``Host: <host>`` and ``Connection: close``, one hard
deadline of ``--timeout`` seconds for connect, send and the whole answer. Outcome (``kind``):

    ok          status 200, ``Content-Length`` bytes of body read, the body is the backend's JSON object
    502 503 504 the status code (also any other non-200 status, as its number)
    refused     connect failed with ECONNREFUSED
    reset       reset by the peer (ECONNRESET, EPIPE), or the connection closed with no byte of an answer
    timeout     the deadline passed
    truncated   the answer began and then ended before ``Content-Length`` bytes of body, or the 200 body is not
                the backend's JSON
    other       any other exception (named in ``err``)

Output: one JSON object per request in ``--out`` (written at the end), a summary object on stdout. The clock is
``time.time()``; every container shares the host's clock.

    client.py --ip 172.31.253.11 --host roll.test --rate 50 --stopfile /tmp/stop --out /tmp/res.jsonl [--timeout 2]

The client stops starting requests once ``--stopfile`` exists (checked before each start), waits for the requests
that are still open (at most ``--timeout`` seconds) and exits.
"""
import argparse
import asyncio
import json
import os
import sys
import time


def classify(exc):
    if isinstance(exc, asyncio.IncompleteReadError):
        return "reset" if not exc.partial else "truncated"
    if isinstance(exc, ConnectionRefusedError):
        return "refused"
    if isinstance(exc, (ConnectionResetError, BrokenPipeError, ConnectionAbortedError)):
        return "reset"
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return "timeout"
    return "other"


async def one(args, i, due, out):
    rec = {"i": i, "due": due, "send": time.time()}
    rec["lag"] = round(rec["send"] - due, 4)
    writer = None
    stage = "connect"

    async def exchange():
        nonlocal writer, stage
        reader, writer = await asyncio.open_connection(args.ip, args.port)
        stage = "send"
        writer.write(f"GET /work?i={i} HTTP/1.1\r\nHost: {args.host}\r\nUser-Agent: cor082\r\nConnection: close\r\n\r\n".encode())
        await writer.drain()
        stage = "head"
        head = await reader.readuntil(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        status = int(lines[0].split(" ")[1])
        headers = {}
        for line in lines[1:]:
            if ":" in line:
                k, _, v = line.partition(":")
                headers[k.strip().lower()] = v.strip()
        stage = "body"
        if "content-length" in headers:
            body = await reader.readexactly(int(headers["content-length"]))
        else:
            body = await reader.read()
        return status, headers, body

    try:
        status, headers, body = await asyncio.wait_for(exchange(), timeout=args.timeout)
        rec["status"] = status
        if status != 200:
            rec["kind"] = str(status)
            rec["body"] = body[:120].decode("latin-1")
        else:
            try:
                info = json.loads(body)
                if not isinstance(info, dict) or info.get("pad") is None or "version" not in info:
                    raise ValueError("not the backend's object")
                rec.update(kind="ok", version=info["version"], boot=info["boot"], addr=info["addr"],
                           seq=info["seq"], srv=info["t"])
            except ValueError:
                rec["kind"] = "truncated"
                rec["err"] = "200 with a body that is not the backend's JSON"
    except BaseException as exc:  # noqa: BLE001 - every outcome is recorded
        rec["kind"] = classify(exc)
        rec["err"] = f"{type(exc).__name__}: {exc}"[:160]
        rec["stage"] = stage
        if isinstance(exc, asyncio.CancelledError):
            raise
    finally:
        rec["end"] = time.time()
        rec["ms"] = round((rec["end"] - rec["send"]) * 1000, 1)
        if writer is not None:
            try:
                writer.close()
            except Exception:  # noqa: BLE001
                pass
        out.append(rec)


async def main():
    p = argparse.ArgumentParser()
    p.add_argument("--ip", required=True)
    p.add_argument("--port", type=int, default=80)
    p.add_argument("--host", required=True)
    p.add_argument("--rate", type=float, default=50.0)
    p.add_argument("--timeout", type=float, default=2.0)
    p.add_argument("--stopfile", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--max-seconds", type=float, default=900.0)
    args = p.parse_args()
    out, tasks = [], []
    t0 = time.time() + 0.5
    print("CLIENT t0=%.3f" % t0, flush=True)
    i = 0
    while True:
        due = t0 + i / args.rate
        if os.path.exists(args.stopfile) or due - t0 > args.max_seconds:
            break
        delay = due - time.time()
        if delay > 0:
            await asyncio.sleep(delay)
        tasks.append(asyncio.ensure_future(one(args, i, due, out)))
        i += 1
    t_stop = time.time()
    if tasks:
        await asyncio.wait(tasks, timeout=args.timeout + 3)
    out.sort(key=lambda r: r["i"])
    with open(args.out, "w") as f:
        for r in out:
            f.write(json.dumps(r) + "\n")
    kinds = {}
    for r in out:
        kinds[r["kind"]] = kinds.get(r["kind"], 0) + 1
    print(json.dumps({"ip": args.ip, "started": i, "recorded": len(out), "t0": t0, "t_stop": t_stop, "kinds": kinds,
                      "rate": args.rate}), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
    sys.stdout.flush()
