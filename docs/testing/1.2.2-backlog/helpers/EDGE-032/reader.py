"""EDGE-032 reader, run in the client container: python3 - MODE HOST APP POD FOLLOW STREAM MAX_SECONDS < reader.py

MODE http: GET /v3/apps/APP/logs?pod_id=POD&stream=STREAM[&follow=true] on https://HOST:7400 with the admin key,
           and write the response body bytes to stdout exactly as received (TLS is not verified: the fixture's own CA).
MODE sdk:  cluster.apps.logs(APP, pod_id=POD, follow=, stream=) and write one JSON line per Log:
           {"s": stream, "m": message} with the message ASCII-escaped.
A follow read ends at the line "[PING]", at MAX_SECONDS, or when the stream ends. The way it ended goes to stderr as
"STATUS <ping|timeout|eof|error ...> <bytes or lines>".
"""
import http.client
import json
import os
import ssl
import sys
import time

mode, host, app, pod, follow, stream, max_seconds = sys.argv[1:8]
follow = follow == "1"
deadline = time.monotonic() + float(max_seconds)
out = sys.stdout.buffer


def status(text):
    sys.stderr.write("STATUS " + text + "\n")
    sys.stderr.flush()


def http_read():
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    conn = http.client.HTTPSConnection(host, 7400, context=ctx, timeout=float(max_seconds) + 30)  # the daemon sends a keepalive line every 15 s
    path = "/v3/apps/%s/logs?pod_id=%s&stream=%s%s" % (app, pod.replace(":", "%3A"), stream, "&follow=true" if follow else "")
    conn.request("GET", path, headers={"Authorization": "Bearer " + os.environ["NCA_API_KEY"]})
    resp = conn.getresponse()
    sys.stderr.write("HTTP %d %s %s\n" % (resp.status, resp.getheader("Content-Type"), resp.getheader("Transfer-Encoding")))
    total, tail = 0, b""
    while True:
        if time.monotonic() > deadline:
            return status("timeout %d" % total)
        chunk = resp.read1(65536)
        if not chunk:
            return status("eof %d" % total)
        out.write(chunk)
        out.flush()
        total += len(chunk)
        tail = (tail + chunk)[-200:]
        if b'"[PING]"' in tail:
            return status("ping %d" % total)


def sdk_read():
    from nabedra_container_apps import Cluster

    with Cluster("https://%s:7400" % host, api_key=os.environ["NCA_API_KEY"]) as cluster:
        n = 0
        try:
            with cluster.apps.logs(app, follow=follow, pod_id=pod, stream=stream) as logs:
                for log in logs:
                    out.write((json.dumps({"s": log.stream, "m": log.message}, ensure_ascii=True) + "\n").encode())
                    out.flush()
                    n += 1
                    if log.message == "[PING]":
                        return status("ping %d" % n)
                    if time.monotonic() > deadline:
                        return status("timeout %d" % n)
            status("eof %d" % n)
        except Exception as e:  # noqa: BLE001
            status("error %s: %s after %d" % (type(e).__name__, str(e)[:200], n))


try:
    (http_read if mode == "http" else sdk_read)()
except BaseException as e:  # noqa: BLE001
    status("error %s: %s" % (type(e).__name__, str(e)[:200]))
    raise
