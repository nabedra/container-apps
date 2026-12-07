"""Persistent, open-loop HTTPS benchmark for the three-voter admin API."""

import asyncio
import json
import os
import ssl
import sys
from functools import partial
from itertools import count

from bench import pct


RATE = 20
PORT = 7400
TOKEN = os.environ.get("NCA_PERF_ADMIN")
TRACE_IDS = count(1)
APP = "/v1/apps/perf-probe"
BLUEPRINT = "/v1/blueprint"
STATUS = "/v1/status"


def spec(marker):
    return {
        "apps": [{
            "name": "perf-probe",
            "pods": [{
                "name": "idle", "image": "busybox:stable", "replicas": 0,
                "env": {"FIXTURE_MARK": marker},
            }],
        }],
    }


def request(host, method, route, body, port, token, trace=None):
    payload = b"" if body is None else json.dumps(body, separators=(",", ":")).encode()
    header = (
        f"{method} {route} HTTP/1.1\r\nHost: {host}:{port}\r\n"
        + (f"Authorization: Bearer {token}\r\n" if token else "")
        + (f"x-nca-admin-probe: {trace}\r\n" if trace is not None else "")
        + "Accept: application/json\r\n"
        f"Content-Type: application/json\r\nContent-Length: {len(payload)}\r\n\r\n"
    )
    return header.encode() + payload


async def response(reader):
    raw = await reader.readuntil(b"\r\n\r\n")
    start, *headers = raw[:-4].split(b"\r\n")
    code = int(start.split()[1])
    fields = dict(line.lower().split(b":", 1) for line in headers if b":" in line)
    if fields.get(b"transfer-encoding", b"").strip() == b"chunked":
        chunks = []
        while True:
            length = int((await reader.readline()).split(b";", 1)[0].strip(), 16)
            if not length:
                while True:
                    trailer = await reader.readline()
                    if trailer == b"\r\n":
                        break
                    if not trailer:
                        raise EOFError("connection closed before the end of the last chunk")
                break
            chunks.append(await reader.readexactly(length))
            assert await reader.readexactly(2) == b"\r\n"
        body = b"".join(chunks)
    else:
        body = await reader.readexactly(int(fields.get(b"content-length", b"0")))
    return code, json.loads(body)


async def single(context, host, method, path, body=None, *, port=PORT, token=TOKEN):
    reader, writer = await asyncio.open_connection(host, port, ssl=context)
    try:
        writer.write(request(host, method, path, body, port, token))
        await writer.drain()
        code, result = await asyncio.wait_for(response(reader), 8)
        assert 200 <= code < 300, f"{method} {path}: HTTP {code}"
        return result
    finally:
        writer.close()
        await writer.wait_closed()


async def transfer(context, host, method, path, bodies, *, port=PORT, token=TOKEN):
    reader, writer = await asyncio.open_connection(host, port, ssl=context)
    queue = asyncio.Queue()
    loop = asyncio.get_running_loop()
    start = loop.time()

    async def send():
        for index, body in enumerate(bodies):
            scheduled = start + index / RATE
            await asyncio.sleep(max(0, scheduled - loop.time()))
            sent_at = loop.time()
            trace = next(TRACE_IDS) if token and method == "PUT" else None
            writer.write(request(host, method, path, body, port, token, trace))
            await writer.drain()
            queue.put_nowait((scheduled, sent_at, trace))

    async def read():
        rows = []
        for _ in bodies:
            scheduled, sent_at, trace = await queue.get()
            code, result = await response(reader)
            elapsed = loop.time() - sent_at
            rows.append((code, result, elapsed, sent_at - scheduled))
            if trace is not None:
                print(f"PERF-008 trace id={trace} host={host} elapsed_us={elapsed * 1e6:.0f} status={code}")
        return rows

    try:
        _, rows = await asyncio.wait_for(asyncio.gather(send(), read()), len(bodies) / RATE + 15)
        return rows
    finally:
        writer.close()
        await writer.wait_closed()


async def find_voters(context, machines):
    status = await single(context, machines[0], "GET", STATUS)
    result = await single(context, machines[0], "GET", "/v1/machines")
    addresses = {
        item["id"]: item["info"]["advertise"].rsplit(":", 1)[0]
        for item in result["items"]
    }
    found = {addresses[identifier] for identifier in status["voters"]}
    assert found == set(machines), f"expected three voters, received {len(found)}"
    leader = addresses[status["leader"]]
    return leader, next(machine for machine in machines if machine != leader), status["leader"]


