"""VNET-001: one transfer, run with `docker exec -i CONTAINER python3 - ARGS < xfer.py`.

  xfer.py get  URL MIB [HOST]          GET URL, read the whole answer, expect MIB MiB
  xfer.py post URL MIB [HOST] [RATE]   POST MIB MiB of zero bytes (Content-Length), RATE MiB/s at most (0: none)

Prints one JSON line: {"op", "status", "bytes", "secs", "start_ms", "end_ms"}. HOST is sent as the Host header
(for a route through the ingress proxy). Nothing else is sent or read.
"""

import http.client
import json
import sys
import time
import urllib.parse

MIB = 1 << 20
CHUNK = bytes(65536)


def main():
    op, url, mib = sys.argv[1], sys.argv[2], int(sys.argv[3])
    host = sys.argv[4] if len(sys.argv) > 4 and sys.argv[4] not in ("", "-") else None
    rate = float(sys.argv[5]) if len(sys.argv) > 5 else 0.0
    u = urllib.parse.urlparse(url)
    conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=300)
    headers = {"Host": host} if host else {}
    path = u.path + ("?" + u.query if u.query else "")
    t0 = time.time()
    start_ms = int(t0 * 1000)
    got = 0
    if op == "get":
        conn.request("GET", path, headers=headers)
        resp = conn.getresponse()
        while True:
            data = resp.read(1 << 20)
            if not data:
                break
            got += len(data)
        status = resp.status
    else:
        total = mib * MIB
        headers["Content-Length"] = str(total)
        conn.putrequest("POST", path, skip_host=bool(host))
        if host:
            conn.putheader("Host", host)
        conn.putheader("Content-Length", str(total))
        conn.endheaders()
        sent = 0
        while sent < total:
            n = min(len(CHUNK), total - sent)
            conn.send(CHUNK[:n])
            sent += n
            if rate:
                due = t0 + sent / (rate * MIB)
                delay = due - time.time()
                if delay > 0:
                    time.sleep(delay)
        resp = conn.getresponse()
        body = resp.read()
        got = int(body) if body.isdigit() else -1  # the server answers with the number of bytes it read
        status = resp.status
    end = time.time()
    print(json.dumps({"op": op, "url": url, "status": status, "bytes": got, "secs": round(end - t0, 3),
                      "start_ms": start_ms, "end_ms": int(end * 1000)}))
    sys.exit(0 if status == 200 else 1)


main()
