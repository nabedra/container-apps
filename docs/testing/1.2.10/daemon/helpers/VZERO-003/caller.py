"""Run in the caller's own network namespace with the pod's normal resolver."""
import concurrent.futures
import http.client
import json
import socket
import sys
import threading
import time

mode, target = sys.argv[1:]
clock = time.monotonic


def call(index):
    path = "/" + mode
    body = b""
    if mode == "post":
        path = "/upload/part%202?seq=17&flag=yes&seq=21"
        body = bytes(range(256)) * 4096
    if mode == "burst":
        path += f"?id={index}"
        gate.wait(timeout=10)
    start = clock()
    result = dict(id=index, start=start, connected=False)
    deadline = 80 if mode == "hold" else 5 if mode == "deny" else 30
    conn = http.client.HTTPConnection(target, 8080, timeout=deadline)
    # Resolve once, connect once, send once. A reset is a failed request.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            ip = socket.gethostbyname(target)
            result["address"] = ip
            sock.settimeout(deadline)
            sock.connect((ip, 8080))
            result["connected"] = True
            conn.sock = sock
            conn.auto_open = False
            conn.request("POST" if body else "GET", path, body=body,
                         headers={"X-Check": f"ticket-{index}", "Connection": "close"})
            reply = conn.getresponse()
            result["status"] = reply.status
            result["echo"] = json.loads(reply.read())
        except (OSError, http.client.HTTPException, ValueError) as error:
            result["error"] = type(error).__name__
        finally:
            conn.close()
    result["seconds"] = round(clock() - start, 6)
    return result


if mode == "resolve":
    print(json.dumps(socket.gethostbyname(target)))
else:
    if mode == "burst":
        gate = threading.Barrier(20)
        with concurrent.futures.ThreadPoolExecutor(20) as pool:
            rows = list(pool.map(call, range(20)))
    else:
        rows = [call(0)]
    initial = min(row["start"] for row in rows)
    for row in rows:
        row["offset"] = round(row.pop("start") - initial, 6)
    print(json.dumps(rows))
