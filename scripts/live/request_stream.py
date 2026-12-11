"""request_stream.py OUT IPS HOSTS [TIMEOUT]: one thread per (ip, host) sends GET / about 10 times a second
(new TCP connection each time, like curl) until OUT.stop exists. One line per request:
start_ms end_ms ip host code seconds error
Environment: FLOW_PERIOD (seconds between request starts per thread, 0.1), FLOW_THREADS (threads per
(ip, host), 1), FLOW_BODY=1 (an eighth column: the first 40 characters of the answer, spaces as _, so a
check can tell which pod answered and which version), FLOW_PATH (the request path, "/")."""
import http.client
import os
import sys
import threading
import time

out_path, ips, hosts = sys.argv[1], sys.argv[2].split(","), sys.argv[3].split(",")
timeout = float(sys.argv[4]) if len(sys.argv) > 4 else 3.0
lock = threading.Lock()
out = open(out_path, "a", buffering=1)


def run(ip, host, delay):
    time.sleep(delay)
    while not os.path.exists(out_path + ".stop"):
        t0 = time.time()
        code, err, body = 0, "-", "-"
        port = 0
        try:
            c = http.client.HTTPConnection(ip, 80, timeout=timeout)
            c.connect()
            port = c.sock.getsockname()[1]
            c.request("GET", PATH, headers={"Host": host, "Connection": "close"})
            r = c.getresponse()
            raw = r.read()
            if WANT_BODY:
                body = raw[:40].decode("latin-1").strip().replace(" ", "_").replace("\n", "") or "-"
            code = r.status
            c.close()
        except Exception as e:  # noqa: BLE001
            err = type(e).__name__ + ":" + str(e).replace(" ", "_")[:60] + ":port=%d" % port
        t1 = time.time()
        with lock:
            out.write("%d %d %s %s %d %.3f %s%s\n" % (t0 * 1000, t1 * 1000, ip, host, code, t1 - t0, err, (" " + body) if WANT_BODY else ""))
        time.sleep(max(0.0, PERIOD - (t1 - t0)))


PERIOD = float(os.environ.get("FLOW_PERIOD", "0.1"))
WANT_BODY = os.environ.get("FLOW_BODY") == "1"
PATH = os.environ.get("FLOW_PATH", "/")
PER_PAIR = int(os.environ.get("FLOW_THREADS", "1"))
phase = PERIOD / PER_PAIR if os.environ.get("FLOW_STAGGER") == "1" else 0
threads = [
    threading.Thread(target=run, args=(ip, h, phase * i), daemon=True)
    for ip in ips
    for h in hosts
    for i in range(PER_PAIR)
]
for t in threads:
    t.start()
for t in threads:
    t.join()