async def nca_main(filename, *machines):
    assert TOKEN, "the nca comparator requires its own generated administrator credential"
    ctx = ssl.create_default_context(cafile=filename)
    leader, follower, identity = await find_voters(ctx, machines)
    print(f"PERF-008 leader={leader} follower={follower} request_rate={RATE} tls_verify=true")
    failures = []
    initial = await single(ctx, leader, "PUT", BLUEPRINT, spec("created"))
    revision = initial["revision"]
    for role, host in [("leader", leader), ("follower", follower)]:
        for label, method, route, count, warmup in (
            ("status", "GET", STATUS, 1000, 100),
            ("app", "GET", APP, 1000, 100),
            ("changing", "PUT", BLUEPRINT, 600, 100),
            ("identical", "PUT", BLUEPRINT, 200, 20),
        ):
            expected = revision
            if label == "changing":
                bodies = [spec(f"{role}-{i % 2}") for i in range(count + warmup)]
            elif label == "identical":
                bodies = [spec(f"{role}-1")] * (count + warmup)
            else:
                bodies = [None] * (count + warmup)
            rows = await transfer(ctx, host, method, route, bodies)
            for idx, (status_code, value, elapsed, jitter) in enumerate(rows):
                if label == "status" and value.get("leader") != identity:
                    failures.append(f"{role}: leadership moved")
                if label == "app" and value.get("name") != "perf-probe":
                    failures.append(f"{role}: requested resource missing")
                if not 200 <= status_code < 300:
                    failures.append(f"{role} {label}: HTTP {status_code}")
                if label == "changing":
                    expected += 1
                    if value.get("revision") != expected:
                        failures.append(f"{role}: changing write revision mismatch")
                if label == "identical" and value.get("revision") != expected:
                    failures.append(f"{role}: identical write unexpectedly advanced revision")
                if idx >= warmup:
                    print(
                        f"PERF-008 sample role={role} kind={label} status={status_code} "
                        f"elapsed_ms={elapsed * 1000:.3f} admission_ms={jitter * 1000:.3f}"
                    )
            revision = expected
            samples = [elapsed * 1000 for _, _, elapsed, _ in rows[warmup:]]
            p50, p99 = pct(samples, .50), pct(samples, .99)
            admission_max_ms = max(jitter * 1000 for _, _, _, jitter in rows[warmup:])
            print(
                f"PERF-008 product=nca role={role} kind={label} n={count} p50_ms={p50:.3f} p99_ms={p99:.3f} "
                f"admission_max_ms={admission_max_ms:.3f}"
            )
            if admission_max_ms >= 1000 / RATE:
                failures.append(f"{role} {label}: open-loop admission exceeded one request interval")
            changed = await single(ctx, host, "GET", STATUS)
            if changed["leader"] != identity:
                failures.append(f"{role} {label}: leader changed before the final role check")
            if label != "identical":
                p99_bound = (25 if role == "leader" else 35) if label == "changing" else (3 if role == "leader" else 5)
                p50_bound = 10 if label == "changing" else 1
                if p99 > p99_bound or (role == "leader" and p50 > p50_bound):
                    failures.append(f"{role} {label}: latency bound exceeded")
    if failures:
        raise SystemExit("PERF-008 nca observations failed: " + "; ".join(sorted(set(failures))))
    print("PERF-008 nca absolute latency observations meet their bounds")


def config_map(marker):
    return {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": "perf-probe", "namespace": "default"},
        "data": {"fixture": marker},
    }


async def k3s_main(ca, cert, key, leader, follower):
    context = ssl.create_default_context(cafile=ca)
    context.load_cert_chain(cert, key)
    call = partial(single, context, port=6443, token=None)
    run = partial(transfer, context, port=6443, token=None)
    collection = "/api/v1/namespaces/default/configmaps"
    route = collection + "/perf-probe"
    initial = await call(leader, "POST", collection, config_map("initial"))
    revision = int(initial["metadata"]["resourceVersion"])
    failures = []
    for role, host in [("leader", leader), ("follower", follower)]:
        for label, method, count in [("read", "GET", 1000), ("changing", "PUT", 600)]:
            bodies = (
                [None] * (count + 100) if method == "GET"
                else [config_map(f"{role}-{i % 2}") for i in range(count + 100)]
            )
            rows = await run(host, method, route, bodies)
            for idx, (status_code, value, elapsed, jitter) in enumerate(rows):
                if not 200 <= status_code < 300 or "resourceVersion" not in value.get("metadata", {}):
                    failures.append(f"{role} {label}: HTTP {status_code} or invalid response")
                    continue
                if method == "PUT":
                    next_revision = int(value["metadata"]["resourceVersion"])
                    if next_revision <= revision or value.get("data") != bodies[idx]["data"]:
                        failures.append(f"{role}: ConfigMap update did not persist a fresh version")
                    revision = next_revision
                if idx >= 100:
                    print(
                        f"PERF-008 sample product=k3s role={role} kind={label} status={status_code} "
                        f"elapsed_ms={elapsed * 1000:.3f} admission_ms={jitter * 1000:.3f}"
                    )
            samples = [elapsed * 1000 for _, _, elapsed, _ in rows[100:]]
            lag = max(jitter * 1000 for _, _, _, jitter in rows[100:])
            print(
                f"PERF-008 product=k3s role={role} kind={label} n={count} "
                f"p50_ms={pct(samples, .50):.3f} p99_ms={pct(samples, .99):.3f} "
                f"admission_max_ms={lag:.3f}"
            )
            if lag >= 1000 / RATE:
                failures.append(f"{role} {label}: open-loop admission exceeded one request interval")
    if failures:
        raise SystemExit("PERF-008 k3s observations failed: " + "; ".join(sorted(set(failures))))


def compare(nca, k3s):
    def series(path):
        samples = {}
        with open(path, encoding="utf-8") as file:
            for line in file:
                if not line.startswith("PERF-008 product="):
                    continue
                row = dict(part.split("=", 1) for part in line.split()[1:])
                samples[(row["role"], row["kind"])] = float(row["p99_ms"])
        return samples

    nca_series, k3s_series = series(nca), series(k3s)
    failures = []
    for role in ("leader", "follower"):
        for kind in ("status", "app", "changing"):
            comparison = kind if kind == "changing" else "read"
            ratio = nca_series[role, kind] / k3s_series[role, comparison]
            print(f"PERF-008 role={role} kind={kind} p99_nca_over_k3s={ratio:.5f}")
            if ratio > 1:
                failures.append(f"{role} {kind}")
    if failures:
        raise SystemExit("PERF-008 k3s ratio exceeded for " + ", ".join(failures))


if __name__ == "__main__":
    if sys.argv[1] == "k3s":
        asyncio.run(k3s_main(*sys.argv[2:]))
    elif sys.argv[1] == "compare":
        compare(*sys.argv[2:])
    else:
        asyncio.run(nca_main(*sys.argv[1:]))
