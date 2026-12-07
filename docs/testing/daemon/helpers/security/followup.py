"""Defensive checks on the owned WSL fixture, with credential-free observations."""

import base64
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import inspect
import io
import json
import logging
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import warnings

import nabedra_container_apps as nca


ROOT = Path(sys.argv[1]).resolve()
FLEET = ROOT / "sdk-cells"
PRIVATE = ROOT / "security-followup"
CA = FLEET / "ca.pem"
ADMIN = (FLEET / "admin").read_text().strip()
PREFIX = "nca-dec07-sdk-cells"
MACHINES = [f"{PREFIX}-m{number}" for number in range(1, 4)]
HOSTS = [f"172.31.227.{number}" for number in range(11, 14)]
SOURCE = "daemon f510c3d5a2e4 sha256 31c4377c5d4c91ae6e182e7d9016002774dc7f31e4e8fe617c719270679c5d90"
SDK = "installed SDK wheel sha256 615c89e1259a9e76c138cf1491b144d260ec7d5dbcaeb064cfab84a556a985d7"
SNAPSHOT = ROOT / "followup" / "f510c3d5a2e4" / "daemon" / "src"
CLI = ROOT / "followup" / "artifacts" / "nca-f510c3d5a2e4"
TAG = "defensive-" + uuid.uuid4().hex[:6]
KNOWN = [ADMIN]
TLS = ssl.create_default_context(cafile=str(CA))


class RowTimeout(Exception):
    pass


def cutoff(_signal, _frame):
    raise RowTimeout()


def stamp():
    return datetime.now(timezone.utc).isoformat()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def redacted(message):
    for value in KNOWN:
        if value:
            message = message.replace(value, "[fixture credential or value]")
    return re.sub(r"nca_tok_[A-Fa-f0-9]+_[A-Za-z0-9_-]+|ncaj_[A-Za-z0-9_-]+", "[fixture token]", message)


def run(*argv, data=None, timeout=15, env=None, check=True):
    return subprocess.run(argv, input=data, capture_output=True, timeout=timeout, env=env, check=check)


def vm(machine, *argv, data=None, timeout=15, check=True):
    return run("docker", "exec", "-i", machine, *argv, data=data, timeout=timeout, check=check)


def sqlite(machine, query, db="state.db"):
    value = vm(machine, "sqlite3", "-readonly", "-json", f"/var/lib/nca/{db}", query).stdout
    return json.loads(value or b"[]")


def api(host, method, path, *, token=ADMIN, body=None, key=None):
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if key:
        headers["Idempotency-Key"] = key
    if body is not None:
        headers["Content-Type"] = "application/json"
    conn = http.client.HTTPSConnection(host, 7400, timeout=5, context=TLS)
    try:
        conn.request(method, path, body=None if body is None else json.dumps(body), headers=headers)
        response = conn.getresponse()
        return response.status, response.read()
    finally:
        conn.close()


def status(host=None, token=ADMIN):
    code, body = api(host or HOSTS[0], "GET", "/v1/status", token=token)
    assert code == 200, code
    return json.loads(body)


def items(path, token=ADMIN, host=None):
    code, payload = api(host or HOSTS[0], "GET", path, token=token)
    assert code == 200, code
    return json.loads(payload)["items"]


def connect(token=ADMIN, hosts=HOSTS):
    return nca.Cluster.connect([f"https://{host}:7400" for host in hosts],
                               nca.Credentials.from_token(token, ca=str(CA)), timeout=6)


def wait_for(predicate, seconds=15, pause=0.15, label="fixture observable"):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(pause)
    raise AssertionError(f"timed out waiting for {label}")


def secret_value():
    value = base64.b64encode(secrets.token_bytes(36)).decode()
    KNOWN.append(value)
    return value


def create_token(cluster, scope, **options):
    token = cluster.tokens.create(scope, **options)
    KNOWN.append(token.token)
    return token


@contextmanager
def credential(cluster, scope, **options):
    token = create_token(cluster, scope, **options)
    try:
        yield token
    finally:
        try:
            cluster.tokens.revoke(token.id)
        except nca.NotFoundError:
            pass


def inventory_ports():
    result = []
    for name in MACHINES:
        sockets = vm(name, "ss", "-H", "-ltnup").stdout.decode().splitlines()
        product = []
        for line in sockets:
            if any(owner in line for owner in ('"nca"', '"caddy"', '"docker-proxy"', '"dockerd"')):
                fields = line.split()
                product.append({"transport": fields[0], "bind": fields[4],
                                "processes": sorted(set(re.findall(r'"([\w-]+)"', fields[-1])))})
        assert any(p["transport"] == "tcp" and p["bind"].endswith(":7400") for p in product)
        assert any(p["transport"] == "udp" and p["bind"].endswith(":7400") for p in product)
        bridge = json.loads(vm(name, "ip", "-j", "addr", "show", "dev", "nca0", check=False).stdout or b"[]")
        result.append({"machine": name.rsplit("-", 1)[-1], "listeners": product,
                       "bridge_addresses": [addr["local"] for link in bridge for addr in link["addr_info"]]})
    return {"machines": result, "ss_filter": "nca, caddy, dockerd and docker-proxy listener records"}


def joined_members():
    rows = items("/v1/machines")
    voters = set(status()["voters"])
    matched = [row for row in rows if row.get("id") in voters]
    assert len(matched) == 3
    return {"three_committed_voters": len(matched),
            "roles": sorted(str(r.get("status", r.get("state"))) for r in matched),
            "identity_certificates_readable": all(bool(cert(host)) for host in HOSTS)}


def join_data(wrapped):
    encoded = wrapped.removeprefix("ncaj_")
    return json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))


def new_owned_member():
    node, address = PREFIX + "-m4-followup", "172.31.227.14"
    prior = {row["id"] for row in items("/v1/machines")}
    route = f"{HOSTS[0]}:7400"
    run("docker", "run", "-d", "--name", node, "--hostname", "followup-m4",
        "--privileged", "--cgroupns=private", "--cpus", "2", "--memory", "2g",
        "--network", PREFIX + "-net", "--ip", address, "--tmpfs", "/run", "--tmpfs", "/run/lock",
        "--tmpfs", "/tmp", "-v", "/lib/modules:/lib/modules:ro", "nca-review-perf-rollout-machine:1")
    registered = None
    try:
        wait_for(lambda: not vm(node, "systemctl", "is-active", "--quiet", "multi-user.target",
                                check=False).returncode, seconds=38, pause=0.4)
        wait_for(lambda: not vm(node, "docker", "info", "--format", "{{.ServerVersion}}",
                                check=False).returncode, seconds=28, pause=0.4)
        run("docker", "cp", str(CLI), f"{node}:/usr/local/bin/nca")
        vm(node, "nca", "install", timeout=38)
        with connect() as cluster, credential(cluster, "join", expires_in="10m", max_uses=1) as token:
            fingerprint = sha(ssl.PEM_cert_to_DER_cert(CA.read_text()))
            decoded = join_data(token.token)
            KNOWN.append(decoded["bearer"])
            assert decoded["ca_fingerprint"].lower() == fingerprint
            start = time.monotonic()
            vm(node, "nca", "join", "--peer", route, "--token-stdin", "--advertise", f"{address}:7400",
               data=(token.token+"\n").encode(), timeout=40)
            def new_row():
                return next((row for row in items("/v1/machines") if row["id"] not in prior), None)
            row = wait_for(new_row, seconds=18)
            registered = row["id"]
            presented = wait_for(lambda: cert(address), seconds=12)
            record = next(r for r in items("/v1/tokens") if r["id"] == token.id)
            def committed_join():
                return [event for event in items("/v1/events?types=machine.joined&limit=100")
                        if registered in json.dumps(event)]
            events = wait_for(committed_join, seconds=12)
            ca_until = run("openssl", "x509", "-in", str(CA), "-noout", "-enddate").stdout.decode().strip().split("=", 1)[1]
            leaf_until = presented["peer"]["notAfter"]
            return {"valid_credential_used_through_stdin": True, "new_machine_record_committed": True,
                    "new_machine_identity_visible": bool(presented["leaf_sha256"]),
                    "matching_join_events": len(events), "uses_remaining": record.get("uses_left"),
                    "join_ca_fingerprint_matches": True, "elapsed_from_join_s": time.monotonic()-start,
                    "ca_and_fresh_leaf_expiration": [ca_until, leaf_until],
                    "ca_expires_later_than_fresh_leaf": ssl.cert_time_to_seconds(ca_until) >
                                                      ssl.cert_time_to_seconds(leaf_until)}
    finally:
        if registered:
            with connect() as cluster:
                try:
                    cluster.machines.get(registered).leave()
                except nca.ContainerAppsError:
                    pass
        run("docker", "stop", "-t", "4", node, check=False)


def revoked_join_lifecycle():
    with connect() as cluster:
        token = create_token(cluster, "join", expires_in="10m", max_uses=1)
        before = next(t.raw for t in cluster.tokens.list() if t.id == token.id)
        cluster.tokens.revoke(token.id)
        delays = []
        for host in HOSTS:
            start = time.monotonic()
            wait_for(lambda: all(r.get("id") != token.id for r in items("/v1/tokens", host=host)), seconds=6)
            delays.append(time.monotonic() - start)
        return {"issued_with_one_use": before.get("uses_left") == 1,
                "revoked_record_disappeared_on_all_voters": True, "read_after_revoke_s": delays}


