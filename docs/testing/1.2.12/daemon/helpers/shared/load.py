"""Visitors that ask an app at a set rate, on a schedule: a slow answer never delays the next request, and no
request is ever repeated. A visitor's requests alternate between the ingress machines. harness.py starts it as
`cluster.visitors(...)`; `load.py --help` has its options.

One line for each request, when it is over, its fields separated by tabs, "-" for nothing:

  id        its number. The app logs it as "id"
  begin     when it was due and sent    } seconds since 1970, the clock of all machines
  end       when its answer was whole   }
  visitor   0 to N-1
  ingress   m1 or m2
  method    GET or POST
  http      1 or 2
  status    0 without a whole answer
  version, image, color, pod      what the answer said
  sent      the rollout cookie (nca-rollout, nca-preview) that the request carried
  set       the Set-Cookie of a rollout cookie, whole
  reused    1: over a connection that had carried a request before
  reason    why there is no whole answer: timeout, closed, the name of the error

At its end it writes OUT.sum: the rate it held, how late it sent (seconds after a request was due) and the part of
one core that it used. On a quiet laptop `late_p99` is 0.002 at 1,000
requests a second. Above 0.1 something held the load up, and a time measured with it says little.
"""
import argparse
import asyncio
import json
import random
import resource
import signal
import ssl
import time

import http2

COOKIES = ("nca-rollout", "nca-preview")
IDLE = 5  # seconds after which a shared connection is not used again, so that none is just being closed

parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
parser.add_argument("--to", required=True, help="m1=172.30.1.11,m2=172.30.1.12, an address may have a port")
parser.add_argument("--host", required=True)
parser.add_argument("--out", required=True)
parser.add_argument("--path", default="/")
parser.add_argument("--get", type=float, default=200, help="GET requests a second")
parser.add_argument("--post", type=float, default=0, help="POST requests a second")
parser.add_argument("--visitors", type=int, default=2000)
parser.add_argument("--who", default="cookie", help="how a visitor is known: cookie, nothing, or header:NAME")
parser.add_argument("--http", choices=("1", "2", "both"), default="1", help="both: every second visitor uses 2")
parser.add_argument("--connections", choices=("shared", "own", "new"), default="shared",
                    help="own: each visitor keeps one to each ingress machine. new: one for each request")
parser.add_argument("--tls", action="store_true")
parser.add_argument("--header", action="append", default=[], help="NAME: VALUE on every request")
parser.add_argument("--cookie", action="append", default=[], help="NAME=VALUE that every visitor has from the start")
parser.add_argument("--away", help="a file with the names of the ingress machines that no new request goes to, as "
                    "behind a load balancer that saw them fail. It is read all the time")
parser.add_argument("--timeout", type=float, default=10)
parser.add_argument("--seconds", type=float, default=float("inf"), help="how long; else until SIGTERM")
args = parser.parse_args()

TARGETS = [(name, address.partition(":")[0], int(address.partition(":")[2] or (443 if args.tls else 80)))
           for name, _, address in (part.partition("=") for part in args.to.split(","))]
RATE = args.get + args.post
EXTRA = [tuple(part.strip() for part in line.split(":", 1)) for line in args.header]
SCHEME = "https" if args.tls else "http"
jars = [dict(c.split("=", 1) for c in args.cookie) for _ in range(args.visitors)]
kept = {}  # connections by who may use them
away = set()  # what --away says now
late, open_requests, running = [], set(), True


def tls(protocol):
    if not args.tls:
        return {}
    context = ssl.create_default_context()
    context.check_hostname, context.verify_mode = False, ssl.CERT_NONE  # a check's certificate is its own
    context.set_alpn_protocols([protocol])
    return {"ssl": context, "server_hostname": args.host}


TLS = {"1": tls("http/1.1"), "2": tls("h2")}


async def ask1(target, key, method, headers, body):
    """HTTP/1.1: (status, headers, reused)."""
    pool, writer, reused = kept.setdefault(("1", key), []), None, 0
    try:
        while pool and args.connections != "new":
            reader, writer, since = pool.pop()
            if not reader.at_eof() and not writer.is_closing() and (key[1] is not None or time.time() - since < IDLE):
                reused = 1
                break
            writer.close()
            writer = None
        if writer is None:
            reader, writer = await asyncio.open_connection(*target[1:], **TLS["1"])
        lines = [f"{method} {args.path} HTTP/1.1", f"Host: {args.host}", *(f"{n}: {v}" for n, v in headers)]
        if body:
            lines.append(f"Content-Length: {len(body)}")
        if args.connections == "new":
            lines.append("Connection: close")
        writer.write("\r\n".join([*lines, "", ""]).encode() + body)
        head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1").split("\r\n")
        answer = [(n.strip().lower(), v.strip()) for n, _, v in (line.partition(":") for line in head[1:]) if n]
        fields = dict(answer)
        if "content-length" in fields:
            await reader.readexactly(int(fields["content-length"]))
        elif fields.get("transfer-encoding", "").lower() == "chunked":
            while size := int((await reader.readline()).split(b";")[0], 16):
                await reader.readexactly(size + 2)
            await reader.readuntil(b"\r\n")
        else:
            await reader.read()
            fields["connection"] = "close"
        if args.connections != "new" and fields.get("connection", "").lower() != "close":
            pool.append((reader, writer, time.time()))
            writer = None
        return int(head[0].split()[1]), answer, reused
    except Exception as error:
        error.reused = reused
        raise
    finally:
        if writer is not None:
            writer.close()


