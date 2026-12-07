#!/usr/bin/env python3
"""Use real containers and normal application traffic to check daemon networking."""

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import http.client
import ipaddress
import json
import os
from pathlib import Path
import socket
import ssl
import subprocess
from threading import Event
import time

from concurrency_live import Fixture, emit
from echo_server import read_ws_frame, write_ws_frame
from workload_live import wait


CLIENT = Path(__file__).with_name("echo_client.py").read_text()


class ObservationFailure(AssertionError):
    """The test reached its required placement but its traffic did not match."""


def verify(condition, detail):
    if not condition:
        raise ObservationFailure(detail)


class Network(Fixture):
    def __init__(self, args):
        super().__init__(args)
        self.row = args.row
        self.nodes = args.nodes or (1, 2, 3)
        self.fixture_label = args.fixture_label
        self.added_apps = set()
        self.connections = []
        self.machines = {
            row["id"]: self.hosts.index(row["info"]["advertise"].rsplit(":", 1)[0]) + 1
            for row in self.request(1, "GET", "/v1/machines").require(200)["items"]
            if row["info"]["advertise"].rsplit(":", 1)[0] in self.hosts
        }

    def cli(self, node, *args):
        return super().cli(self.nodes[node - 1], *args)

    def pod_spec(self, name, count, **changes):
        spec = self.pod(name, self.image, name, count)
        return {**spec, "resources": {"cpu": 0.03, "memory": "48Mi"},
                "ports": [80, 8080, 5432, 6379, 40000, 5353],
                "readiness": {"type": "http", "path": "/ready", "port": 80,
                              "interval": "1s", "timeout": "1s", "retries": 1}, **changes}

    def instances(self, app, pod):
        return self.request(1, "GET", f"/v1/apps/{app}/pods/{pod}/instances").require(200)["items"]

    def apply(self, apps):
        self.added_apps.update(app["name"] for app in apps)
        self.request(1, "PUT", "/v1/blueprint", {"apps": apps}).require(200)

    def app(self, pods, name=None, **changes):
        placement = {"strategy": "spread", "distinct_machines": True}
        if self.fixture_label:
            label, value = self.fixture_label.split("=", 1)
            placement["selector"] = {"labels": {label: value}}
        return {"name": name or self.name, "pods": pods,
                "placement": placement, **changes}

    def ready(self, app, pods, seconds=100):
        def matching():
            return {name: self.instances(app, name) for name, _ in pods}

        def condition(rows):
            return all(len(rows[name]) == count and all(row["status"] == "Ready" for row in rows[name])
                       for name, count in pods)

        return wait(matching, condition, seconds)

    def running(self, app, pods, seconds=100):
        def reports():
            return {name: self.instances(app, name) for name, _ in pods}

        def present(groups):
            return all(len(groups[name]) == count and all(
                row["machine_id"] in self.machines and len(self.slot(row)[1].splitlines()) == 1
                for row in groups[name]
            ) for name, count in pods)

        return wait(reports, present, seconds)

    def slot(self, row):
        node = self.machines[row["machine_id"]]
        member = f"{self.prefix}-m{self.nodes[node - 1]}"
        container = self.cli(node, "docker", "ps", "-q", "--filter", f"label=nca.alloc={row['id']}")
        return member, container

    def execute(self, row, *command, timeout=15):
        member, container = self.slot(row)
        assert len(container.splitlines()) == 1, (row, container)
        outcome = subprocess.run(
            ["docker", "exec", member, "docker", "exec", container, *command],
            timeout=timeout, capture_output=True, check=True, text=True,
        )
        return outcome.stdout.strip()

    def exchanges(self, endpoints, timeout=45):
        def run_one(item):
            source, operations = item
            raw = self.execute(source, "python", "-c", CLIENT, json.dumps(operations), timeout=timeout)
            return [{"source": source["id"], "source_ip": source["ip"],
                     "source_machine": source["machine_id"], **entry} for entry in json.loads(raw)]

        with ThreadPoolExecutor(max_workers=min(len(endpoints), 6)) as pool:
            return [entry for group in pool.map(run_one, endpoints) for entry in group]

    def ingress(self, node, value):
        machine = next(mid for mid, index in self.machines.items() if index == node)
        self.request(1, "POST", f"/v1/machines/{machine}:label", {"labels": {"ingress": value}}).require(200)

    def cleanup(self):
        for connection in self.connections:
            self.request(1, "DELETE", f"/v1/connections/{connection}").require(200, 204, 404)
        for app in sorted(self.added_apps):
            self.request(1, "DELETE", f"/v1/apps/{app}").require(200, 204, 404)


