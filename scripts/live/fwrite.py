"""fwrite.py IP OUT SECONDS AUTH_HEADER_FILE NAME [RATE]: PUT a changed secret value to https://IP:7400/v2/secrets/NAME about
RATE (10) times a second, one at a time with a 5 s timeout and a fresh Idempotency-Key per write; a second thread reads
GET /v2/secrets/NAME (the secret's metadata) the same number of times a second into OUT.reads. One line per call:

  start_ms end_ms http_code error

http_code is 0 when the call failed before an answer; error is `-` or the exception name. No value is written to OUT."""
import http.client
import json
import ssl
import sys
import threading
import time

ip, out_path, seconds, hdr_file, name = sys.argv[1], sys.argv[2], float(sys.argv[3]), sys.argv[4], sys.argv[5]
rate = float(sys.argv[6]) if len(sys.argv) > 6 else 10.0
hname, _, hvalue = open(hdr_file).read().strip().partition(": ")
ctx = ssl.create_default_context()
ctx.check_hostname = False
ctx.verify_mode = ssl.CERT_NONE
end = time.time() + seconds


def reader():
    n = 0
    with open(out_path + ".reads", "a", buffering=1) as rout:
        while time.time() < end:
            n += 1
            t0 = time.time()
            code, err = 0, "-"
            try:
                c = http.client.HTTPSConnection(ip, 7400, timeout=5, context=ctx)
                c.request("GET", "/v2/secrets/" + name, None, {hname: hvalue})
                r = c.getresponse()
                r.read()
                code = r.status
                c.close()
            except Exception as e:  # noqa: BLE001
                err = type(e).__name__
            t1 = time.time()
            rout.write("%d %d %d %s\n" % (t0 * 1000, t1 * 1000, code, err))
            time.sleep(max(0.0, 1.0 / rate - (t1 - t0)))


rt = threading.Thread(target=reader)
rt.start()
i = 0
with open(out_path, "a", buffering=1) as out:
    while time.time() < end:
        i += 1
        t0 = time.time()
        code, err = 0, "-"
        try:
            c = http.client.HTTPSConnection(ip, 7400, timeout=5, context=ctx)
            body = json.dumps({"value": "w%d-%d" % (i, int(t0 * 1000))})
            c.request("PUT", "/v2/secrets/" + name, body, {hname: hvalue, "Content-Type": "application/json", "Idempotency-Key": "fw-%s-%d-%d" % (name, int(t0 * 1000), i)})
            code = c.getresponse().status
            c.close()
        except Exception as e:  # noqa: BLE001
            err = type(e).__name__
        t1 = time.time()
        out.write("%d %d %d %s\n" % (t0 * 1000, t1 * 1000, code, err))
        time.sleep(max(0.0, 1.0 / rate - (t1 - t0)))

rt.join()