async def connection2(target, key):
    """An HTTP/2 connection with room for one more request, and whether it carried one before."""
    if args.connections == "new":
        return http2.Connection(*await asyncio.open_connection(*target[1:], **TLS["2"])), 0
    lock, pool = kept.setdefault(("2", key), (asyncio.Lock(), []))
    async with lock:
        pool[:] = [c for c in pool if c.open]
        for connection in pool:
            if connection.free:
                return connection, 1
        pool.append(http2.Connection(*await asyncio.open_connection(*target[1:], **TLS["2"])))
        return pool[-1], 0


async def ask2(target, key, method, headers, body):
    """HTTP/2. What the ingress says it did not process goes over a new connection, as a browser does it."""
    for last in (False, True):
        connection, reused = await connection2(target, key)
        try:
            status, answer = await connection.ask(method, SCHEME, args.host, args.path, headers, body)
            return status, answer, reused
        except http2.Refused:
            if last:
                raise
        except Exception as error:
            error.reused = reused
            raise
        finally:
            if args.connections == "new":
                connection.close()


async def request(number, visitor, turn, method, due, out):
    begin = time.time()
    late.append(asyncio.get_running_loop().time() - due)
    target = TARGETS[(visitor + turn) % len(TARGETS)]
    if target[0] in away:
        target = next((t for t in TARGETS if t[0] not in away), target)
    version = "1" if args.http == "1" or args.http == "both" and visitor % 2 else "2"
    headers, jar = [("X-Check", str(number)), *EXTRA], jars[visitor]
    if args.who.startswith("header:"):
        headers.append((args.who.partition(":")[2], f"user-{visitor}"))
    if jar:
        headers.append(("Cookie", "; ".join(f"{name}={value}" for name, value in jar.items())))
    sent = " ".join(f"{name}={jar[name]}" for name in COOKIES if name in jar)
    status, fields, cookies, reused, reason = 0, {}, [], 0, "-"
    key = (target[0], visitor if args.connections == "own" else None)
    try:
        async with asyncio.timeout(args.timeout):
            status, answer, reused = await (ask1 if version == "1" else ask2)(
                target, key, method, headers, b"x" if method == "POST" else b"")
        fields = dict(answer)
        cookies = [value for name, value in answer if name == "set-cookie"]
    except TimeoutError as error:
        reason, reused = "timeout", getattr(error, "reused", 0)
    except (OSError, asyncio.IncompleteReadError, ValueError) as error:
        reused = getattr(error, "reused", 0)
        if isinstance(error, (asyncio.IncompleteReadError, ConnectionResetError, BrokenPipeError)):
            reason = "closed"
        else:  # http2.py says in one word what happened
            reason = str(error) if type(error) in (ConnectionError, http2.Refused) else type(error).__name__
    end = time.time()
    if args.who == "cookie":
        for cookie in cookies:
            pair, *rest = (part.strip() for part in cookie.split(";"))
            name, _, value = pair.partition("=")
            rest = [part.lower() for part in rest]
            if "max-age=0" in rest:
                jar.pop(name, None)
            elif args.tls or "secure" not in rest:  # a browser drops a secure cookie of a plain address
                jar[name] = value
    out.write("\t".join((str(number), f"{begin:.4f}", f"{end:.4f}", str(visitor), target[0], method, version,
                         str(status), *(fields.get(f"x-{n}") or "-" for n in ("version", "image", "color", "pod")),
                         sent or "-", " && ".join(c for c in cookies if c.split("=")[0] in COOKIES) or "-",
                         str(reused), reason)) + "\n")


def stop():
    global running
    running = False


async def main():
    hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
    resource.setrlimit(resource.RLIMIT_NOFILE, (hard, hard))
    loop, number = asyncio.get_running_loop(), 0
    loop.add_signal_handler(signal.SIGTERM, stop)
    order = list(range(args.visitors))
    random.Random(1).shuffle(order)  # so that no visitor's number says when, where or how it asks
    start = loop.time()
    with open(args.out, "w", buffering=1 << 16) as out:

        async def flush():
            while True:
                await asyncio.sleep(0.1)
                out.flush()

        async def follow():
            while args.away:
                try:
                    with open(args.away) as file:
                        now = set(file.read().split())
                except FileNotFoundError:
                    now = set()
                away.clear()
                away.update(now)
                await asyncio.sleep(0.02)

        flusher, follower = asyncio.create_task(flush()), asyncio.create_task(follow())
        while running and number < args.seconds * RATE:
            due = start + number / RATE
            await asyncio.sleep(max(0.0, due - loop.time()))
            post = int((number + 1) * args.post / RATE) > int(number * args.post / RATE)
            task = asyncio.create_task(request(number, order[number % args.visitors], number // args.visitors,
                                               "POST" if post else "GET", due, out))
            open_requests.add(task)
            task.add_done_callback(open_requests.discard)
            number += 1
        took = loop.time() - start
        if open_requests:
            await asyncio.wait(set(open_requests), timeout=args.timeout + 1)
        flusher.cancel()
        follower.cancel()
    late.sort()
    used = resource.getrusage(resource.RUSAGE_SELF)
    with open(args.out + ".sum", "w") as file:
        json.dump({"requests": number, "seconds": round(took, 2), "rate": round(number / took, 1), "asked": RATE,
                   "late_p50": round(late[len(late) // 2], 4), "late_p99": round(late[len(late) * 99 // 100], 4),
                   "late_max": round(late[-1], 4), "core": round((used.ru_utime + used.ru_stime) / took, 3)}, file)


asyncio.run(main())