def operation(kind, target, port=0, **changes):
    return {"kind": kind, "target": target, "port": port, **changes}


def address_blocks(f):
    f.apply([f.app([f.pod_spec("web", 9)], placement={"strategy": "spread"})])
    rows = f.ready(f.name, [("web", 9)], seconds=118)["web"]
    machines = {row["id"]: row for row in f.request(1, "GET", "/v1/machines").require(200)["items"]}
    assert len({row["machine_id"] for row in rows}) == 3
    for machine, row in machines.items():
        owned = [instance for instance in rows if instance["machine_id"] == machine]
        assert len(owned) >= 2, owned
        bridge = json.loads(f.cli(f.machines[machine], "ip", "-j", "-4", "address", "show", "type", "bridge"))
        prefixes = {
            str(ipaddress.ip_network(f"{address['local']}/{address['prefixlen']}", strict=False))
            for interface in bridge for address in interface.get("addr_info", [])
        }
        for instance in owned:
            code = ("import fcntl,socket,struct; s=socket.socket(); "
                    "print(socket.inet_ntoa(fcntl.ioctl(s,0x8915,struct.pack('256s',b'eth0'))[20:24]))")
            ip = f.execute(instance, "python", "-c", code)
            emit(id=instance["id"], block=row["block"], reported=instance["ip"], runtime=ip,
                 machine=machine, bridge_prefixes=sorted(prefixes))
            verify(ip == instance["ip"] and ipaddress.ip_address(ip) in ipaddress.ip_network(row["block"])
                   and row["block"] in prefixes, (instance, ip, prefixes))
    return {"instances": 9, "cluster_blocks": sorted(row["block"] for row in machines.values())}


def source_addresses(f):
    f.apply([f.app([f.pod_spec("echo", 3), f.pod_spec("client", 3)])])
    rows = f.running(f.name, [("echo", 3), ("client", 3)])
    assert all(len({row["machine_id"] for row in pool}) == 3 for pool in rows.values()), rows
    for row in rows["echo"] + rows["client"]:
        f.execute(row, "python", "-c",
                  'import urllib.request; urllib.request.urlopen("http://127.0.0.1/ready",timeout=3).close()')
    work = [(source, [operation(kind, receiver["ip"], port, callback=True, timeout=5)
                      for receiver in rows["echo"] for kind, port in (("tcp", 5432), ("udp", 5353))])
            for source in rows["client"]]
    samples = f.exchanges(work)
    for sample in samples:
        emit(**sample)
    crossed = sum(source["machine_id"] != receiver["machine_id"]
                  for source in rows["client"] for receiver in rows["echo"]) * 2
    verify(len(samples) == 18 and crossed == 12, (len(samples), crossed))
    verify(all(s["reply"].get("peer") == s["source_ip"] and s["reply"].get("callback") for s in samples), samples)
    return {"exchanges": 18, "cross_machine": crossed}


