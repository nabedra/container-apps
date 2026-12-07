"""PYCMP-003 fault matrix over the installed SDK's ordinary public calls."""

from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
import socket
import tempfile
import unittest
from urllib.parse import urlsplit

import nabedra_container_apps as nca

from .review_wire import Reply, answer, certificates, emit, endpoint, error


STATUS = {"id": "cluster-1", "name": "review", "revision": 12, "voters": ["m1"]}
MACHINE = {"id": "m1", "daemon_version": "1.0.0", "addresses": ["127.0.0.1"], "labels": {}}
APP = "/v1/apps/app"
POD = f"{APP}/pods/web"
INSTANCE = f"{POD}/instances"


def bootstrap(request):
    rows = {
        "/v1/status": STATUS, "/v1/machines": {"items": [MACHINE]}, "/v1/machines/m1": MACHINE,
        APP: {"name": "app"}, POD: {"name": "web", "image": "busybox:stable"},
        INSTANCE: [{"name": "web-0"}],
    }
    return replace(answer(rows[urlsplit(request.path).path]), close=True)


def raw_reply(message):
    def send(handler):
        handler.connection.sendall(message)
        handler.close_connection = True
    return send


def replies():
    codes = ((401, "unauthenticated"), (403, "forbidden"), (404, "not_found"), (409, "conflict"),
             (400, "invalid"), (503, "unavailable"), (504, "unknown_outcome"))
    yield from ((f"error-{code}", error(status, code)) for status, code in codes)
    shapes = (
        {"revision": "not-an-int"}, {"capacity": {"cpu": []}}, {"addresses": 7}, {"labels": 7},
        {"voters": "not-a-list"}, {"items": False}, {"changes": "bad"}, [{"ordinal": "bad"}],
    )
    yield from ((f"wrong-field-{i}", answer(value)) for i, value in enumerate(shapes))
    for i, body in enumerate((b"{", b'{"a":', b"undefined", b"\xff", b"}", b"true false", b"{bad}", b"[1,]")):
        yield f"malformed-json-{i}", Reply(body=body)
    for i in range(8):
        body = b'{"revision":34,"name":"fixture"}\n'
        yield f"cut-body-offset-{i + 1}", Reply(body=body[:i + 1], content_length=len(body), close=True)
    yield "reset-after-request", None
    yield "cut-status-line", raw_reply(b"HTTP/1.1")
    yield "cut-response-headers", raw_reply(b"HTTP/1.1 200 OK\r\nContent-Len")
    yield "invalid-status-line", raw_reply(b"not an HTTP response\r\n")
    yield "cut-chunk", raw_reply(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n10\r\nabc")


def calls(cluster):
    machine = cluster.machines.get("m1")
    app = cluster.apps.get("app")
    pod = app.pods.get("web")
    instance, = pod.instances()

    def first_log():
        lines = instance.logs()
        try:
            return next(lines, None)
        finally:
            lines.close()

    return {
        "cluster.status": cluster.status, "cluster.resources": cluster.resources, "cluster.metrics": cluster.metrics,
        "cluster.plan": lambda: cluster.plan(nca.Blueprint()), "cluster.apply": lambda: cluster.apply(nca.Blueprint()),
        "blueprint.get": cluster.blueprint.get, "blueprint.history": lambda: list(cluster.blueprint.history()),
        "blueprint.diff": lambda: cluster.blueprint.diff(1), "blueprint.rollback": lambda: cluster.blueprint.rollback(1),
        "machines.list": lambda: list(cluster.machines.list()), "machines.get": lambda: cluster.machines.get("m1"),
        "machine.status": machine.status, "machine.resources": machine.resources, "machine.metrics": machine.metrics,
        "machine.update_labels": lambda: machine.update_labels({"role": "review"}),
        "machine.cordon": machine.cordon, "machine.uncordon": machine.uncordon,
        "apps.list": lambda: list(cluster.apps.list()), "apps.get": lambda: cluster.apps.get("app"),
        "app.status": app.status, "app.resources": app.resources, "app.metrics": app.metrics, "app.start": app.start,
        "pods.list": lambda: list(app.pods.list()), "pods.get": lambda: app.pods.get("web"),
        "pod.status": pod.status, "pod.metrics": pod.metrics, "pod.scale": lambda: pod.scale(2),
        "pod.instances": pod.instances, "instance.logs": first_log,
    }


class ExceptionMatrix(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(scratch.cleanup)
        root = Path(scratch.name)
        for name in ("trusted", "untrusted", "wrong-host"):
            (root / name).mkdir()
        cls.trusted = certificates(root / "trusted")
        cls.untrusted = certificates(root / "untrusted")
        cls.wrong_host = certificates(root / "wrong-host", san="IP:127.0.0.2", issuer=cls.trusted[0])
        cls.creds = nca.Credentials.from_token("synthetic-exception-grid", ca=str(cls.trusted[0]))

    def checked(self, fault, operations):
        self.assertEqual(len(operations), 30)
        for name, run in operations.items():
            with self.subTest(fault=fault, operation=name):
                try:
                    run()
                except nca.ContainerAppsError as caught:
                    label = type(caught).__name__
                except Exception as escaped:
                    emit("PYCMP-003", fault=fault, operation=name, escaped=type(escaped).__name__)
                    self.fail(f"{type(escaped).__name__} escaped {name} during {fault}")
                else:
                    # Several methods expose a compatible fallback or raw data.
                    label = "returned"
                emit("PYCMP-003", fault=fault, operation=name, outcome=label)

    def test_PYCMP_003_1200_public_call_exception_matrix(self):
        matrix = dict(replies())
        self.assertEqual(len(matrix), 36)
        for fault, reply in matrix.items():
            armed = False

            def script(request):
                return reply if armed else bootstrap(request)

            with endpoint(self.trusted, script) as (address, _):
                with nca.Cluster.connect(address, self.creds, timeout=1.5) as cluster:
                    operations = calls(cluster)
                    armed = True
                    self.checked(fault, operations)

        for fault, cert in (
            ("refused", None), ("untrusted-issuer", self.untrusted),
            ("wrong-certificate-name", self.wrong_host), ("plaintext-on-tls-port", None),
        ):
            with ExitStack() as stack:
                # The boot server is closed after every successful setup exchange.
                boot = endpoint(self.trusted, bootstrap)
                with boot as (address, _):
                    extras = []
                    if fault != "refused":
                        extra, _ = stack.enter_context(endpoint(cert, bootstrap))
                        extras.append(extra)
                    cluster = stack.enter_context(nca.Cluster.connect([address, *extras], self.creds, timeout=1.0))
                    operations = calls(cluster)
                self.checked(fault, operations)

    def test_PYCMP_003_rejects_50_invalid_spec_constructions(self):
        durations = ["10x", "-5s", "", "3 sec", "h", "2hour", "NaN", "s", "2m3s", "1.5s"]
        sizes = ["8GB", "-1Gi", "Gi", "-1", "", "4kB", "12 XB", "Mi", "3m", "Inf"]
        cpus = ["2", True, False, -1, -0.5, float("nan"), float("inf"), float("-inf"), [], {}]
        constructors = (
            [(nca.Lifecycle, "drain_timeout", value) for value in durations]
            + [(nca.HealthCheck.tcp, "interval", value) for value in durations]
            + [(nca.Resources, "memory", value) for value in sizes]
            + [(nca.Capacity, "disk", value) for value in sizes]
            + [(nca.Resources, "cpu", value) for value in cpus]
        )
        self.assertEqual(len(constructors), 50)
        for index, (constructor, field, value) in enumerate(constructors):
            with self.subTest(case=index, field=field), self.assertRaises(nca.ValidationError):
                args = (80,) if constructor == nca.HealthCheck.tcp else ()
                constructor(*args, **{field: value})
            emit("PYCMP-003", constructor=constructor.__name__, field=field, outcome="ValidationError",
                 value_type=type(value).__name__)

    def test_PYCMP_003_direct_spec_decoders_and_unit_parsers_return_typed_errors(self):
        failures = (
            (nca.Resources.from_dict, {"gpu": "not an integer"}),
            (nca.MachineSelector.from_dict, []),
            (nca.Pod.from_dict, {"name": "worker", "image": "busybox:stable", "replicas": {}}),
            (nca.Blueprint.from_dict, {"apps": [None]}),
            (nca.parse_duration, float("inf")),
            (nca.parse_duration, 10 ** 400),
            (nca.parse_duration, "9" * 5000 + "d"),
            (nca.parse_size, "9" * 400 + "Gi"),
            (nca.parse_size, "1..5Gi"),
        )
        for read, value in failures:
            with self.subTest(read=read.__qualname__), self.assertRaises(nca.ValidationError):
                read(value)
            emit("PYCMP-003", direct=read.__qualname__, outcome="ValidationError")
        with self.assertRaises(TypeError):
            nca.Resources.from_dict()
        self.assertEqual(nca.Resources.from_dict(d={"gpu": 3}).gpu, 3)
        self.assertEqual(nca.Blueprint.from_dict(data={}), nca.Blueprint())
        self.assertEqual(nca.parse_duration("250ms"), 0.25)
        self.assertEqual(nca.parse_size("0.5Gi"), 536_870_912)


if __name__ == "__main__":
    unittest.main(verbosity=2)