def cert(host, *, version=None):
    ctx = ssl.create_default_context(cafile=str(CA))
    if version:
        ctx.minimum_version = version
        ctx.maximum_version = version
    with socket.create_connection((host, 7400), timeout=5) as conn:
        with ctx.wrap_socket(conn, server_hostname=host) as trusted:
            return {"peer": trusted.getpeercert(), "leaf_sha256": sha(trusted.getpeercert(binary_form=True)),
                    "tls": trusted.version(), "cipher": trusted.cipher()[0]}


def join_ca_fingerprint():
    ca_hash = sha(ssl.PEM_cert_to_DER_cert(CA.read_text()))
    with connect() as cluster, credential(cluster, "join", expires_in="10m", max_uses=1) as token:
        payload = join_data(token.token)
        KNOWN.append(payload["bearer"])
        embedded = payload["ca_fingerprint"].lower() == ca_hash
        peers = [cert(host) for host in HOSTS]
        return {"join_token_ca_fingerprint_matches": embedded,
                "cluster_ca_der_sha256": ca_hash, "trusted_hostname_checked_peers": len(peers)}


def identity_key_boundaries():
    keys, checked = [], 0
    for machine in MACHINES:
        rows = sqlite(machine, "SELECT key, CAST(value AS TEXT) value FROM identity "
                      "WHERE key IN ('ca.key','data_key','gossip_key')", db="local.db")
        keys += [row["value"].encode() for row in rows]
        checked += len(rows)
    assert checked == 9, checked
    counts = []
    for host in HOSTS:
        matches = 0
        for path in ("/v1/status", "/v1/machines?limit=100", "/v1/blueprint", "/v1/events?limit=25"):
            code, payload = api(host, "GET", path)
            assert code == 200, (host, path, code)
            matches += sum(key in payload or key.hex().encode() in payload or base64.b64encode(key) in payload
                           for key in set(keys))
        counts.append(matches)
    return {"local_identity_key_records": checked, "ordinary_admin_responses": 12,
            "key_matches_by_voter": counts}


def pinned_source(path, phrases):
    data = (SNAPSHOT / path).read_bytes()
    return {"path": f"daemon/src/{path}", "sha256": sha(data),
            "source_markers_present": {phrase: phrase.encode() in data for phrase in phrases}}


def swim_configuration():
    return {"gossip_listeners": [row["machine"] for row in inventory_ports()["machines"]
                                 if any(p["transport"] == "udp" and p["bind"].endswith(":7400")
                                        for p in row["listeners"])],
            "source": pinned_source("swim/mod.rs", ("GossipKey", "verify", "incarnation"))}


def signed_normal_gossip():
    measured = swim_configuration()
    pid = int(run("docker", "inspect", "--format", "{{.State.Pid}}", MACHINES[0]).stdout)
    assert pid > 0
    (stored,) = sqlite(MACHINES[0], "SELECT CAST(value AS TEXT) value FROM identity WHERE key='gossip_key'",
                      db="local.db")
    script = """
import base64, hashlib, hmac, ipaddress, json, socket, struct, sys, time
encoded = sys.stdin.buffer.readline().strip()
key = base64.urlsafe_b64decode(encoded + b"=" * (-len(encoded) % 4))
approved = {ipaddress.IPv4Address(h).packed for h in sys.argv[2:]}
valid, total = 0, 0
deadline = time.monotonic() + 16
with socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(0x0800)) as capture:
    capture.bind((sys.argv[1], 0))
    capture.settimeout(0.5)
    while total < 20 and time.monotonic() < deadline:
        try:
            packet = capture.recv(8192)
        except TimeoutError:
            continue
        if len(packet) < 42 or packet[23] != 17 or packet[26:30] not in approved or packet[30:34] not in approved:
            continue
        offset = 14 + (packet[14] & 15) * 4
        source, destination, length, _ = struct.unpack_from("!HHHH", packet, offset)
        if 7400 not in (source, destination) or length <= 40:
            continue
        payload = packet[offset+8:offset+length]
        if len(payload) != length-8:
            continue
        tag, body = payload[:32], payload[32:]
        valid += hmac.compare_digest(tag, hmac.new(key, body, hashlib.sha256).digest())
        total += 1
print(json.dumps({"ordinary_datagrams_captured": total, "valid_hmac_sha256": valid}))
"""
    credential_bytes = (stored["value"]+"\n").encode()
    try:
        capture = run("sudo", "-n", "/usr/bin/nsenter", "-t", str(pid), "-n", "/usr/bin/python3",
                      "-I", "-B", "-c", script, "eth0", *HOSTS, data=credential_bytes, timeout=22)
    finally:
        del credential_bytes
    return {**measured, **json.loads(capture.stdout), "capture_interface": "eth0 in the owned first voter's network namespace"}


def ordinary_consensus_sample():
    leader = status()["leader"]
    start = time.monotonic()
    delays = []
    for index in range(100):
        planned = start + index / 10
        time.sleep(max(0, planned-time.monotonic()))
        begun = time.monotonic()
        view = status(HOSTS[index % 3])
        assert view["leader"] == leader
        delays.append(time.monotonic()-begun)
    return {"authorized_reads": len(delays), "nominal_requests_per_second": 10,
            "leader_unchanged_in_all_samples": True, "p99_s": sorted(delays)[98],
            "maximum_s": max(delays)}


def receipt_ownership():
    with connect() as cluster, credential(cluster, "admin", expires_in="10m") as token:
        name = TAG + "-receipt"
        key = uuid.uuid4().hex
        code, _ = api(HOSTS[0], "POST", "/v1/apps", token=token.token, body={"name": name}, key=key)
        assert 200 <= code < 300, code
        try:
            owners = []
            for machine in MACHINES:
                def receipt():
                    return sqlite(machine, f"SELECT token, length(request_hash) bytes FROM idempotency WHERE key = '{key}'")
                (record,) = wait_for(receipt)
                owners.append(record["token"] == token.id and record["bytes"] == 32)
            return {"authorized_write": True, "owning_token_and_256bit_request_hash_by_voter": owners}
        finally:
            cluster.apps.delete(name)


@contextmanager
def cli_context(token=ADMIN, host=HOSTS[0]):
    with tempfile.TemporaryDirectory(dir=PRIVATE) as directory:
        env = dict(os.environ, XDG_CONFIG_HOME=directory)
        run(str(CLI), "context", "add", "owned", "--endpoint", f"{host}:7400",
            "--ca", str(CA), "--token-stdin", data=(token+"\n").encode(), env=env)
        yield env, Path(directory)


def remote_cli_ca():
    with cli_context() as (env, folder):
        config = json.loads((folder / "nca/contexts.json").read_bytes())["contexts"]["owned"]
        code = run(str(CLI), "--context", "owned", "--json", "apps", "list", env=env)
        status_json = json.loads(run(str(CLI), "--context", "owned", "--json", "cluster", "status", env=env).stdout)
        assert status_json["id"] == status()["id"]
        assert ssl.PEM_cert_to_DER_cert(config["ca_pem"]) == ssl.PEM_cert_to_DER_cert(CA.read_text())
        return {"configured_authorized_apps_exit": code.returncode, "same_live_cluster_id": True,
                "saved_ca_matches_the_enrolled_cluster": True,
                "normal_tls_hostname_matches": bool(cert(HOSTS[0]))}


def firewall(name, table=True):
    arguments = ["nft", "-j", "list", "table", "inet", "nca"] if table else ["nft", "-j", "list", "ruleset"]
    result = vm(name, *arguments, check=False)
    return json.loads(result.stdout).get("nftables", []) if result.returncode == 0 else []


def network_metadata(kind):
    evidence = []
    for machine in MACHINES:
        links = json.loads(vm(machine, "ip", "-d", "-j", "link", "show").stdout)
        nft = firewall(machine)
        rendered = [json.dumps(rule["rule"], sort_keys=True) for rule in nft if "rule" in rule]
        evidence.append({"machine": machine.rsplit("-", 1)[-1], "policy_rule_count": len(rendered),
                         "policy_sha256": sha("\n".join(rendered).encode()),
                         "ingress_hook": any(row.get("chain", {}).get("hook") == "input" for row in nft),
                         "forward_hook": any(row.get("chain", {}).get("hook") == "forward" for row in nft),
                         "vxlan_interface_count": sum(link.get("linkinfo", {}).get("info_kind") == "vxlan"
                                                      for link in links)})
    return {"inspection": kind, "machines": evidence}


def exposure_origin():
    return network_metadata("owned forward hook, logical interface and installed-rule inventory")


def exposure_host():
    return {"policy": network_metadata("owned input/forward hook inventory"),
            "listeners": inventory_ports()["machines"]}


def exposure_overlay():
    return {**network_metadata("local VXLAN interfaces and rules"),
            "enrolled_daemons_listening_on_udp": inventory_ports()["machines"]}