def outside(f):
    subnet = f.hosts[0].rsplit(".", 1)[0]
    target = f"{subnet}.20"
    endpoint = f.name + "-outside"
    subprocess.run(["docker", "run", "-d", "--name", endpoint, "--network", f"{f.prefix}-net",
                    "--ip", target, "nca-dec07-network-fixture:1"], timeout=15,
                   check=True, capture_output=True)
    try:
        f.apply([f.app([f.pod_spec("client", 3)])])
        rows = f.ready(f.name, [("client", 3)])["client"]
        assert len({row["machine_id"] for row in rows}) == 3
        requests = [operation(kind, target, port) for kind, port in (("http", 80), ("udp", 5353))] * 10
        # The client mutates its decoded local request copy only.
        samples = f.exchanges([(row, requests) for row in rows])
        for sample in samples:
            emit(**sample)
        verify(len(samples) == 60 and all(
            sample["reply"].get("peer") == f.hosts[f.machines[sample["source_machine"]] - 1]
            for sample in samples
        ), samples)
        return {"exchanges": 60}
    finally:
        subprocess.run(["docker", "rm", "-f", endpoint], timeout=15, check=True, capture_output=True)


def mtu(f):
    f.apply([f.app([f.pod_spec("wire", 3)])])
    rows = sorted(f.ready(f.name, [("wire", 3)])["wire"], key=lambda entry: entry["machine_id"])
    assert len({row["machine_id"] for row in rows}) == 3
    mtus = {m: json.loads(f.cli(m, "ip", "-j", "link", "show", "dev", "eth0"))[0]["mtu"] for m in (1, 2, 3)}
    assert mtus == {1: 1500, 2: 1500, 3: 1500}, mtus
    work = [(rows[index], [operation("stream", rows[(index + 1) % 3]["ip"], 5432),
                           operation("mtu", rows[(index + 1) % 3]["ip"], 5353)]) for index in range(3)]
    samples = f.exchanges(work, timeout=65)
    for sample in samples:
        emit(**sample)
        answer = sample["reply"]
        if sample["operation"]["kind"] == "stream":
            verify(answer.get("transferred") == 256 * 1024**2
                   and answer["local_sha256"] == answer["remote_sha256"] and answer["elapsed_s"] <= 60, sample)
        else:
            verify(answer.get("delivered", 0) >= 99 and answer["message_too_long"], sample)
    return {"uplink_mtu": mtus, "machine_pairs": 3}


def dns(f, ordinal):
    name = "seed" if ordinal else "web"
    spec = f.pod_spec(name, 3)
    if ordinal:
        spec["env"]["FIXTURE_UNREADY"] = "1"
    f.apply([f.app([spec, f.pod_spec("query", 3)],
                   placement={"strategy": "spread", "distinct_machines": ordinal})])
    clients = f.running(f.name, [("query", 3)])["query"]
    assert len({row["machine_id"] for row in clients}) == 3
    domain = f"{name}.{f.name}.internal"
    if ordinal:
        targets = wait(lambda: f.instances(f.name, name), lambda rows: len(rows) == 3 and all(
            row["status"] != "Ready" and row["machine_id"] in f.machines and f.slot(row)[1] for row in rows
        ), 85)
        assert len({row["machine_id"] for row in targets}) == 3
        expectations = {f"{row['name']}.{f.name}.internal": [row["ip"]] for row in targets}
        expectations[domain] = []
        samples = f.exchanges([
            (row, [operation("dns", host) for host in expectations] * 10) for row in clients
        ])
        for entry in samples:
            emit(**entry)
            verify(entry["reply"].get("addresses") == expectations[entry["operation"]["target"]], entry)
        return {"queries": len(samples), "ordinal_addresses": expectations}

    targets = f.ready(f.name, [(name, 3)])[name]
    current = list(targets)
    count = 0

    def query_phase(label):
        operations = [operation("dns", domain, interval=0.2) for _ in range(100)]
        time.sleep(5.1)
        expected = sorted(row["ip"] for row in current if row["status"] == "Ready")
        samples = f.exchanges([(row, operations) for row in clients])
        for entry in samples:
            emit(phase=label, expected=expected, **entry)
            verify(entry["reply"].get("addresses") == expected, entry)
        return len(samples)

    count += query_phase("all-ready")
    f.execute(targets[0], "touch", "/tmp/fixture-not-ready")
    current = wait(lambda: f.instances(f.name, name),
                   lambda rows: sum(row["status"] == "Ready" for row in rows) == 2, 15)
    count += query_phase("one-unready")
    for replicas in (5, 2):
        f.request(1, "POST", f"/v1/apps/{f.name}/pods/{name}:scale", {"replicas": replicas}).require(200)
        current = wait(lambda: f.instances(f.name, name),
                       lambda rows: len(rows) == replicas and all(row["status"] in ("Starting", "Ready")
                                                                   and f.slot(row)[1] for row in rows), 75)
        count += query_phase(f"scale-{replicas}")
    for row in current:
        f.execute(row, "touch", "/tmp/fixture-not-ready")
    current = wait(lambda: f.instances(f.name, name),
                   lambda rows: all(row["status"] != "Ready" for row in rows), 15)
    count += query_phase("all-unready")
    return {"queries": count}


