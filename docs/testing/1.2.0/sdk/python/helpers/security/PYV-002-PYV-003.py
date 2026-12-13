#!/usr/bin/env python3
"""Installed-SDK compatibility and diagnostic checks against disposable loopback peers."""

import argparse
import base64
from collections import Counter
from contextlib import contextmanager
from dataclasses import asdict
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.metadata import distribution
from io import StringIO
import json
import logging
from pathlib import Path
import secrets
import socket
import ssl
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
import traceback
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4
import warnings

import nabedra_container_apps as sdk
from nabedra_container_apps import App, Cluster, Job, Secret, errors


CLUSTER_ID = "synthetic-loopback-sdk"
IMAGE = "fixture.invalid/local/example:synthetic"


def emit(event, **details):
    print(json.dumps({"event": event, **details}, sort_keys=True), flush=True)


def run_openssl(*args):
    subprocess.run(["openssl", *map(str, args)], check=True, capture_output=True)


def make_certificates(work):
    ca, leaf = work / "ca.pem", work / "leaf.pem"
    ca_key, leaf_key = work / "ca.key", work / "leaf.key"
    request, config = work / "leaf.csr", work / "leaf.cnf"
    config.write_text(
        "basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\n"
        "extendedKeyUsage=serverAuth\nsubjectAltName=IP:127.0.0.1\n"
        "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid,issuer\n", encoding="ascii",
    )
    run_openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", 1,
                "-subj", "/CN=PYV Loopback CA", "-keyout", ca_key, "-out", ca,
                "-addext", "basicConstraints=critical,CA:TRUE",
                "-addext", "keyUsage=critical,keyCertSign,cRLSign")
    run_openssl("req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=PYV Loopback Peer",
                "-keyout", leaf_key, "-out", request)
    run_openssl("x509", "-req", "-days", 1, "-in", request, "-CA", ca, "-CAkey", ca_key,
                "-CAcreateserial", "-out", leaf, "-extfile", config)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(leaf, leaf_key)
    fingerprints = {p.stem: hashlib.sha256(ssl.PEM_cert_to_DER_cert(p.read_text())).hexdigest()
                    for p in (ca, leaf)}
    emit("fixture certificates", subject="PYV Loopback Peer", issuer="PYV Loopback CA",
         ip_san="127.0.0.1", fingerprints_sha256=fingerprints)
    return ca.read_text(), context


def b64(value):
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def meta(ca, label):
    return {"version": 1, "cluster_id": CLUSTER_ID, "token_id": f"fixture-{label}", "ca_certificate": ca}


def key_for(metadata):
    return f"nca_v1.{b64(json.dumps(metadata).encode())}.{b64(uuid4().bytes)}"


def status_payload():
    return {"id": CLUSTER_ID, "name": "fixture", "revision": 0, "voter_ids": [],
            "quorum_available": True, "machine_count": 0, "app_count": 0, "pod_count": 0}


def event_payload(cursor):
    return {"id": cursor, "timestamp": 0, "type": "app.updated", "cluster_id": CLUSTER_ID,
            "app_id": "example", "data": {"revision": 0}}


@contextmanager
def peer(context, keys, route, *, version=3):
    expected = [f"Bearer {key}" for key in keys]
    requests = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def dispatch(self):
            header = self.headers.get("Authorization", "")
            matched = any(secrets.compare_digest(header, value) for value in expected)
            address = urlsplit(self.path)
            target = address.path
            data = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            requests.append({"method": self.command, "path": target, "matched": matched,
                             "connection": self.client_address[1], "tls": self.connection.version()})
            if not matched:
                status, payload = 401, {"error": {"code": "unauthenticated"}}
            elif target == "/v3/info":
                status, payload = 200, {"api_version": version, "cluster_id": CLUSTER_ID,
                                        "daemon_version": "1.2.0-fixture"}
            else:
                status, payload = route(self.command, target, parse_qs(address.query),
                                        json.loads(data) if data else None, header)
            content_type = "application/json"
            if isinstance(payload, bytes):
                body, content_type = payload, "application/x-ndjson"
            else:
                body = json.dumps(payload).encode()
            try:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.send_header("X-NCA-Cluster-Id", CLUSTER_ID)
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ssl.SSLError):
                pass  # The timeout scenario closes callers before this send.

        do_GET = do_POST = do_PUT = dispatch

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.socket = context.wrap_socket(server.socket, server_side=True)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            yield f"https://127.0.0.1:{server.server_port}", requests
        finally:
            server.shutdown()
            thread.join()


