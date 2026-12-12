"""bt_stream.py OUT IP HOST [TIMEOUT]: one thread sends GET / to IP:80 with the Host header HOST at a fixed rate (a new TCP
connection each time) until OUT.stop exists. One line per request, times on the BOOTTIME clock in ms (the clock behind
/proc/uptime, shared by every container of this host, so a pod's own `/proc/uptime` reading is on the same scale):

  start_ms end_ms ip host code seconds error body

`body` is the first 40 characters of the answer (spaces as _), which names the answering pod. FLOW_PERIOD is the time between
two request starts (default 0.05 s: 20 requests per second); a request that outlasts it delays the next one by the overrun."""
import http.client
import os
import sys
import time

out_path, ip, host = sys.argv[1], sys.argv[2], sys.argv[3]
timeout = float(sys.argv[4]) if len(sys.argv) > 4 else 3.0
period = float(os.environ.get("FLOW_PERIOD", "0.05"))


def bt() -> float:
    return time.clock_gettime(time.CLOCK_BOOTTIME)


out = open(out_path, "a", buffering=1)
nxt = time.time()
while not os.path.exists(out_path + ".stop"):
    t0 = bt()
    code, err, body = 0, "-", "-"
    try:
        c = http.client.HTTPConnection(ip, 80, timeout=timeout)
        c.request("GET", "/", headers={"Host": host, "Connection": "close"})
        r = c.getresponse()
        raw = r.read()
        body = raw[:40].decode("latin-1").strip().replace(" ", "_").replace("\n", "") or "-"
        code = r.status
        c.close()
    except Exception as e:  # noqa: BLE001
        err = type(e).__name__ + ":" + str(e).replace(" ", "_")[:60]
    t1 = bt()
    out.write("%d %d %s %s %d %.3f %s %s\n" % (t0 * 1000, t1 * 1000, ip, host, code, t1 - t0, err, body))
    nxt += period
    time.sleep(max(0.0, nxt - time.time()))
    if time.time() - nxt > 1.0:
        nxt = time.time()
