#!/usr/bin/env python3
"""Replay stock daemon concurrency cases on three named machine containers."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import http.client
import json
import math
from pathlib import Path
import ssl
import subprocess
import threading
import time
import uuid


@dataclass(frozen=True)
class Reply:
    status: int
    headers: dict
    body: dict
    elapsed_ms: float

    def require(self, *statuses):
        assert self.status in statuses, (self.status, self.body)
        return self.body

    def error(self, code, status):
        assert self.status == status and self.body.get("error", {}).get("code") == code, (
            self.status, self.body
        )


class Fixture:
    def __init__(self, args):
        self.prefix = args.prefix
        self.hosts = args.hosts
        self.bearer = args.admin_file.read_text().strip()
        self.tls = ssl.create_default_context(cafile=args.ca)
        self.image = args.image
        self.alt_image = args.alt_image
        self.name = f"review-{args.row.lower()}-{uuid.uuid4().hex[:6]}"

    def request(self, node, method, path, body=None, etag=None, barrier=None, timeout=8,
                idempotency_key=None):
        host = self.hosts[node - 1]
        headers = {"Authorization": f"Bearer {self.bearer}"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        if method != "GET":
            headers["Idempotency-Key"] = idempotency_key or uuid.uuid4().hex
        if etag is not None:
            headers["If-Match"] = etag
        client = http.client.HTTPSConnection(host, port=7400, context=self.tls, timeout=timeout)
        try:
            client.connect()
            if barrier:
                barrier.wait(timeout=10)
            start = time.monotonic_ns()
            client.request(method, path, body=data, headers=headers)
            response = client.getresponse()
            payload = response.read()
            reply = Reply(
                response.status,
                {k.lower(): v for k, v in response.getheaders()},
                json.loads(payload) if payload else {},
                (time.monotonic_ns() - start) / 1e6,
            )
            return (start, reply) if barrier else reply
        finally:
            client.close()

    def race(self, pool, requests):
        barrier = threading.Barrier(len(requests))
        pending = [pool.submit(self.request, *request, barrier=barrier) for request in requests]
        results = [task.result() for task in pending]
        stamp = [start for start, _ in results]
        return (max(stamp) - min(stamp)) / 1e6, [reply for _, reply in results]

    def cli(self, node, *args):
        output = subprocess.run(
            ["docker", "exec", f"{self.prefix}-m{node}", *args],
            timeout=10,
            capture_output=True,
            check=True,
            text=True,
        )
        return output.stdout.strip()

    def disposable_app(self):
        self.request(1, "POST", "/v1/apps", {"name": self.name}).require(200, 201)
        return f"/v1/apps/{self.name}/pods"

    def pod(self, name, image, marker, replicas):
        return {
            "name": name, "image": image, "env": {"FIXTURE_MARKER": marker}, "replicas": replicas,
            "resources": {"cpu": 0.02, "memory": "32Mi"},
            "lifecycle": {"grace_period": "1s"},
        }

    def converge(self, nodes, path, predicate, bounds=5):
        deadline = time.monotonic() + bounds
        latest = {}
        while time.monotonic() < deadline:
            latest = {node: self.request(node, "GET", path) for node in nodes}
            if all(predicate(response) for response in latest.values()):
                return latest
            time.sleep(0.08)
        raise AssertionError((path, latest))

    def live_containers(self):
        result = {}
        for node in range(1, 4):
            output = self.cli(
                node, "docker", "ps", "--filter", "label=nca.alloc",
                "--format", '{{.ID}} {{.Label "nca.alloc"}}',
            )
            for line in output.splitlines():
                container, key = line.split(" ", 1)
                if key.startswith(f"{self.name}/"):
                    image = self.cli(node, "docker", "inspect", "--format", "{{.Image}}", container)
                    result.setdefault(key, []).append((node, image))
        return result


def emit(**data):
    print(json.dumps(data, sort_keys=True), flush=True)


def percentile99(data):
    return sorted(data)[math.ceil(len(data) * .99) - 1] if len(data) >= 100 else None


def conditional_pod(fixture):
    collection = fixture.disposable_app()
    path = f"{collection}/candidate"
    initial = fixture.pod("candidate", fixture.image, "initial", 0)
    fixture.request(1, "POST", collection, initial).require(200, 201)
    current = fixture.request(1, "GET", path)
    current.require(200)
    timings = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        for round_number in range(200):
            started = time.monotonic_ns()
            etag = current.headers["etag"]
            readers = fixture.converge((1, 2, 3), path, lambda r: r.headers.get("etag") == etag)
            nodes = (1, 2, 3, 1 + round_number % 3)
            values = [f"round-{round_number}-{client}" for client in range(4)]
            span, replies = fixture.race(pool, [
                (node, "PUT", path, {**initial, "env": {"FIXTURE_MARKER": val}}, readers[node].headers["etag"])
                for node, val in zip(nodes, values)
            ])
            winners = [client for client, reply in enumerate(replies) if 200 <= reply.status < 300]
            assert len(winners) == 1, (round_number, [reply.status for reply in replies])
            for client, reply in enumerate(replies):
                if client != winners[0]:
                    reply.error("conflict", 409)
            current = fixture.request(1, "GET", path)
            resource = current.require(200)
            assert int(current.headers["etag"].strip('"')) == int(etag.strip('"')) + 1, (
                round_number, etag, current.headers.get("etag")
            )
            assert resource["spec"]["env"]["FIXTURE_MARKER"] == values[winners[0]], resource
            timings.extend(r.elapsed_ms for r in replies)
            emit(round=round_number, ingress=nodes, winner=winners[0], release_span_ms=span,
                 statuses=[r.status for r in replies], version=resource["version"],
                 request_ms=[r.elapsed_ms for r in replies], round_ms=(time.monotonic_ns() - started) / 1e6)
    emit(result="pass", rounds=200, request_samples=len(timings), empirical_request_p99_ms=percentile99(timings))


def competing_creates(fixture):
    collection = fixture.disposable_app()
    refs = (fixture.image, fixture.alt_image)
    image_ids = {
        image: fixture.cli(1, "docker", "image", "inspect", "--format", "{{.Id}}", image)
        for image in refs
    }
    timings = []
    desired = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        for round_number in range(50):
            name = f"candidate-{round_number:02}"
            pods = [fixture.pod(name, refs[i % 2], f"client-{i}", 1) for i in range(4)]
            nodes = (1, 2, 3, 1 + round_number % 3)
            span, replies = fixture.race(pool, [
                (node, "POST", collection, body, None) for node, body in zip(nodes, pods)
            ])
            winners = [client for client, reply in enumerate(replies) if 200 <= reply.status < 300]
            assert len(winners) == 1, (round_number, [reply.status for reply in replies])
            winner = pods[winners[0]]
            for client, reply in enumerate(replies):
                if client != winners[0]:
                    reply.error("conflict", 409)
            resource = fixture.request(1, "GET", f"{collection}/{name}").require(200)
            for key, value in winner.items():
                observed = resource["spec"][key]
                if isinstance(value, dict):
                    observed = {field: observed[field] for field in value}
                assert observed == value, (round_number, key, observed, value)
            desired[f"{fixture.name}/{name}/0"] = image_ids[winner["image"]]
            timings.extend(r.elapsed_ms for r in replies)
            emit(round=round_number, ingress=nodes, winner=winners[0], release_span_ms=span,
                 statuses=[r.status for r in replies], image=winner["image"], request_ms=[r.elapsed_ms for r in replies])

    deadline = time.monotonic() + 135
    observed = {}
    while time.monotonic() < deadline:
        observed = fixture.live_containers()
        for key, containers in observed.items():
            assert len(containers) == 1 and containers[0][1] == desired.get(key), (key, containers, desired.get(key))
        if len(observed) == len(desired):
            break
        time.sleep(1)
    emit(expected=desired, running=observed)
    assert set(desired) == set(observed), sorted(desired.keys() - observed.keys())
    emit(result="pass", rounds=50, request_samples=len(timings), empirical_request_p99_ms=percentile99(timings))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("row", choices=["CON-004", "CON-005"])
    parser.add_argument("--prefix", required=True)
    parser.add_argument("--hosts", nargs=3, required=True)
    parser.add_argument("--ca", type=Path, required=True)
    parser.add_argument("--admin-file", type=Path, required=True)
    parser.add_argument("--image", required=True)
    parser.add_argument("--alt-image")
    args = parser.parse_args()
    if args.row == "CON-005" and not args.alt_image:
        parser.error("CON-005 needs --alt-image")
    fixture = Fixture(args)
    started = time.monotonic_ns()
    emit(row=args.row, app=fixture.name, hosts=fixture.hosts)
    try:
        cluster = [fixture.request(node, "GET", "/v1/status").require(200) for node in (1, 2, 3)]
        assert len({status["id"] for status in cluster}) == 1 and all(len(s["voters"]) == 3 for s in cluster), cluster
        test = {"CON-004": conditional_pod, "CON-005": competing_creates}[args.row]
        test(fixture)
    finally:
        try:
            fixture.request(1, "DELETE", f"/v1/apps/{fixture.name}").require(200, 204, 404)
        finally:
            emit(total_elapsed_ms=(time.monotonic_ns() - started) / 1e6)


if __name__ == "__main__":
    main()
