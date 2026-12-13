#!/usr/bin/env python3
"""Exercise the installed SDK against a local scripted and forwarding HTTPS peer."""

import base64
import http.server
import json
import socket
import ssl
import subprocess
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from nabedra_container_apps import App, Cluster, Job, _transport, errors

from pyv_live import IMAGE, WORK, emit, installed, raw, sdk


CLUSTER_ID = "pyv005-peer"
OPS = [
    ("cluster status", False, False, lambda c: c.status()),
    ("app get", False, False, lambda c: c.apps.get("canary")),
    ("app status", False, False, lambda c: c.apps.status("canary")),
    ("job get", False, False, lambda c: c.jobs.get("canary")),
    ("app start", True, False, lambda c: c.apps.start("canary")),
    ("app limit", True, False, lambda c: c.apps.set_max_runtime("canary", "1m")),
    ("app deploy", True, False, lambda c: c.deploy(App("canary", image=IMAGE))),
    ("app restart", True, True, lambda c: c.apps.restart("canary")),
    ("app rollback", True, True, lambda c: c.apps.rollback("canary", 1)),
    ("job run", True, True, lambda c: c.jobs.run("canary")),
]
CODES = [
    ("unauthenticated", 401, errors.AuthenticationError),
    ("forbidden", 403, errors.ForbiddenError),
    ("not_found", 404, errors.NotFoundError),
    ("conflict", 409, errors.ConflictError),
    ("invalid", 400, errors.ValidationError),
    ("unavailable", 503, errors.UnavailableError),
    ("unknown_outcome", 504, errors.UnknownOutcomeError),
]


def b64(data):
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


class ScriptedPeer:
    def __init__(self, path, cluster_id, respond):
        self.token = "nca_v1." + b64(json.dumps({
            "version": 1, "cluster_id": cluster_id, "token_id": "matrix", "ca_certificate":
            (path / "cert.pem").read_text(),
        }).encode()) + "." + b64(b"synthetic-matrix-secret")
        self.attempts = []
        self.calls = {}
        self.lock = threading.Lock()
        peer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                length = int(self.headers.get("Content-Length", 0))
                request = self.rfile.read(length) if length else b""
                if self.path == "/v3/info":
                    status, payload, request_id = 200, {
                        "cluster_id": cluster_id, "daemon_version": "1.2.0", "api_version": 3,
                    }, "fixture-handshake"
                else:
                    idempotency = self.headers.get("Idempotency-Key")
                    with peer.lock:
                        index = peer.calls.get(self.path, 0) + 1
                        peer.calls[self.path] = index
                    result = respond(self.command, self.path, request, idempotency, index)
                    if result is None:
                        self.close_connection = True
                        self.connection.shutdown(socket.SHUT_RDWR)
                        return
                    status, payload, request_id = result
                    with peer.lock:
                        peer.attempts.append((self.command, self.path, bool(idempotency), status, request_id))
                data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Content-Type", "application/json")
                self.send_header("X-Request-Id", request_id)
                self.send_header("X-NCA-Cluster-Id", cluster_id)
                self.end_headers()
                self.wfile.write(data)

            do_POST = do_GET

            def log_message(self, *_):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(path / "cert.pem", path / "key.pem")
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.thread = threading.Thread(target=lambda: self.server.serve_forever(poll_interval=.05))
        self.endpoint = f"https://127.0.0.1:{self.server.server_port}"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()


def scripted(name, status):
    def respond(method, path, payload, idempotency, index):
        request = f"fixture-{name}-{uuid4().hex[:12]}"
        body = b"<html>fixture 502</html>" if name == "non-JSON" else {
            "error": {"code": name, "message": f"fixture {name}", "request_id": request},
        }
        return status, body, request
    return respond


def exception(action):
    try:
        action()
    except errors.ContainerAppsError as error:
        return error
    raise AssertionError("scripted HTTP error did not raise")


def test_operation(peer, code, http_status, expected, spec):
    label, write, non_repeatable, operation = spec
    with Cluster(peer.endpoint, api_key=peer.token, timeout="4s") as cluster:
        result = exception(lambda: operation(cluster))
    expected_type = (errors.TransportError if code == "unknown_outcome" and not non_repeatable
                     else expected)
    assert type(result) is expected_type, (label, code, type(result))
    if expected_type is not errors.TransportError:
        assert result.status == http_status and result.code == code
        assert result.message == f"fixture {code}"
    assert result.request_id
    method, path, has_key, status, header = next(row for row in peer.attempts if row[-1] == result.request_id)
    assert has_key == write and status == http_status
    emit("scripted HTTPS response", method=method, path=path, code=code, status=status,
         error=type(result).__name__, operation=label, idempotency_header=has_key,
         request_id=result.request_id, response_header=header)