def same_app(f):
    completed = 0
    for isolation in ("shared", "pod"):
        app = f.name + "-" + isolation
        f.apply([f.app([f.pod_spec("p1", 2), f.pod_spec("p2", 2)], name=app,
                       placement={"strategy": "spread", "isolation": isolation})])
        result = f.running(app, [("p1", 2), ("p2", 2)])
        rows = result["p1"] + result["p2"]
        assert len({row["machine_id"] for row in rows}) >= 2
        work = []
        for source in rows:
            choices = []
            for target in rows:
                if target == source:
                    continue
                fqdn = f"{target['name']}.{app}.internal"
                for endpoint in (target["ip"], fqdn):
                    choices.extend(operation(kind, endpoint, port) for kind, port in (
                        ("http", 80), ("tcp", 5432), ("tcp", 40000), ("udp", 5353)))
            work.append((source, choices))
        samples = f.exchanges(work)
        for sample in samples:
            emit(isolation=isolation, **sample)
        verify(len(samples) == 96 and all("error" not in sample["reply"] for sample in samples), samples)
        completed += len(samples)
        f.request(1, "DELETE", f"/v1/apps/{app}").require(200, 204)
        f.added_apps.remove(app)
    return {"probes": completed}


def connections(f):
    source, target = f.name + "-src", f.name + "-dst"
    f.apply([f.app([f.pod_spec("s", 2)], name=source),
             f.app([f.pod_spec("d1", 2), f.pod_spec("d2", 2)], name=target)])
    clients = f.running(source, [("s", 2)])["s"]
    servers = f.running(target, [("d1", 2), ("d2", 2)])
    rows = clients + servers["d1"] + servers["d2"]
    identities = {row["id"]: f.slot(row) for row in rows}

    def exercise(label, source_name, target_name, protocol, port, forward, reverse=None):
        connection = f"{f.name}-{label}"
        f.connections.append(connection)
        created = f.request(1, "POST", "/v1/connections",
                            {"name": connection, "source": source_name, "target": target_name,
                             "ports": [port], "protocol": protocol, "bidirectional": reverse is not None})
        created.require(200)
        started = time.monotonic_ns()
        build = lambda pair: [(row, [operation(protocol, dest["ip"], port, timeout=0.35) for dest in pair[1]])
                              for row in pair[0]]
        operations = build(forward) + (build(reverse) if reverse else [])
        samples = []
        while time.monotonic_ns() - started < 5e9:
            samples = f.exchanges(operations)
            if all(sample["reply"].get("ack") for sample in samples):
                break
        elapsed = (max(sample["observed_monotonic_ns"] for sample in samples) - started) / 1e9
        emit(connection=label, elapsed_after_commit_s=elapsed, exchanges=samples)
        verify(elapsed <= 5 and all(sample["reply"].get("ack") for sample in samples), (label, elapsed, samples))
        return len(samples)

    count = exercise("tcp-one", source, f"{target}/d1", "tcp", 5432, (clients, servers["d1"]))
    count += exercise("udp-all", source, target, "udp", 5353, (clients, servers["d1"] + servers["d2"]))
    count += exercise("tcp-both", source, f"{target}/d2", "tcp", 6379,
                      (clients, servers["d2"]), (servers["d2"], clients))
    verify(identities == {row["id"]: f.slot(row) for row in rows}, "container ID changed")
    return {"exchanges": count}