def installed_policy_observation():
    metadata = network_metadata("read-only rule inspection after live setup attempts")
    foreign = foreign_rules()
    for machine, report in zip(MACHINES, metadata["machines"]):
        rendered = [row["rule"] for row in firewall(machine) if row.get("rule", {}).get("chain") == "forward"]
        report["forward_terminal_verdicts"] = [
            next(iter(expression))
            for rule in rendered[-2:] for expression in rule["expr"]
            if isinstance(expression, dict) and any(key in expression for key in ("accept", "reject", "drop"))
        ]
        report["contains_ordinary_connection_tracking_expression"] = any(
            '"ct"' in json.dumps(rule) for rule in rendered)
        report["foreign_definitions"] = foreign[machine]["rules_and_definitions"]
        report["foreign_normalized_sha256"] = foreign[machine]["normalized_sha256"]
    return {**metadata, "traffic_sent": False,
            "policy_builder_source": pinned_source("net/policy.rs", ("table inet", "reject", "established,related")),
            "policy_application_source": pinned_source("net/mod.rs", ("policy::render", "nft"))}


def ready(pod, count=1, seconds=38):
    def instances():
        found = [i for i in pod.instances() if str(i.status).lower() == "ready"]
        return found if len(found) == count else None
    return wait_for(instances, seconds=seconds, pause=0.25, label=f"{pod.name} Ready replica count {count}")


def foreign_rules():
    def clean(value):
        if isinstance(value, dict):
            return {key: clean(child) for key, child in value.items()
                    if key not in {"packets", "bytes", "handle", "index"}}
        if isinstance(value, list):
            return [clean(child) for child in value]
        return value

    ret = {}
    for machine in MACHINES:
        rows = [clean(row) for row in firewall(machine, table=False)
                if isinstance(row, dict) and any(
                    key in {"table", "chain", "rule"} and
                    isinstance(value, dict) and value.get("table", value.get("name")) != "nca"
                    for key, value in row.items())]
        ret[machine] = {"rules_and_definitions": len(rows),
                        "normalized_sha256": sha(json.dumps(rows, sort_keys=True).encode())}
    return ret


def policy_lifecycle():
    local, remote = TAG + "-client", TAG + "-service"
    conn_name = TAG + "-http"
    before = foreign_rules()
    with connect() as cluster:
        cli = nca.Pod("client", "busybox:stable", command=["sleep", "180"],
                      resources=nca.Resources(cpu=0.1, memory="24Mi"),
                      placement=nca.Placement(cells=["review-outside"]))
        server = nca.Pod("web", "nginx:stable-alpine", ports=[80],
                         resources=nca.Resources(cpu=0.15, memory="64Mi"),
                         placement=nca.Placement(cells=["review-drain"]),
                         readiness=nca.HealthCheck.http("/", port=80, interval="1s", timeout="1s"))
        cluster.apply(nca.Blueprint(apps=[nca.App(local, pods=[cli]), nca.App(remote, pods=[server])]))
        try:
            local_handle = cluster.apps.get(local).pods.get("client")
            remote_handle = cluster.apps.get(remote).pods.get("web")
            (client,), (target,) = ready(local_handle, seconds=80), ready(remote_handle, seconds=80)
            source = MACHINES[int(str(client.machine_id), 16) - 1]
            old_ip = str(client.ip)
            address = str(target.ip)

            def rule_present():
                return any(old_ip in json.dumps(row) and address in json.dumps(row)
                           for row in firewall(source))

            initial_permit = rule_present()
            started = time.monotonic()
            cluster.connections.create(nca.Connection(f"{local}/client", f"{remote}/web",
                                                       ports=[80], name=conn_name))
            wait_for(rule_present, seconds=10, label="active declared connection permit")
            permit_delay = time.monotonic() - started
            http_ok = client.exec(["wget", "-q", "-T", "4", "-O", "/dev/null", f"http://{address}:80/"])
            assert http_ok.exit_code == 0, http_ok.exit_code
            removed_at = time.monotonic()
            cluster.connections.delete(conn_name)
            ack = time.monotonic()
            wait_for(lambda: not rule_present(), seconds=10, label="withdrawn connection permit")
            withdrawal = time.monotonic()-ack
            after = foreign_rules()
            local_handle.scale(0)
            wait_for(lambda: all(str(i.status).lower() != "ready" for i in local_handle.instances()),
                     seconds=25, label="old ready image retired")
            local_handle.scale(1)
            (replacement,) = ready(local_handle, seconds=80)
            retained_rule = any(str(replacement.ip) in json.dumps(row) and address in json.dumps(row)
                                for row in firewall(source))
            return {
                "cross_machine": client.machine_id != target.machine_id,
                "matching_permit_before_admission": initial_permit,
                "approved_http_exit": http_ok.exit_code, "permit_installed_s": permit_delay,
                "withdrawal_request_s": ack-removed_at, "matching_permit_removed_after_response_s": withdrawal,
                "post_withdrawal_traffic_sent": False, "replacement_ready": True,
                "replacement_reused_original_ip": str(replacement.ip) == old_ip,
                "old_destination_allow_for_replacement": retained_rule,
                "foreign_rule_and_definition_counts": {k: v["rules_and_definitions"] for k, v in before.items()},
                "foreign_rules_unchanged": before == after,
                "owned_filters": network_metadata("stable installed forward policy")["machines"],
            }
        finally:
            try:
                cluster.connections.delete(conn_name)
            except nca.NotFoundError:
                pass
            cluster.apps.delete(local)
            cluster.apps.delete(remote)


def hostpath_positive():
    name = TAG + "-mount"
    folder = "/mnt/" + name
    machine = MACHINES[1]
    vm(machine, "mkdir", "-m", "700", folder)
    desired = nca.Volume("fixture", type="persistent", scope="app",
                         driver=nca.StorageDriver("hostpath", path=folder), retain=False)
    pod = nca.Pod("work", "busybox:stable", command=["sleep", "120"],
                  mounts=[nca.Mount("fixture", "/review")],
                  placement=nca.Placement(cells=["review-outside"]))
    with connect() as cluster:
        cluster.apply(nca.Blueprint(apps=[nca.App(name, pods=[pod], volumes=[desired])]))
        try:
            (instance,) = ready(cluster.apps.get(name).pods.get("work"))
            marker = uuid.uuid4().hex
            result = instance.exec(["sh", "-ec", f"printf %s {marker} > /review/marker"])
            assert result.exit_code == 0
            present = vm(machine, "sha256sum", folder + "/marker").stdout.decode().split()[0]
            assert present == sha(marker.encode())
            return {"allowed_absolute_hostpath": True, "pod_to_same_host_file_sha256_matches": True}
        finally:
            cluster.apps.delete(name)


def encodings(value):
    raw = value.encode()
    return raw, raw.hex().encode(), base64.b64encode(raw), base64.urlsafe_b64encode(raw)


def sample_command_lines(values, operation):
    count = 0
    hits = 0
    stop = threading.Event()
    ready_event = threading.Event()

    def capture():
        nonlocal hits, count
        while not stop.is_set():
            for entry in Path("/proc").glob("[0-9]*/cmdline"):
                try:
                    args = entry.read_bytes()
                except (PermissionError, FileNotFoundError, ProcessLookupError):
                    continue
                hits += sum(value.encode() in args for value in values)
            count += 1
            ready_event.set()
            stop.wait(0.01)

    watcher = threading.Thread(target=capture, daemon=True)
    watcher.start()
    try:
        assert ready_event.wait(2)
        operation()
    finally:
        stop.set()
        watcher.join(2)
    return count, hits


def secret_command_channel():
    values = [secret_value() for _ in range(3)]
    names = [f"{TAG}-stdin-{index}" for index in range(3)]
    with connect() as cluster, cli_context() as (env, _):
        def set_all():
            for name, value in zip(names, values):
                run(str(CLI), "--context", "owned", "secret", "set", name, data=(value+"\n").encode(), env=env)
        try:
            samples, hits = sample_command_lines(values, set_all)
            rows = {r.get("name") for r in items("/v1/secrets")}
            assert all(name in rows for name in names)
            help_text = run(str(CLI), "secret", "set", "--help").stdout.decode()
            paths = []
            with connect() as measured:
                transport = measured._transport
                original = transport._exchange

                def track(index, method, uri, payload, headers):
                    paths.append(uri)
                    return original(index, method, uri, payload, headers)

                transport._exchange = track
                for name, value in zip(names, values):
                    measured.secrets.set(name, value)
                    measured.secrets.rotate(name, secret_value())
            return {"set_from_stdin": len(names), "local_proc_samples": samples, "sentinel_arguments": hits,
                    "sdk_urls_checked": len(paths), "sentinel_urls": sum(v in p for v in KNOWN[1:] for p in paths),
                    "value_flag_in_help": "--value" in help_text}
        finally:
            for name in names:
                try:
                    cluster.secrets.delete(name)
                except nca.NotFoundError:
                    pass


