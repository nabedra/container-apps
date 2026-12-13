#!/usr/bin/env python3
"""VDEP-006 on the candidate: seeded credentials never appear in NCA output.

Seeds a secret value, API keys, a registry password, a join token and a webhook key, drives the
operations the criteria list, keeps every output in memory, then scans API responses, previews,
history, watch events, controller and worker journals, CLI errors, diagnostic exports and the raw
backup for each canary in plaintext, JSON-escaped, base64 (and hex, URL) forms. Only redacted
counts and redacted match contexts are printed. Run it from the repository root in WSL with the
local fixture and two extra machines (`extra_machine.sh`: m5 joins the cluster, m6 hosts the control cluster) running:

    export LIVE_PREFIX=nca-p006 LIVE_SUBNET_PREFIX=172.31.203 PYTHONDONTWRITEBYTECODE=1
    coord=docs/testing/1.2.0/daemon/helpers/coordination
    export PYTHONPATH=sdk/python/src:$coord
    python3 $coord/VDEP-006/candidate_run.py SHA256 m5 m6 > results.jsonl
"""

import base64
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import secrets
import ssl
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time
from uuid import uuid4

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent), str(HERE.parent.parent / "storage" / "VVOL-003")]

from nabedra_container_apps import App, Cluster, Job, Secret, Volume, Webhook  # noqa: E402
from nabedra_container_apps._key import ApiKey  # noqa: E402
from nabedra_container_apps.webhook import verify  # noqa: E402

from callbacks import Device, containers, open_operation, poll  # noqa: E402
from canary_scan import ENCODINGS, Canary, Scan, control_fixture, forms_of  # noqa: E402
from v3_fixture import (FIXTURE, IMAGE, PORT, REGISTRY, SUBNET, VOTERS, WORK, Http, MutableTag,  # noqa: E402
                        endpoint, key_for, local, spec)

CONTROLLERS = VOTERS
BASE_MACHINES = ("m1", "m2", "m3", "m4")
INFORMATIONAL = {"at_rest"}
OUT = []


def emit(check, **data):
    line = json.dumps({"check": check, **data}, sort_keys=True)
    OUT.append(line)
    print(line, flush=True)


def wait(predicate, seconds=60, interval=0.5):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            result = predicate()
        except Exception:  # noqa: BLE001 - a poll tolerates a transient error
            result = None
        if result:
            return result
        time.sleep(interval)
    return None


def template(method, target):
    """The route shape of a request: IDs replaced, query dropped, no values."""
    path = target.split("?", 1)[0].strip("/").split("/")
    shaped = []
    for index, part in enumerate(path):
        if index == 2:
            _, colon, action = part.partition(":")
            part = "{id}" + colon + action
        shaped.append(part)
    return f"{method} /" + "/".join(shaped)


DIAGNOSTIC = ("/v3/info", "/v3/cluster/", "/v3/machines", "/v3/usage", "/v3/prices", "/v3/local/", "/v3/restore-authority")


def classify(method, target, status, body):
    """(group, label, exclusion) of one API response."""
    label = template(method, target)
    route = label.split(" ", 1)[1]
    if method == "POST" and route in ("/v3/tokens", "/v3/machines:invite") and status < 300:
        return "issuance", label, ("issuance response: the one-time API key, join token and bootstrap script "
                                   "are returned to the requester by design")
    if status >= 400:
        return "api_error", label, None
    if route == "/v3/deploy" and b'"review_token"' in body:
        return "preview", label, None
    if route.endswith("/history"):
        return "history", label, None
    if route.startswith("/v3/events") or route.endswith("/deliveries"):
        return "events", label, None
    if route.startswith("/v3/backup"):
        return "backup", label, None
    if route.endswith("/logs"):
        return "workload_logs", label, None
    if route.startswith(DIAGNOSTIC) or route.endswith("/metrics"):
        return "diagnostic", label, None
    return "api", label, None


class Capture:
    def __init__(self, group, label, payload, exclusion=None):
        self.group, self.label, self.payload, self.exclusion = group, label, payload, exclusion