def routes(f):
    f.ingress(2, "true")
    domain = f"{f.name}.test"
    app = f.app([f.pod_spec("web", 1), f.pod_spec("api", 1)])
    f.apply([app])
    f.ready(f.name, [("web", 1), ("api", 1)])
    f.apply([{**app, "routes": [
        {"name": "web", "target": "web:80", "domain": domain, "path": "/", "https": False},
        {"name": "api", "target": "api:8080", "domain": domain, "path": "/api", "https": False},
    ]}])
    paths = {"/": "web", "/about": "web", "/api": "api", "/api/v1/items": "api", "/apix": "web"}

    def request(node, path):
        conn = http.client.HTTPConnection(f.hosts[node - 1], 80, timeout=2)
        try:
            conn.request("GET", path, headers={"Host": domain})
            answer = conn.getresponse()
            payload = answer.read()
            return answer.status, json.loads(payload) if answer.status == 200 else {}
        except OSError:
            return 0, {}
        finally:
            conn.close()

    wait(lambda: [request(node, "/") for node in (1, 2)], lambda rows: all(code == 200 for code, _ in rows), 45)
    f.ingress(3, "true")
    promoted = time.monotonic()
    wait(lambda: request(3, "/"), lambda row: row[0] == 200, 10)
    promotion_s = time.monotonic() - promoted
    for node in (1, 2, 3):
        for path, want in paths.items():
            for n in range(20):
                status, answer = request(node, path)
                emit(node=node, route=path, expected=want, repeat=n, status=status, response=answer)
                verify(status == 200 and answer["backend"] == want and answer["path"] == path,
                       (node, path, status, answer))
    return {"requests": 300, "third_ingress_s_after_label": promotion_s,
            "second_ingress": "enabled by label in this fixture"}


def protocol_ingress(f):
    domain = f"{f.name}.test"
    secure = f"tls-{domain}"
    requested = f.app([f.pod_spec("web", 1)])
    f.ingress(2, "true")
    f.apply([requested])
    f.ready(f.name, [("web", 1)], seconds=110)
    f.apply([{**requested, "routes": [
        {"name": "plain", "target": "web:80", "domain": domain, "https": False},
        {"name": "internal", "target": "web:80", "domain": secure, "https": "internal"},
    ]}])

    def plain(node):
        conn = http.client.HTTPConnection(f.hosts[node - 1], 80, timeout=1.5)
        try:
            conn.request("GET", "/", headers={"Host": domain})
            r = conn.getresponse()
            payload = r.read()
            return {"status": r.status, "body": json.loads(payload) if r.status == 200 else None}
        except OSError:
            return {"status": 0}
        finally:
            conn.close()

    def local_roots(node):
        return f.cli(node, "find", "/var/lib/nca/caddy", "-name", "root.crt").splitlines()

    def secure_http(node, pem):
        tls = ssl.create_default_context(cadata=pem)
        with socket.create_connection((f.hosts[node - 1], 443), timeout=1.5) as raw:
            with tls.wrap_socket(raw, server_hostname=secure) as connection:
                connection.sendall(f"GET / HTTP/1.1\r\nHost: {secure}\r\nConnection: close\r\n\r\n".encode())
                reply = http.client.HTTPResponse(connection)
                reply.begin()
                body = reply.read()
                return {"status": reply.status, "certificate_sans": connection.getpeercert().get("subjectAltName"),
                        "body": json.loads(body) if reply.status == 200 else None}

    channels = []
    for node in (1, 2):
        response = wait(lambda: plain(node), lambda row: row["status"] == 200, 30)
        emit(id="COR-079", node=node, plain=response, observation="one ordinary HTTP route")
        verify(response["body"]["forwarded_proto"] == "http", response)
        root = wait(lambda: local_roots(node), bool, 30)
        pem = f.cli(node, "cat", root[0])

        def secure_sample():
            try:
                return secure_http(node, pem)
            except OSError:
                return {"status": 0}

        reply = wait(secure_sample, lambda row: row["status"] == 200, 30)
        verify(("DNS", secure) in map(tuple, reply["certificate_sans"]), reply)
        verify(reply["body"]["forwarded_proto"] == "https", reply)
        emit(id="COR-080", node=node, local_root_path=root[0], internal=reply, plain=response)
        emit(id="COR-083", node=node, normal_http=response["body"]["forwarded_for"],
             normal_https=reply["body"]["forwarded_for"],
             observation="ordinary headers from the WSL bridge client")
        channels.extend([(node, domain, None), (node, secure, pem)])
    if f.row == "COR-084":
        stream_ingress(f, channels)
    return {"modes": ["plain HTTP", "internal HTTPS"], "ingress_machines": 2}


