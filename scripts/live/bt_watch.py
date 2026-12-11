"""bt_watch.py ENDPOINT AUTH_HEADER_FILE APPS SECONDS PERIOD OUT: poll the pods and the status of the apps (comma separated)
through the admin API of one machine for SECONDS, one line per app per poll, stamped with the BOOTTIME clock in ms (the
clock behind /proc/uptime, which every container of this host shares, so the stamp can be compared with the times pods,
`mono_ms` and bt_stream.py write):

  ts_ms app desired=D ready=R pods=N ID|GEN|STATUS|READY|CPU|MEM[,...]      (or `ts_ms app error TEXT`)

CPU is the pod's `cpu_usage` in cores and MEM its `memory_usage` in bytes ("-" when the list does not carry one).
AUTH_HEADER_FILE holds one `Authorization: Bearer KEY` line (mode 0600); the key is never written to OUT.
One TLS connection is kept open and reused, so a poll every 0.1 s costs little."""
import http.client
import json
import ssl
import sys
import time
from urllib.parse import urlparse

endpoint, hdr_file, apps, seconds, period, out_path = sys.argv[1], sys.argv[2], sys.argv[3].split(","), float(sys.argv[4]), float(sys.argv[5]), sys.argv[6]
name, _, value = open(hdr_file).read().strip().partition(": ")
u = urlparse(endpoint)
ctx = ssl.create_default_context()
ctx.check_hostname = False
ctx.verify_mode = ssl.CERT_NONE
conn = None


def bt_ms() -> int:
    return int(time.clock_gettime(time.CLOCK_BOOTTIME) * 1000)


def get(path):
    global conn
    for attempt in (0, 1):
        try:
            if conn is None:
                conn = http.client.HTTPSConnection(u.hostname, u.port, timeout=5, context=ctx)
            conn.request("GET", path, headers={name: value})
            r = conn.getresponse()
            body = r.read()
            if r.status != 200:
                raise RuntimeError("HTTP %d" % r.status)
            return json.loads(body)
        except Exception:  # noqa: BLE001
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
            conn = None
            if attempt:
                raise


def num(x):
    return "-" if x is None else ("%.4f" % x if isinstance(x, float) else str(x))


end = time.time() + seconds
with open(out_path, "a", buffering=1) as out:
    while time.time() < end:
        t0 = time.time()
        for app in apps:
            ts = bt_ms()
            try:
                st = get("/v2/apps/%s/status" % app)
                items = get("/v2/apps/%s/pods" % app)["items"]
                ready = sum(1 for p in items if p.get("ready"))
                row = ",".join("%s|%s|%s|%d|%s|%s" % (p["id"], p.get("generation"), p.get("status"), 1 if p.get("ready") else 0,
                                                       num(p.get("cpu_usage")), num(p.get("memory_usage"))) for p in items)
                out.write("%d %s desired=%s ready=%d pods=%d %s\n" % (ts, app, st.get("desired_pods"), ready, len(items), row or "-"))
            except Exception as e:  # noqa: BLE001
                out.write("%d %s error %s\n" % (ts, app, str(e).replace(" ", "_")[:80]))
        time.sleep(max(0.0, period - (time.time() - t0)))