def scripted_matrix(path):
    for code, status, expected in CODES:
        with ScriptedPeer(path, CLUSTER_ID, scripted(code, status)) as peer:
            with ThreadPoolExecutor(max_workers=10) as pool:
                running = [pool.submit(test_operation, peer, code, status, expected, item) for item in OPS]
                for result in running:
                    result.result()
            counts = {"/v3/cluster/status": 5, "/v3/apps/canary": 5,
                      "/v3/apps/canary/status": 5, "/v3/jobs/canary": 5, "/v3/apps/canary:start": 5,
                      "/v3/apps/canary:set-max-runtime": 5, "/v3/deploy": 5, "/v3/apps/canary:restart": 5,
                      "/v3/apps/canary:rollback": 5, "/v3/jobs/canary/runs": 5}
            if status not in (503, 504):
                counts = {target: 1 for target in counts}
            assert peer.calls == counts, (code, peer.calls)
            emit("scripted attempt counts", code=code, counts=peer.calls)
    for code in ("future_code", "non-JSON"):
        with ScriptedPeer(path, CLUSTER_ID, scripted(code, 502)) as peer:
            with Cluster(peer.endpoint, api_key=peer.token) as cluster:
                result = exception(cluster.status)
                assert type(result) is errors.ContainerAppsError and result.status == 502
                assert result.code == ("http_502" if code == "non-JSON" else code)
            emit("unrecognized failure", code=code, status=result.status,
                 error=type(result).__name__, request_id=result.request_id)
    reserved = socket.socket()
    try:
        reserved.bind(("127.0.0.1", 0))
        host, port = reserved.getsockname()
        with Cluster(f"https://{host}:{port}", api_key=peer.token, timeout="400ms") as cluster:
            for label, _, _, operation in OPS:
                result = exception(lambda: operation(cluster))
                assert type(result) is errors.TransportError and result.request_id is None
                emit("connection refused before send", operation=label, error=type(result).__name__)
    finally:
        reserved.close()

    original = _transport.error_from_wire

    def wrong_unavailable(*args, **kwargs):
        result = original(*args, **kwargs)
        if isinstance(result, errors.UnavailableError):
            return errors.TransportError(result.message, code=result.code, request_id=result.request_id,
                                         status=result.status)
        return result

    with ScriptedPeer(path, CLUSTER_ID, scripted("unavailable", 503)) as peer:
        with patch.object(_transport, "error_from_wire", wrong_unavailable):
            try:
                test_operation(peer, "unavailable", 503, errors.UnavailableError, OPS[0])
            except AssertionError as rejected:
                assert "TransportError" in str(rejected)
                emit("mis-mapped unavailable control rejected", expected="UnavailableError",
                     actual="TransportError")
            else:
                raise AssertionError("unavailable mapping control escaped the oracle")


def forwarding_run(path):
    name = f"pyv5-peer-{uuid4().hex[:8]}"
    attempts = []
    with sdk() as upstream:
        upstream.deploy(Job(name, image=IMAGE, command=["echo", "run"],
                            reserved_cpu=.08, reserved_memory="32Mi"))
        try:
            def forward(method, target, payload, idempotency, index):
                assert target == f"/v3/jobs/{name}/runs" and method == "POST"
                response = raw(method, target.removeprefix("/v3/"), json.loads(payload),
                               headers={"Idempotency-Key": idempotency})
                assert 200 <= response[0] < 300 and idempotency
                attempts.append((idempotency, response[2]["id"], response[1]))
                return None if index == 1 else (response[0], response[2], response[1])

            with ScriptedPeer(path, upstream.status().id, forward) as peer:
                with Cluster(peer.endpoint, api_key=peer.token, timeout="4s") as client:
                    run = client.jobs.run(name)
            assert len(attempts) == 2 and attempts[0][:2] == attempts[1][:2]
            assert attempts[0][1] == run.id and [entry.id for entry in upstream.jobs.runs.list(name)] == [run.id]
            done = upstream.jobs.runs.wait(run.id, timeout="45s")
            assert done.state == "succeeded"
            emit("HTTPS connection closed after first upstream job receipt", app=name, run=run.id,
                 attempts=len(attempts), idempotency_keys=1, runs=1,
                 upstream_request_ids=[entry[2] for entry in attempts], outcome=done.state)
        finally:
            upstream.jobs.remove(name)


def main():
    installed()
    with tempfile.TemporaryDirectory(prefix="pyv005-peer-", dir=WORK) as location:
        path = Path(location)
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=PYV-005 fixture", "-addext", "subjectAltName=IP:127.0.0.1",
                        "-keyout", str(path / "key.pem"), "-out", str(path / "cert.pem")],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        scripted_matrix(path)
        forwarding_run(path)


if __name__ == "__main__":
    main()