def secret_removal():
    name = TAG + "-delete"
    with connect() as cluster:
        cluster.secrets.set(name, secret_value())
        counts = []
        for machine in MACHINES:
            data = wait_for(lambda: sqlite(machine, f"SELECT length(ciphertext) bytes FROM secret WHERE name='{name}'"))
            counts.append(data[0]["bytes"])
        started = time.monotonic()
        cluster.secrets.delete(name)
        for machine, host in zip(MACHINES, HOSTS):
            wait_for(lambda: not sqlite(machine, f"SELECT name FROM secret WHERE name='{name}'"), seconds=6)
            wait_for(lambda: all(r.get("name") != name for r in items("/v1/secrets", host=host)), seconds=6)
        return {"encrypted_storage_bytes_before_delete": counts, "rows_and_listing_absent_on_three_voters": True,
                "all_visible_s": time.monotonic()-started}


def concealed_workloads():
    name, direct, independent = TAG + "-payload", TAG + "-uses-secret", TAG + "-ordinary"
    one, two = secret_value(), secret_value()
    api_shapes = ["/v1/secrets", "/v1/blueprint", "/v1/events?limit=100", "/v1/metrics", "/v1/status"]
    with connect() as cluster:
        cluster.secrets.set(name, one)
        pod_specs = [nca.Pod(f"sample-{index}", "busybox:stable", replicas=2, command=["sleep", "360"],
                             placement=nca.Placement(cells=["review-outside"]),
                             resources=nca.Resources(cpu=0.1, memory="24Mi"))
                     for index in range(2)]
        other = nca.Pod("work", "busybox:stable", command=["sleep", "360"],
                        placement=nca.Placement(cells=["review-drain"]),
                        resources=nca.Resources(cpu=0.1, memory="24Mi"))
        cluster.apply(nca.Blueprint(apps=[nca.App(direct, pods=pod_specs, secrets={"FOLLOWUP_SECRET": name}),
                                         nca.App(independent, pods=[other])]))
        try:
            app = cluster.apps.get(direct)
            referenced = [app.pods.get(p.name) for p in pod_specs]
            outsider = cluster.apps.get(independent).pods.get("work")
            (ordinary,) = ready(outsider, seconds=70)
            output = ordinary.exec(["sh", "-ec", 'test -z "$FOLLOWUP_SECRET"'])
            assert output.exit_code == 0

            def verify(instances, value):
                references = []
                for inst in instances:
                    got = inst.exec(["sh", "-ec", 'printf %s "$FOLLOWUP_SECRET" | sha256sum'])
                    references.append(got.exit_code == 0 and got.stdout.split()[0] == sha(value.encode()))
                return references

            old = [i for pod in referenced for i in ready(pod, 2, seconds=70)]
            pre = verify(old, one)
            old_generations = [pod.refresh().generation for pod in referenced]
            old_independent = outsider.refresh().generation
            start = time.monotonic()
            cluster.secrets.rotate(name, two)
            wait_for(lambda: all(pod.refresh().generation == old_gen + 1
                                 for pod, old_gen in zip(referenced, old_generations)), seconds=30,
                     label="exactly one generation advance on both referencing pods")
            def fresh_ready(pod, generation):
                matches = [i for i in pod.instances() if str(i.status).lower() == "ready" and i.generation == generation]
                return matches if len(matches) == 2 else None
            phase_deadline = start + 180
            fresh = []
            while time.monotonic() < phase_deadline:
                snapshots = [fresh_ready(pod, generation + 1)
                             for pod, generation in zip(referenced, old_generations)]
                if all(snapshots):
                    fresh = [instance for group in snapshots for instance in group]
                    break
                time.sleep(0.35)
            if not fresh:
                return {"four_original_values_match_in_containers": all(pre),
                        "rotation_raises_exactly_one_generation": True,
                        "old_instance_generations": [instance.generation for instance in old],
                        "final_instance_generations_and_states":
                            [[{"generation": i.generation, "status": str(i.status)}
                              for i in pod.instances()] for pod in referenced],
                        "elapsed_after_rotation_s": time.monotonic()-start,
                        "all_four_replaced_within_180_s": False}
            replacement_elapsed = time.monotonic()-start
            post = verify(fresh, two)
            assert len(pre) == len(post) == 4 and all(pre) and all(post)
            (still_ordinary,) = ready(outsider)
            job = app.jobs.create(nca.Job("validate-secret", "busybox:stable",
                                          command=["sh", "-ec", 'printf %s "$FOLLOWUP_SECRET" | sha256sum']))
            assert job.wait("25s").state == "succeeded"
            job_matches = any(line.split()[0] == sha(two.encode()) for line in job.logs() if line.split())
            storage = []
            for machine in MACHINES:
                (record,) = sqlite(machine, f"SELECT version, length(ciphertext) size, hex(ciphertext) bits "
                                            f"FROM secret WHERE name='{name}'")
                ciphertext = bytes.fromhex(record.pop("bits"))
                storage.append({**record, "sentinel_found": any(part in ciphertext for value in (one, two)
                                                               for part in encodings(value))})
            replies = [api(host, "GET", path) for host in HOSTS for path in api_shapes]
            assert all(code == 200 for code, _ in replies)
            logs = [vm(machine, "journalctl", "--no-pager", "-u", "nca", "-n", "200").stdout
                    for machine in MACHINES]
            looks = [body for _, body in replies] + logs
            misses = sum(part in body for part in set(encodings(one)+encodings(two)) for body in looks)
            return {"four_original_values_match_in_containers": all(pre),
                    "four_rotated_values_match_in_containers": all(post),
                    "rotation_raises_exactly_one_generation": True,
                    "all_four_replaced_within_180_s": replacement_elapsed < 180,
                    "non_referencing_pod_kept_generation": outsider.refresh().generation == old_independent,
                    "non_referencing_pod_kept_ip": still_ordinary.ip == ordinary.ip,
                    "non_referencing_variable_absent": True, "job_new_value_digest_matches": job_matches,
                    "elapsed_after_rotation_s": replacement_elapsed, "encrypted_rows": storage,
                    "normal_response_bodies": len(replies), "recent_daemon_log_streams": len(logs),
                    "sentinel_occurrences_in_responses_and_logs": misses}
        finally:
            cluster.apps.delete(direct)
            cluster.apps.delete(independent)
            cluster.secrets.delete(name)


def named_variable_positive():
    name, direct, independent = TAG + "-initial", TAG + "-uses-initial", TAG + "-unused"
    value = secret_value()
    initial_digest = sha(value.encode())
    with connect() as cluster:
        cluster.secrets.set(name, value)
        pods = [
            nca.Pod(f"sample-{index}", "busybox:stable", replicas=2, command=["sleep", "180"],
                    resources=nca.Resources(cpu=0.1, memory="24Mi"),
                    placement=nca.Placement(cells=[cell]))
            for index, cell in enumerate(("review-outside", "review-drain"))
        ]
        isolated = nca.Pod("work", "busybox:stable", command=["sleep", "180"],
                           resources=nca.Resources(cpu=0.1, memory="24Mi"),
                           placement=nca.Placement(cells=["review-outside"]))
        cluster.apply(nca.Blueprint(apps=[nca.App(direct, pods=pods, secrets={"FOLLOWUP_SECRET": name}),
                                         nca.App(independent, pods=[isolated])]))
        try:
            app = cluster.apps.get(direct)
            cmd = ["sh", "-ec", 'printf %s "$FOLLOWUP_SECRET" | sha256sum']
            active = [instance for pod in pods for instance in ready(app.pods.get(pod.name), 2, seconds=70)]
            digests = []
            for instance in active:
                observed = instance.exec(cmd)
                digests.append(observed.exit_code == 0 and observed.stdout.split()[0] == initial_digest)
            (outside,) = ready(cluster.apps.get(independent).pods.get("work"), seconds=70)
            own = outside.exec(["sh", "-ec", 'test -z "$FOLLOWUP_SECRET"'])
            job = app.jobs.create(nca.Job("validate-initial", "busybox:stable", command=cmd))
            state = job.wait("35s").state
            job_digest = any(line.split()[0] == initial_digest for line in job.logs() if line.split())
            return {"referencing_container_digests_match": digests,
                    "referencing_containers_on_distinct_machines": len({i.machine_id for i in active}),
                    "unreferenced_container_variable_absent": own.exit_code == 0,
                    "authorized_job_state": state, "authorized_job_secret_digest_matches": job_digest}
        finally:
            cluster.apps.delete(direct)
            cluster.apps.delete(independent)
            cluster.secrets.delete(name)


def stored_and_returned_secret_bytes():
    name = TAG + "-bytes"
    initial, replacement = secret_value(), secret_value()
    routes = ("/v1/secrets", "/v1/blueprint", "/v1/events?limit=100", "/v1/metrics", "/v1/status")
    subjects = set(encodings(initial) + encodings(replacement))
    with connect() as cluster:
        cluster.secrets.set(name, initial)
        cluster.secrets.rotate(name, replacement)
        backup = f"/tmp/{name}.backup"
        try:
            ciphertext_by_node = []
            http_responses = []
            for machine, host in zip(MACHINES, HOSTS):
                (record,) = wait_for(lambda: sqlite(machine, f"SELECT version, hex(ciphertext) bits "
                                                     f"FROM secret WHERE name='{name}' AND version>=2"))
                ciphertext = bytes.fromhex(record["bits"])
                ciphertext_by_node.append({"version": record["version"], "ciphertext_size": len(ciphertext),
                                           "plaintext_or_encoding_present": any(v in ciphertext for v in subjects)})
                http_responses.extend(api(host, "GET", route) for route in routes)
            assert all(code == 200 for code, _ in http_responses)
            vm(MACHINES[0], "nca", "--json", "cluster", "backup", backup)
            backup_bytes = vm(MACHINES[0], "cat", backup, timeout=16).stdout
            journal = [vm(node, "journalctl", "--no-pager", "-u", "nca", "-n", "200").stdout for node in MACHINES]
            return {"replicated_rows": ciphertext_by_node,
                    "checked_response_count": len(http_responses), "checked_recent_journals": len(journal),
                    "response_sentinel_hits": sum(v in body for _, body in http_responses for v in subjects),
                    "journal_sentinel_hits": sum(v in body for body in journal for v in subjects),
                    "backup_size": len(backup_bytes), "fixture_sentinels_in_backup_bytes":
                        sum(part in backup_bytes for part in subjects)}
        finally:
            vm(MACHINES[0], "rm", "-f", "--", backup, check=False)
            cluster.secrets.delete(name)


