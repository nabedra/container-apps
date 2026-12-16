#!/usr/bin/env python3
"""FT-028 load generator: open loop, a new connection for every request, standard library only.

    load.py --host 172.31.251.11 --domain ft028.test --rate 20 --timeout 5 --out requests.csv --stop-file STOP

Request number i is started at start + i / rate whatever happened to the earlier ones (open loop). Each request
opens its own TCP connection, sends ``GET /hostname`` with ``Connection: close`` and reads to the end of the
connection; the whole of it (connect, send, answer) has a 5 s limit. It ends when the stop file exists; requests
in flight are waited for (at most the 5 s limit). One CSV row per request, written as it ends:

    seq, t_intended, t_send, lag_ms, t_end, latency_s, status, kind, served

``t_*`` are ``time.time()`` (one clock for the whole host). ``kind`` is ``ok`` for a 2xx answer whose body is as
long as its Content-Length says, ``http_<code>`` for another status, ``timeout``, ``refused``, ``reset``,
``empty`` (closed with no answer), ``truncated`` or ``error:<name>``. ``served`` is the body (the container's
hostname) of an ok answer.
"""
import argparse
import asyncio
import csv
import errno
import os
import sys
import time


async def one(args, seq, intended, writer, out):
    t_send = time.time()
    p0 = time.perf_counter()
    status, kind, served = 0, "ok", ""

    async def go():
        reader, w = await asyncio.open_connection(args.host, args.port)
        try:
            w.write((f"GET /hostname HTTP/1.1\r\nHost: {args.domain}\r\nConnection: close\r\n"
                     f"User-Agent: ft028-load\r\n\r\n").encode())
            await w.drain()
            return await reader.read()
        finally:
            w.close()

    try:
        data = await asyncio.wait_for(go(), args.timeout)
        head, _, body = data.partition(b"\r\n\r\n")
        line = head.split(b"\r\n", 1)[0].decode("latin-1")
        parts = line.split()
        if not data or len(parts) < 2 or not parts[1].isdigit():
            kind = "empty"
        else:
            status = int(parts[1])
            length = None
            for h in head.split(b"\r\n")[1:]:
                k, _, v = h.partition(b":")
                if k.strip().lower() == b"content-length" and v.strip().isdigit():
                    length = int(v)
            if length is not None and len(body) < length:
                kind = "truncated"
            elif 200 <= status < 300:
                kind = "ok"
                served = body.decode("latin-1").strip()[:64]
            else:
                kind = f"http_{status}"
    except asyncio.TimeoutError:
        kind = "timeout"
    except ConnectionRefusedError:
        kind = "refused"
    except ConnectionResetError:
        kind = "reset"
    except OSError as e:
        kind = f"error:{errno.errorcode.get(e.errno, e.errno)}"
    except Exception as e:  # noqa: BLE001
        kind = f"error:{type(e).__name__}"
    t_end = time.time()
    writer.writerow([seq, f"{intended:.4f}", f"{t_send:.4f}", f"{(t_send - intended) * 1000:.1f}", f"{t_end:.4f}",
                     f"{time.perf_counter() - p0:.4f}", status, kind, served])


async def main(args):
    start = time.time() + 0.5
    with open(args.out, "w", newline="") as out:
        writer = csv.writer(out)
        writer.writerow(["seq", "t_intended", "t_send", "lag_ms", "t_end", "latency_s", "status", "kind", "served"])
        tasks = set()
        seq = 0
        last_flush = time.time()
        while not os.path.exists(args.stop_file):
            intended = start + seq / args.rate
            delay = intended - time.time()
            if delay > 0:
                await asyncio.sleep(min(delay, 0.05))
                if intended - time.time() > 0:
                    continue
            task = asyncio.ensure_future(one(args, seq, intended, writer, out))
            tasks.add(task)
            task.add_done_callback(tasks.discard)
            seq += 1
            if time.time() - last_flush > 1:
                out.flush()
                last_flush = time.time()
        if tasks:
            await asyncio.wait(tasks, timeout=args.timeout + 2)
        out.flush()
    print(f"sent {seq} requests", flush=True)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", required=True)
    ap.add_argument("--port", type=int, default=80)
    ap.add_argument("--domain", required=True)
    ap.add_argument("--rate", type=float, default=20.0)
    ap.add_argument("--timeout", type=float, default=5.0)
    ap.add_argument("--out", required=True)
    ap.add_argument("--stop-file", required=True)
    asyncio.run(main(ap.parse_args()))
    sys.exit(0)