def stream_ingress(f, channels):
    def connect(channel):
        node, domain, pem = channel
        sock = socket.create_connection((f.hosts[node - 1], 443 if pem else 80), timeout=3)
        if pem:
            sock = ssl.create_default_context(cadata=pem).wrap_socket(sock, server_hostname=domain)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        return sock

    def websocket(channel):
        node, domain, pem = channel
        with connect(channel) as sock:
            key = base64.b64encode(os.urandom(16)).decode()
            request = (
                f"GET /ws HTTP/1.1\r\nHost: {domain}\r\nUpgrade: websocket\r\n"
                f"Connection: Upgrade\r\nSec-WebSocket-Version: 13\r\nSec-WebSocket-Key: {key}\r\n\r\n"
            )
            sock.sendall(request.encode())
            with sock.makefile("rwb") as stream:
                status = stream.readline()
                verify(b" 101 " in status, (channel[:2], status))
                while stream.readline().strip():
                    pass
                for counter in range(1000):
                    payload = str(counter).encode()
                    write_ws_frame(stream, 1, payload, mask=os.urandom(4))
                    verify(read_ws_frame(stream) == (1, payload), (node, domain, counter))
                until = time.monotonic() + 300
                while (remaining := until - time.monotonic()) > 0:
                    time.sleep(min(remaining, 20))
                write_ws_frame(stream, 1, b"post-idle", mask=os.urandom(4))
                verify(read_ws_frame(stream) == (1, b"post-idle"), (node, domain, "post-idle"))
        emit(id="COR-084", type="websocket", node=node, secure=bool(pem), echoes=1000, post_idle_echo=True)

    def sse(channel):
        node, domain, pem = channel
        with connect(channel) as sock:
            sock.sendall(f"GET /sse HTTP/1.1\r\nHost: {domain}\r\nAccept: text/event-stream\r\nConnection: close\r\n\r\n".encode())
            response = http.client.HTTPResponse(sock)
            response.begin()
            verify(response.status == 200 and response.headers.get("Content-Type") == "text/event-stream",
                   (node, domain, response.status, str(response.headers)))
            delays = []
            while line := response.readline():
                if not line.startswith(b"data: "):
                    continue
                item = json.loads(line[6:])
                verify(item["sequence"] == len(delays), (node, domain, item))
                delays.append((time.time_ns() - item["written_ns"]) / 1e6)
            verify(len(delays) == 60 and max(delays, default=float("inf")) <= 1000, (node, domain, delays))
        emit(id="COR-084", type="server-sent-events", node=node, secure=bool(pem), delays_ms=delays)

    with ThreadPoolExecutor(max_workers=8) as pool:
        tasks = [pool.submit(action, channel) for action in (websocket, sse) for channel in channels]
        for task in tasks:
            task.result()