def declared_secret_generations():
    name = TAG + "-declared"
    referenced, unreferenced = name + "-referenced", name + "-independent"
    pod = nca.Pod("work", "busybox:stable", replicas=0, command=["true"])
    with connect() as cluster:
        cluster.secrets.set(name, secret_value())
        cluster.apply(nca.Blueprint(apps=[nca.App(referenced, pods=[pod], secrets={"FOLLOWUP_SECRET": name}),
                                         nca.App(unreferenced, pods=[pod])]))
        try:
            ref = cluster.apps.get(referenced).pods.get("work")
            other = cluster.apps.get(unreferenced).pods.get("work")
            before = ref.generation, other.generation
            cluster.secrets.rotate(name, secret_value())
            after = ref.refresh().generation, other.refresh().generation
            exported = next(app for app in cluster.blueprint.get().apps if app.name == referenced)
            (row,) = sqlite(MACHINES[0], f"SELECT version FROM secret WHERE name='{name}'")
            pinned = sqlite(MACHINES[0], f"SELECT generation, version FROM pinned_secret WHERE app='{referenced}' "
                                         f"AND secret='{name}' ORDER BY generation DESC LIMIT 1")
            return {"declared_env_to_secret_reference_preserved": exported.secrets == {"FOLLOWUP_SECRET": name},
                    "generations_before": before, "generations_after": after,
                    "referencing_generation_advanced_once": after[0] == before[0]+1,
                    "independent_generation_unchanged": after[1] == before[1],
                    "current_secret_version": row["version"], "newest_pin_metadata": pinned,
                    "requested_workload_replicas": 0}
        finally:
            cluster.apps.delete(referenced)
            cluster.apps.delete(unreferenced)
            cluster.secrets.delete(name)


def trusted_read_boundary():
    with connect() as cluster, credential(cluster, "read", expires_in="10m") as token:
        clean = [status(host, token.token)["id"] for host in HOSTS]
        # A normal signed-out status interaction, once against the owned endpoint.
        code, reply = api(HOSTS[0], "GET", "/v1/status", token=None)
        decoded = json.loads(reply)
        return {"authorized_reads": len(clean), "same_cluster": len(set(clean)) == 1,
                "unsigned_status_http": code, "signed_out_error": decoded.get("error", {}).get("code"),
                "resource_data_returned_signed_out": "id" in decoded}


def live_revoke():
    with connect() as cluster:
        token = create_token(cluster, "read", expires_in="10m")
        before = [status(host, token.token)["id"] for host in HOSTS]
        cluster.tokens.revoke(token.id)
        acknowledged = time.monotonic()
        observations = []
        for host in HOSTS:
            code, reply = api(host, "GET", "/v1/status", token=token.token)
            observations.append({"http": code, "elapsed_s": time.monotonic() - acknowledged,
                                 "error": json.loads(reply).get("error", {}).get("code")})
        return {"status_succeeded_before_revoke": len(set(before)) == 1,
                "first_standard_post_revoke_read_per_endpoint": observations}


def grants_lifecycle():
    name = TAG + "-role"
    with connect() as cluster:
        cluster.roles.create(nca.Role(name, permissions=["apps.read"]))
        try:
            with credential(cluster, name, expires_in="10m") as token:
                # Check the documented read operation as its own capability.
                prior = [api(host, "GET", "/v1/apps?limit=1", token=token.token)[0] for host in HOSTS]
                cluster.roles.update(name, nca.Role(name, permissions=[]))
                started = time.monotonic()
                revoked = []
                for host in HOSTS:
                    code, response = api(host, "GET", "/v1/apps?limit=1", token=token.token)
                    revoked.append({"status": code, "elapsed_s": time.monotonic()-started,
                                    "code": json.loads(response).get("error", {}).get("code")})
                cluster.roles.update(name, nca.Role(name, permissions=["apps.read"]))
                restored = [api(host, "GET", "/v1/apps?limit=1", token=token.token)[0] for host in HOSTS]
                return {"normal_read_before_change": prior, "first_reads_after_permission_removed": revoked,
                        "normal_read_after_permission_restored": restored}
        finally:
            cluster.roles.delete(name)


def join_scope_metadata():
    with connect() as cluster, credential(cluster, "join", expires_in="10m", max_uses=1) as token:
        observations = []
        for host in HOSTS:
            (row,) = [row for row in items("/v1/tokens", host=host) if row["id"] == token.id]
            observations.append({"scope": row.get("scope", row.get("role")), "remaining_uses": row.get("uses_left"),
                                 "listed_bearer": token.token.encode() in json.dumps(row).encode()})
        return {"issued_only_join_scope": observations, "presented_join_token_outside_enrollment": False}


def token_storage():
    with connect() as cluster, credential(cluster, "admin", expires_in="10m") as admin_token, \
            credential(cluster, "read", expires_in="10m") as reader, \
            credential(cluster, "join", expires_in="10m", max_uses=1) as joiner:
        created = [admin_token, reader, joiner]
        snapshots = [json.dumps(items("/v1/tokens", host=host)).encode() for host in HOSTS]
        hashes = []
        for token in created:
            bearer = join_data(token.token)["bearer"] if token.token.startswith("ncaj_") else token.token
            KNOWN.append(bearer)
            per_voter = []
            for machine in MACHINES:
                (saved,) = wait_for(lambda: sqlite(machine, f"SELECT hex(hash) digest FROM token WHERE id = '{token.id}'"))
                stored = saved["digest"].lower()
                # Join token transport wraps the bare token; preserve that distinction in the witness.
                per_voter.append({"sha256_of_public_bearer_matches": stored == sha(token.token.encode()),
                                  "sha256_of_authenticated_bearer_matches": stored == sha(bearer.encode()),
                                  "sha256_byte_count": len(bytes.fromhex(stored)),
                                  "any_hash_in_list": any(stored.encode() in snapshot.lower() for snapshot in snapshots)})
            hashes.append(per_voter)
        return {"issued_distinct_tokens": len({t.id for t in created}), "hash_metadata_by_scope_and_voter": hashes,
                "created_bearers_visible_in_list": sum(t.token.encode() in b for t in created for b in snapshots)}


def read_role_access():
    with connect() as cluster, credential(cluster, "read", expires_in="10m") as reader:
        name = TAG + "-readonly"
        revision = status()["revision"]
        statuses = {}
        for path in ("/v1/status", "/v1/apps", "/v1/machines", "/v1/secrets", "/v1/blueprint"):
            statuses[path] = api(HOSTS[0], "GET", path, token=reader.token)[0]
        plan = api(HOSTS[0], "POST", "/v1/blueprint/plan", token=reader.token, body={})[0]
        deny, response = api(HOSTS[0], "PUT", f"/v1/secrets/{name}", token=reader.token,
                             body={"value": secret_value()})
        if deny < 300:
            cluster.secrets.delete(name)
        return {"authorized_reads": statuses, "read_only_plan_http": plan,
                "one_ordinary_denied_secret_write_http": deny, "denial_code": json.loads(response).get("error", {}).get("code"),
                "revision_unchanged": status()["revision"] == revision,
                "secret_absent_after_check": all(r.get("name") != name for r in items("/v1/secrets"))}


def custom_role_positive():
    names = [TAG + "-viewer", TAG + "-deployer"]
    app_name = TAG + "-role-use"
    with connect() as cluster:
        cluster.apply(nca.Blueprint(apps=[nca.App(app_name, pods=[
            nca.Pod("work", "busybox:stable", replicas=0, command=["sleep", "30"])
        ])]))
        for name, permissions in zip(names, (["apps.read", "pods.read"], ["apps.read", "pods.write"])):
            cluster.roles.create(nca.Role(name, permissions=permissions))
        try:
            with credential(cluster, names[0], expires_in="10m") as viewer, \
                    credential(cluster, names[1], expires_in="10m") as deployer:
                path = f"/v1/apps/{app_name}/pods/work"
                view = api(HOSTS[0], "GET", path, token=viewer.token)[0]
                scaled = api(HOSTS[1], "POST", path + ":scale", token=deployer.token, body={"replicas": 1})[0]
                revision = cluster.apps.get(app_name).pods.get("work").spec.replicas
                return {"viewer_pod_read_http": view, "deployer_scale_http": scaled, "deployed_replica_count": revision}
        finally:
            for name in names:
                cluster.roles.delete(name)
            cluster.apps.delete(app_name)