def failure(action, kind):
    try:
        action()
    except errors.ContainerAppsError as error:
        assert type(error) is kind, (kind.__name__, type(error).__name__)
        return error
    raise AssertionError(f"expected {kind.__name__}")


@contextmanager
def interrupted_handshake():
    """Accept a loopback connection and close after the TLS record header arrives."""
    stopped = Event()
    client_hellos = []
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(0.1)

        def serve():
            while not stopped.is_set():
                try:
                    connection, _ = listener.accept()
                except TimeoutError:
                    continue
                with connection:
                    connection.settimeout(0.2)
                    prefix = connection.recv(5, socket.MSG_WAITALL)
                    client_hellos.append(len(prefix) == 5 and prefix[:2] == b"\x16\x03")

        thread = Thread(target=serve)
        thread.start()
        try:
            yield f"https://127.0.0.1:{listener.getsockname()[1]}", client_hellos
        finally:
            stopped.set()
            thread.join()


def construction(endpoint, ca, pem_key, der_key):
    from os import environ
    from unittest.mock import patch

    good = meta(ca, "construction")
    sample = b64(json.dumps(good).encode())
    names_and_keys = [
        ("empty", ""), ("non-string", None), ("non-ASCII", "synthetic-ø"),
        ("parts", f"nca_v1.{sample}"), ("prefix", f"sample.{sample}.YQ"),
        ("metadata alphabet", "nca_v1.***.YQ"), ("metadata length", "nca_v1.Z.YQ"),
        ("metadata JSON", f"nca_v1.{b64(b'{example')}.YQ"),
        ("metadata type", f"nca_v1.{b64(b'[]')}.YQ"),
        ("version number", key_for({**good, "version": 2})),
        ("version type", key_for({**good, "version": True})),
        ("secret alphabet", f"nca_v1.{sample}.***"), ("empty secret", f"nca_v1.{sample}."),
        ("invalid DER", key_for({**good, "ca_certificate": "YQ"})),
    ]
    for field in ("cluster_id", "token_id", "ca_certificate"):
        names_and_keys.extend([
            (f"missing {field}", key_for({k: v for k, v in good.items() if k != field})),
            (f"empty {field}", key_for({**good, field: ""})),
        ])
    valid_env = {"NCA_ENDPOINT": endpoint, "NCA_API_KEY": pem_key}
    env_cases = [
        ("missing endpoint", {"NCA_API_KEY": pem_key, "NCA_URL": endpoint}, "NCA_ENDPOINT"),
        ("missing key", {"NCA_ENDPOINT": endpoint, "NCA_TOKEN": pem_key}, "NCA_API_KEY"),
        ("empty endpoint", {**valid_env, "NCA_ENDPOINT": " "}, "NCA_ENDPOINT"),
        ("empty key", {**valid_env, "NCA_API_KEY": " "}, "NCA_API_KEY"),
        ("malformed endpoint", {**valid_env, "NCA_ENDPOINT": "https://127.0.0.1:abc"}, "endpoint"),
        ("malformed key", {**valid_env, "NCA_API_KEY": "synthetic-invalid"}, "api_key"),
    ]
    audit = Counter()
    active = False

    def observe(event, _):
        if active and (event == "open" or event.startswith("socket.")):
            audit[event] += 1

    sys.addaudithook(observe)
    active = True
    try:
        for _, malformed in names_and_keys:
            assert failure(lambda: Cluster(endpoint, api_key=malformed), errors.ValidationError).path == "api_key"
        for _, values, path in env_cases:
            with patch.dict(environ, values, clear=True):
                assert failure(Cluster.from_env, errors.ValidationError).path == path
        for alias, expected in ((endpoint, endpoint), (endpoint.removeprefix("https://"), endpoint),
                                ("https://127.0.0.1", "https://127.0.0.1:443"),
                                ("127.0.0.1", "https://127.0.0.1:7400")):
            for key in (pem_key, der_key):
                with Cluster(alias, api_key=key) as client:
                    assert client.endpoint == expected
        with patch.dict(environ, valid_env, clear=True), Cluster.from_env() as client:
            assert client.endpoint == endpoint
    finally:
        active = False
    assert not audit
    emit("local construction", malformed_keys=[name for name, _ in names_and_keys],
         environment_cases=[name for name, _, _ in env_cases], endpoint_key_pairs=8,
         file_open_audit_count=audit["open"], socket_audit_count=0)