class Run:
    def __init__(self, sha, extra, control):
        self.sha, self.extra, self.control = sha, extra, control
        self.machines = (*BASE_MACHINES, extra)
        self.captures = []
        self.canaries = []
        self.failed = []
        self.admin = key_for()
        self.tls = ApiKey.parse(self.admin).tls_context()
        self.start = int(time.time())
        self.tag = uuid4().hex[:6]
        self.n = lambda text: f"p006{self.tag}-{text}"
        self.facts = {}
        self.keys = {}
        self.short_expires = 0

    # ------------------------------------------------------------------ capture

    def keep(self, group, label, payload, exclusion=None):
        self.captures.append(Capture(group, label, bytes(payload), exclusion))

    def api(self, method, target, status, body):
        group, label, exclusion = classify(method, target, status, body)
        self.keep(group, f"{label} {status // 100}xx", body, exclusion)

    def error_text(self, label, exc):
        # The text a caller of the SDK sees when a call fails.
        self.keep("sdk_error", label, f"{type(exc).__name__}: {exc}".encode())

    def raw(self, method, target, *, machine="m2", key=None, anonymous=False, body=None, raw=None):
        conn = http.client.HTTPSConnection(endpoint(machine).split("//", 1)[1].split(":")[0], PORT,
                                           context=self.tls, timeout=60)
        headers = {"X-NCA-API-Version": "3", "X-Request-Id": f"req_{uuid4().hex}", "Accept": "application/json"}
        if not anonymous:
            headers["Authorization"] = f"Bearer {key or self.admin}"
        payload = raw
        if body is not None:
            payload = json.dumps(body, separators=(",", ":")).encode()
        if payload is not None:
            headers["Content-Type"] = "application/json"
        try:
            conn.request(method, "/v3/" + target, body=payload, headers=headers)
            reply = conn.getresponse()
            data = reply.read()
        finally:
            conn.close()
        self.api(method, "/v3/" + target, reply.status, data)
        return reply.status, data

    def cli(self, machine, *args, data=None, exclusion=None):
        result = local(machine, "nca", "--json", *args, data=data, check=False)
        words = list(args)
        if words[:1] == ["--context"]:
            words = words[2:]
        shape = " ".join(word for word in words if not word.startswith("-"))[:40].split(" ", 2)
        shape = " ".join(shape[:2])
        if exclusion:
            self.keep("issuance", f"nca {shape} stdout", result.stdout, exclusion)
        else:
            self.keep("cli_stdout", f"nca {shape}", result.stdout)
        self.keep("cli_error", f"nca {shape} (exit {'0' if result.returncode == 0 else 'nonzero'})", result.stderr)
        return result

    def sdk_capture(self, cluster):
        transport = cluster._transport
        fetch = transport._attempt

        def attempt(method, target, *args, **kwargs):
            answer = fetch(method, target, *args, **kwargs)
            if answer.body:
                self.api(method, target, answer.status, answer.body)
            return answer

        transport._attempt = attempt

    def cap_http(self, machine="m2", key=None, tls_key=None):
        run = self

        class Capturing(Http):
            def call(self, method, path, body=None, headers=None):
                connection = self.connection()
                try:
                    request_id = self.send(connection, method, path, body, headers)
                    response = connection.getresponse()
                    data = response.read()
                    run.api(method, "/v3/" + path, response.status, data)
                    ctype = response.getheader("Content-Type", "")
                    parsed = json.loads(data) if data and "json" in ctype and "ndjson" not in ctype else None
                    return response.status, parsed, response.getheader("X-Request-Id", request_id)
                finally:
                    connection.close()

        return Capturing(machine, key, tls_key=tls_key or self.admin)

    # ------------------------------------------------------------------ canaries

    def safe(self, text):
        """Text for the trace: only when no canary is in it."""
        if any(next(canary.matches(text.encode()), None) for canary in self.canaries):
            return "<withheld: holds a canary>"
        return text[:200]

    def seed(self, kind, name, value, extras=()):
        canary = Canary(kind, name, value, extras)
        self.canaries.append(canary)
        return canary

    def add_key(self, name, key):
        return self.seed("api_key", name, key, [key.split(".")[2]])

    @contextmanager
    def phase(self, name):
        began = time.monotonic()
        try:
            yield
            emit("phase", name=name, ok=True, seconds=round(time.monotonic() - began, 1))
        except Exception as error:  # noqa: BLE001 - the run continues; the trace keeps type and helper line
            frame, line = error.__traceback__, None
            while frame is not None:
                if frame.tb_frame.f_code.co_filename == __file__:
                    line = frame.tb_lineno
                frame = frame.tb_next
            self.failed.append(name)
            self.error_text(f"phase {name}", error)
            emit("phase", name=name, ok=False, error_type=type(error).__name__, helper_line=line)

    # ------------------------------------------------------------------ the run

    def fixture(self):
        assert (FIXTURE, SUBNET) == ("nca-p006", "172.31.203")
        for machine in BASE_MACHINES:
            digest = local(machine, "sha256sum", "/usr/local/bin/nca").stdout.split()[0].decode()
            assert digest == self.sha, machine
        status = [Http(machine).ok("GET", "cluster/status") for machine in CONTROLLERS]
        assert len({s["id"] for s in status}) == 1 and all(s["quorum_available"] for s in status)
        assert sorted(map(int, status[0]["voter_ids"])) == [1, 2, 4]
        for machine in (self.extra, self.control):
            digest = local(machine, "sha256sum", "/usr/local/bin/nca").stdout.split()[0].decode()
            assert digest == self.sha, machine
        emit("fixture", fixture=FIXTURE, sha256=self.sha, controllers=3, workers=1, extra_machine=self.extra,
             control_machine=self.control, started_utc=datetime.fromtimestamp(self.start, timezone.utc).isoformat())

    def main(self):
        self.fixture()
        # The random part of each value is also a needle of its own: a value split across journal
        # entries (the journal stores a line at a time) or trimmed at its ends is still found by it.
        parts = [secrets.token_hex(16) for _ in range(5)]
        self.secret1 = f'p006 secret {parts[0]}: "café" \\ tab\there\nend/slash'
        self.secret2 = f'p006 changed {parts[1]}: "naïve" \\ \t\nend/slash'
        self.registry_pw = f'p006pw{parts[2]}"\\é/+='
        self.webhook_key = secrets.token_hex(32)
        self.provider_message = f"p006 provider text {parts[3]} \"quoted\""
        self.echo_literal = f"p006 literal {parts[4]}"
        self.seed("secret", "secret-v1", self.secret1, [parts[0]])
        self.seed("secret", "secret-v2", self.secret2, [parts[1]])
        self.seed("registry_password", "registry", self.registry_pw, [parts[2]])
        self.seed("webhook_key", "webhook", self.webhook_key)
        self.add_key("admin", self.admin)
        # Extra, not one of the five kinds: reported apart from the criteria.
        self.seed("extra_provider_message", "provider-failure-text", self.provider_message, [parts[3]])
        self.seed("extra_submitted_literal", "malformed-literal", self.echo_literal, [parts[4]])
        with Cluster(endpoint("m2"), api_key=self.admin, timeout="30s") as cluster, \
                TemporaryDirectory(prefix="p006-recv-") as tmp:
            self.cluster = cluster
            self.sdk_capture(cluster)
            self.receiver_dir = Path(tmp)
            with self.receiver() as receiver:
                self.receiver_state = receiver
                self.drive(cluster)
        self.collect_state()
        return self.report()

    # ------------------------------------------------------------------ webhook receiver

    @contextmanager
    def receiver(self):
        run = self
        ip = f"{SUBNET}.1"
        namespace = f"p006{self.tag}"
        trust = f"/usr/local/share/ca-certificates/{namespace}.crt"
        received = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                received.append((self.path, {k: v for k, v in self.headers.items()}, body))
                self.send_response(204)
                self.end_headers()

        def restart():
            leader = f"m{int(Http('m2').ok('GET', 'cluster/status')['leader_id'])}"
            for node in (*[n for n in CONTROLLERS if n != leader], leader):
                local(node, "systemctl", "restart", "nca")
                poll(lambda: Http(node).ok("GET", "cluster/status")["quorum_available"], 60)

        with TemporaryDirectory(prefix="p006-ca-") as directory:
            path = Path(directory)
            key, cert, root_key, root, req, ext = (path / n for n in ("key.pem", "cert.pem", "root-key.pem", "root.pem",
                                                                      "req.pem", "server.ext"))
            ext.write_text("basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\n"
                           f"extendedKeyUsage=serverAuth\nsubjectAltName=IP:{ip}\n")
            for operation in [
                ["req", "-new", "-x509", "-nodes", "-newkey", "rsa:2048", "-subj", f"/CN={namespace}-ca", "-days", "1",
                 "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign,cRLSign",
                 "-keyout", root_key, "-out", root],
                ["req", "-new", "-nodes", "-newkey", "rsa:2048", "-subj", f"/CN={namespace}", "-keyout", key, "-out", req],
                ["x509", "-req", "-in", req, "-CA", root, "-CAkey", root_key, "-CAcreateserial", "-days", "1",
                 "-sha256", "-extfile", ext, "-out", cert],
            ]:
                subprocess.run(["openssl", *operation], capture_output=True, timeout=30, check=True)
            server = ThreadingHTTPServer((ip, 0), Handler)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(cert, key)
            server.socket = context.wrap_socket(server.socket, server_side=True)
            Thread(target=server.serve_forever, daemon=True).start()
            installed = []
            try:
                for node in CONTROLLERS:
                    local(node, "test", "!", "-e", trust)
                    local(node, "sh", "-ec", 'cat > "$1"; update-ca-certificates', "trust", trust, data=root.read_bytes())
                    installed.append(node)
                restart()
                yield {"url": f"https://{ip}:{server.server_port}/{namespace}", "received": received, "run": run}
            finally:
                server.shutdown()
                server.server_close()
                for node in installed:
                    local(node, "sh", "-ec", 'rm -f -- "$1"; update-ca-certificates', "untrust", trust)
                if installed:
                    restart()

    # ------------------------------------------------------------------ the operations

    def drive(self, cluster):
        r = self
        sec, whk = r.n("sec"), r.n("whk")
        app_ok, app_crash, job_fail = r.n("ok"), r.n("crash"), r.n("job")
        hook, vol_hook = r.n("events"), r.n("volumes")
        r.names = dict(sec=sec, whk=whk, app_ok=app_ok, app_crash=app_crash, job=job_fail, hook=hook, vol_hook=vol_hook)
        watch = r.start_watch()
        try:
            with r.phase("registry login"):
                self.phase_registry(cluster)
            with r.phase("API keys and join token issuance"):
                self.phase_keys(cluster)
            with r.phase("secrets and webhooks"):
                self.phase_secrets_webhooks(cluster, sec, whk, hook, vol_hook)
            with r.phase("successful deploy"):
                self.phase_deploy(cluster, sec, app_ok)
            with r.phase("secret update"):
                self.phase_update(cluster, sec, app_ok)
            with r.phase("malformed deploy"):
                self.phase_malformed(cluster, sec)
            with r.phase("invalid authentication"):
                self.phase_invalid_auth()
            with r.phase("app and job failure"):
                self.phase_failures(cluster, sec, app_crash, job_fail)
            with r.phase("provider callback"):
                self.phase_provider(cluster, sec, vol_hook)
            with r.phase("event delivery"):
                self.phase_events(cluster, hook)
            with r.phase("join"):
                self.phase_join(cluster)
            with r.phase("diagnostic exports"):
                self.phase_diagnostics(cluster)
            with r.phase("backup"):
                self.phase_backup()
        finally:
            with r.phase("cleanup"):
                self.phase_cleanup(cluster)
            r.stop_watch(watch)

    def start_watch(self):
        """Raw NDJSON of the committed event stream, read by a thread until stop_watch."""
        http_ = Http("m2", self.admin)
        conn = http.client.HTTPSConnection(http_.host, PORT, context=http_.context, timeout=None)
        http_.send(conn, "GET", "events?follow=true")
        reply = conn.getresponse()
        assert reply.status == 200
        lines = []

        def read():
            try:
                while True:
                    line = reply.readline()
                    if not line:
                        break
                    lines.append(line)
            except Exception:  # noqa: BLE001 - closing the connection ends the read
                pass

        thread = Thread(target=read, daemon=True)
        thread.start()
        return {"conn": conn, "lines": lines, "thread": thread}

    def stop_watch(self, watch):
        watch["conn"].close()
        watch["thread"].join(5)
        self.keep("watch", "GET /v3/events?follow=true (raw NDJSON)", b"".join(watch["lines"]))
        emit("watch stream", event_lines=len(watch["lines"]))

    # -- registry

    def phase_registry(self, cluster):
        cluster.registries.set(REGISTRY, username="p006user", password=self.registry_pw)
        cluster.registries.get(REGISTRY)
        cluster.registries.list()
        result = cluster.registries.test(REGISTRY)
        emit("registry login stored", host_is_fixture_registry=True, test_ok=result.ok,
             test_message=self.safe(result.message or ""))
        self.cli("m1", "--context", "local", "registry", "list")
        self.cli("m1", "--context", "local", "registry", "get", REGISTRY)
        self.cli("m1", "--context", "local", "registry", "test", REGISTRY)

    # -- keys and the join token

    def issue(self, name, **options):
        """One API key through the SDK (the two-step issuance); a failure is recorded and the run goes on."""
        try:
            token = self.cluster.tokens.create(**options)
        except Exception as error:  # noqa: BLE001
            self.error_text(f"issue {name}", error)
            emit("issuance failed", key=name, error_type=type(error).__name__)
            return None
        self.keys[name] = token.value
        self.add_key(name, token.value)
        return token

    def phase_keys(self, cluster):
        r = self
        r.issue("read", scope="read", expires_in="1h")
        r.issue("infra", scope="infrastructure", expires_in="1h")
        revoked = r.issue("revoked", scope="read", expires_in="1h")
        if revoked:
            # A context holds this key before it is revoked, for the CLI's invalid-authentication path.
            r.cli("m1", "--context", "local", "context", "add", "p006revoked", "--endpoint", f"https://{SUBNET}.12:{PORT}",
                  "--api-key-stdin", data=revoked.value.encode())
            cluster.tokens.revoke(revoked.id)
        short = r.issue("expired", scope="read", expires_in="3s")
        r.short_expires = time.monotonic() + 3
        cli_token = r.cli("m1", "--context", "local", "token", "create", "--scope", "read", "--expires-in", "1h",
                          exclusion="issuance output: the one-time API key is printed once to its requester")
        if cli_token.returncode == 0:
            text = cli_token.stdout.decode().strip()
            try:
                value = json.loads(text)["value"]
            except (ValueError, KeyError, TypeError):
                value = text.splitlines()[-1].strip().strip('"')
            r.add_key("cli-read", value)
        invite = cluster.machines.invite(role="worker", expires_in="30m")
        r.invite = invite
        bearer = json.loads(base64.urlsafe_b64decode(invite.value[5:] + "=" * (-len(invite.value[5:]) % 4)))["bearer"]
        r.join_bearer = bearer
        r.seed("join_token", "invite", invite.value, [bearer])
        emit("credentials issued", api_keys_via_sdk=len(r.keys), api_keys_via_cli=int(cli_token.returncode == 0),
             join_tokens=1, scopes=["read", "infrastructure"], short_lived_ok=short is not None)

    # -- secrets and webhooks

    def phase_secrets_webhooks(self, cluster, sec, whk, hook, vol_hook):
        first = cluster.secrets.set(sec, self.secret1)
        second = cluster.secrets.set(sec, self.secret1)
        readback = cluster.secrets.get(sec)
        cluster.secrets.set(whk, self.webhook_key)
        cluster.secrets.list()
        cluster.secrets.get(whk)
        self.facts["equal_sets"] = {"first": first.version, "second": second.version, "readback": readback.version}
        emit("equal secret sets", returned_versions=[first.version, second.version], readback_version=readback.version)
        assert first.version == second.version == readback.version == 1
        url = self.receiver_state["url"]
        events = Webhook(hook, url=url + "/events", events=["app.*", "pod.*", "run.*"], secret=Secret(whk))
        volumes = Webhook(vol_hook, url=url + "/volumes", events=["volume.*"], secret=Secret(whk), infrastructure=True)
        preview = cluster.deploy(events, volumes, dry_run=True)
        cluster.deploy(preview)
        cluster.webhooks.list()
        cluster.webhooks.get(hook)
        emit("webhooks registered", webhooks=2)

    # -- successful deploy

    def image(self, name):
        tag = MutableTag(name)
        tag.set(1)
        return tag.image

    def workload_args(self, sec):
        return dict(reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="1s", env={"P006_SECRET": Secret(sec)},
                    files={"/etc/p006/secret": Secret(sec)})

    def phase_deploy(self, cluster, sec, name):
        app = App(name, image=self.image(f"p006a{self.tag}"), port=None, **self.workload_args(sec),
                  command=["sh", "-ec", 'test -s /etc/p006/secret; echo "p006 projected file readable"; exec sleep 3600'])
        preview = cluster.deploy(app, dry_run=True)
        receipt = cluster.deploy(preview)
        assert receipt.wait_ready(timeout="120s").state == "ready"
        pod = wait(lambda: self.ready_pod(cluster, name, 1), 60)
        assert pod
        self.facts["pod1"] = pod.id
        # The secret reaches its own workload: this is the authorized delivery the criteria exclude.
        machine, container = poll(lambda: containers(name), 60)[0]
        digest = lambda text: hashlib.sha256(text.encode()).hexdigest()  # noqa: E731
        file_hash = local(machine, "docker", "exec", container, "sh", "-c", "sha256sum < /etc/p006/secret").stdout.split()[0]
        env_hash = local(machine, "docker", "exec", container, "sh", "-c", 'printf %s "$P006_SECRET" | sha256sum').stdout.split()[0]
        emit("deploy committed", app_ready=True, delivered_file_matches=file_hash.decode() == digest(self.secret1),
             delivered_env_matches=env_hash.decode() == digest(self.secret1))
        self.issue("deploy", scope="deploy", expires_in="1h", workloads=[f"app/{name}"])
        cluster.apps.get(name)
        cluster.apps.status(name)
        cluster.apps.pods(name)
        cluster.apps.history(name)
        with cluster.apps.logs(name, tail=20) as stream:
            self.keep("workload_logs", "SDK app logs", "\n".join(entry.message for entry in stream).encode())

    @staticmethod
    def ready_pod(cluster, name, generation):
        pods = cluster.apps.pods(name)
        if len(pods) == 1 and pods[0].generation == generation and pods[0].ready:
            return pods[0]
        return None

    # -- secret update

    def phase_update(self, cluster, sec, name):
        cli_equal = self.cli("m1", "--context", "local", "secret", "set", sec, "--value-stdin", data=self.secret1.encode())
        after = cluster.secrets.get(sec)
        pod_before = self.ready_pod(cluster, name, 1)
        updated = cluster.secrets.set(sec, self.secret2)
        replacement = wait(lambda: self.ready_pod(cluster, name, 2), 120)
        machine, container = poll(lambda: containers(name), 60)[0]
        file_hash = local(machine, "docker", "exec", container, "sh", "-c", "sha256sum < /etc/p006/secret").stdout.split()[0]
        cluster.secrets.get(sec)
        emit("secret update", cli_equal_exit=cli_equal.returncode, version_after_cli_equal=after.version,
             changed_version=updated.version, same_pod_before_change=bool(pod_before and pod_before.id == self.facts["pod1"]),
             replacement_pod_ready=bool(replacement), replacement_new_pod=bool(replacement and replacement.id != self.facts["pod1"]),
             delivered_file_matches_new_value=file_hash.decode() == hashlib.sha256(self.secret2.encode()).hexdigest())
        self.cli("m1", "--context", "local", "secret", "get", sec)
        self.cli("m1", "--context", "local", "secret", "list")
        self.cli("m1", "--context", "local", "app", "get", name)
        self.cli("m1", "--context", "local", "app", "status", name)
        self.cli("m1", "--context", "local", "app", "history", name)
        self.cli("m1", "--context", "local", "app", "pods", name)

    # -- malformed deploys

    def phase_malformed(self, cluster, sec):
        bad_env = {"A": {"secret": sec}, "B": self.echo_literal}
        cases = [
            ("truncated JSON", b'{"resources":[{"kind":"app","spec":{"id":"p006bad","image":"x","env":{"A":{"secret":"' + sec.encode() + b'"}}'),
            ("wrong type", json.dumps({"resources": "not-a-list", "secret": sec}).encode()),
            ("unknown field with literal", json.dumps({"resources": [{"kind": "app", "spec": {
                "id": self.n("bad"), "image": IMAGE, "env": bad_env, "no_such_field": self.echo_literal}}]}).encode()),
            ("invalid port with secret reference", json.dumps({"resources": [{"kind": "app", "spec": {
                "id": self.n("bad"), "image": IMAGE, "port": "not-a-port", "env": bad_env}}]}).encode()),
            ("missing secret", json.dumps({"resources": [{"kind": "app", "spec": {
                "id": self.n("bad"), "image": IMAGE, "port": None, "env": {"A": {"secret": self.n("absent")}}}}]}).encode()),
            ("unresolvable image", json.dumps({"resources": [{"kind": "app", "spec": {
                "id": self.n("bad"), "image": f"{REGISTRY}/live/absent:{self.tag}", "port": None,
                "env": {"A": {"secret": sec}}}}]}).encode()),
        ]
        statuses = {}
        for label, body in cases:
            status, _ = self.raw("POST", "deploy", raw=body)
            statuses[label] = status
        # The SDK refuses invalid declarations before sending; one server-side refusal as well.
        try:
            App("p006bad", image=IMAGE, port="bad", env={"A": Secret(sec)})
        except Exception as error:  # noqa: BLE001
            self.error_text("SDK validation", error)
        try:
            cluster.deploy(App(self.n("bad"), image=f"{REGISTRY}/live/absent:{self.tag}", port=None, env={"A": Secret(sec)}))
        except Exception as error:  # noqa: BLE001
            self.error_text("SDK server-side refusal", error)
        try:
            cluster.secrets.get(self.n("absent"))
        except Exception as error:  # noqa: BLE001
            self.error_text("SDK missing secret", error)
        local("m1", "sh", "-c", "cat > /tmp/p006-bad.json", data=cases[2][1])
        local("m1", "sh", "-c", "cat > /tmp/p006-trunc.json", data=cases[0][1])
        self.cli("m1", "--context", "local", "deploy", "-f", "/tmp/p006-bad.json")
        self.cli("m1", "--context", "local", "deploy", "-f", "/tmp/p006-trunc.json", "--dry-run")
        self.cli("m1", "--context", "local", "secret", "get", self.n("absent"))
        local("m1", "rm", "-f", "/tmp/p006-bad.json", "/tmp/p006-trunc.json")
        emit("malformed deploys", statuses=statuses)

    # -- invalid authentication

    def phase_invalid_auth(self):
        keys = {k: self.keys.get(k, "nca_v1.absent.absent") for k in ("read", "infra", "deploy", "revoked", "expired")}
        forged = ".".join([*self.admin.split(".")[:2], base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("=")])
        remaining = self.short_expires - time.monotonic()
        if remaining > 0:
            time.sleep(remaining + 1)
        statuses = {
            "no key": self.raw("GET", "cluster/status", anonymous=True)[0],
            "forged key": self.raw("GET", "cluster/status", key=forged)[0],
            "revoked key": self.raw("GET", "cluster/status", key=keys["revoked"])[0],
            "expired key": self.raw("GET", "cluster/status", key=keys["expired"])[0],
            "join bearer on admin route": self.raw("GET", "cluster/status", key=self.join_bearer)[0],
            "join token on admin route": self.raw("GET", "cluster/status", key=self.invite.value)[0],
            "read key on admin route": self.raw("GET", "tokens", key=keys["read"])[0],
            "read key deploy": self.raw("POST", "deploy", key=keys["read"], body={"resources": []})[0],
            "deploy key other app": self.raw("POST", "deploy", key=keys["deploy"], body={"resources": [{
                "kind": "app", "spec": {"id": self.n("other"), "image": IMAGE, "port": None}}]})[0],
            "infra key on backup": self.raw("GET", "backup", key=keys["infra"])[0],
            "revoked key on events": self.raw("GET", "events", key=keys["revoked"])[0],
        }
        # The CLI with a stored revoked key and with the join token.
        failed = self.cli("m1", "--context", "p006revoked", "cluster", "status")
        failed_expired = self.cli("m1", "--context", "p006revoked", "apps")
        emit("invalid authentication", statuses=statuses, cli_with_revoked_key_exit=failed.returncode,
             cli_second_command_exit=failed_expired.returncode)

    # -- app and job failure

    def phase_failures(self, cluster, sec, crash, job):
        image = self.image(f"p006b{self.tag}")
        broken = App(crash, image=image, port=None, **self.workload_args(sec),
                     command=["sh", "-c", "echo p006 crash start; exit 3"])
        cluster.deploy(broken)
        http_ = self.cap_http()

        def failed():
            events = http_.ok("GET", "events?types=pod.failed,app.degraded")["items"]
            return [e for e in events if crash in json.dumps(e["data"])]

        seen = wait(failed, 150, 3)
        cluster.apps.status(crash)
        cluster.apps.pods(crash)
        cluster.apps.history(crash)
        with cluster.apps.logs(crash, tail=50) as stream:
            self.keep("workload_logs", "SDK crashing app logs", "\n".join(entry.message for entry in stream).encode())
        self.cli("m1", "--context", "local", "app", "status", crash)
        self.cli("m1", "--context", "local", "app", "pods", crash)
        emit("app failure", failure_events=len(seen or []))
        spec_job = Job(job, image=image, command=["sh", "-ec", "echo p006 job start; exit 7"], retries=1, timeout="60s",
                       **self.workload_args(sec))
        cluster.deploy(spec_job)
        run = cluster.jobs.run(job)
        final = cluster.jobs.runs.wait(run.id, timeout="150s")
        with cluster.jobs.runs.logs(run.id) as stream:
            self.keep("workload_logs", "SDK job run logs", "\n".join(entry.message for entry in stream).encode())
        cluster.jobs.runs.get(run.id)
        cluster.jobs.runs.list(job)
        cluster.jobs.get(job)
        self.cli("m1", "--context", "local", "job", "runs", job)
        self.cli("m1", "--context", "local", "job", "run", "get", run.id)
        self.cli("m1", "--context", "local", "job", "run", "logs", run.id)
        emit("job failure", run_state=final.state, exit_code=final.exit_code, attempts=len(final.attempts))

    # -- provider callback

    def phase_provider(self, cluster, sec, vol_hook):
        admin = self.cap_http("m2")
        infra = self.cap_http("m4", self.keys["infra"])
        read = self.cap_http("m2", self.keys["read"])
        name = self.n("vol")
        workload = App(name, image=IMAGE, port=None, command=["sleep", "1800"], reserved_cpu=0.1, reserved_memory="32Mi",
                       stop_timeout="1s", env={"P006_SECRET": Secret(sec)},
                       volumes={"/data": Volume("disk", type="persistent", size="128Mi")})
        provider = Device(name)
        machine = volume = None
        try:
            admin.ok("POST", "deploy", {"resources": [spec("app", workload)]})
            event, row = open_operation(admin, name, "create")
            volume, request = row["volume_id"], row["request_id"]
            machine = f"m{int(row['machine_id'])}"
            device, _ = provider.allocate(machine)
            refusals = {
                "read key": read.call("POST", f"volumes/{request}:done", {"external_id": f"fixture-{name}", "device": device})[0],
                "unknown request": infra.call("POST", "volumes/vr-p006-missing:done", {})[0],
                "malformed body": infra.call("POST", f"volumes/{request}:done", {"external_id": f"fixture-{name}", "nfs": "x:/y"})[0],
            }
            done = infra.call("POST", f"volumes/{request}:done", {"external_id": f"fixture-{name}", "device": device})
            wait(lambda: containers(name), 60)
            admin.ok("DELETE", f"apps/{name}")
            _, detach = open_operation(admin, name, "detach")
            provider.release(machine, volume)
            detached = infra.call("POST", f"volumes/{detach['request_id']}:done", {})
            admin.ok("DELETE", f"volumes/{volume}")
            _, delete = open_operation(admin, name, "delete")
            deleted = infra.call("POST", f"volumes/{delete['request_id']}:done", {})
            volume = None
            emit("provider callbacks", refusals=refusals, create_status=done[0], detach_status=detached[0],
                 delete_status=deleted[0])
        finally:
            admin.call("DELETE", f"apps/{name}")
            if machine and machine in provider.nodes:
                try:
                    _, detach = open_operation(admin, name, "detach")
                    provider.release(machine, volume)
                    admin.call("POST", f"volumes/{detach['request_id']}:done", {})
                except Exception:  # noqa: BLE001
                    pass
            if machine and machine not in provider.nodes:
                provider.remove_file(machine)
        # A provider failure message that carries seeded text.
        shared = self.n("shr")
        workload = App(shared, image=IMAGE, port=None, command=["sleep", "1800"], reserved_cpu=0.1, reserved_memory="32Mi",
                       stop_timeout="1s", volumes={"/data": Volume("shared", type="shared", size="128Mi", retain=False)})
        try:
            admin.ok("POST", "deploy", {"resources": [spec("app", workload)]})
            _, row = open_operation(admin, shared, "create")
            failure = infra.call("POST", f"volumes/{row['request_id']}:failed", {"message": self.provider_message})
            state = admin.ok("GET", f"volumes/{row['volume_id']}")
            emit("provider failure callback", status=failure[0], state=state["state"])
        finally:
            admin.call("DELETE", f"apps/{shared}")
            admin.call("DELETE", f"volumes?app_id={shared}")

    # -- event delivery

    def phase_events(self, cluster, hook):
        received = self.receiver_state["received"]
        cluster.webhooks.test(hook)
        wait(lambda: len([x for x in received if x[0].endswith("/events")]) >= 6, 60, 1)
        deliveries = cluster.webhooks.deliveries(hook)
        self.cli("m1", "--context", "local", "webhook", "list")
        self.cli("m1", "--context", "local", "webhook", "deliveries", hook)
        cluster.webhooks.deliveries(self.names["vol_hook"])
        states = Counter(d.state for d in deliveries)
        emit("event delivery", receiver_requests=len(received), deliveries=dict(states))

    # -- join

    def phase_join(self, cluster):
        token = self.invite.value
        joined = self.cli(self.extra, "join", "--peer", f"{SUBNET}.12:{PORT}", "--token-stdin", "--advertise",
                          f"{SUBNET}.1{self.extra[1:]}:{PORT}", data=(token + "\n").encode())
        active = wait(lambda: any(m.state == "active" and m.address.startswith(f"{SUBNET}.1{self.extra[1:]}")
                                  for m in cluster.machines.list()), 90, 2)
        again = self.raw("POST", "join", key=self.join_bearer, body={})[0]
        rejoin = self.cli(self.extra, "join", "--peer", f"{SUBNET}.12:{PORT}", "--token-stdin", "--advertise",
                          f"{SUBNET}.1{self.extra[1:]}:{PORT}", data=(token + "\n").encode())
        emit("join", cli_join_exit=joined.returncode, machine_active=bool(active), reused_token_status=again,
             second_cli_join_exit=rejoin.returncode)

    # -- diagnostic exports

    def phase_diagnostics(self, cluster):
        http_ = self.cap_http("m2")
        statuses = {}
        ids = [m.id for m in cluster.machines.list()]
        paths = ["info", "cluster/status", "cluster/resources", "cluster/metrics", "machines", "tokens", "secrets",
                 "registries", "webhooks", "jobs", "runs", "apps", "volumes", "prices", "events", "events?scope=daemon",
                 "usage?start=2026-12-13&end=2026-12-13&group_by=app_id", "usage?start=2026-12-13&end=2026-12-13&group_by=job_id",
                 "restore-authority"]
        for machine in ids:
            paths += [f"machines/{machine}", f"machines/{machine}/pods", f"machines/{machine}/metrics",
                      f"machines/{machine}/drain"]
        for path in paths:
            statuses[path.replace("usage?start=2026-12-13&end=2026-12-13&group_by=", "usage:")] = http_.call("GET", path)[0]
        for machine in CONTROLLERS:
            self.raw("GET", "local/status", machine=machine)
        for args in [("status",), ("machines",), ("cluster", "status"), ("cluster", "resources"), ("apps",), ("jobs",),
                     ("token", "list"), ("secret", "list"), ("webhook", "list"), ("volumes",), ("events", "--limit", "50"),
                     ("events", "--daemon", "--limit", "50"), ("costs", "--start", "2026-12-13", "--end", "2026-12-13"),
                     ("usage", "--start", "2026-12-13", "--end", "2026-12-13"), ("prices", "get")]:
            self.cli("m1", "--context", "local", *args)
        for machine in (self.extra, "m3"):
            self.cli(machine, "status")
        out = self.cli("m1", "--context", "local", "cluster", "restore-authority", "--out", "/tmp/p006-restore-authority")
        export = local("m1", "sh", "-c", "cat /tmp/p006-restore-authority; rm -f /tmp/p006-restore-authority", check=False)
        self.keep("diagnostic", "nca cluster restore-authority export file", export.stdout)
        logs = self.cli("m1", "--context", "local", "logs")
        emit("diagnostic exports read", statuses=statuses, restore_authority_exit=out.returncode, nca_logs_exit=logs.returncode)

    # -- backup

    def phase_backup(self):
        status, data = self.raw("GET", "backup", machine="m2")
        assert status == 200 and data.startswith(b"SQLite format 3\0")
        cli = self.cli("m1", "--context", "local", "cluster", "backup", "-o", "/tmp/p006-backup.db")
        copy = local("m1", "sh", "-c", "cat /tmp/p006-backup.db; rm -f /tmp/p006-backup.db").stdout
        self.keep("backup", "nca cluster backup file (CLI, controller m1)", copy)
        emit("backup", api_bytes=len(data), cli_bytes=len(copy), cli_exit=cli.returncode,
             sqlite_header=copy.startswith(b"SQLite format 3\0"),
             holds_app_ids=all(name.encode() in data for name in (self.names["app_ok"],)),
             backup_bytes_in_api_response=len(data))

    # -- cleanup

    def phase_cleanup(self, cluster):
        r = self
        for name in (r.names["app_ok"], r.names["app_crash"]):
            try:
                cluster.apps.remove(name)
            except Exception:  # noqa: BLE001
                pass
        for name in (r.names["job"],):
            try:
                cluster.jobs.remove(name)
            except Exception:  # noqa: BLE001
                pass
        for name in (r.names["hook"], r.names["vol_hook"]):
            try:
                cluster.webhooks.remove(name)
            except Exception:  # noqa: BLE001
                pass
        for secret in (r.names["sec"], r.names["whk"]):
            try:
                cluster.secrets.remove(secret)
            except Exception:  # noqa: BLE001
                pass
        for method in (lambda: cluster.registries.remove(REGISTRY),):
            try:
                method()
            except Exception:  # noqa: BLE001
                pass
        for token in cluster.tokens.list():
            if token.scope in ("read", "infrastructure", "deploy") or token.scope.startswith("join"):
                try:
                    cluster.tokens.revoke(token.id)
                except Exception:  # noqa: BLE001
                    pass
        wait(lambda: not containers(r.names["app_ok"]) and not containers(r.names["app_crash"]), 60, 2)
        wait(lambda: True, 1)
        emit("cleanup", apps_removed=True)

    # ------------------------------------------------------------------ state at the end

    def collect_state(self):
        window = {}
        for machine in self.machines:
            role = "controller" if machine in CONTROLLERS else "worker"
            group = f"{role}_journal"
            for view, flags in (("nca cat", ["-u", "nca", "-a", "-o", "cat"]), ("nca json", ["-u", "nca", "-o", "json"]),
                                ("nca export", ["-u", "nca", "-o", "export"]), ("all units cat", ["-a", "-o", "cat"])):
                out = local(machine, "journalctl", "--no-pager", *flags, check=False)
                self.keep(group, f"{machine} {view}", out.stdout)
                if view == "nca cat":
                    since = local(machine, "journalctl", "--no-pager", "-u", "nca", "-o", "cat", "--since", f"@{self.start}",
                                  check=False).stdout
                    window[machine] = {"lines_since_run_start": since.count(b"\n"),
                                       "lines_total": out.stdout.count(b"\n"),
                                       "suppressed_markers": out.stdout.count(b"Suppressed")}
        self.facts["journal_window"] = window
        for machine in ("m1", "m3"):
            db = local(machine, "sh", "-c", "cat /var/lib/nca/state.db /var/lib/nca/state.db-wal 2>/dev/null", check=False).stdout
            self.keep("at_rest", f"{machine} /var/lib/nca/state.db and wal", db)
        for path, headers, body in self.receiver_state["received"]:
            head = "\n".join(f"{k}: {v}" for k, v in headers.items()).encode()
            self.keep("webhook_receiver", f"POST {path.rsplit('/', 1)[-1]} headers", head)
            self.keep("webhook_receiver", f"POST {path.rsplit('/', 1)[-1]} body", body)
        verified = 0
        for path, headers, body in self.receiver_state["received"]:
            try:
                verify(body, headers, secret=self.webhook_key)
                verified += 1
            except Exception:  # noqa: BLE001
                pass
        self.facts["receiver"] = {"requests": len(self.receiver_state["received"]), "signature_verified_with_key": verified}

    # ------------------------------------------------------------------ results

    def report(self):
        extra_kinds = {c.kind for c in self.canaries if c.kind.startswith("extra")}
        scan = Scan(self.canaries)
        for capture in self.captures:
            scan.observe(capture.group, capture.label, capture.payload, capture.exclusion)
        sources = scan.sources()
        for label, counts in sources.items():
            emit("scan counts", source=label, matches=sum(v for k, v in counts.items() if "." in k),
                 counts={k: v for k, v in counts.items()})
        for label, counts in scan.exclusions().items():
            emit("excluded capture", source=label, counts=counts)
        groups = scan.table()
        emit("scan counts by group", groups=groups)
        required_kinds = {"secret", "api_key", "registry_password", "join_token", "webhook_key"}

        def matches(kinds, in_groups=None):
            return sum(count for (group, _), row in scan.rows.items()
                       if group not in INFORMATIONAL and (in_groups is None or group in in_groups)
                       for key, count in row.items() if "." in key and key.split(".")[0] in kinds)

        required = matches(required_kinds)
        extras = matches(extra_kinds)
        informational = sum(count for (group, _), row in scan.rows.items() if group in INFORMATIONAL
                            for key, count in row.items() if "." in key)
        for finding in scan.findings:
            emit("match", **finding)
        # What was observed per excluded capture: each issuance response holds only its own credential.
        excluded_kinds = {}
        for (group, label, reason), row in scan.excluded.items():
            excluded_kinds[f"{group} :: {label}"] = sorted({k.split(".")[0] for k in row if "." in k})
        emit("excluded kinds", kinds=excluded_kinds)
        emit("canaries", count=len(self.canaries), by_kind=dict(Counter(c.kind for c in self.canaries)))
        emit("facts", **self.facts)
        emit("result", required_matches=required, extra_canary_matches=extras, informational_at_rest_matches=informational,
             captures=len(self.captures), bytes=sum(len(c.payload) for c in self.captures), failed_phases=self.failed)
        return scan

    def controls(self, scan):
        """The controls: offline fixture, then live channels with the same readers."""
        report = control_fixture([c for c in self.canaries if not c.kind.startswith("extra")])
        by_kind = {}
        total_pairs = bad = identical = 0
        for row in report:
            if row.get("identical"):
                identical += 1
                continue
            total_pairs += 1
            ok = row["seeded"] == row["detected"] and not row["extra"]
            bad += not ok
            cell = by_kind.setdefault(f"{row['kind']}.{row['encoding']}", [])
            cell.append(ok)
        emit("control offline fixture", pairs_seeded=total_pairs, missed_or_confused=bad,
             encodings_identical_to_plaintext=identical, shapes=["api_body", "journal_text", "cli_stderr", "raw_db", "receiver"],
             per_kind_encoding={k: all(v) for k, v in sorted(by_kind.items())})
        self.live_controls()

    def live_controls(self):
        """The separate fixture: a second, one-machine cluster on `control` (own admin key, journal,
        database and backups), initialised only now. Every canary is seeded into it in each encoding and
        read back through the same kinds of reader as the scan: the machine journal (journalctl -a -o
        cat), CLI stdout, a real backup file with the seeds appended, and an API response that returns
        declared literal values. Each seed must be detected as exactly its own canary and encoding (the
        API channel re-encodes JSON, so there a seed counts when its canary is found in any encoding)."""
        canaries = [c for c in self.canaries if not c.kind.startswith("extra")]
        machine = self.control
        tag = f"p006ctl{self.tag}"
        seeds = []
        for canary in canaries:
            for encoding in ENCODINGS:
                own = forms_of(canary.value)[encoding]
                if own:
                    seeds.append((canary, encoding, own[0]))
        init = local(machine, "nca", "--json", "init", "--name", f"p006ctl{self.tag}", "--advertise",
                     f"{SUBNET}.1{machine[1:]}:{PORT}", check=False)
        assert init.returncode == 0
        control_key = json.loads(init.stdout)["api_key"]
        results = {"separate fixture": {"machine": machine, "cluster": "one-machine cluster initialised after the scan",
                                         "own_admin_key": control_key != self.admin, "seeds": len(seeds)}}
        for index, (canary, encoding, pattern) in enumerate(seeds):
            local(machine, "systemd-cat", "-t", tag, data=seed_bytes(index, pattern) + b"\n")
        wait(lambda: local(machine, "journalctl", "--no-pager", "-a", "-t", tag, "-o", "cat", check=False).stdout
             .count(b"<<<end>>>") >= len(seeds), 30, 1)
        journal = local(machine, "journalctl", "--no-pager", "-a", "-t", tag, "-o", "cat", check=False).stdout
        results["journal (journalctl -a -o cat)"] = verdict_lines(seeds, journal, canaries)
        printed = b"\n".join(seed_bytes(i, p) for i, (_, _, p) in enumerate(seeds)) + b"\n"
        cli = local(machine, "cat", data=printed, check=False)
        results["CLI stdout capture"] = verdict_lines(seeds, cli.stdout, canaries)
        real = local(machine, "sh", "-c", "nca --json --context local cluster backup -o /tmp/p006-ctl.db >/dev/null && "
                     "cat /tmp/p006-ctl.db; rm -f /tmp/p006-ctl.db").stdout
        results["raw backup (real backup of the control cluster + seeds)"] = verdict_lines(
            seeds, real + b"\n" + printed, canaries)
        literal = {}
        for index, (_, _, pattern) in enumerate(seeds):
            try:
                value = pattern.decode()
                App("p006probe", image=IMAGE, port=None, env={"C": value})
                literal[f"C{index:03d}"] = value
            except Exception:  # noqa: BLE001 - a value the SDK refuses cannot be declared
                continue
        name = self.n("ctl")
        body, status = b"", None
        base = f"https://{SUBNET}.1{machine[1:]}:{PORT}"
        with Cluster(base, api_key=control_key, timeout="30s") as cluster:
            try:
                cluster.deploy(App(name, image=IMAGE, port=None, reserved_cpu=0.1, reserved_memory="32Mi",
                                   stop_timeout="1s", command=["sleep", "30"], env=literal))
                conn = http.client.HTTPSConnection(f"{SUBNET}.1{machine[1:]}", PORT,
                                                   context=ApiKey.parse(control_key).tls_context(), timeout=60)
                try:
                    conn.request("GET", f"/v3/apps/{name}", headers={
                        "Authorization": f"Bearer {control_key}", "X-NCA-API-Version": "3", "Accept": "application/json"})
                    reply = conn.getresponse()
                    body, status = reply.read(), reply.status
                finally:
                    conn.close()
            finally:
                try:
                    cluster.apps.remove(name)
                except Exception:  # noqa: BLE001
                    pass
        by_seed = {(canary.kind, canary.name, encoding)
                   for index, (canary, encoding, _p) in enumerate(seeds) if f"C{index:03d}" in literal}
        scan = Scan(canaries)
        hits = scan.observe("control", "API app read", body)
        results["API response (app read returning declared literals)"] = {
            "http_status": status, "seeds_declared": len(by_seed),
            "own_canary_and_encoding_detected": len({key for key in by_seed if hits.get(key, 0) >= 1}),
            "canaries_seeded": len({key[:2] for key in by_seed}),
            "canaries_detected_in_any_encoding": len({key[:2] for key in hits})}
        emit("control live channels", **results)