def member_certificates():
    check = []
    for machine, host in zip(MACHINES, HOSTS):
        cert_metadata = cert(host)
        # Curl uses the enrolled member's own cert and key inside that machine.
        # Response bytes and private files stay inside the fixture process.
        script = ("set -eu; umask 077; tmp=$(mktemp -d); trap 'rm -f \"$tmp/cert\" \"$tmp/key\"; rmdir \"$tmp\"' EXIT; "
                  "db=/var/lib/nca/local.db; "
                  "sqlite3 -readonly \"$db\" \"SELECT CAST(value AS TEXT) FROM identity WHERE key='cert.pem'\" > \"$tmp/cert\"; "
                  "sqlite3 -readonly \"$db\" \"SELECT CAST(value AS TEXT) FROM identity WHERE key='key.pem'\" > \"$tmp/key\"; "
                  "id=$(sqlite3 -readonly \"$db\" \"SELECT CAST(value AS TEXT) FROM identity WHERE key='machine_id'\"); "
                  "curl --silent --show-error --max-time 8 --output /dev/null --write-out '%{http_code}' "
                  "--cacert /var/lib/nca/tls/ca.pem --cert \"$tmp/cert\" --key \"$tmp/key\" "
                  "\"https://$1:7400/peer/v1/view?machine=$id&cursor=0\"")
        own = vm(machine, "sh", "-ec", script, "--", host, check=False)
        check.append({"certificate_validated_by_address": bool(cert_metadata["peer"]), "machine_self_view_http":
                      own.stdout.decode().strip(), "curl_exit": own.returncode})
    return {"selected_enrolled_identity_only": True, "peer_observations": check}


def certificate_validity():
    ca_expiry = subprocess.run(["openssl", "x509", "-in", str(CA), "-noout", "-enddate"],
                               capture_output=True, check=True, timeout=8).stdout.decode().strip().split("=", 1)[1]
    ca_until = ssl.cert_time_to_seconds(ca_expiry)
    remaining = []
    for host in HOSTS:
        metadata = cert(host)
        dates = metadata["peer"]
        leaf_until = ssl.cert_time_to_seconds(dates["notAfter"])
        remaining.append({"not_after_utc": datetime.fromtimestamp(leaf_until, timezone.utc).isoformat(),
                          "valid_for_seconds": int(leaf_until - time.time()),
                          "ca_expires_later": ca_until > leaf_until, "negotiated_tls": metadata["tls"],
                          "sha256": metadata["leaf_sha256"]})
    return {"ca_not_after_utc": datetime.fromtimestamp(ca_until, timezone.utc).isoformat(),
            "verified_machine_certificates": remaining}