def ready_routes(f):
    domain = f"{f.name}.test"
    f.ingress(2, "true")
    app = f.app([f.pod_spec("web", 3)], placement={"strategy": "spread"})
    f.apply([app])
    initial = f.ready(f.name, [("web", 3)])["web"]
    f.apply([{**app, "routes": [{"name": "ready", "target": "web:80", "domain": domain, "https": False}]}])
    first = initial[0]
    original = f.slot(first)

    def request(node):
        begin = time.monotonic_ns()
        conn = http.client.HTTPConnection(f.hosts[node - 1], 80, timeout=1.5)
        try:
            conn.request("GET", "/", headers={"Host": domain})
            reply = conn.getresponse()
            payload = json.loads(reply.read()) if reply.status == 200 else {}
            return {"status": reply.status, "backend": payload.get("hostname"),
                    "elapsed_ms": (time.monotonic_ns() - begin) / 1e6}
        except OSError as error:
            return {"status": 0, "detail": str(error)}
        finally:
            conn.close()

    def phase(name, expected):
        def traffic(node):
            output = []
            began = time.monotonic()
            for idx in range(500):
                pause = idx * .05 - (time.monotonic() - began)
                if pause > 0:
                    time.sleep(pause)
                reply = request(node)
                output.append({"number": idx, "node": node, **reply})
            return output

        time.sleep(5.1)
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = [r for result in pool.map(traffic, (1, 2)) for r in result]
        wrong = [result for result in outcomes if result["status"] != 200 or result["backend"] not in expected]
        witnessed = {result["backend"] for result in outcomes if result["status"] == 200}
        emit(phase=name, expected=sorted(expected), samples=len(outcomes),
             witnesses=sorted(witnessed), errors=wrong[:25], wrong_count=len(wrong))
        verify(not wrong and witnessed == expected, (name, wrong[:5], witnessed, expected))

    for node in (1, 2):
        wait(lambda: request(node), lambda row: row["status"] == 200, 30)
    f.execute(first, "touch", "/tmp/fixture-not-ready")
    names = {r["name"] for r in initial}
    wrong = wait(lambda: f.instances(f.name, "web"), lambda rows: any(
        row["id"] == first["id"] and row["status"] != "Ready" for row in rows
    ), 15)
    assert f.slot(first) == original
    emit(id="COR-054", toggled=first["id"], status=next(r["status"] for r in wrong if r["id"] == first["id"]),
         same_container=original[1])
    phase("not-ready", names - {first["name"]})
    f.execute(first, "rm", "-f", "/tmp/fixture-not-ready")
    f.ready(f.name, [("web", 3)], seconds=25)
    phase("ready-again", names)
    for count in (5, 2):
        f.request(1, "POST", f"/v1/apps/{f.name}/pods/web:scale", {"replicas": count}).require(200)
        rows = f.ready(f.name, [("web", count)], seconds=75)["web"]
        phase(f"scale-{count}", {row["name"] for row in rows})
    return {"requests": 4000, "phases": 4}


