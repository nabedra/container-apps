"""PERF-022 sender and receiver on an isolated shared-clock Docker fleet."""

import http.client
import json
import os
import ssl
import sys
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Lock

from bench import pct


COUNT = 300
WARMUP = 20
INTERVAL = .5
DATA = {"immediate": [], "delayed": []}
LOCK = Lock()


class Receiver(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_json(self, status, value):
        data = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/clock":
            self.send_json(200, {"wall_ns": time.time_ns()})
            return
        mode = self.path.removeprefix("/timings/")
        if mode not in DATA:
            self.send_json(404, {})
            return
        with LOCK:
            samples = DATA[mode].copy()
        self.send_json(200, samples)

    def do_POST(self):
        mode = self.path.removeprefix("/deliver/")
        if mode not in DATA:
            self.send_json(404, {})
            return
        events = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        received = time.time_ns()
        if not events or any(event["type"] != "blueprint.applied" for event in events):
            self.send_json(400, {})
            return
        if mode == "delayed":
            time.sleep(2.0)
        self.send_json(200, {})
        answered = time.time_ns()
        with LOCK:
            DATA[mode].extend(
                (event["cursor"], event["data"]["revision"], event["ts"], received, answered)
                for event in events
            )


class Driver:
    def __init__(self, admin, receiver):
        self.admin = admin
        self.receiver = receiver
        self.headers = {
            "Authorization": "Bearer " + os.environ["NCA_PERF_ADMIN"],
            "Content-Type": "application/json",
        }

    def request(self, method, path, value=None):
        body = json.dumps(value) if value is not None else None
        self.admin.request(method, path, body=body, headers=self.headers)
        response = self.admin.getresponse()
        data = response.read()
        if response.status >= 400:
            raise RuntimeError(f"{method} {path}: HTTP {response.status}")
        return json.loads(data)

    def report(self, path):
        with closing(http.client.HTTPConnection(self.receiver, timeout=3)) as connection:
            connection.request("GET", path)
            response = connection.getresponse()
            assert response.status == 200
            return json.loads(response.read())

    def apply(self, count, previous):
        started = time.monotonic()
        revisions = []
        for i in range(count):
            time.sleep(max(0, started + INTERVAL * i - time.monotonic()))
            sent_at = time.monotonic() - started
            revision = self.request(
                "PUT", "/v1/blueprint",
                {"apps": [{"name": "perf022", "pods": [{
                    "name": "idle", "image": "busybox:stable", "replicas": 0,
                    "env": {"FIXTURE_MARK": str(i % 2)},
                }]}]},
            )["revision"]
            if previous is not None:
                assert revision == previous + 1
            previous = revision
            revisions.append((revision, sent_at))
        return revisions

    def wait_deliveries(self, mode, count, timeout):
        deadline = time.monotonic() + timeout
        observed = []
        while time.monotonic() < deadline:
            observed = self.report("/timings/" + mode)
            if len(observed) >= count:
                return observed
            time.sleep(1.0)
        raise RuntimeError(f"{mode}: expected {count} deliveries, got {len(observed)}")


def measure(driver, mode):
    name = "perf022-" + mode
    driver.request(
        "POST", "/v1/webhooks",
        {"name": name, "url": f"http://{driver.receiver}/deliver/{mode}", "events": ["blueprint.applied"]},
    )
    try:
        before = time.time_ns()
        clock = driver.report("/clock")["wall_ns"]
        assert before <= clock <= time.time_ns(), "receiver and client clocks are not aligned"
        warmup = driver.apply(WARMUP, None)
        driver.wait_deliveries(mode, WARMUP, 80)
        attempts = driver.apply(COUNT, warmup[-1][0])
        deadline = 750 if mode == "delayed" else 60
        rows = driver.wait_deliveries(mode, WARMUP + COUNT, deadline)[WARMUP:]
        assert len(rows) == COUNT
        assert 149.4 <= attempts[-1][1] <= 150.0, f"send timing: {attempts[-1][1]}"
        cursors = [cursor for cursor, *_ in rows]
        assert cursors == list(range(cursors[0], cursors[0] + COUNT))
        assert [revision for _, revision, *_ in rows] == [revision for revision, _ in attempts]
        arrivals = []
        for (cursor, revision, committed_ms, received, answered), (_, sent_at) in zip(rows, attempts, strict=True):
            delay_ms = received / 1_000_000 - committed_ms
            response_delay_ms = (answered - received) / 1_000_000
            assert delay_ms >= 0
            arrivals.append(delay_ms)
            print(
                f"PERF-022 mode={mode} cursor={cursor} revision={revision} "
                f"sent_at_s={sent_at:.6f} arrival_ms={delay_ms:.3f} receiver_ms={response_delay_ms:.3f} status=200"
            )
        p50, p99 = pct(arrivals, .50), pct(arrivals, .99)
        print(
            f"PERF-022 mode={mode} n={len(rows)} p50_ms={p50:.3f} p99_ms={p99:.3f} "
            f"min_ms={min(arrivals):.3f} max_ms={max(arrivals):.3f} consecutive=true",
            flush=True,
        )
        if mode == "immediate":
            return p50 <= 750 and p99 <= 1500
        return p50 >= 2000
    finally:
        driver.request("DELETE", "/v1/webhooks/" + name)


def main():
    mode, *args = sys.argv[1:]
    if mode == "receiver":
        ThreadingHTTPServer(("0.0.0.0", int(args[0])), Receiver).serve_forever()
    elif mode == "client":
        machine, ca, receiver = args
        context = ssl.create_default_context(cafile=ca)
        with closing(http.client.HTTPSConnection(machine, 7400, context=context, timeout=8)) as admin:
            driver = Driver(admin, receiver)
            immediate = measure(driver, "immediate")
            delayed = measure(driver, "delayed")
        assert immediate, "PERF-022 immediate receiver latency exceeded a bound"
        assert delayed, "PERF-022 2 s receiver delay did not cross the p50 threshold"
    else:
        raise SystemExit("use receiver PORT or client MACHINE CA RECEIVER")


if __name__ == "__main__":
    main()
