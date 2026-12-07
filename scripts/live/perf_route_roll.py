"""Time a real image-digest route cutover from the isolated fourth client."""

import csv
import http.client
import json
import os
import ssl
import statistics
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor


APP = "route-roll"
PORT = 8080
DOMAIN = "perf-roll.live.test"
NGINX = """worker_processes 1;
events { worker_connections 512; }
http {
    server {
        listen 8080;
        add_header X-Backend $hostname;
        location / { root /fixture; try_files /body =404; }
    }
}
"""


def spec(image):
    digest = image.rsplit("@", 1)[1]
    return {"apps": [{"name": APP, "placement": {"strategy": "spread", "distinct_machines": True},
            "pods": [{"name": "web", "image": image, "replicas": 2, "ports": [PORT],
                "env": {"FIXTURE_IMAGE_DIGEST": digest}, "command": [
                    "sh", "-ec", 'printf "%s" "$FIXTURE_IMAGE_DIGEST" >/fixture/body\n'
                    + "cat >/tmp/perf.nginx <<'CONF'\n" + NGINX
                    + "CONF\nexec nginx -c /tmp/perf.nginx -g 'daemon off;'"],
                "resources": {"cpu": .05, "memory": "32Mi"},
                "readiness": {"type": "http", "path": "/", "port": PORT, "interval": "1s"}}],
            "routes": [{"name": "roll", "domain": DOMAIN, "target": "web:8080", "https": False}]}]}


class Client:
    def __init__(self, gateway, api, ca):
        context = ssl.create_default_context(cafile=ca)
        self.api = http.client.HTTPSConnection(api, 7400, context=context, timeout=15)
        self.headers = {"Authorization": f"Bearer {os.environ['NCA_PERF_ADMIN']}",
                        "Content-Type": "application/json"}
        self.gateway = gateway
        self.thread = threading.local()

    def apply(self, image):
        self.api.request("PUT", "/v1/blueprint", json.dumps(spec(image)), self.headers)
        response = self.api.getresponse()
        response.read()
        assert 200 <= response.status < 300
        return time.monotonic()

    def get(self):
        if not hasattr(self.thread, "conn"):
            self.thread.conn = http.client.HTTPConnection(self.gateway, timeout=3)
        conn = self.thread.conn
        sent = time.monotonic()
        try:
            conn.request("GET", "/", headers={"Host": DOMAIN})
            reply = conn.getresponse()
            body = reply.read(128).decode(errors="replace")
            return sent, time.monotonic(), reply.status, reply.getheader("X-Backend", ""), body
        except (OSError, http.client.HTTPException):
            conn.close()
            return sent, time.monotonic(), 0, "", ""

    def confirmed(self, digest):
        self.api.request("GET", f"/v1/apps/{APP}/pods/web/instances", headers=self.headers)
        response = self.api.getresponse()
        rows = json.loads(response.read())["items"]
        return (len(rows) == 2 and all(r["status"] == "Ready" and r["image_digest"] == digest
                                       for r in rows))


def trial(client, pool, before, image):
    old_digest, new_digest = before.rsplit("@", 1)[1], image.rsplit("@", 1)[1]
    result = []
    go = threading.Event()
    done = threading.Event()
    clock = time.monotonic()

    def produce():
        pending = []
        index = 0
        while not done.is_set():
            shift = clock + index / 50 - time.monotonic()
            if done.wait(max(0, shift)):
                break
            pending.append(pool.submit(client.get))
            index += 1
            if index == 500:
                # The issue rate is fixed. Most pre-mutation responses are already finished.
                go.set()
        result.extend(p.result() for p in pending)

    thread = threading.Thread(target=produce)
    thread.start()
    try:
        assert go.wait(15)
        time.sleep(max(0, clock + 10 - time.monotonic()))
        mutation = time.monotonic()
        answered = client.apply(image)
        time.sleep(35)
    finally:
        done.set()
        thread.join(timeout=15)
    assert not thread.is_alive()
    warm = [row for row in result if row[1] < mutation]
    assert len(warm) >= 490 and all(row[2] == 200 and row[4] == old_digest for row in warm)
    assert len({row[3] for row in warm}) == 2 and all(row[3] for row in warm)
    post = [row for row in result if row[1] >= answered]
    new = [row[1] - answered for row in post if row[2] == 200 and row[4] == new_digest]
    old = [row[1] - answered for row in post if row[2] == 200 and row[4] == old_digest]
    assert new, "updated digest never received"
    assert all(row[4] in (old_digest, new_digest) for row in post if row[2] == 200)
    assert client.confirmed(new_digest), "runtime digest did not converge"
    first, last = min(new), max(old, default=0)
    errors = sum(row[2] != 200 for row in post)
    return first, last, errors, answered, result


def main():
    gateway, api, ca, old, new = sys.argv[1:]
    client = Client(gateway, api, ca)
    client.apply(old)
    deadline = time.monotonic() + 90
    expected = old.rsplit("@", 1)[1]
    observed = set()
    while len(observed) < 2:
        assert time.monotonic() < deadline, "both starting backends must respond"
        _, _, status, backend, body = client.get()
        if status == 200 and body == expected and backend:
            observed.add(backend)
        time.sleep(.1)
    first_times, last_times = [], []
    with open("/tmp/perf019.csv", "w") as file, ThreadPoolExecutor(max_workers=16) as pool:
        writer = csv.writer(file)
        writer.writerow(("repeat", "sent_relative_s", "received_relative_s", "status", "backend", "digest"))
        for repetition in range(8):
            first, last, errors, answered, trace = trial(client, pool, old, new)
            for sent, received, status, backend, digest in trace:
                writer.writerow((repetition, sent - answered, received - answered, status, backend, digest))
            file.flush()
            print(f"PERF-019 run={repetition} first_new_s={first:.6f} last_old_s={last:.6f} "
                  f"responses={len(trace)} errors={errors}", flush=True)
            if repetition:
                first_times.append(first)
                last_times.append(last)
            old, new = new, old
    for metric, samples, p50, cap in (("first_new", first_times, 6, 10), ("last_old", last_times, 20, 30)):
        middle = statistics.median(samples)
        print(f"PERF-019 metric={metric} n={len(samples)} min_s={min(samples):.6f} median_s={middle:.6f} "
              f"max_s={max(samples):.6f} absolute_pass={middle <= p50 and max(samples) <= cap}")


if __name__ == "__main__":
    main()