def seed_bytes(index, pattern):
    return b"<<<seed %03d>>>" % index + pattern + b"<<<end>>>"


def verdict_lines(seeds, payload, canaries):
    """Each seed sits between `<<<seed NNN>>>` and `<<<end>>>`; scan each segment apart so a seed is
    judged on its own: found as its own (canary, encoding), and as nothing else."""
    segments = {int(m.group(1)): m.group(2) for m in re.finditer(rb"<<<seed (\d{3})>>>(.*?)<<<end>>>", payload, re.S)}
    found = confused = 0
    missed = []
    for index, (canary, encoding, _pattern) in enumerate(seeds):
        scan = Scan(canaries)
        hits = scan.observe("control", "seed segment", segments.get(index, b""))
        if hits.get((canary.kind, canary.name, encoding), 0) >= 1:
            found += 1
        else:
            missed.append(f"{canary.kind}/{canary.name}/{encoding}")
        confused += any(key[:2] != (canary.kind, canary.name) for key in hits)
    return {"seeds": len(seeds), "segments_read_back": len(segments), "detected": found, "confused": confused,
            "missed": missed}


def main(sha, extra, control):
    run = Run(sha, extra, control)
    scan = run.main()
    run.controls(scan)
    # The printed trace must not hold a canary.
    asset = Scan(run.canaries)
    asset.observe("asset", "stdout of this run", ("\n".join(OUT)).encode())
    emit("asset self-scan", matches=asset.total())
    return 1 if run.failed or asset.total() else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2], sys.argv[3]))