def legitimate_webhook():
    signing = secret_value().encode()
    captured = []
    installed = TAG + "-signed"
    with connect() as cluster:
        # The receiver binds only the owned bridge gateway and an ephemeral port.
        class Receiver(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                payload = self.rfile.read(int(self.headers["Content-Length"]))
                fields = dict(part.split("=", 1) for part in self.headers.get("X-NCA-Signature", "").split(",")
                              if "=" in part)
                at = fields.get("t", "")
                signature = hmac.new(signing, at.encode()+b"."+payload, hashlib.sha256).hexdigest()
                captured.append({"body_bytes": len(payload), "signature_header_present": bool(fields),
                                 "verified": hmac.compare_digest(signature, fields.get("v1", "")),
                                 "timestamp_field_is_numeric": at.isdigit(), "body_mentions_signing_value": signing in payload})
                self.send_response(204)
                self.end_headers()

        with ThreadingHTTPServer(("172.31.227.1", 0), Receiver) as server:
            server.timeout = 1
            worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
            worker.start()
            cluster.secrets.set(installed, signing.decode())
            webhook = nca.Webhook(installed, f"http://172.31.227.1:{server.server_port}/owned",
                                  ["app.created"], nca.Secret(installed))
            try:
                cluster.webhooks.create(webhook)
                cluster.webhooks.test(installed)
                wait_for(lambda: captured, seconds=15)
                return {"approved_receiver": True, "normal_signed_test_deliveries": captured.copy()}
            finally:
                cluster.webhooks.delete(installed)
                cluster.secrets.delete(installed)
                server.shutdown()
                worker.join(2)


def action_audit():
    name = TAG + "-audited"
    started = datetime.now(timezone.utc)
    with connect() as cluster:
        events_before = list(cluster.events.list())
        cursor = events_before[-1].cursor if events_before else 0
        token = create_token(cluster, "read", expires_in="10m")
        cluster.tokens.revoke(token.id)
        cluster.roles.create(nca.Role(name, permissions=["apps.read"]))
        cluster.roles.update(name, nca.Role(name, permissions=["pods.read"]))
        cluster.roles.delete(name)
        old, replacement = secret_value(), secret_value()
        cluster.secrets.set(name, old)
        cluster.secrets.rotate(name, replacement)
        cluster.secrets.delete(name)
        backup = f"/tmp/{name}.backup"
        ck = vm(MACHINES[0], "nca", "--json", "cluster", "backup", backup)
        actual_mode = vm(MACHINES[0], "stat", "-c", "%a", backup).stdout.decode().strip()
        vm(MACHINES[0], "rm", "-f", "--", backup)
        start_query = started.strftime("%Y-%m-%d %H:%M:%S UTC")
        control = name + "-event-control"
        cluster.apps.create(nca.App(control))
        time.sleep(5)
        logs = [vm(machine, "journalctl", "--no-pager", "-u", "nca", "--since", start_query).stdout
                for machine in MACHINES]
        events = items(f"/v1/events?cursor={cursor}&limit=100")
        relevant = [row for row in events if json.dumps(name) in json.dumps(row) or token.id in json.dumps(row)]
        control_events = [row for row in events if control in json.dumps(row)]
        cluster.apps.delete(control)
        needle_set = set(sum((encodings(value) for value in (old, replacement, token.token)), ()))
        target = re.compile(rb"(?<![\w-])" + re.escape(name.encode()) + rb"(?![\w-])")
        return {"operations_issued": ["token.create", "token.revoke", "role.create", "role.update", "role.delete",
                                      "secret.set", "secret.rotate", "secret.delete", "backup"],
                "backup_mode_returned": actual_mode, "backup_exit": ck.returncode,
                "event_cursor_before_actions": cursor, "events_after_cursor_checked": len(events),
                "ordinary_positive_event_control": [row.get("type") for row in control_events],
                "committed_matching_event_types": sorted(row.get("type", "") for row in relevant),
                "journal_subject_lines": sum(bool(target.search(line)) or token.id.encode() in line
                                             for log in logs for line in log.splitlines()),
                "fixture_value_occurrences_in_checked_logs_and_events":
                    sum(needle in payload for needle in needle_set for payload in
                        [*logs, json.dumps(relevant).encode()])}


def auth_warning_baseline():
    started = datetime.now(timezone.utc)
    code, response = api(HOSTS[0], "GET", "/v1/status", token=None)
    then = status(HOSTS[0])
    log = vm(MACHINES[0], "journalctl", "--no-pager", "-u", "nca",
             "--since", started.strftime("%Y-%m-%d %H:%M:%S UTC")).stdout
    warning_matches = sum(b"warning" in line.lower() and b"authentication" in line.lower()
                          for line in log.splitlines())
    return {"normal_signed_out_status_http": code, "signed_out_error": json.loads(response).get("error", {}).get("code"),
            "subsequent_authorized_status": bool(then["id"]), "matching_own_recent_warning_lines": warning_matches,
            "deliberately_generated_unauthenticated_requests": 1}


def sdk_verified_tls():
    with connect() as cluster:
        view = cluster.status()
        sock = cluster._transport._conn.sock
        assert isinstance(sock, ssl.SSLSocket)
        verified = sock.context.verify_mode == ssl.CERT_REQUIRED and sock.context.check_hostname
        return {"authorized_status": bool(view.id), "tls": sock.version(), "chain_and_hostname_required": verified,
                "leaf_sha256": sha(sock.getpeercert(binary_form=True))}


def sdk_endpoint_audit():
    reached = []
    active = True

    def hook(event, args):
        if active and event == "socket.connect" and isinstance(args[1], tuple):
            reached.append((args[1][0], args[1][1]))
    sys.addaudithook(hook)
    try:
        for host in HOSTS:
            with connect(hosts=[host]) as cluster:
                cluster.status()
                cluster.resources()
                list(cluster.apps.list())
                list(cluster.machines.list())
    finally:
        active = False
    expected = {(host, 7400) for host in HOSTS}
    return {"successful_normal_sdk_connections": len(reached), "distinct_tcp_destinations": sorted(set(reached)),
            "all_transports_configured": bool(reached) and set(reached) == expected}


def sdk_bearer_text():
    with connect() as cluster, credential(cluster, "read", expires_in="10m") as token:
        visible = []
        output = io.StringIO()
        stream = logging.StreamHandler(output)
        root = logging.getLogger()
        old_level = root.level
        root.setLevel(logging.DEBUG)
        root.addHandler(stream)
        try:
            with warnings.catch_warnings(record=True) as caught, connect(token.token) as read:
                warnings.simplefilter("always")
                values = [cluster, read, cluster.credentials, read.credentials, token, read.apps,
                          read.secrets, read.status(), read.resources(), *list(read.machines.list())]
                visible.extend(repr(item) for item in values)
                visible.extend(str(item) for item in values)
                visible.extend(str(w.message) for w in caught)
        finally:
            root.removeHandler(stream)
            root.setLevel(old_level)
        visible.append(output.getvalue())
        return {"repr_str_warning_debug_texts_tested": len(visible),
                "bearer_occurrences": sum(value in text for value in (ADMIN, token.token) for text in visible)}


def sdk_reference_only():
    names = [f"{TAG}-ref-{index}" for index in range(3)]
    values = [secret_value() for _ in range(6)]
    with connect() as cluster:
        try:
            returned = []
            for index, name in enumerate(names):
                returned += [cluster.secrets.set(name, values[index]), cluster.secrets.rotate(name, values[index+3]),
                             cluster.secrets.get(name)]
            listed = [s for s in cluster.secrets.list() if s.name in names]
            blueprint = nca.Blueprint(registries=[nca.Registry(TAG, "https://fixture.invalid",
                                      auth=nca.Credentials(username="owned", password=nca.Secret(names[0])))])
            samples = [repr(v).encode() for v in [*listed, *returned]]
            samples += [json.dumps(blueprint.to_dict()).encode(), repr(cluster.plan(blueprint)).encode()]
            count = sum(part in sample for value in values for part in encodings(value) for sample in samples)
            return {"secret_signature": list(inspect.signature(nca.Secret).parameters),
                    "set_rotate_get_return_values": len(returned), "listed_fixture_names": sorted(s.name for s in listed),
                    "reference_name_preserved": names[0] in json.dumps(blueprint.to_dict()),
                    "value_matches_in_structured_output": count}
        finally:
            for name in names:
                cluster.secrets.delete(name)


def sdk_import_observation():
    script = Path(__file__).with_name("audit_sdk_import.py")
    configs = []
    with tempfile.TemporaryDirectory(dir=PRIVATE) as directory:
        folder = Path(directory)
        (folder / "nca").mkdir()
        (folder / "nca/contexts.json").write_text('{"contexts":{}}')
        (folder / "unreadable").mkdir(mode=0o000)
        for key, values in [("profile-only", {"XDG_CONFIG_HOME": directory}),
                            ("proxy-unreadable-home", {"XDG_CONFIG_HOME": directory,
                                                       "HOME": str(folder / "unreadable"),
                                                       "HTTPS_PROXY": "http://127.0.0.1:36777"})]:
            env = dict(os.environ, **values)
            control = run(sys.executable, "-I", "-B", str(script), "--without-sdk-import", env=env)
            child = run(sys.executable, "-I", "-B", str(script), env=env)
            controls = json.loads(control.stdout)
            configs.append({"environment": key, **json.loads(child.stdout),
                            "no_import_audited_events": controls["audited_events"],
                            "no_import_global_hooks_unchanged": controls["global_hooks_unchanged"]})
    return {"platform": sys.platform, "interpreter": sys.version.split()[0], "fresh_processes": configs}


# The shared operations below run once per invocation. Each row points to the
# same original timing and describes the clauses its observation can support.
CASES = {
    "SEC-001": (inventory_ports, 35, "Passive listener inventory on all three enrolled voters.",
                "Representative ingress lab, external port survey, DNS isolation and altered build."),
    "SEC-002": (joined_members, 35, "Verified three machine identities and matching committed voter records.",
                "Fresh enrollment matrix, refused invalid token states, simulated failover and model."),
    "SEC-003": (revoked_join_lifecycle, 35, "Issued and revoked a disposable one-use join token through the supported API.",
                "Lost enrollment reply, pre-join retry denial, duplicate/failover cases and model."),
    "SEC-004": (join_ca_fingerprint, 35, "Compared the locally issued join token fingerprint with the enrolled CA.",
                "Mismatched trust and abort-before-credential-send scenarios."),
    "SEC-005": (identity_key_boundaries, 45, "Checked recorded identities and scanned normal admin responses locally.",
                "Exhaustive peer/admin/output corpus, failed consensus commit, dropped reply and model."),
    "SEC-006": (signed_normal_gossip, 40, "Passively verified HMACs on ordinary SWIM datagrams from owned voters.",
                "Forgery/replay simulations and model, which require different checks."),
    "SEC-008": (ordinary_consensus_sample, 35, "Sampled ordinary authenticated status traffic across all voters.",
                "Untrusted connection and DNS saturation, heartbeat behavior under that load."),
    "SEC-009": (receipt_ownership, 40, "Verified receipt ownership and request-hash metadata for an authorized write.",
                "Cross-token receipt reuse, mixed-node receipts and model."),
    "SEC-010": (remote_cli_ca, 35, "Used the supported remote CLI context with the enrolled CA on normal routes.",
                "Wrong-server matrix and streamed command behavior during certificate verification failures."),
    "SEC-013": (exposure_origin, 45, "Inspected active forward hooks, policy metadata and VXLAN interface presence.",
                "Source authenticity under manipulated packets and adversarial overlay admission."),
    "SEC-014": (exposure_host, 65, "Inspected host listener binds and installed input and forwarding rules.",
                "Runtime denial across host-local paths and altered policy check."),
    "SEC-015": (exposure_overlay, 65, "Inspected owned overlay interfaces, installed rules and normal UDP listener metadata.",
                "Admission of untrusted overlay traffic and its altered policy check."),
    "SEC-016": (policy_lifecycle, 275, "Observed a supported Connection permit and an authorized inter-app HTTP request.",
                "Unpermitted cross-app TCP and UDP traffic across placements, and altered policy check."),
    "SEC-017": (policy_lifecycle, 275, "Replaced a normal fixture pod after withdrawing its former Connection.",
                "Force exact address reuse, establish denied flows and exercise altered policy."),
    "SEC-018": (policy_lifecycle, 275, "Timed disappearance of the specific installed permit after Connection removal.",
                "Actual data-flow withdrawal timing across the complete connection and workload matrix."),
    "SEC-019": (policy_lifecycle, 275, "Observed before, admitted and withdrawn policy snapshots during normal changes.",
                "Continuous packet-level proof during multiple concurrent policy changes and altered policy."),
    "SEC-020": (policy_lifecycle, 275, "Compared actual non-NCA firewall policy definitions before and after the Connection changes.",
                "Operator-rule reboot and reconfiguration matrix, and altered policy check."),
    "SEC-021": (hostpath_positive, 90, "Mounted an operator-owned absolute share and compared pod-written file bytes by digest.",
                "Forbidden path matrix, symlink redirection, revision invariants and altered build."),
    "SEC-022": (secret_command_channel, 85, "Used stdin for normal CLI secret writes and captured only SDK request-path metadata.",
                "Shell history proof and exhaustive command sampling with independent positive sampler control."),
    "SEC-023": (secret_removal, 70, "Read ciphertext presence and then deleted a disposable unreferenced secret.",
                "Before/after backup restore witnesses and recreation in a new container."),
    "SEC-024": (named_variable_positive, 270, "Compared named environment value digests in referencing pod containers and a job.",
                "Exhaustive on-disk scan and all workload topology/lifetime clauses."),
    "SEC-025": (concealed_workloads, 380, "Rotated one real secret and observed generation/value changes for referencing pods.",
                "Stateful versus stateless surge bounds, continuous lifetime sampling and complete workload corpus."),
    "SEC-026": (stored_and_returned_secret_bytes, 85, "Inspected replicated ciphertext and scanned a private backup and recent logs for sentinels.",
                "Full file and backup sweep, registry/webhook sentinels, compaction, restart, restore and altered storage."),
    "SEC-027": (stored_and_returned_secret_bytes, 85, "Scanned response and recent log bytes from a normal secret lifecycle for sentinel encodings.",
                "Full role/route matrix, registry and webhook workflows, verbose logs and altered debug output."),
    "SEC-028": (trusted_read_boundary, 35, "Compared normal authorized status with one signed-out status operation.",
                "All-route and token-state matrix, timing boundary, relay and altered authorization."),
    "SEC-029": (live_revoke, 35, "Measured the first status read on each voter after revoking its formerly authorized read token.",
                "Replicated write history and active stream termination, member trials, concurrency model and altered caching."),
    "SEC-030": (grants_lifecycle, 45, "Observed a normal custom role's grant, withdrawal and restoration across three voters.",
                "Delete propagation test, concurrent write trials, plain members and altered caching."),
    "SEC-031": (join_scope_metadata, 35, "Issued a one-use join token and checked its scope and use count from all three voters.",
                "Role/route enrollment isolation, enrolled control and scope-mutation test."),
    "SEC-032": (token_storage, 55, "Compared authorized token lists with replicated storage hash metadata.",
                "One thousand tokens, redacted same-key responses, persistent stores and backup scan."),
    "SEC-033": (read_role_access, 45, "Checked ordinary read/plan operations plus a single documented read-role write denial.",
                "Exhaustive authenticated GET/write routes, multiple node roles and altered authorization."),
    "SEC-034": (custom_role_positive, 65, "Issued narrowly scoped roles and used permitted pod reads and scaling.",
                "Whole route/role matrix, invalid/deleted built-ins, and broadened permission control."),
    "SEC-036": (member_certificates, 55, "Used enrolled certificates locally for their own normal peer view requests.",
                "Untrusted credential and mismatched identity matrices plus altered trust control."),
    "SEC-038": (certificate_validity, 35, "Verified the presented leaf validity and CA expiration on three voters.",
                "Simulated renewal, no-election guarantee, expiry warnings and altered renewal control."),
    "SEC-039": (legitimate_webhook, 55, "Verified the timestamped HMAC over a normal webhook test delivery to the owned receiver.",
                "Full delivery/redelivery population, tampering and replay-related controls."),
    "SEC-040": (legitimate_webhook, 55, "Confirmed that an approved ordinary receiver receives a configured delivery.",
                "Forbidden destinations, changed resolutions and redirects, including altered worker control."),
    "SEC-042": (action_audit, 65, "Ran supported token, role, secret and backup changes and scanned attributable audit data.",
                "Normal enrollment/removal and access-denial coverage, every actor/time field and altered audit control."),
    "SEC-043": (auth_warning_baseline, 35, "Observed a single normal signed-out status operation and the answering voter journal.",
                "Threshold, per-source rate and log-volume scenarios with the altered warning control."),
    "PYSEC-002": (sdk_verified_tls, 30, "Inspected the installed SDK's verified live TLS connection after an authorized call.",
                  "Plaintext listener, disallowed scheme and fallback scenarios, and altered transport."),
    "PYSEC-003": (sdk_endpoint_audit, 35, "Audited actual destinations of normal SDK calls on the configured endpoints.",
                  "Redirected calls and streams, proxy target census for full T8, and altered redirect handling."),
    "PYSEC-004": (sdk_bearer_text, 40, "Checked the installed SDK's normal public representations, warnings and debug records.",
                  "Full exception/failure corpus, controlled echoed headers and altered redaction."),
    "PYSEC-006": (sdk_reference_only, 45, "Used normal set, rotate, get and list operations, then scanned reference serialization.",
                  "Full reachable-object inventory after failed calls and altered request-retention control."),
    "PYSEC-008": (sdk_import_observation, 45, "Audited two fresh WSL installed-SDK import environments.",
                  "macOS and native Windows import audit, exact loader normalization and the altered import-time profile read."),
}


def assertions(ident, observed, outcome):
    if outcome in {"blocked_before_test", "timed_out"}:
        return "no", outcome
    applicability = {
        "SEC-002": "new_machine_record_committed" in observed,
        "SEC-003": (observed.get("ordinary_unregistered_join_attempt") and observed.get("membership_unchanged")
                    and observed.get("join_error_code") == "unauthenticated"
                    and observed.get("certificates_created") == 0),
        "SEC-004": observed.get("join_ca_fingerprint_matches") or observed.get("join_token_ca_fingerprint_matches"),
        "SEC-006": bool(observed.get("ordinary_datagrams_captured")),
        "SEC-008": False,
        "SEC-013": False,
        "SEC-014": False,
        "SEC-015": False,
        "SEC-016": observed.get("approved_http_exit") == 0 or (
            bool(observed.get("machines")) and all("reject" in row.get("forward_terminal_verdicts", [])
                                                   for row in observed["machines"])
        ),
        "SEC-017": observed.get("replacement_reused_original_ip"),
        "SEC-018": "matching_permit_removed_after_response_s" in observed,
        "SEC-019": False,
        "SEC-020": any(observed.get("foreign_rule_and_definition_counts", {}).values()),
        "SEC-031": "new_machine_record_committed" in observed,
        "SEC-042": bool(observed.get("ordinary_positive_event_control")),
    }
    if ident in applicability and not applicability[ident]:
        return "no", "partial_observed"
    known_failure = (
        ident == "SEC-038" and (
            observed.get("ca_expires_later_than_fresh_leaf") is False
            or any(row["ca_expires_later"] is False for row in observed.get("verified_machine_certificates", []))
        )
        or ident == "SEC-042" and observed.get("ordinary_positive_event_control")
        and not observed["committed_matching_event_types"] and observed["journal_subject_lines"] == 0
        or ident == "SEC-006" and observed.get("valid_hmac_sha256") != observed.get("ordinary_datagrams_captured")
        or ident == "SEC-025" and observed.get("all_four_replaced_within_180_s") is False
        or ident == "PYSEC-008" and any(
            "stdlib_loader_file" in sample["audited_events"]
            for sample in observed.get("fresh_processes", [])
        )
    )
    return "yes", "partial_fail" if known_failure else "partial_pass"


def publish():
    import csv

    testing = Path(__file__).resolve().parents[3]
    target = testing / "daemon/evidence/laptop-followup"
    target.mkdir(exist_ok=True, parents=True)
    evidence_file = target / "defensive-observations.jsonl"
    ledger_file = target / "defensive.jsonl"
    with (testing / "LAPTOP-FOLLOWUP.csv").open(newline="", encoding="utf-8-sig") as file:
        rows = list(csv.DictReader(file))
    passive = os.environ.get("NCA_DEFENSIVE_PASSIVE_POLICY") == "1"
    declared = os.environ.get("NCA_DEFENSIVE_DECLARED_SECRET") == "1"
    family = ("installed_policy_inspection" if passive else
              "declared_secret_version_inspection" if declared else "owned_defensive_followup")
    if passive:
        for ident in ("SEC-016", "SEC-017", "SEC-018", "SEC-019", "SEC-020"):
            CASES[ident] = (installed_policy_observation, 45,
                            "Inspected the installed forwarding verdicts and namespace-local firewall definitions.",
                            CASES[ident][3])
    if declared:
        for ident in ("SEC-024", "SEC-025"):
            CASES[ident] = (declared_secret_generations, 45,
                            "Applied a named secret reference on zero-replica specs and observed secret version and generation metadata.",
                            "Runtime environment delivery and comparisons in Ready pod and job containers, plus rollout bounds.")
    if os.environ.get("NCA_DEFENSIVE_OWNED_JOIN") == "1":
        for ident in ("SEC-002", "SEC-004", "SEC-005", "SEC-031", "SEC-038"):
            CASES[ident] = (new_owned_member, 150,
                            "Enrolled one disposable machine with a one-use join credential, the enrolled CA and normal TLS.",
                            CASES[ident][3])
    requested = set(sys.argv[2:])
    selected = [row["record_id"] for row in rows if row["record_id"] in CASES
                and (not requested or row["record_id"] in requested)]
    assert len(CASES) == 42 and selected, (len(CASES), selected)
    memo = {}
    counts = {}
    if ledger_file.is_file():
        for line in ledger_file.read_text().splitlines():
            earlier = json.loads(line)
            ident = earlier["id"]
            if earlier.get("retry_family") == family:
                counts[ident] = max(counts.get(ident, 0), earlier["retry_ordinal"])
    signal.signal(signal.SIGALRM, cutoff)
    for ident in selected:
        work, cap, detail, outstanding = CASES[ident]
        ordinal = counts.get(ident, 0) + 1
        if ordinal > 3:
            print(ident, "three attempts already recorded", flush=True)
            continue
        if work not in memo:
            started, timer = stamp(), time.monotonic()
            signal.setitimer(signal.ITIMER_REAL, cap)
            try:
                observation = work()
            except RowTimeout:
                outcome, observed = "timed_out", False
                observation = {"timeout": cap}
            except (AssertionError, AttributeError, OSError, KeyError, ValueError, TypeError, IndexError,
                    RuntimeError,
                    subprocess.SubprocessError, nca.ContainerAppsError) as error:
                outcome, observed = "blocked_before_test", False
                observation = {"setup_or_oracle_error": type(error).__name__,
                               "reason": redacted(str(error))[:600]}
            else:
                outcome, observed = "partial_observed", True
            finally:
                signal.setitimer(signal.ITIMER_REAL, 0)
            memo[work] = (started, round(time.monotonic()-timer, 4), outcome, observed, observation)
        started, elapsed, outcome, observed, observation = memo[work]
        product_assertion, outcome = assertions(ident, observation, outcome)
        record = {"id": ident, "attempt": f"Defensive observation {ordinal} ({work.__name__})",
                  "local_outcome": outcome, "started_utc": started, "elapsed_s": elapsed,
                  "enforced_cap_s": cap, "evidence": "daemon/evidence/laptop-followup/defensive-observations.jsonl",
                  "detail": detail if observed else "The selected fixture or oracle stopped before a defensible observation.",
                  "outstanding": outstanding, "product_assertion": product_assertion,
                  "source_identity": (SOURCE + "; " + SDK) if ident.startswith("PYSEC") else SOURCE,
                  "retry_family": family, "retry_ordinal": ordinal,
                  "method": "ordinary authorized operations and passive inspection"}
        with evidence_file.open("a", encoding="utf-8") as file:
            print(redacted(json.dumps({**record, "observation": observation}, ensure_ascii=False)), file=file)
        with ledger_file.open("a", encoding="utf-8") as file:
            print(json.dumps(record, ensure_ascii=False), file=file)
        print(ident, outcome, elapsed, flush=True)


if __name__ == "__main__":
    publish()