def rolling_ingress(f):
    domain = f"{f.name}.test"
    routes = [{"name": "rollout", "target": "web:80", "domain": domain, "https": False}]
    if not f.alt_image:
        raise RuntimeError("an alternate pinned fixture image is required")
    f.ingress(2, "true")
    first = f.pod_spec("web", 3, lifecycle={"grace_period": "10s"})
    first["env"]["FIXTURE_MARKER"] = "v1"
    following = {**first, "image": f.alt_image, "env": {"FIXTURE_MARKER": "v2"}}
    app = f.app([first])
    f.apply([app])
    f.ready(f.name, [("web", 3)], seconds=100)
    f.apply([{**app, "routes": routes}])
    pod_path = f"/v1/apps/{f.name}/pods/web"

    def exchange(node):
        begin = time.monotonic()
        conn = http.client.HTTPConnection(f.hosts[node - 1], 80, timeout=2)
        try:
            conn.request("GET", "/", headers={"Host": domain, "Connection": "close"})
            reply = conn.getresponse()
            payload = json.loads(reply.read()) if reply.status == 200 else {}
            return (begin, time.monotonic(), reply.status, payload.get("backend"))
        except (OSError, ValueError, http.client.HTTPException):
            return begin, time.monotonic(), 0, None
        finally:
            conn.close()

    for node in (1, 2):
        wait(lambda: exchange(node), lambda row: row[2:] == (200, "v1"), 35)

    def generation_ready(generation):
        predicate = lambda rows: len(rows) == 3 and all(
            row["generation"] == generation and row["status"] == "Ready" for row in rows
        )
        return wait(lambda: f.instances(f.name, "web"), predicate, 115)

    for trial in range(3):
        if trial:
            f.request(1, "PUT", pod_path, first).require(200)
            generation_ready(f.request(1, "GET", pod_path).require(200)["generation"])
        finished = Event()
        began = time.monotonic()

        def traffic(node, lane):
            samples = []
            # Five interleaved lanes produce 50 requests per second per ingress.
            due = began + lane * .02
            while not finished.is_set():
                delay = due - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
                samples.append(exchange(node))
                due += .1
            return samples

        with ThreadPoolExecutor(max_workers=10) as pool:
            requests = [pool.submit(traffic, node, lane) for node in (1, 2) for lane in range(5)]
            try:
                time.sleep(0.5)
                f.request(1, "PUT", pod_path, following).require(200)
                generation = f.request(1, "GET", pod_path).require(200)["generation"]
                generation_ready(generation)
                convergence = time.monotonic()
                end = max(began + 60.5, convergence + 30)
                while (remaining := end - time.monotonic()) > 0:
                    time.sleep(min(remaining, 10))
            finally:
                finished.set()
            samples = [sample for future in requests for sample in future.result()]
        failed = [sample for sample in samples if sample[2] != 200]
        tail = [sample for sample in samples if sample[0] >= end - 25]
        versions = sorted({sample[3] for sample in samples if sample[3]})
        emit(trial=trial + 1, elapsed_s=time.monotonic() - began,
             convergence_s=convergence - began, total_requests=len(samples),
             failed=len(failed), failed_examples=failed[:10], versions=versions,
             tail_responses=len(tail), tail_wrong=sum(sample[3] != "v2" for sample in tail))
        verify(len(samples) >= 6000 and not failed and versions == ["v1", "v2"]
               and all(sample[3] == "v2" for sample in tail), (trial + 1, len(samples), failed[:5], versions))
    return {"trials": 3}


CASES = {
    "COR-070": address_blocks, "COR-071": source_addresses, "COR-072": outside, "COR-073": mtu,
    "COR-074": lambda f: dns(f, False), "COR-075": lambda f: dns(f, True),
    "COR-077": same_app, "COR-078": connections, "COR-079": routes,
    "COR-080": protocol_ingress, "COR-081": ready_routes, "COR-082": rolling_ingress,
    "COR-084": protocol_ingress,
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("row", choices=CASES)
    parser.add_argument("--prefix", required=True)
    parser.add_argument("--hosts", nargs=3, required=True)
    parser.add_argument("--nodes", nargs=3, type=int)
    parser.add_argument("--fixture-label")
    parser.add_argument("--ca", type=Path, required=True)
    parser.add_argument("--admin-file", type=Path, required=True)
    parser.add_argument("--image", required=True)
    parser.add_argument("--alt-image")
    args = parser.parse_args()
    f = Network(args)
    started = time.monotonic()
    emit(row=args.row, prefix=f.prefix, image=f.image, app=f.name)
    try:
        emit(result="observed", **CASES[args.row](f))
    except ObservationFailure as error:
        emit(result="counterexample", detail=repr(error))
        raise
    finally:
        try:
            f.cleanup()
        finally:
            emit(total_elapsed_s=time.monotonic() - started)


if __name__ == "__main__":
    main()
