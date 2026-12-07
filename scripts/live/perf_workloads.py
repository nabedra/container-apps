"""Live cached start, scale and rolling-update workloads on the shared Docker fixture."""

import http.client
import json
import os
import queue
import ssl
import subprocess
import sys
import threading
import time
from contextlib import closing
from pathlib import Path

from bench import pct


IMAGES = tuple(os.environ.get("NCA_PERF_WORKLOAD_IMAGES", "nginx:stable-alpine nginx:mainline-alpine").split())
READY = ("Ready", "Running")
PORT = 7400


class Daemon:
    def __init__(self, host, ca, event_types="pod.ready", trace=None):
        self.host = host
        self.context = ssl.create_default_context(cafile=ca)
        self.token = os.environ["NCA_PERF_ADMIN"]
        self.headers = {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"}
        self.conn = http.client.HTTPSConnection(host, PORT, context=self.context, timeout=7)
        self.events = queue.Queue()
        self.closing = threading.Event()
        self.connected = threading.Event()
        self.trace = trace
        if event_types:
            self.watcher = threading.Thread(target=self.read_events, args=(event_types,), daemon=True)
            self.watcher.start()
            assert self.connected.wait(8), "event watch request was not accepted"

    def close(self):
        self.closing.set()
        self.conn.close()

    def request(self, method, route, body=None):
        payload = json.dumps(body) if body is not None else None
        self.conn.request(method, route, body=payload, headers=self.headers)
        reply = self.conn.getresponse()
        data = reply.read()
        if not 200 <= reply.status < 300:
            raise RuntimeError(f"{method} {route}: status={reply.status}")
        return json.loads(data)

    def read_events(self, event_types):
        try:
            with closing(http.client.HTTPSConnection(self.host, PORT, context=self.context, timeout=25)) as conn:
                conn.request("GET", "/v1/events?follow=1&cursor=0&types=" + event_types, headers=self.headers)
                response = conn.getresponse()
                if response.status != 200:
                    raise RuntimeError(f"event watch: HTTP {response.status}")
                self.connected.set()
                while not self.closing.is_set():
                    line = response.readline()
                    received_at = time.monotonic()
                    if not line:
                        raise RuntimeError("event watch ended")
                    if line.strip():
                        event = json.loads(line)
                        if self.trace:
                            self.trace.write(json.dumps({"watch_real_ns": time.time_ns(),
                                                          "watch_mono_s": received_at, **event}) + "\n")
                        self.events.put((received_at, event))
        except Exception as error:
            self.events.put(error)

    @staticmethod
    def path(name):
        return f"/v1/apps/{name}/pods/web"

    def instances(self, name):
        return self.request("GET", self.path(name) + "/instances")["items"]

    def apply(self, name, replicas, image, readiness, distinct=False, command=None):
        pod = {"name": "web", "image": image, "replicas": replicas}
        if command:
            pod["command"] = command
        if readiness:
            pod.update({
                "ports": [80],
                "resources": {"cpu": .05, "memory": "32Mi"},
                "readiness": {"type": "http", "path": "/", "port": 80, "interval": "1s"},
            })
        self.request("PUT", "/v1/blueprint", {
            "apps": [{"name": name, "placement": {"strategy": "spread", "distinct_machines": distinct},
                      "pods": [pod]}],
        })
        return time.monotonic()

    def scale(self, name, replicas):
        subprocess.run(["docker", "exec", f"{os.environ['LIVE_PREFIX']}-m1", "nca", "--json",
                        "pod", "scale", f"{name}/web", "--replicas", str(replicas)],
                       capture_output=True, check=True, timeout=30)
        return time.monotonic()

    def delete(self, name):
        self.request("DELETE", f"/v1/apps/{name}")

    def runtime(self, name):
        containers = {}
        for machine in ("m1", "m2", "m3"):
            result = subprocess.run(
                ["docker", "exec", f"{os.environ['LIVE_PREFIX']}-{machine}", "docker", "ps", "-a",
                 "--filter", "label=nca.alloc", "--format", '{{.ID}} {{.Label "nca.alloc"}}'],
                text=True, capture_output=True, check=True, timeout=5,
            )
            for line in result.stdout.splitlines():
                identifier, workload = line.split()
                if workload.startswith(name + "/web/"):
                    containers[identifier] = (machine, workload)
        return containers

    def cached(self, *images):
        for machine in ("m1", "m2", "m3"):
            subprocess.run(["docker", "exec", f"{os.environ['LIVE_PREFIX']}-{machine}", "docker",
                            "image", "inspect", *images], check=True, capture_output=True, timeout=5)

    def scale_capacity(self):
        rows = self.request("GET", "/v1/machines")["items"]
        assert len(rows) == 3 and all(
            row["joined"] and row["reachable"] and row["available"]["cpu_milli"] >= 25 * 50
            and row["available"]["memory_bytes"] >= 25 * 32 * 1024 * 1024 for row in rows
        )

    def wait_ready(self, name, n, sent_at, response_at, generation=None, skip_ordinal_zero=False):
        observed = {}
        until = time.monotonic() + 120
        while len(observed) < n and time.monotonic() < until:
            try:
                event = self.events.get(timeout=1)
            except queue.Empty:
                continue
            if isinstance(event, Exception):
                raise event
            received_at, payload = event
            data = payload.get("data") or {}
            identity = data.get("instance", "")
            if (payload.get("type") != "pod.ready" or not identity.startswith(name + "/web/")
                    or received_at < sent_at):
                continue
            if generation is not None and data.get("generation") != generation:
                continue
            if skip_ordinal_zero and identity.endswith("/0"):
                continue
            observed.setdefault(identity, received_at)
        assert len(observed) == n, f"{name}: expected {n} Ready events, got {len(observed)}"
        # A Ready already delivered before the mutation's answer has zero remaining wait.
        return sorted(max(0, arrival - response_at) for arrival in observed.values())


def wait_for(predicate, label, timeout=90):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        value = predicate()
        if value:
            return value
        time.sleep(.25)
    raise RuntimeError(f"did not observe {label}")


def ready(driver, name, count):
    instances = driver.instances(name)
    if len(instances) == count and all(instance["status"] in READY for instance in instances):
        return instances


def cached_starts(driver):
    samples = []
    for run in range(75):
        name = f"cached-{run}"
        assert not driver.runtime(name)
        driver.cached(IMAGES[0])
        sent = time.monotonic()
        answered = driver.apply(name, 3, IMAGES[0], False)
        latencies = driver.wait_ready(name, 3, sent, answered)
        if run >= 5:
            samples.extend(latencies)
            for elapsed in latencies:
                print(f"PERF-011 run={run - 5} ready_s={elapsed:.6f}", flush=True)
        driver.delete(name)
        wait_for(lambda: not driver.runtime(name), f"{name} deleted")
    assert len(samples) == 210
    print("PERF-011 product=nca warmup_repetitions=5 tested_repetitions=70 final_fixture=removed", flush=True)
    p50, p99 = pct(samples, .50), pct(samples, .99)
    print(f"PERF-011 n={len(samples)} p50_s={p50:.6f} p99_s={p99:.6f} min_s={min(samples):.6f} max_s={max(samples):.6f}")
    assert p50 <= 2 and p99 <= 5, "PERF-011 nca absolute bound"


def scale(driver):
    name = "scale-perf"
    driver.apply(name, 1, IMAGES[0], True)
    results = []
    for run in range(8):
        wait_for(lambda: ready(driver, name, 1) and len(driver.runtime(name)) == 1, "one Ready replica")
        driver.cached(IMAGES[0])
        driver.scale_capacity()
        before_ns = time.time_ns()
        sent = time.monotonic()
        answered = driver.scale(name, 50)
        answer_ns = time.time_ns()
        elapsed = driver.wait_ready(name, 49, sent, answered, skip_ordinal_zero=True)[-1]
        assert ready(driver, name, 50)
        if run:
            results.append(elapsed)
            print(f"PERF-012 run={run} sent_ns={before_ns} answer_ns={answer_ns} "
                  f"fiftieth_ready_s={elapsed:.6f}", flush=True)
        driver.scale(name, 1)
    wait_for(lambda: ready(driver, name, 1) and len(driver.runtime(name)) == 1,
             "last scale returned to one Ready replica")
    print("PERF-012 product=nca final_boundary=one_ready", flush=True)
    driver.delete(name)
    median = pct(results, .50)
    print(f"PERF-012 n={len(results)} median_s={median:.6f} min_s={min(results):.6f} max_s={max(results):.6f}")
    assert median <= 20 and max(results) <= 30, "PERF-012 nca absolute bound"


def rollout(driver):
    name = "rollout-perf"
    driver.apply(name, 6, IMAGES[0], True)
    results = []
    for run in range(8):
        previous = wait_for(lambda: ready(driver, name, 6), "six previous Ready replicas")
        driver.cached(*IMAGES)
        generation = previous[0]["generation"]
        assert all(instance["generation"] == generation for instance in previous)
        old_ids = set(driver.runtime(name))
        assert len(old_ids) == 6
        before_ns = time.time_ns()
        sent = time.monotonic()
        answered = driver.apply(name, 6, IMAGES[(run + 1) % 2], True)
        answer_ns = time.time_ns()
        driver.wait_ready(name, 6, sent, answered, generation + 1)

        def completed_rollout():
            runtime = driver.runtime(name)
            if len(runtime) != 6 or set(runtime) & old_ids:
                return None
            current = ready(driver, name, 6)
            if current and all(instance["generation"] == generation + 1 for instance in current):
                return current

        final = wait_for(completed_rollout, "six current Ready replicas and all old runtimes gone")
        elapsed = time.monotonic() - answered
        assert all(instance["image_digest"] != previous[0]["image_digest"] for instance in final)
        if run:
            results.append(elapsed)
            print(f"PERF-014 run={run} generation={generation + 1} sent_ns={before_ns} "
                  f"answer_ns={answer_ns} old_generation_gone_s={elapsed:.6f}", flush=True)
    driver.delete(name)
    median = pct(results, .50)
    print(f"PERF-014 n={len(results)} median_s={median:.6f} min_s={min(results):.6f} max_s={max(results):.6f}")
    assert median <= 30 and max(results) <= 45, "PERF-014 nca absolute bound"


def main():
    workload, host, ca = sys.argv[1:]
    actions = {"startup": cached_starts, "scale": scale, "rollout": rollout, "prepare": prewarm}
    trace = None
    if workload in ("scale", "rollout") and os.environ.get("PERF_ARTIFACTS"):
        trace = (Path(os.environ["PERF_ARTIFACTS"]) / f"{workload}-committed.ndjson").open("w", buffering=1)
    driver = Daemon(host, ca, "pod.scheduled,pod.started,pod.ready" if trace else "pod.ready", trace)
    try:
        actions[workload](driver)
    finally:
        driver.close()
        if trace:
            trace.close()


def prewarm(driver):
    for i, image in enumerate(IMAGES):
        name = f"warm-cache-{i}"
        sent = time.monotonic()
        answered = driver.apply(name, 3, image, False, distinct=True)
        driver.wait_ready(name, 3, sent, answered)
        assert {loc for loc, _ in driver.runtime(name).values()} == {"m1", "m2", "m3"}
        driver.delete(name)
        wait_for(lambda: not driver.runtime(name), "warm-cache containers removed")


if __name__ == "__main__":
    main()