def connection_checks(ca, context):
    from os import environ
    from unittest.mock import patch

    pem_key = key_for(meta(ca, "pem"))
    der_text = base64.b64encode(ssl.PEM_cert_to_DER_cert(ca)).decode("ascii")
    der_key = key_for(meta(der_text, "der"))
    cursors = []

    def route(method, path, query, _body, _header):
        assert method == "GET"
        if path == "/v3/cluster/status":
            return 200, status_payload()
        assert path == "/v3/events" and query["follow"] == ["true"]
        cursor = int(query["cursor"][0])
        cursors.append(cursor)
        return 200, json.dumps(event_payload(cursor + 1)).encode() + b"\n"

    with peer(context, [pem_key, der_key], route) as (endpoint, requests):
        construction(endpoint, ca, pem_key, der_key)
        assert not requests
        with Cluster(endpoint, api_key=pem_key) as client:
            assert client.status().id == client.status().id == CLUSTER_ID
            with client.watch(cursor=9) as watch:
                assert [next(watch).cursor, next(watch).cursor] == [10, 11]
        with patch.dict(environ, {"NCA_ENDPOINT": endpoint, "NCA_API_KEY": der_key}, clear=True):
            with Cluster.from_env() as client:
                assert client.status().id == CLUSTER_ID
        assert cursors == [9, 10]
        expected = ["/v3/info", "/v3/cluster/status", "/v3/cluster/status", "/v3/events",
                    "/v3/events", "/v3/info", "/v3/cluster/status"]
        assert [row["path"] for row in requests] == expected
        assert all(row["matched"] for row in requests)
        connections = {row["connection"] for row in requests}
        assert len(connections) == len(expected)
        emit("accepted HTTPS", paths=expected, bearer_matches=len(requests),
             tls_versions=sorted({row["tls"] for row in requests}), connections=len(connections),
             watch_request_cursors=cursors)

    with peer(context, [pem_key], route, version=2) as (endpoint, requests):
        with Cluster(endpoint, api_key=pem_key) as client:
            app = App("example", image=IMAGE)
            for _ in range(2):
                result = failure(lambda: client.deploy(app), errors.UnavailableError)
                assert result.code == "incompatible_api"
        assert len(requests) == 1 and requests[0]["path"] == "/v3/info" and requests[0]["matched"]
        emit("unsupported API version", advertised_api=2, error=type(result).__name__, code=result.code,
             info_requests=1, deploy_requests=0, repeat_requests=0)


