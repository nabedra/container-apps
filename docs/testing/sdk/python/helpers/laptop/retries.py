"""Check ordinary write retry semantics using disposable scripted HTTPS endpoints."""

from contextlib import ExitStack
from itertools import product
import json
from pathlib import Path
import socket
import struct
import sys
import tempfile
import threading
import time
from urllib.parse import urlsplit

import nabedra_container_apps as nca

sys.path.insert(0, str(Path(sys.argv[1]) / "tests"))
from review_wire import answer, certificates, emit, endpoint, error


RESPONSES = {
    "closed": None,
    "unknown": error(504, "unknown_outcome"),
    "unavailable": error(503, "unavailable"),
    "unauthenticated": error(401, "unauthenticated"),
    "forbidden": error(403, "forbidden"),
    "not_found": error(404, "not_found"),
    "conflict": error(409, "conflict"),
    "invalid": error(400, "invalid"),
    "success": answer({"revision": 17, "id": "run-17", "name": "review"}),
}


def setup_answer(req):
    path = urlsplit(req.path).path
    if path == "/v1/status":
        return answer({"id": "cluster", "name": "scripted", "revision": 12, "voters": ["m1"]})
    if path == "/v1/machines":
        return answer({"items": [{"id": "m1", "daemon_version": "1.0.0"}]})
    if path == "/v1/machines/m1":
        return answer({"id": "m1", "daemon_version": "1.0.0", "addresses": [], "labels": {}})
    if path == "/v1/apps/app":
        return answer({"name": "app"})
    if path == "/v1/apps/app/pods/web":
        return answer({"name": "web", "image": "busybox:stable", "version": 4})
    return error(404, "not_found")


def operations(cluster):
    app = cluster.apps.get("app")
    pod = app.pods.get("web")
    machine = cluster.machines.get("m1")
    return {
        "apply": lambda: cluster.apply(nca.Blueprint()),
        "rollback": lambda: cluster.blueprint.rollback(12),
        "scale": lambda: pod.scale(2),
        "update": lambda: pod.update(image="busybox:stable"),
        "restart": pod.restart,
        "secrets.set": lambda: cluster.secrets.set("review-secret", "synthetic"),
        "tokens.create": lambda: cluster.tokens.create("read"),
        "jobs.create": lambda: app.jobs.create(nca.Job("one", "busybox:stable")),
        "jobs.cancel": lambda: app.jobs.cancel("run-17"),
        "crons.run": lambda: app.crons.run("clock"),
        "delete": lambda: cluster.apps.delete("app"),
        "cordon": machine.cordon,
    }


def matrix(certificate):
    armed = False
    current = ("success",) * 3

    def script(number):
        def answer_request(req):
            return RESPONSES[current[number]] if armed else setup_answer(req)
        return answer_request

    used_keys = set()
    with ExitStack() as stack:
        servers = [stack.enter_context(endpoint(certificate, script(number))) for number in range(3)]
        endpoints = [f"https://{host}" for host, _ in servers]
        credentials = nca.Credentials.from_token("local-retry-fixture", ca=str(certificate[0]))

        def measure(operation, outcomes):
            nonlocal current, armed
            current = outcomes
            armed = False
            with nca.Cluster.connect(endpoints, credentials, timeout=1.5) as cluster:
                run = operations(cluster)[operation]
                checkpoints = [len(trace) for _, trace in servers]
                started = time.monotonic()
                armed = True
                try:
                    run()
                except nca.ContainerAppsError as err:
                    result = type(err).__name__
                else:
                    result = "success"
                finally:
                    armed = False
                elapsed = time.monotonic() - started
                partial = [trace[start:] for start, (_, trace) in zip(checkpoints, servers)]
                emitted = [entry for requests in partial for entry in requests]
                assert emitted
                keys = [entry.headers.get("Idempotency-Key") for entry in emitted]
                assert len(set(keys)) == 1 and keys[0], (operation, outcomes, len(set(keys)))
                assert keys[0] not in used_keys
                used_keys.add(keys[0])
                assert len({(req.method, req.path, req.body) for req in emitted}) == 1
                return result, [len(requests) for requests in partial], elapsed, emitted[0].path

        for method in OPERATIONS:
            for index in range(3):
                statuses = ("closed", "unknown", "unavailable")
                sequence = statuses[index:] + statuses[:index]
                result, attempts, elapsed, path = measure(method, sequence)
                assert result == "UnknownOutcomeError"
                assert attempts == [2 if status == "unknown" else 1 for status in sequence]
                emit("PYFT-003", operation=method, path=path, outcomes=sequence, attempts=attempts,
                     elapsed_s=elapsed, same_key=True, key_unique_across_calls=True, result=result)

        stops = {"unauthenticated": "AuthenticationError", "forbidden": "ForbiddenError",
                 "not_found": "NotFoundError", "conflict": "ConflictError", "invalid": "ValidationError"}
        methods = ("apply", "rollback", "scale", "secrets.set", "jobs.create", "delete")
        for method, (outcome, want) in product(methods, stops.items()):
            result, attempts, elapsed, path = measure(method, (outcome, "success", "success"))
            assert result == want and attempts == [1, 0, 0], (method, outcome, attempts, result)
            emit("PYFT-004", operation=method, path=path, outcome=outcome, attempts=attempts,
                 elapsed_s=elapsed, result=result)
        for method, outcome in product(methods, ("closed", "unknown", "unavailable", "success")):
            cap = {"closed": 3, "unknown": 4, "unavailable": 3, "success": 1}[outcome]
            result, attempts, elapsed, path = measure(method, (outcome,) * 3)
            assert sum(attempts) <= cap
            assert (result == "success") == (outcome == "success")
            emit("PYFT-004", operation=method, path=path, outcome=outcome, attempts=attempts,
                 max_requests=cap, elapsed_s=elapsed, result=result)


