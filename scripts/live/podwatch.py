"""podwatch.py ENDPOINT AUTH_HEADER_FILE APPS SECONDS PERIOD OUT: poll the pods of the apps (comma separated) through the
admin API of one machine until SECONDS have passed, one line per app per poll:

  ts_ms app pods=N ready=R POD:GEN:STATUS:READY[,...]        (or `ts_ms app error TEXT` when a poll fails)

AUTH_HEADER_FILE holds one `Authorization: Bearer KEY` line (mode 0600); the key is never written to OUT."""
import json
import ssl
import sys
import time
import urllib.request

endpoint, hdr_file, apps, seconds, period, out_path = sys.argv[1], sys.argv[2], sys.argv[3].split(","), float(sys.argv[4]), float(sys.argv[5]), sys.argv[6]
name, _, value = open(hdr_file).read().strip().partition(": ")
ctx = ssl.create_default_context()
ctx.check_hostname = False
ctx.verify_mode = ssl.CERT_NONE
end = time.time() + seconds
with open(out_path, "a", buffering=1) as out:
    while time.time() < end:
        t0 = time.time()
        for app in apps:
            ts = int(time.time() * 1000)
            try:
                req = urllib.request.Request("%s/v2/apps/%s/pods" % (endpoint, app), headers={name: value})
                items = json.load(urllib.request.urlopen(req, timeout=5, context=ctx))["items"]
                ready = sum(1 for p in items if p.get("ready"))
                row = ",".join("%s:%s:%s:%d" % (p["id"], p.get("generation"), p.get("status"), 1 if p.get("ready") else 0) for p in items)
                out.write("%d %s pods=%d ready=%d %s\n" % (ts, app, len(items), ready, row or "-"))
            except Exception as e:  # noqa: BLE001
                out.write("%d %s error %s\n" % (ts, app, str(e).replace(" ", "_")[:80]))
        time.sleep(max(0.0, period - (time.time() - t0)))