def diagnostics_checks(ca, context):
    init_key = key_for(meta(ca, "init"))
    issued_key = key_for(meta(ca, "api-issuance"))
    markers = {name: f'PYV-SYNTHETIC-{name}-{uuid4().hex}' for name in (
        "join", "bootstrap", "secret-1", "secret-2", "secret-3", "password-1", "password-2", "literal",
    )}
    for label in ("bootstrap", "secret-2", "password-2", "literal"):
        markers[label] += '\n"quoted" café'
    for label, key in (("init", init_key), ("issued", issued_key)):
        _, metadata, secret = key.split(".")
        markers.update({f"{label}-key": key, f"{label}-metadata": metadata, f"{label}-component": secret})
    variants = {
        label: {text, json.dumps(text)[1:-1], json.dumps(text, ensure_ascii=False)[1:-1]}
        for label, text in markers.items()
    }
    captures = {}
    observed_errors = Counter()

    def scan(value, *, exclude=()):
        return sorted(label for label, forms in variants.items() if label not in exclude
                      and any(form in value for form in forms))

    def capture(label, value, *, public=None, exclude=()):
        captures[f"{label} str"] = scan(str(value))
        captures[f"{label} repr"] = scan(repr(value))
        if public is not None:
            captures[f"{label} public data"] = scan(json.dumps(public, default=str), exclude=exclude)

    def chained(error):
        try:
            raise RuntimeError("fixture wraps an SDK exception") from error
        except RuntimeError as wrapper:
            return "".join(traceback.format_exception(wrapper))

    def capture_error(label, action, kind, code=None):
        error = failure(action, kind)
        if code is not None:
            assert error.code == code
        observed_errors[kind.__name__] += 1
        capture(label, error, public={field: getattr(error, field) for field in
                                       ("message", "path", "request_id", "args", "code", "status")})
        captures[f"{label} traceback"] = scan(chained(error))
        return error

    def wire_error(code, header, *values):
        _, metadata, component = header.removeprefix("Bearer ").split(".")
        texts = (header, metadata, component, *values)
        echoes = [text for value in texts for text in (value, json.dumps(value)[1:-1],
                                                      json.dumps(value, ensure_ascii=False)[1:-1])]
        return {"error": {"code": code, "message": " | ".join(echoes),
                          "path": metadata, "request_id": component}}

    version = 0
    echo_confirmation = False
    declaration_specs = {}
    timestamp = 0
    secret_ref = {"secret": "fixture"}
    redacted_diff = {"files./app/config": {"before": None, "after": "fixture digest"},
                     "files./app/secret": {"before": None, "after": secret_ref}}
    change = {"action": "create", "kind": "app", "resource_id": "example", "requires_rollout": True,
              "diff": redacted_diff}
    api_issuance = {"id": "api-issuance", "scope": "read", "value": issued_key}
    join_issuance = {"id": "join-issuance", "scope": "join-as-worker", "value": markers["join"],
                     "bootstrap": markers["bootstrap"]}
    faults = {
        "invalid": (400, errors.ValidationError), "unauthenticated": (401, errors.AuthenticationError),
        "forbidden": (403, errors.ForbiddenError), "not_found": (404, errors.NotFoundError),
        "conflict": (409, errors.ConflictError), "unavailable": (503, errors.UnavailableError),
        "cursor_expired": (410, errors.CursorExpiredError), "future_error": (502, errors.ContainerAppsError),
    }

    def route(method, path, _query, body, header):
        nonlocal version
        if path == "/v3/cluster/status":
            return 200, status_payload()
        if path == "/v3/deploy":
            assert method == "POST"
            for entry in body["resources"]:
                assert entry["spec"]["files"] == {"/app/config": markers["literal"], "/app/secret": secret_ref}
                declaration_specs[entry["kind"]] = entry["spec"]
            if body["dry_run"]:
                return 200, {"changes": [change], "resolved_images": {}, "review_token": "fixture-review"}
            assert body["review_token"] == "fixture-review"
            return 200, {"id": "fixture-deploy", "kind": "app", "resource_id": "example", "app_id": "example",
                         "revision": 1, "action": "created", "changes": [change]}
        if path == "/v3/deployments/fixture-deploy":
            return 200, {"deployment_id": "fixture-deploy", "revision": 1, "state": "failed", "apps": [],
                         "message": "synthetic rollout failed"}
        if path in ("/v3/apps/example", "/v3/jobs/example"):
            return 200, declaration_specs["app" if path.startswith("/v3/apps/") else "job"]
        if path == "/v3/apps/example/history":
            return 200, {"items": [{"id": 1, "kind": "app", "resource_id": "example", "created_at": timestamp,
                                    "spec": declaration_specs["app"], "resolved_images": {}}]}
        if path == "/v3/events":
            return 200, json.dumps(event_payload(1)).encode() + b"\n"
        if path == "/v3/tokens":
            return 200, api_issuance
        if path == "/v3/machines:invite":
            return 200, join_issuance
        if path.endswith(":confirm"):
            if echo_confirmation:
                values = ((issued_key,) if path.endswith("/api-issuance:confirm") else
                          (markers["join"], markers["bootstrap"]))
                return 400, wire_error("invalid", header, *values)
            return 200, {}
        if path == "/v3/secrets/fixture":
            version += 1
            assert body["value"] == markers[f"secret-{version}"]
            if version == 3:
                return 400, wire_error("invalid", header, body["value"])
            return 200, {"name": "fixture", "version": version, "updated_at": timestamp}
        if path == "/v3/registries/fixture.invalid":
            if body["password"] == markers["password-2"]:
                return 400, wire_error("invalid", header, body["password"])
            assert body["password"] == markers["password-1"]
            return 200, {"host": "fixture.invalid", "username": "fixture", "updated_at": timestamp}
        if path == "/v3/apps/example:restart":
            return 504, wire_error("unknown_outcome", header)
        if path == "/v3/runs/synthetic":
            return 503, wire_error("unavailable", header)
        if path == "/v3/apps/timeout":
            time.sleep(0.7)
            return 200, {}
        code = path.rsplit("/", 1)[-1].replace("-", "_")
        assert code in faults, path
        return faults[code][0], wire_error(code, header)

    logger = logging.getLogger()
    log_level = logger.level
    log_stream = StringIO()
    log_handler = logging.StreamHandler(log_stream)
    logger.addHandler(log_handler)
    logger.setLevel(logging.DEBUG)
    try:
        with warnings.catch_warnings(record=True) as caught, peer(context, [init_key], route) as (endpoint, requests):
            warnings.simplefilter("always")
            with Cluster(endpoint, api_key=init_key, timeout=0.3) as client:
                capture("client", client)
                capture("status", client.status())
                files = {"/app/config": markers["literal"], "/app/secret": Secret("fixture")}
                app, job = App("example", image=IMAGE, files=files), Job("example", image=IMAGE, files=files)
                capture("input app", app)
                capture("input job", job)
                preview = client.deploy(app, job, dry_run=True)
                capture("preview", preview, public=[asdict(item) for item in preview.changes])
                deployed = client.deploy(preview)
                capture("commit", deployed, public=[asdict(item) for item in deployed.changes])
                for label, declaration in (("fetched app", client.apps.get("example")),
                                           ("fetched job", client.jobs.get("example"))):
                    public = declaration.to_dict()
                    assert public["files"] == {"/app/config": markers["literal"], "/app/secret": secret_ref}
                    capture(label, declaration, public=public, exclude=("literal",))
                [revision] = client.apps.history("example")
                assert revision.spec["files"]["/app/config"] == markers["literal"]
                capture("history", revision, public=revision.spec, exclude=("literal",))
                with client.watch(cursor=0) as watch:
                    event = next(watch)
                    capture("event", event, public=asdict(event))
                for label, token, expected in (("api issuance", client.tokens.create(scope="read"), api_issuance),
                                               ("join issuance", client.machines.invite(), join_issuance)):
                    assert token.value == expected["value"] and token.bootstrap == expected.get("bootstrap")
                    public = asdict(token)
                    del public["value"], public["bootstrap"]
                    capture(label, token, public=public)
                echo_confirmation = True
                capture_error("api issuance confirmation echo", lambda: client.tokens.create(scope="read"),
                              errors.ValidationError, "invalid")
                capture_error("join issuance confirmation echo", client.machines.invite,
                              errors.ValidationError, "invalid")
                for index in (1, 2):
                    info = client.secrets.set("fixture", markers[f"secret-{index}"])
                    assert info.version == index
                    capture(f"secret result {index}", info, public=asdict(info))
                capture_error("secret write echo", lambda: client.secrets.set("fixture", markers["secret-3"]),
                              errors.ValidationError, "invalid")
                result = client.registries.set("fixture.invalid", username="fixture", password=markers["password-1"])
                capture("registry result", result, public=asdict(result))
                capture_error("password write echo", lambda: client.registries.set(
                    "fixture.invalid", username="fixture", password=markers["password-2"]),
                    errors.ValidationError, "invalid")
                for code, (_, kind) in faults.items():
                    capture_error(f"header echo {code}", lambda: client.apps.get(code.replace("_", "-")), kind, code)
                capture_error("header echo unknown outcome", lambda: client.apps.restart("example"),
                              errors.UnknownOutcomeError, "unknown_outcome")
                timeout = capture_error("request timeout", lambda: client.apps.get("timeout"), errors.TransportError)
                assert "timed out" in timeout.message
                timeout = capture_error("job wait with transient error", lambda: client.jobs.runs.wait(
                    "synthetic", timeout=0.1), errors.WaitTimeoutError)
                assert type(timeout.__cause__) is errors.UnavailableError
                capture_error("failed deployment", deployed.wait_ready, errors.DeploymentError)
                capture_error("missing deploy resource", client.deploy, errors.ValidationError)
            capture_error("malformed key", lambda: Cluster(endpoint, api_key=init_key + ".invalid"),
                          errors.ValidationError)
            assert requests and all(row["matched"] for row in requests)
            assert any(row["path"] == "/v3/apps/timeout" for row in requests)

        with socket.socket() as disconnected:
            disconnected.bind(("127.0.0.1", 0))
            local = f"https://127.0.0.1:{disconnected.getsockname()[1]}"
            with Cluster(local, api_key=init_key, timeout=0.1) as client:
                capture_error("unavailable local HTTPS endpoint", client.status, errors.TransportError)
        with interrupted_handshake() as (local, hellos):
            with Cluster(local, api_key=init_key, timeout=0.15) as client:
                capture_error("interrupted TLS handshake", client.status, errors.TransportError)
        assert hellos and all(hellos)
    finally:
        logger.removeHandler(log_handler)
        logger.setLevel(log_level)
    captures["debug logs"] = scan(log_stream.getvalue())
    captures["warnings"] = scan("\n".join(str(item.message) for item in caught))

    assert scan(chained(RuntimeError(markers["init-key"]))) == ["init-component", "init-key", "init-metadata"]
    assert scan(json.dumps({"diff": {"value": markers["secret-2"]}})) == ["secret-2"]
    findings = {label: hits for label, hits in captures.items() if hits}
    emit("diagnostic scans", captures=len(captures), markers=sorted(markers), error_counts=observed_errors,
         bearer_matches=len(requests), warning_count=len(caught), debug_log_lines=len(log_stream.getvalue().splitlines()),
         findings=findings, scanner_controls_detected=2, interrupted_tls_connections=len(hellos))
    assert not findings, findings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("check", choices=("PYV-002", "PYV-003"))
    parser.add_argument("wheel", type=Path)
    options = parser.parse_args()
    installed = distribution("nabedra-container-apps")
    assert installed.version == sdk.__version__ == "1.2.0"
    assert Path(sdk.__file__).resolve() == Path(installed.locate_file("nabedra_container_apps/__init__.py")).resolve()
    assert sys.prefix != sys.base_prefix and sys.flags.isolated
    emit("installed SDK", check=options.check, version=installed.version, python=sys.version.split()[0],
         ssl=ssl.OPENSSL_VERSION, wheel_sha256=hashlib.sha256(options.wheel.read_bytes()).hexdigest())
    with TemporaryDirectory(prefix="pyv-loopback-") as directory:
        ca, context = make_certificates(Path(directory))
        if options.check == "PYV-002":
            connection_checks(ca, context)
        else:
            diagnostics_checks(ca, context)


if __name__ == "__main__":
    main()