OPERATIONS = (
    "apply", "rollback", "scale", "update", "restart", "secrets.set", "tokens.create",
    "jobs.create", "jobs.cancel", "crons.run", "delete", "cordon",
)


def idle_connections(certificate):
    interrupts = ("one_request", "idle_5s", "tcp_reset")
    armed = False
    negative = "negative" in sys.argv
    modes = []
    responses = []

    def script(request):
        nonlocal armed
        if not armed:
            return setup_answer(request)
        path = urlsplit(request.path).path
        if path == "/v1/status":
            payload = setup_answer(request).body
        else:
            payload = answer({"revision": 17}).body
        mode = "idle_5s" if negative else interrupts[len(modes) % len(interrupts)]
        modes.append(mode)

        def finish(handler):
            handler.send_response(200)
            handler.send_header("Content-Length", str(len(payload)))
            handler.end_headers()
            handler.wfile.write(payload)
            handler.wfile.flush()
            responses.append(request.peer_port)
            if mode == "idle_5s":
                def close():
                    try:
                        handler.connection.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                timer = threading.Timer(5, close)
                timer.daemon = True
                timer.start()
            else:
                if mode == "tcp_reset":
                    handler.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                                                  struct.pack("ii", 1, 0))
                handler.close_connection = True
        return finish

    with endpoint(certificate, script) as (address, requests):
        credentials = nca.Credentials.from_token("local-idle-fixture", ca=str(certificate[0]))
        with nca.Cluster.connect([f"https://{address}"], credentials, timeout=5) as cluster:
            before = len(requests)
            started = time.monotonic()
            armed = True
            for attempt in range(2 if negative else 100):
                if attempt:
                    time.sleep(6)
                try:
                    if attempt % 2:
                        assert cluster.apply(nca.Blueprint()).revision == 17
                    else:
                        assert cluster.status().id == "cluster"
                except nca.TransportError as error:
                    if not negative:
                        raise
                    emit("PYFT-005", altered_stale_connection_rejected=True, exception=type(error).__name__,
                         first_failed_call=attempt + 1)
                    return
                except nca.UnknownOutcomeError as error:
                    if not negative:
                        raise
                    emit("PYFT-005", altered_stale_connection_rejected=True, exception=type(error).__name__,
                         first_failed_call=attempt + 1)
                    return
            if negative:
                raise AssertionError("altered connection reuse unexpectedly passed")
            writes = [request for request in requests[before:] if request.method == "PUT"]
            ids = {request.headers.get("Idempotency-Key") for request in writes}
            assert len(ids) == len(writes) == 50 and None not in ids
            assert len(requests) - before == 100
            counts = {mode: modes.count(mode) for mode in interrupts}
            emit("PYFT-005", scripted_calls=len(modes), write_keys=len(ids), distinct_peer_ports=len(set(responses)),
                 close_modes=counts, interval_s=6, failures=0, elapsed_s=time.monotonic() - started)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as work:
        case = idle_connections if "idle" in sys.argv else matrix
        case(certificates(work))

