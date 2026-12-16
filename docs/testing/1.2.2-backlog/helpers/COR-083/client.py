#!/usr/bin/env python3
"""COR-083 client, standard library only. Used in two ways:

  * as a module on the WSL host (run.py imports ``request`` for its readiness probes);
  * as a script inside a client container (``docker exec -i <client> python3 /client.py``): reads
    ``{"tasks": [...], "parallel": false}`` from stdin and writes one JSON line per task to stdout.

One task is one GET on a new TCP connection (TLS without certificate verification for ``scheme`` https,
with the server name set to ``host``). The request is written to the wire as given: the request line, then
``Host``, ``User-Agent``, ``Connection: close``, then each string of ``lines`` verbatim (so a lower-case
name, an empty value, or two lines of one header go out exactly so). A task:

    {"label": ..., "ip": "172.31.244.11", "port": 80, "scheme": "http", "host": "plain.test",
     "target": "/echo?x=1", "lines": ["X-Forwarded-For: 192.0.2.1"], "timeout": 15, "hold_s": 0}

``hold_s`` > 0 sends everything but the last empty line, waits that long, then finishes the request (the
connection stays open meanwhile). The record has the client's own address (``local``: the local address and
port of the socket), the status, the reply headers and the parsed echo of ``backend.py``.
"""
import http.client
import json
import socket
import ssl
import sys
import threading
import time


def request(t):
    rec = {k: t.get(k) for k in ("label", "machine", "client", "route", "i", "forged", "ip", "port", "scheme", "host", "target")}
    rec["lines"] = list(t.get("lines", []))
    t0 = time.monotonic()
    s = None
    try:
        s = socket.create_connection((t["ip"], t["port"]), timeout=t.get("timeout", 15))
        rec["local"] = list(s.getsockname()[:2])
        if t["scheme"] == "https":
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            s = ctx.wrap_socket(s, server_hostname=t["host"])
            rec["tls"] = s.version()
        head = (f"GET {t['target']} HTTP/1.1\r\nHost: {t['host']}\r\nUser-Agent: cor083\r\nConnection: close\r\n"
                + "".join(line + "\r\n" for line in rec["lines"]))
        hold = float(t.get("hold_s") or 0)
        if hold:
            s.sendall(head.encode("latin-1"))
            rec["held_s"] = hold
            time.sleep(hold)
            s.sendall(b"\r\n")
        else:
            s.sendall((head + "\r\n").encode("latin-1"))
        r = http.client.HTTPResponse(s, method="GET")
        r.begin()
        body = r.read()
        rec["status"] = r.status
        rec["reply_headers"] = r.getheaders()
        try:
            rec["echo"] = json.loads(body)
        except ValueError:
            rec["body"] = body[:200].decode("latin-1")
    except Exception as e:  # refused, reset, timeout, TLS alert, malformed answer
        rec["error"] = f"{type(e).__name__}: {e}"
    finally:
        try:
            if s is not None:
                s.close()
        except Exception:
            pass
    rec["ms"] = round((time.monotonic() - t0) * 1000, 1)
    return rec


def run_tasks(tasks, parallel=False):
    if not parallel:
        return [request(t) for t in tasks]
    out = [None] * len(tasks)

    def work(k):
        out[k] = request(tasks[k])

    threads = [threading.Thread(target=work, args=(k,)) for k in range(len(tasks))]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    return out


if __name__ == "__main__":
    job = json.load(sys.stdin)
    for r in run_tasks(job["tasks"], job.get("parallel", False)):
        sys.stdout.write(json.dumps(r) + "\n")
    sys.stdout.flush()
