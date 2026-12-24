#!/usr/bin/env python3
"""COR-007, beside the record: what an app answers from the moment its pod is ready. EXPECTED.md says how.

    probe.py OUTFILE     with PROBE_IP, PROBE_IMAGE, PROBE_CLIENT (a container with the SDK at /sdk) and
                         PROBE_KEY in the environment. Judges nothing.
"""
import json
import os
import subprocess
import sys

INSIDE = """
import http.client, json, os, time
from nabedra_container_apps import App, Cluster, Route
ip = os.environ["PROBE_IP"]
def get(host):
    try:
        c = http.client.HTTPConnection(ip, 80, timeout=10)
        c.request("GET", "/", headers={"Host": host})
        r = c.getresponse()
        r.read()
        c.close()
        return r.status
    except Exception as e:
        return type(e).__name__
out = []
with Cluster("https://%s:7400" % ip, api_key=os.environ["NCA_API_KEY"]) as c:
    for n in (1, 2, 3):
        name, host = "probe%d" % n, "probe%d.test" % n
        app = App(name, image=os.environ["PROBE_IMAGE"], port=8080, scale=1, health="/",
                  command=["sh", "-c", 'echo ok > /tmp/index.html; exec httpd -f -p 8080 -h /tmp'],
                  routes=[Route(host, https=False)], reserved_cpu=0.05, max_cpu=1, reserved_memory="32Mi",
                  max_memory="64Mi", stop_timeout="1s")
        began = time.monotonic()
        c.deploy(app)
        ready = None
        while time.monotonic() - began < 60:
            pods = c.apps.pods(name)
            if len(pods) == 1 and pods[0].state == "ready" and pods[0].ready:
                ready = time.monotonic()
                break
            time.sleep(0.02)
        answers = []
        while ready is not None and time.monotonic() - ready < 2.0:
            sent = time.monotonic()
            status = get(host)
            answers.append([round((sent - ready) * 1000), round((time.monotonic() - sent) * 1000), status])
            time.sleep(max(0.0, sent + 0.05 - time.monotonic()))
        out.append({"app": name, "ready_after_ms": None if ready is None else round((ready - began) * 1000),
                    "answers_ms_after_ready_seen__ms_taken__status": answers})
print(json.dumps(out))
"""

env = dict(os.environ, NCA_API_KEY=os.environ["PROBE_KEY"])
done = subprocess.run(
    ["docker", "exec", "-i", "-e", "NCA_API_KEY", "-e", "PROBE_IP", "-e", "PROBE_IMAGE", "-e", "PYTHONPATH=/sdk/src",
     "-e", "PYTHONDONTWRITEBYTECODE=1", os.environ["PROBE_CLIENT"], "python3", "-"],
    input=INSIDE, capture_output=True, text=True, env=env, timeout=300)
try:
    apps = json.loads(done.stdout.strip().splitlines()[-1])
except (ValueError, IndexError):
    print(f"probe: no result, exit {done.returncode}: {done.stderr.strip()[-600:]}".replace(env["NCA_API_KEY"], "<key>"))
    sys.exit(1)
with open(sys.argv[1], "w") as file:
    json.dump(apps, file)
    file.write("\n")
for app in apps:
    answers = app["answers_ms_after_ready_seen__ms_taken__status"]
    bad = [a for a in answers if a[2] != 200]
    print(f"probe {app['app']}: ready {app['ready_after_ms']} ms after the deploy call; {len(answers)} requests in the "
          f"2 s from ready, {len(bad)} not 200; first {answers[:1]}; last not 200 sent "
          f"{bad[-1][0] if bad else '-'} ms after ready seen: {bad[:6]}")
