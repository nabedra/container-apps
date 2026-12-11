"""Spec classes: round trips, validation tables, equality, independence, units (no cluster, no fake).

Records covered: PYCOR-005, PYCOR-006 (the local half), PYCOR-007, PYCOR-008 (as v2.md section 7
defines the wire form), PYCOR-025, PYCOR-026, PYCOR-027, PYSEC-006 (the spec half), PYEDGE-004
(spec half), PYEDGE-007 (Unicode in specs).

Every validation case is run under an audit hook: constructing, validating and parsing do no
network, file or process I/O.
"""

from __future__ import annotations

import support  # noqa: F401  (makes the package importable and must come first)

import copy
import inspect
import json
import math
import pickle
import random
import unittest
from collections.abc import Callable
from typing import Any

import nabedra_container_apps as nca
from nabedra_container_apps import (
    App, Autoscale, Connection, Cron, Handler, Metric, PodSpec, Price, PriceSheet, Route, Secret, Volume, Webhook,
)
from support import AuditRecorder

P = PodSpec("nginx")  # a minimal valid pod spec used by the tables
SPEC_CLASSES = (App, PodSpec, Autoscale, Metric, Route, Handler, Volume, Connection, Cron, Webhook, Secret,
                PriceSheet, Price)
IO = ("socket.", "open", "subprocess.", "os.system", "os.exec", "os.spawn", "os.posix_spawn", "_thread.", "threading.")


def full_pod(**kw: Any) -> PodSpec:
    base: dict[str, Any] = dict(
        port=9000, cpu=0.5, memory="512Mi", max_cpu=1.5, max_memory="1Gi",
        env={"LOG_LEVEL": "info", "DB_PASSWORD": Secret("db-password")}, command=["python", "-m", "app"],
        health="/health", metrics_port=9100,
    )
    base.update(kw)
    return PodSpec("ghcr.io/acme/weather:1.0.0", **base)


def full_app(app_id: str = "weather-api") -> App:
    return App(
        app_id,
        pod_spec=full_pod(),
        scale=Autoscale(
            min=1, max=100, scale_up_cooldown="45s", scale_down_cooldown="10m",
            rules=[Metric.cpu(target=70), Metric.memory(target=80),
                   Metric.custom("queue_depth", target=100, aggregation="total", source="external", max_age="2m"),
                   Metric.custom("rps", target=50, aggregation="mean", source="app")],
        ),
        routes=[Route("weather.example.com"), Route("w.example.com", path="/api", https="internal"),
                Route("plain.example.com", https=False)],
        volumes={"/var/lib/data": Volume("data", type="persistent", size="50Gi", retain=False),
                 "/tmp/scratch": Volume("scratch"), "/srv/shared": Volume("shared-one", type="shared", size="1Gi")},
        labels={"team": "weather", "tier.x-y_z": "gold"},
        handlers=[Handler("volume.*", pod_spec=PodSpec("ghcr.io/acme/infra:1.0", cpu=0.1, memory="128Mi"), timeout="10m"),
                  Handler("capacity.needed", pod_spec=P)],
    )


def corpus() -> list[tuple[str, Any]]:
    """One minimal and one every-field instance of each of the 13 classes, and 10 seeded composite apps."""
    full_cron = Cron("nightly-report", pod_spec=full_pod(), schedule="0 3 * * *", timezone="Europe/Madrid",
                     app_id="reports", retries=2, timeout="1h", labels={"team": "data"})
    items: list[tuple[str, Any]] = [
        ("App minimal", App("a", pod_spec=P)), ("App full", full_app()),
        ("App handler-only", App("h", handlers=[Handler("app.*", pod_spec=P)])),
        ("App scale 0", App("z", pod_spec=P, scale=0)),
        ("PodSpec minimal", P), ("PodSpec full", full_pod()),
        ("Autoscale minimal", Autoscale(max=3)),
        ("Autoscale full", Autoscale(min=0, max=9, rules=[Metric.custom("q", target=5, source="external")],
                                     scale_up_cooldown="1m", scale_down_cooldown="1h")),
        ("Metric cpu", Metric.cpu(target=70)), ("Metric memory", Metric.memory(target=100)),
        ("Metric custom", Metric.custom("queue_depth", target=100, aggregation="mean", source="external", max_age="5m")),
        ("Route minimal", Route("a.example.com")), ("Route full", Route("a.example.com", path="/x/y", https="internal")),
        ("Handler minimal", Handler("app.*", pod_spec=P)),
        ("Handler full", Handler("capacity.needed", pod_spec=full_pod(), timeout="90s")),
        ("Volume minimal", Volume("v")), ("Volume full", Volume("data", type="persistent", size="10Gi", retain=False)),
        ("Connection minimal", Connection("a", "b")),
        ("Connection full", Connection("a", "b", protocol="udp", bidirectional=True, name="statsd")),
        ("Cron minimal", Cron("c", pod_spec=P)), ("Cron full", full_cron),
        ("Webhook", Webhook("ops-slack", url="https://hooks.example.com/nca", events=["app.*", "capacity.needed"],
                            secret=Secret("ops-webhook-key"))),
        ("Secret", Secret("db-password")),
        ("PriceSheet minimal", PriceSheet(rules=[Price()])),
        ("PriceSheet full", PriceSheet(currency="EUR", basis="used", rules=[
            Price(match={"tier": "gpu"}, cpu_core_hour="0.040", memory_gib_hour="0.005", disk_gib_month="0.08"),
            Price(cpu_core_hour="0.02")])),
        ("Price minimal", Price()),
        ("Price full", Price(match={"zone": "eu"}, cpu_core_hour="1.5", memory_gib_hour="0.25", disk_gib_month="3")),
    ]
    for seed in range(1, 11):
        rng = random.Random(seed)
        pod = PodSpec(
            rng.choice(["nginx", "reg:5000/a/b:v1", "ghcr.io/x/y@sha256:" + "a" * 64]),
            port=rng.randint(1, 65000), cpu=rng.randint(1, 4000) / 1000, memory=f"{rng.randint(6, 4096)}Mi",
            env={f"V{i}": rng.choice(["x", "y z", "é☃"]) for i in range(rng.randint(0, 3))},
            command=rng.choice([None, ["a", "b"]]), health=rng.choice([None, "/h"]),
        )
        items.append((f"composite seed {seed}", App(
            f"app-{seed}", pod_spec=pod, scale=rng.choice([0, 1, 7, Autoscale(min=1, max=rng.randint(1, 50))]),
            routes=[Route(f"r{i}.example.com", path=rng.choice(["/", "/a", "/a/b"])) for i in range(rng.randint(0, 3))],
            volumes={f"/v/{i}": Volume(f"vol{i}") for i in range(rng.randint(0, 2))},
            labels={f"k{i}": "v" * rng.randint(0, 5) for i in range(rng.randint(0, 3))},
        )))
    return items


def json_types_only(value: Any) -> bool:
    if value is None or isinstance(value, (bool, int, float, str)):
        return not isinstance(value, float) or math.isfinite(value)
    if isinstance(value, list):
        return all(json_types_only(v) for v in value)
    if isinstance(value, dict):
        return all(isinstance(k, str) and json_types_only(v) for k, v in value.items())
    return False


# ── PYCOR-005 ───────────────────────────────────────────────────────────────────────────────


class RoundTripTests(unittest.TestCase):
    def test_pycor_005_every_instance_round_trips(self) -> None:
        items = corpus()
        self.assertGreaterEqual(len(items), 36)
        self.assertEqual({type(spec) for _, spec in items}, set(SPEC_CLASSES))
        for label, spec in items:
            with self.subTest(label):
                data = spec.to_dict()
                self.assertTrue(json_types_only(data), data)
                self.assertEqual(json.loads(json.dumps(data)), data)
                back = type(spec).from_dict(data)
                self.assertEqual(back, spec)
                self.assertEqual(back.to_dict(), data)
                self.assertEqual(type(spec).from_dict(json.loads(json.dumps(data))), spec)

    def test_pycor_005_to_dict_returns_a_new_object_every_time(self) -> None:
        for label, spec in corpus():
            with self.subTest(label):
                first = spec.to_dict()
                reference = copy.deepcopy(first)
                for value in list(first.values()):
                    if isinstance(value, dict):
                        value["injected"] = 1
                    elif isinstance(value, list):
                        value.append("injected")
                first["injected"] = 1
                self.assertEqual(spec.to_dict(), reference)
                self.assertIsNot(spec.to_dict(), spec.to_dict())

    def test_pycor_005_the_wire_form_of_the_doc_example_is_exactly_the_docs(self) -> None:
        """v2.md 7.1 literally (the JSON a `nca ... deploy -f` file holds)."""
        doc = {
            "id": "weather-api",
            "pod_spec": {"image": "ghcr.io/acme/weather:1.0.0", "port": 8080, "cpu": 0.5, "memory": 536870912,
                         "max_cpu": None, "max_memory": None,
                         "env": {"LOG_LEVEL": "info", "DB_PASSWORD": {"secret": "db-password"}}, "command": None,
                         "health": "/health", "metrics_port": 9100},
            "scale": {"min": 1, "max": 100,
                      "rules": [{"type": "cpu", "target": 70}, {"type": "memory", "target": 80},
                                {"type": "custom", "name": "queue_depth", "target": 100, "aggregation": "total",
                                 "source": "external", "max_age": 60000}],
                      "scale_up_cooldown": 30000, "scale_down_cooldown": 300000},
            "routes": [{"domain": "weather.example.com", "path": "/", "https": True}],
            "volumes": {"/var/lib/data": {"name": "data", "type": "persistent", "size": 53687091200, "retain": True},
                        "/tmp/scratch": {"name": "scratch", "type": "ephemeral", "size": None, "retain": True}},
            "labels": {"team": "weather"},
            "handlers": [{"event": "volume.*", "pod_spec": {
                "image": "ghcr.io/acme/infra:1.0", "port": 8080, "cpu": 0.1, "memory": 134217728, "max_cpu": None,
                "max_memory": None, "env": {}, "command": None, "health": None, "metrics_port": None},
                "timeout": 300000}],
        }
        built = App(
            "weather-api",
            pod_spec=PodSpec("ghcr.io/acme/weather:1.0.0", cpu=0.5, memory="512Mi", health="/health", metrics_port=9100,
                             env={"LOG_LEVEL": "info", "DB_PASSWORD": Secret("db-password")}),
            scale=Autoscale(max=100, rules=[Metric.cpu(target=70), Metric.memory(target=80),
                                            Metric.custom("queue_depth", target=100, source="external")]),
            routes=[Route("weather.example.com")],
            volumes={"/var/lib/data": Volume("data", type="persistent", size="50Gi"), "/tmp/scratch": Volume("scratch")},
            labels={"team": "weather"},
            handlers=[Handler("volume.*", pod_spec=PodSpec("ghcr.io/acme/infra:1.0", cpu=0.1, memory="128Mi"))],
        )
        self.assertEqual(built.to_dict(), doc)
        self.assertEqual(App.from_dict(doc), built)
        self.assertEqual(App.from_dict(doc).to_dict(), doc)
        # Control: the minimal document with every default omitted is read with the defaults filled.
        minimal = App.from_dict({"id": "a", "pod_spec": {"image": "nginx"}})
        self.assertEqual(minimal.to_dict()["pod_spec"]["memory"], 268435456)
        self.assertEqual(minimal.to_dict()["scale"], 1)

    def test_pycor_005_handler_only_app_wire_form(self) -> None:
        wire = App("h", handlers=[Handler("app.*", pod_spec=P)]).to_dict()
        self.assertEqual((wire["pod_spec"], wire["scale"], wire["routes"], wire["volumes"]), (None, None, [], {}))
        self.assertEqual(App.from_dict(wire).to_dict(), wire)

    def test_pycor_005_a_dropped_field_would_be_noticed(self) -> None:
        """Negative control of the rubric (Handler.to_dict dropping timeout): the round trip compares timeouts."""
        a = Handler("app.*", pod_spec=P, timeout="10m")
        b = Handler("app.*", pod_spec=P, timeout="5m")
        self.assertNotEqual(a, b)
        self.assertNotEqual(Handler.from_dict({**a.to_dict(), "timeout": 300000}), a)

    def test_pycor_005_spec_json_may_omit_optional_fields_and_accepts_unit_strings(self) -> None:
        pod = PodSpec.from_dict({"image": "nginx", "memory": "2Gi", "cpu": 2})
        self.assertEqual((pod.memory, pod.cpu), ("2Gi", 2.0))
        self.assertEqual(Handler.from_dict({"event": "app.*", "pod_spec": {"image": "nginx"}, "timeout": "90s"}).timeout, "90s")
        self.assertEqual(Price.from_dict({}), Price())
        self.assertEqual(Price.from_dict({"match": None}), Price(match=None))


# ── PYCOR-007 ───────────────────────────────────────────────────────────────────────────────


class IndependenceTests(unittest.TestCase):
    def test_pycor_007_equality_copy_and_pickle(self) -> None:
        for (label, spec), (_, twin) in zip(corpus(), corpus()):
            with self.subTest(label):
                self.assertEqual(spec, twin)
                self.assertEqual(hash(spec), hash(twin))
                self.assertEqual(copy.deepcopy(spec), spec)
                self.assertEqual(copy.copy(spec), spec)
                self.assertEqual(pickle.loads(pickle.dumps(spec)), spec)
                self.assertNotEqual(spec, object())
                self.assertFalse(spec == spec.to_dict())

    def test_pycor_007_one_changed_field_makes_instances_differ(self) -> None:
        pairs = [
            (PodSpec("nginx", port=80), PodSpec("nginx", port=81)), (Route("a.example.com"), Route("a.example.com", https=False)),
            (Volume("v"), Volume("w")), (Connection("a", "b"), Connection("a", "b", protocol="udp")),
            (Metric.cpu(target=70), Metric.cpu(target=71)), (Secret("a"), Secret("b")), (Price(), Price(cpu_core_hour="1")),
            (App("a", pod_spec=P), App("a", pod_spec=P, scale=2)), (Autoscale(max=2), Autoscale(max=3)),
            (Cron("c", pod_spec=P), Cron("c", pod_spec=P, retries=1)),
            (Webhook("w", url="https://a.example.com/x", events=["app.*"], secret=Secret("s")),
             Webhook("w", url="https://a.example.com/y", events=["app.*"], secret=Secret("s"))),
            (PriceSheet(rules=[Price()]), PriceSheet(currency="EUR", rules=[Price()])),
        ]
        for a, b in pairs:
            with self.subTest(type(a).__name__):
                self.assertNotEqual(a, b)

    def test_pycor_007_collections_given_by_the_caller_are_copied(self) -> None:
        routes = [Route("a.example.com")]
        volumes = {"/d": Volume("d")}
        labels = {"k": "v"}
        env = {"A": "1"}
        command = ["a", "b"]
        handlers = [Handler("app.*", pod_spec=P)]
        rules = [Metric.cpu(target=50)]
        app = App("a", pod_spec=PodSpec("nginx", env=env, command=command), routes=routes, volumes=volumes,
                  labels=labels, handlers=handlers, scale=Autoscale(max=3, rules=rules))
        before = app.to_dict()
        routes.append(Route("b.example.com"))
        volumes["/e"] = Volume("e")
        labels["x"] = "y"
        env["B"] = "2"
        command.append("c")
        handlers.clear()
        rules.append(Metric.memory(target=10))
        self.assertEqual(app.to_dict(), before)

    def test_pycor_007_collection_parameters_default_to_fresh_empty_collections(self) -> None:
        for build in (lambda: App("a", pod_spec=P), lambda: PodSpec("nginx"), lambda: Cron("c", pod_spec=P),
                      lambda: Price(), lambda: Autoscale(max=2)):
            first, second = build(), build()
            with self.subTest(type(first).__name__):
                for name in ("routes", "volumes", "labels", "handlers", "env", "match", "rules"):
                    if hasattr(first, name):
                        value = getattr(first, name)
                        with self.assertRaises((AttributeError, TypeError)):
                            value.append(1) if isinstance(value, list) else value.__setitem__("x", 1)  # type: ignore[union-attr]
                        self.assertEqual(getattr(second, name), getattr(build(), name))

    def test_pycor_007_no_public_callable_has_a_mutable_default(self) -> None:
        for cls in SPEC_CLASSES:
            callables = [cls.__init__] + [m for _, m in inspect.getmembers(cls, inspect.isroutine) if not _.startswith("_")]
            for fn in callables:
                params = inspect.signature(fn).parameters.values()
                for param in params:
                    with self.subTest(f"{cls.__name__}.{getattr(fn, '__name__', fn)}.{param.name}"):
                        self.assertNotIsInstance(param.default, (list, dict, set, bytearray))

    def test_pycor_007_attributes_are_read_only(self) -> None:
        for label, spec in corpus()[:26]:
            names = [n for n in vars(spec) if not n.startswith("_")] or ["x"]
            for name in names:
                with self.subTest(label, attribute=name):
                    with self.assertRaises(AttributeError):
                        setattr(spec, name, 1)
                    with self.assertRaises(AttributeError):
                        delattr(spec, name)
        with self.assertRaises(AttributeError):
            Route("a.example.com").id = "x"  # type: ignore[misc]
        with self.assertRaises(AttributeError):
            Connection("a", "b").id = "x"  # type: ignore[misc]

    def test_pycor_007_no_io_while_building_serialising_parsing_and_validating(self) -> None:
        with AuditRecorder(*IO, all_threads=True) as recorder:
            for _ in range(1000):
                app = full_app()
                App.from_dict(app.to_dict())
                _ = (app == full_app(), hash(app), repr(app), copy.deepcopy(app))
            for _ in range(200):
                for bad in (lambda: App("Bad"), lambda: PodSpec("x", port=0), lambda: Route("a"), lambda: App.from_dict({})):
                    with self.assertRaises(nca.ValidationError):
                        bad()
        self.assertEqual(recorder.events, [])

    def test_pycor_007_a_mutable_default_would_be_noticed(self) -> None:
        """Negative control: the scan above flags a signature whose default is a list."""
        def leaky(labels={}):  # noqa: B006
            return labels

        self.assertIsInstance(inspect.signature(leaky).parameters["labels"].default, dict)


# ── equality follows the daemon's no-op rules (v2.md section 8) ─────────────────────────────


class EqualityTests(unittest.TestCase):
    def test_equal_by_normalized_form(self) -> None:
        self.assertEqual(PodSpec("postgres"), PodSpec("docker.io/library/postgres:latest"))
        self.assertEqual(PodSpec("nginx", memory="0.5Gi"), PodSpec("nginx", memory="512Mi"))
        self.assertEqual(PodSpec("nginx", memory="1G"), PodSpec("nginx", memory="1000000000"))
        self.assertEqual(PodSpec("nginx", cpu=0.25), PodSpec("nginx", cpu=0.250))
        self.assertEqual(PodSpec("nginx", env={"A": "1", "B": "2"}), PodSpec("nginx", env={"B": "2", "A": "1"}))
        self.assertEqual(Handler("app.*", pod_spec=P, timeout="300s"), Handler("app.*", pod_spec=P, timeout="5m"))
        self.assertEqual(Price(cpu_core_hour="0.040"), Price(cpu_core_hour="0.04"))
        routes = [Route("a.example.com"), Route("b.example.com", path="/x")]
        self.assertEqual(App("a", pod_spec=P, routes=routes), App("a", pod_spec=P, routes=routes[::-1]))
        hs = [Handler("app.*", pod_spec=P), Handler("run.*", pod_spec=P)]
        self.assertEqual(App("a", pod_spec=P, handlers=hs), App("a", pod_spec=P, handlers=hs[::-1]))
        rules = [Metric.cpu(target=70), Metric.memory(target=80)]
        self.assertEqual(Autoscale(max=3, rules=rules), Autoscale(max=3, rules=rules[::-1]))
        self.assertEqual(Cron("c", pod_spec=P, schedule="0  3 * *  *"), Cron("c", pod_spec=P, schedule="0 3 * * *"))
        self.assertEqual(App("a", pod_spec=P, labels={"a": "1", "b": "2"}), App("a", pod_spec=P, labels={"b": "2", "a": "1"}))

    def test_unequal_where_order_or_value_matters(self) -> None:
        self.assertNotEqual(PodSpec("nginx", command=["a", "b"]), PodSpec("nginx", command=["b", "a"]))
        self.assertNotEqual(PodSpec("nginx:1"), PodSpec("nginx:2"))
        self.assertNotEqual(PodSpec("a/b"), PodSpec("c/b"))
        r1, r2 = Price(match={"a": "1"}, cpu_core_hour="1"), Price(cpu_core_hour="2")
        self.assertNotEqual(PriceSheet(rules=[r1, r2]), PriceSheet(rules=[r1, Price(cpu_core_hour="3")]))
        self.assertNotEqual(PriceSheet(rules=[r1, r2]), PriceSheet(rules=[Price(match={"a": "1"}, cpu_core_hour="9"), r2]))

    def test_hashes_follow_equality(self) -> None:
        a, b = PodSpec("postgres"), PodSpec("docker.io/library/postgres:latest")
        self.assertEqual(len({a, b}), 1)
        self.assertEqual(len({Route("a.example.com"), Route("a.example.com"), Route("b.example.com")}), 2)


# ── PYCOR-008: units ────────────────────────────────────────────────────────────────────────


class UnitTests(unittest.TestCase):
    """v2.md section 7 (the decided PYCOR-008): ``to_dict()`` emits the canonical wire form, bytes and
    milliseconds; sizes and durations are read from strings and canonicalised, while image references,
    schedules and price decimals pass through as given (the daemon normalizes them, v2.md section 8)."""

    SIZES = {"512Mi": 536870912, "2Gi": 2147483648, "1G": 10**9, "1.5Gi": 1610612736, "6Mi": 6291456, "8Gi": 8589934592,
             "1000000000": 10**9, "2T": 2 * 10**12, "1Ti": 2**40, "0.5Gi": 536870912, "256M": 256 * 10**6, "1k": 1000}
    DURATIONS = {"250ms": 250, "30s": 30000, "5m": 300000, "2h": 7200000, "1d": 86400000, "90s": 90000}

    def test_pycor_008_sizes_go_to_bytes_and_come_back_canonical(self) -> None:
        for text, n in self.SIZES.items():
            if n < 6 * 2**20:
                continue
            with self.subTest(text):
                pod = PodSpec("nginx", memory=text)
                self.assertEqual(pod.to_dict()["memory"], n)
                self.assertEqual(PodSpec.from_dict(pod.to_dict()), pod)
                self.assertEqual(PodSpec.from_dict({"image": "nginx", "memory": n}).to_dict()["memory"], n)
        self.assertEqual(PodSpec("nginx", memory="0.5Gi").memory, "512Mi")
        self.assertEqual(Volume("v", type="persistent", size="1G").to_dict()["size"], 10**9)

    def test_pycor_008_durations_go_to_milliseconds(self) -> None:
        for text, ms in self.DURATIONS.items():
            with self.subTest(text):
                handler = Handler("app.*", pod_spec=P, timeout=text)
                self.assertEqual(handler.to_dict()["timeout"], ms)
                self.assertEqual(Handler.from_dict(handler.to_dict()), handler)
        self.assertEqual(Handler("app.*", pod_spec=P, timeout="300s").timeout, "5m")
        self.assertEqual(Autoscale(max=2, scale_up_cooldown="2m").to_dict()["scale_up_cooldown"], 120000)
        self.assertEqual(Metric.custom("q", target=1, max_age="45s").to_dict()["max_age"], 45000)

    def test_pycor_008_cpu_is_cores_never_millicores(self) -> None:
        for cores in (0.25, 0.5, 1, 2, 0.001, 0.125, 16):
            with self.subTest(cores):
                self.assertEqual(PodSpec("nginx", cpu=cores).to_dict()["cpu"], cores)
        self.assertEqual(PodSpec("nginx", max_cpu=2).to_dict()["max_cpu"], 2)

    def test_pycor_008_image_references_are_written_as_given(self) -> None:
        refs = [
            "nginx", "nginx:1.25", "library/nginx", "docker.io/library/nginx:latest", "ghcr.io/acme/weather:1.0.0",
            "reg:5000/a/b:v1", "reg:5000/a/b:v1@sha256:" + "a" * 64, "localhost/app", "localhost:5000/app:dev",
            "registry.example.com:443/team/sub/app", "a/b/c/d/e:tag", "app@sha256:" + "0" * 64, "x.y/z:1_2-3.4",
            "[::1]:5000/app", "my_repo/app__x", "a.b.c.d.example.com/img", "img:UPPER_tag", "a-b/c-d",
            "gcr.io/p/i@sha256:" + "f" * 64, "quay.io/org/img:v1.2.3-rc.1", "a" * 60 + "/img",
        ]
        for ref in refs:
            with self.subTest(ref):
                pod = PodSpec(ref)
                self.assertEqual(pod.to_dict()["image"], ref)
                self.assertEqual(pod.image, ref)
                self.assertEqual(PodSpec.from_dict(pod.to_dict()).to_dict()["image"], ref)

    def test_pycor_008_schedules_and_prices_are_written_as_given(self) -> None:
        for schedule in ("0 3 * * *", "*/5 * * * *", "5m", "1h", "1d", "60s", "0 0 1 JAN MON-FRI", "0 3 * * 1,3,5"):
            with self.subTest(schedule):
                self.assertEqual(Cron("c", pod_spec=P, schedule=schedule).to_dict()["schedule"], schedule)
        for price in ("0.012", "0.040", "1", "0", "10.5", "0.000000000000000001"):
            with self.subTest(price):
                self.assertEqual(Price(cpu_core_hour=price).to_dict()["cpu_core_hour"], price)
                self.assertIsInstance(Price(memory_gib_hour=price).to_dict()["memory_gib_hour"], str)

    def test_pycor_008_a_millicore_writer_would_be_noticed(self) -> None:
        """Negative control: the body check compares cores, so 500 for 0.5 fails it."""
        self.assertNotEqual(PodSpec("nginx", cpu=0.5).to_dict()["cpu"], 500)


# ── validation tables (PYCOR-025, 026, 027) ─────────────────────────────────────────────────

Case = tuple[str, Callable[[], Any], str]  # label, build, expected path


def bad_app_cases() -> list[Case]:
    cases: list[Case] = []
    for label, value in {"upper": "Upper", "underscore": "a_b", "leading hyphen": "-a", "trailing hyphen": "a-",
                         "64 chars": "a" * 64, "empty": "", "space": "a b", "dot": "a.b", "int": 5, "None": None,
                         "unicode": "café", "newline": "a\n"}.items():
        cases.append((f"App.id {label}", lambda v=value: App(v, pod_spec=P), "id"))
    for label, value in {"bool": True, "negative": -1, "float": 1.5, "string": "3", "None": None, "list": [1]}.items():
        cases.append((f"scale {label}", lambda v=value: App("a", pod_spec=P, scale=v), "scale"))
    cases += [
        ("neither pod_spec nor handlers", lambda: App("a"), "pod_spec"),
        ("pod_spec of another type", lambda: App("a", pod_spec="nginx"), "pod_spec"),
        ("handler-only with routes", lambda: App("a", handlers=[Handler("app.*", pod_spec=P)], routes=[Route("a.example.com")]), "routes"),
        ("handler-only with volumes", lambda: App("a", handlers=[Handler("app.*", pod_spec=P)], volumes={"/d": Volume("d")}), "volumes"),
        ("handler-only with scale 3", lambda: App("a", handlers=[Handler("app.*", pod_spec=P)], scale=3), "scale"),
        ("labels value int", lambda: App("a", pod_spec=P, labels={"a": 1}), 'labels["a"]'),
        ("labels key upper", lambda: App("a", pod_spec=P, labels={"A": "x"}), 'labels["A"]'),
        ("labels value 256", lambda: App("a", pod_spec=P, labels={"a": "x" * 256}), 'labels["a"]'),
        ("labels value control", lambda: App("a", pod_spec=P, labels={"a": "x\x07"}), 'labels["a"]'),
        ("labels not a mapping", lambda: App("a", pod_spec=P, labels=[("a", "b")]), "labels"),
        ("volume path relative", lambda: App("a", pod_spec=P, volumes={"data": Volume("d")}), 'volumes["data"]'),
        ("volume path root", lambda: App("a", pod_spec=P, volumes={"/": Volume("d")}), 'volumes["/"]'),
        ("volume path trailing slash", lambda: App("a", pod_spec=P, volumes={"/d/": Volume("d")}), 'volumes["/d/"]'),
        ("volume path dotdot", lambda: App("a", pod_spec=P, volumes={"/a/../b": Volume("d")}), 'volumes["/a/../b"]'),
        ("volume name twice", lambda: App("a", pod_spec=P, volumes={"/a": Volume("d"), "/b": Volume("d")}), 'volumes["/b"].name'),
        ("volume value not a Volume", lambda: App("a", pod_spec=P, volumes={"/a": "d"}), 'volumes["/a"]'),
        ("route twice", lambda: App("a", pod_spec=P, routes=[Route("a.example.com"), Route("a.example.com")]), "routes[1]"),
        ("route not a Route", lambda: App("a", pod_spec=P, routes=["a.example.com"]), "routes[0]"),
        ("routes a string", lambda: App("a", pod_spec=P, routes="a.example.com"), "routes"),
        ("handler event twice", lambda: App("a", pod_spec=P, handlers=[Handler("app.*", pod_spec=P), Handler("app.*", pod_spec=P)]), "handlers[1].event"),
        ("rule source app without metrics_port", lambda: App("a", pod_spec=P, scale=Autoscale(max=3, rules=[Metric.custom("q", target=1)])), "scale.rules[0].source"),
    ]
    for label, value in {"scheme": "http://a.example.com", "port": "a.example.com:80", "path": "a.example.com/x",
                         "space": "a .example.com", "upper": "A.example.com", "one label": "localhost",
                         "ip": "1.2.3.4", "wildcard": "*.example.com", "trailing dot": "a.example.com.",
                         "empty label": "a..example.com", "underscore": "a_b.example.com", "int": 5}.items():
        cases.append((f"Route.domain {label}", lambda v=value: Route(v), "domain"))
    for label, value in {"no slash": "api", "query": "/a?x=1", "fragment": "/a#f", "double slash": "/a//b",
                         "trailing slash": "/a/", "empty": ""}.items():
        cases.append((f"Route.path {label}", lambda v=value: Route("a.example.com", path=v), "path"))
    for label, value in {"string yes": "yes", "int": 1, "None": None, "string true": "true"}.items():
        cases.append((f"Route.https {label}", lambda v=value: Route("a.example.com", https=v), "https"))
    cases += [
        ("Volume type", lambda: Volume("v", type="local"), "type"),
        ("Volume persistent without size", lambda: Volume("v", type="persistent"), "size"),
        ("Volume size zero", lambda: Volume("v", type="persistent", size="0"), "size"),
        ("Volume size junk", lambda: Volume("v", size="lots"), "size"),
        ("Volume retain string", lambda: Volume("v", retain="yes"), "retain"),
        ("Volume retain int", lambda: Volume("v", retain=1), "retain"),
        ("Volume name upper", lambda: Volume("V"), "name"),
        ("Secret upper", lambda: Secret("Upper"), "name"),
        ("Secret empty", lambda: Secret(""), "name"),
        ("Secret int", lambda: Secret(7), "name"),
    ]
    return cases


def good_app_cases() -> list[tuple[str, Callable[[], Any]]]:
    return [
        ("id 1 char", lambda: App("a", pod_spec=P)), ("id 63 chars", lambda: App("a" * 63, pod_spec=P)),
        ("id 9lives", lambda: App("9lives", pod_spec=P)), ("id inner hyphen", lambda: App("a-b-c", pod_spec=P)),
        ("scale 0", lambda: App("a", pod_spec=P, scale=0)), ("scale Autoscale", lambda: App("a", pod_spec=P, scale=Autoscale(max=2))),
        ("handler-only", lambda: App("a", handlers=[Handler("app.*", pod_spec=P)])),
        ("labels empty value", lambda: App("a", pod_spec=P, labels={"k": ""})),
        ("labels dotted key", lambda: App("a", pod_spec=P, labels={"a.b_c-d": "x"})),
        ("labels unicode value", lambda: App("a", pod_spec=P, labels={"k": "café ☃"})),
        ("volume path deep", lambda: App("a", pod_spec=P, volumes={"/var/lib/data": Volume("d")})),
        ("two routes same domain different path", lambda: App("a", pod_spec=P, routes=[Route("a.example.com"), Route("a.example.com", path="/x")])),
        ("route https internal", lambda: Route("a.example.com", https="internal")), ("route https False", lambda: Route("a.example.com", https=False)),
        ("route punycode", lambda: Route("xn--bcher-kva.example")), ("route 63 char label", lambda: Route("a" * 63 + ".example.com")),
        ("route path deep", lambda: Route("a.example.com", path="/a/b-c_d.e")),
        ("volume persistent 1Gi", lambda: Volume("v", type="persistent", size="1Gi")),
        ("volume shared no size", lambda: Volume("v", type="shared")), ("volume ephemeral size", lambda: Volume("v", size="1Gi")),
        ("volume retain False", lambda: Volume("v", retain=False)),
        ("rule source app with metrics_port", lambda: App("a", pod_spec=PodSpec("nginx", metrics_port=9100), scale=Autoscale(max=3, rules=[Metric.custom("q", target=1)]))),
    ]


class ValidationTableTests(unittest.TestCase):
    def check_table(self, cases: list[Case], minimum: int) -> None:
        self.assertGreaterEqual(len(cases), minimum)
        with AuditRecorder(*IO, all_threads=True) as recorder:
            for label, build, path in cases:
                with self.subTest(label):
                    with self.assertRaises(nca.ValidationError) as raised:
                        build()
                    error = raised.exception
                    self.assertIs(type(error), nca.ValidationError)
                    self.assertEqual(error.path, path, error)
                    self.assertTrue(error.message.startswith(f"{path}: "), error.message)
                    self.assertEqual(error.code, "invalid")
        self.assertEqual(recorder.events, [], "validation does no I/O")

    def test_pycor_025_app_route_volume_secret_invalid_declarations(self) -> None:
        self.check_table(bad_app_cases(), 70)

    def test_pycor_025_valid_boundaries_are_accepted(self) -> None:
        for label, build in good_app_cases():
            with self.subTest(label):
                built = build()
                for spec in (built if isinstance(built, list) else [built]):
                    self.assertEqual(type(spec).from_dict(spec.to_dict()), spec)

    def test_pycor_025_derived_route_id_and_secret_signature(self) -> None:
        self.assertEqual(Route("api.example.com", path="/v1").id, "api.example.com/v1")
        self.assertEqual(Route("api.example.com").id, "api.example.com/")
        self.assertEqual(list(inspect.signature(Secret).parameters), ["name"])
        self.assertNotIn("id", Route("a.example.com").to_dict())

    def test_pycor_025_nothing_is_case_folded(self) -> None:
        with self.assertRaises(nca.ValidationError):
            App("MyApp", pod_spec=P)
        with self.assertRaises(nca.ValidationError):
            Route("API.example.com")

    def test_pycor_026_podspec_handler_cron_invalid_declarations(self) -> None:
        self.check_table(bad_pod_cases(), 80)

    def test_pycor_026_valid_boundaries_are_accepted(self) -> None:
        for label, build in good_pod_cases():
            with self.subTest(label):
                built = build()
                for spec in (built if isinstance(built, list) else [built]):
                    self.assertEqual(type(spec).from_dict(spec.to_dict()), spec)

    def test_pycor_026_handler_pod_spec_ignores_port_health_and_metrics_port(self) -> None:
        handler = Handler("app.*", pod_spec=PodSpec("nginx", port=1234, health="/x", metrics_port=9999))
        self.assertEqual(Handler.from_dict(handler.to_dict()), handler)
        cron = Cron("c", pod_spec=PodSpec("nginx", port=1234, health="/x"))
        self.assertEqual(Cron.from_dict(cron.to_dict()), cron)

    def test_pycor_027_autoscale_metric_connection_webhook_pricesheet_invalid_declarations(self) -> None:
        self.check_table(bad_scale_cases(), 90)

    def test_pycor_027_valid_boundaries_are_accepted(self) -> None:
        for label, build in good_scale_cases():
            with self.subTest(label):
                built = build()
                for spec in (built if isinstance(built, list) else [built]):
                    self.assertEqual(type(spec).from_dict(spec.to_dict()), spec)

    def test_pycor_027_connection_id_in_all_twelve_combinations(self) -> None:
        count = 0
        for protocol in ("tcp", "udp"):
            for name in (None, "pipe", "n1"):
                for bidirectional in (False, True):
                    connection = Connection("api", "statsd", protocol=protocol, bidirectional=bidirectional, name=name)
                    want = name if name is not None else f"api->statsd/{protocol}"
                    self.assertEqual(connection.id, want)
                    self.assertNotIn("id", connection.to_dict())
                    count += 1
        self.assertEqual(count, 12)

    def test_pycor_027_a_float_price_is_refused_so_it_never_reaches_a_request(self) -> None:
        with self.assertRaises(nca.ValidationError):
            Price(cpu_core_hour=0.012)  # type: ignore[arg-type]

    def test_pyedge_004_booleans_are_never_numbers(self) -> None:
        for build in (lambda: PodSpec("nginx", port=True), lambda: PodSpec("nginx", cpu=True), lambda: PodSpec("nginx", memory=True),
                      lambda: App("a", pod_spec=P, scale=True), lambda: Autoscale(min=True, max=2), lambda: Autoscale(max=True),
                      lambda: Metric.cpu(target=True), lambda: Cron("c", pod_spec=P, retries=True),
                      lambda: PodSpec("nginx", max_cpu=True), lambda: PodSpec("nginx", metrics_port=True)):
            with self.assertRaises(nca.ValidationError):
                build()

    def test_pyedge_007_unicode_values_survive_unchanged(self) -> None:
        text = "café ☃ \U0001f680 漢字"
        pod = PodSpec("nginx", env={"GREETING": text, "É": "x"} if False else {"GREETING": text}, command=["echo", text])
        app = App("a", pod_spec=pod, labels={"note": text})
        wire = json.loads(json.dumps(app.to_dict(), ensure_ascii=False))
        self.assertEqual(wire["pod_spec"]["env"]["GREETING"], text)
        self.assertEqual(wire["pod_spec"]["command"], ["echo", text])
        self.assertEqual(wire["labels"]["note"], text)
        self.assertEqual(App.from_dict(wire), app)
        self.assertEqual(App.from_dict(json.loads(json.dumps(app.to_dict()))), app)

    def test_pycor_006_a_declaration_with_five_defects_reports_the_first_in_document_order(self) -> None:
        """v2.md section 5: 'The daemon reports the first error in document order'; the SDK uses
        the same paths."""
        data = {"id": "Bad", "pod_spec": {"image": "", "port": 0}, "scale": -1, "routes": [{"domain": "x"}]}
        with self.assertRaises(nca.ValidationError) as raised:
            App.from_dict(data)
        self.assertEqual(raised.exception.path, "id")

    def test_pycor_006_a_declaration_with_five_defects_names_the_same_first_path_on_every_run(self) -> None:
        """v2.md section 5 (decision): the first failure only, in document order (the order of the declaration's
        fields, not of the caller's keys), the same on every run; the other four defects are not named."""
        defects = {"id": "Bad", "pod_spec": {"image": "", "port": 0}, "scale": -1, "routes": [{"domain": "x"}]}
        reordered = {k: defects[k] for k in ("routes", "scale", "pod_spec", "id")}
        seen = set()
        for data in (defects, reordered) * 10:
            with self.assertRaises(nca.ValidationError) as raised:
                App.from_dict(copy.deepcopy(data))
            seen.add((raised.exception.path, str(raised.exception)))
        self.assertEqual(len(seen), 1, "one answer on every run, whatever the order of the caller's keys")
        ((path, text),) = seen
        self.assertEqual(path, "id")
        for later in ("pod_spec.image", "pod_spec.port", "scale", "routes[0].domain"):
            self.assertNotIn(later, text, "the first failure only")
        valid_id = {**defects, "id": "good"}
        with self.assertRaises(nca.ValidationError) as second:
            App.from_dict(valid_id)
        self.assertEqual(second.exception.path, "pod_spec.image", "with the first defect fixed, the next in document order")


# ── from_dict: paths, unknown fields, missing fields ────────────────────────────────────────


class FromDictTests(unittest.TestCase):
    def path_of(self, cls: Any, data: Any) -> str | None:
        with self.assertRaises(nca.ValidationError) as raised:
            cls.from_dict(data)
        return raised.exception.path

    def test_the_documented_error_paths(self) -> None:
        """The five examples of v2.md section 5, read through from_dict (full paths from the root)."""
        pod = {"image": "nginx"}
        cases = [
            (App, {"id": "a", "pod_spec": {**pod, "env": {"DB_PASSWORD": 5}}}, 'pod_spec.env["DB_PASSWORD"]'),
            (App, {"id": "a", "pod_spec": pod, "volumes": {"/var/lib/data": {"name": "d", "type": "persistent", "size": None}}},
             'volumes["/var/lib/data"].size'),
            (App, {"id": "a", "handlers": [{"event": "app.*", "pod_spec": pod}, {"event": "app.created", "pod_spec": pod},
                                          {"event": "nonsense", "pod_spec": pod}]}, "handlers[2].event"),
            (App, {"id": "a", "pod_spec": pod, "scale": {"max": 3, "rules": [{"type": "cpu", "target": 0}]}}, "scale.rules[0].target"),
            (PriceSheet, {"rules": [{"match": {"tier": "x"}}, {"match": {"tier": 5}}, {}]}, 'rules[1].match["tier"]'),
        ]
        for cls, data, path in cases:
            with self.subTest(path):
                self.assertEqual(self.path_of(cls, data), path)

    def test_constructor_paths_are_relative_and_from_dict_paths_are_full(self) -> None:
        with self.assertRaises(nca.ValidationError) as raised:
            PodSpec("nginx", memory="1Ki")
        self.assertEqual(raised.exception.path, "memory")
        self.assertEqual(self.path_of(App, {"id": "a", "pod_spec": {"image": "nginx", "memory": 1024}}), "pod_spec.memory")
        self.assertEqual(self.path_of(Cron, {"cron_id": "c", "pod_spec": {"image": "nginx", "port": 0}}), "pod_spec.port")
        self.assertEqual(self.path_of(App, {"id": "a", "pod_spec": {"image": "nginx"}, "routes": [{"domain": "a.example.com"}, {"domain": "x"}]}),
                         "routes[1].domain")

    def test_unknown_missing_and_mistyped_fields(self) -> None:
        self.assertEqual(self.path_of(App, {"id": "a", "pod_spec": {"image": "nginx", "bogus": 1}}), "pod_spec.bogus")
        self.assertEqual(self.path_of(App, {"id": "a", "extra": 1}), "extra")
        self.assertEqual(self.path_of(App, {}), "id")
        self.assertEqual(self.path_of(PodSpec, {}), "image")
        self.assertEqual(self.path_of(Webhook, {"name": "w", "url": "https://a.example.com", "events": ["app.*"]}), "secret")
        for junk in (None, [], "x", 5, True):
            with self.subTest(repr(junk)), self.assertRaises(nca.ValidationError):
                App.from_dict(junk)  # type: ignore[arg-type]
        self.assertEqual(self.path_of(PodSpec, {"image": "nginx", "memory": 3.5}), "memory")
        self.assertEqual(self.path_of(PodSpec, {"image": "nginx", "memory": -5}), "memory")
        self.assertEqual(self.path_of(Handler, {"event": "app.*", "pod_spec": {"image": "nginx"}, "timeout": 0}), "timeout")
        self.assertEqual(self.path_of(Volume, {"name": "v", "size": True}), "size")

    def test_from_dict_never_raises_a_bare_value_error(self) -> None:
        """PYCMP-003, spec half: 50 spec constructions and from_dict calls with invalid durations, sizes,
        CPU values and booleans in place of numbers raise ValidationError, never ValueError/TypeError."""
        calls: list[Callable[[], Any]] = []
        for junk in (True, False, None, "x", "", "1.5.2", [], {}, float("nan"), float("inf"), -1, 0, 2**70, b"1", object()):
            calls += [lambda j=junk: PodSpec("nginx", cpu=j), lambda j=junk: PodSpec("nginx", memory=j),
                      lambda j=junk: Handler("app.*", pod_spec=P, timeout=j), lambda j=junk: Autoscale(max=j),
                      lambda j=junk: PodSpec.from_dict({"image": "nginx", "cpu": j}),
                      lambda j=junk: Volume.from_dict({"name": "v", "type": "persistent", "size": j})]
        self.assertGreaterEqual(len(calls), 50)
        for call in calls:
            try:
                call()
            except nca.ValidationError:
                pass
            except Exception as escaped:  # noqa: BLE001
                self.fail(f"{type(escaped).__name__} escaped: {escaped}")

    def test_secrets_never_carry_a_value(self) -> None:
        """PYSEC-006, spec half: a Secret reference holds only a name; repr and to_dict show no env value."""
        pod = PodSpec("nginx", env={"PLAIN": "super-secret-plain-value", "REF": Secret("db-pass")})
        self.assertNotIn("super-secret-plain-value", repr(pod))
        self.assertNotIn("super-secret-plain-value", repr(App("a", pod_spec=pod)))
        self.assertEqual(pod.to_dict()["env"]["REF"], {"secret": "db-pass"})
        self.assertEqual(Webhook("w", url="https://hooks.example.com/T000/B000/tokenvalue", events=["app.*"],
                                 secret=Secret("s")).__repr__().count("tokenvalue"), 0)
        with self.assertRaises(nca.ValidationError):
            Webhook("w", url="https://a.example.com", events=["app.*"], secret="plain-signing-key")  # type: ignore[arg-type]


def bad_pod_cases() -> list[Case]:
    c: list[Case] = []
    for label, v in {"empty": "", "space": "a b", "upper repo": "Nginx", "None": None, "int": 5, "too long": "a" * 600,
                     "tab": "a\tb", "double slash": "a//b", "trailing slash": "a/", "bad digest": "a@sha256:xyz",
                     "upper digest": "a@sha256:" + "A" * 64, "newline": "a\n"}.items():
        c.append((f"image {label}", lambda v=v: PodSpec(v), "image"))
    for label, v in {"zero": 0, "65536": 65536, "negative": -1, "bool": True, "string": "80", "float": 80.5, "None": None}.items():
        c.append((f"port {label}", lambda v=v: PodSpec("nginx", port=v), "port"))
    for label, v in {"zero": 0, "negative": -1, "nan": float("nan"), "inf": float("inf"), "bool": True, "string": "1",
                     "sub-milli": 0.0005, "not a multiple": 0.0015, "None": None}.items():
        c.append((f"cpu {label}", lambda v=v: PodSpec("nginx", cpu=v), "cpu"))
    c += [
        ("max_cpu below cpu", lambda: PodSpec("nginx", cpu=1, max_cpu=0.5), "max_cpu"),
        ("max_cpu zero", lambda: PodSpec("nginx", max_cpu=0), "max_cpu"),
        ("memory 1Ki", lambda: PodSpec("nginx", memory="1Ki"), "memory"),
        ("memory 5Mi", lambda: PodSpec("nginx", memory="5Mi"), "memory"),
        ("memory junk", lambda: PodSpec("nginx", memory="abc"), "memory"),
        ("memory zero", lambda: PodSpec("nginx", memory=0), "memory"),
        ("memory negative", lambda: PodSpec("nginx", memory="-5Mi"), "memory"),
        ("memory fractional byte", lambda: PodSpec("nginx", memory="1.0000001Gi"), "memory"),
        ("memory too large", lambda: PodSpec("nginx", memory=2**64), "memory"),
        ("memory bool", lambda: PodSpec("nginx", memory=True), "memory"),
        ("max_memory below memory", lambda: PodSpec("nginx", memory="512Mi", max_memory="256Mi"), "max_memory"),
        ("env name empty", lambda: PodSpec("nginx", env={"": "x"}), 'env[""]'),
        ("env name with =", lambda: PodSpec("nginx", env={"A=B": "x"}), 'env["A=B"]'),
        ("env name digit first", lambda: PodSpec("nginx", env={"1X": "x"}), 'env["1X"]'),
        ("env name PORT", lambda: PodSpec("nginx", env={"PORT": "1"}), 'env["PORT"]'),
        ("env name METRICS_PORT", lambda: PodSpec("nginx", env={"METRICS_PORT": "1"}), 'env["METRICS_PORT"]'),
        ("env name NCA_", lambda: PodSpec("nginx", env={"NCA_X": "1"}), 'env["NCA_X"]'),
        ("env value int", lambda: PodSpec("nginx", env={"A": 1}), 'env["A"]'),
        ("env value None", lambda: PodSpec("nginx", env={"A": None}), 'env["A"]'),
        ("env value bytes", lambda: PodSpec("nginx", env={"A": b"x"}), 'env["A"]'),
        ("env value NUL", lambda: PodSpec("nginx", env={"A": "a\x00b"}), 'env["A"]'),
        ("env not a mapping", lambda: PodSpec("nginx", env=[("A", "b")]), "env"),
        ("command bare string", lambda: PodSpec("nginx", command="ls -l"), "command"),
        ("command empty", lambda: PodSpec("nginx", command=[]), "command"),
        ("command int item", lambda: PodSpec("nginx", command=["a", 1]), "command[1]"),
        ("command NUL", lambda: PodSpec("nginx", command=["a\x00"]), "command[0]"),
        ("health relative", lambda: PodSpec("nginx", health="healthz"), "health"),
        ("health query", lambda: PodSpec("nginx", health="/h?x=1"), "health"),
        ("health fragment", lambda: PodSpec("nginx", health="/h#f"), "health"),
        ("health 1025", lambda: PodSpec("nginx", health="/" + "a" * 1024), "health"),
        ("metrics_port equals port", lambda: PodSpec("nginx", port=80, metrics_port=80), "metrics_port"),
        ("metrics_port zero", lambda: PodSpec("nginx", metrics_port=0), "metrics_port"),
    ]
    for label, v in {"star": "*", "middle star": "a.*.b", "leading star": "*.x", "empty": "", "unknown type": "nonsense",
                     "unknown prefix": "x.*", "bare prefix": "app", "bool": True, "None": None,
                     "webhook.test": "webhook.test", "double wildcard": "app.**"}.items():
        c.append((f"Handler.event {label}", lambda v=v: Handler(v, pod_spec=P), "event"))
    for label, v in {"zero": "0s", "negative": "-1m", "bare int": 5, "space": "5 m", "None": None, "float": 1.5,
                     "unit": "5x", "huge": "99999999999999999999d"}.items():
        c.append((f"Handler.timeout {label}", lambda v=v: Handler("app.*", pod_spec=P, timeout=v), "timeout"))
    c += [
        ("Handler pod_spec string", lambda: Handler("app.*", pod_spec="nginx"), "pod_spec"),
        ("Cron id upper", lambda: Cron("Bad", pod_spec=P), "cron_id"),
        ("Cron id empty", lambda: Cron("", pod_spec=P), "cron_id"),
        ("Cron pod_spec string", lambda: Cron("c", pod_spec="nginx"), "pod_spec"),
        ("Cron app_id upper", lambda: Cron("c", pod_spec=P, app_id="Bad"), "app_id"),
        ("Cron retries -1", lambda: Cron("c", pod_spec=P, retries=-1), "retries"),
        ("Cron retries 1.5", lambda: Cron("c", pod_spec=P, retries=1.5), "retries"),
        ("Cron timeout 0s", lambda: Cron("c", pod_spec=P, timeout="0s"), "timeout"),
        ("Cron timeout bare int", lambda: Cron("c", pod_spec=P, timeout=60), "timeout"),
        ("Cron labels value int", lambda: Cron("c", pod_spec=P, labels={"a": 1}), 'labels["a"]'),
        ("Cron timezone with interval", lambda: Cron("c", pod_spec=P, schedule="5m", timezone="Europe/Madrid"), "timezone"),
        ("Cron timezone with manual", lambda: Cron("c", pod_spec=P, timezone="Europe/Madrid"), "timezone"),
        ("Cron timezone junk", lambda: Cron("c", pod_spec=P, schedule="0 3 * * *", timezone="not a zone"), "timezone"),
    ]
    for label, v in {"30s": "30s", "59s": "59s", "0m": "0m", "4 fields": "0 3 * *", "6 fields": "0 3 * * * *",
                     "minute 60": "60 * * * *", "hour 24": "* 24 * * *", "dom 0": "* * 0 * *", "dom 32": "* * 32 * *",
                     "month 13": "* * * 13 *", "dow 8": "* * * * 8", "step 0": "*/0 * * * *", "reversed": "30-10 * * * *",
                     "junk": "every day", "empty": "", "int": 5, "question in minute": "? * * * *", "negative": "-5 * * * *"}.items():
        c.append((f"Cron.schedule {label}", lambda v=v: Cron("c", pod_spec=P, schedule=v), "schedule"))
    return c


def good_pod_cases() -> list[tuple[str, Callable[[], Any]]]:
    out: list[tuple[str, Callable[[], Any]]] = [
        ("port 1", lambda: PodSpec("nginx", port=1)), ("port 65535", lambda: PodSpec("nginx", port=65535)),
        ("max_cpu equals cpu", lambda: PodSpec("nginx", cpu=1, max_cpu=1)),
        ("max_memory equals memory", lambda: PodSpec("nginx", memory="512Mi", max_memory="512Mi")),
        ("memory 6Mi", lambda: PodSpec("nginx", memory="6Mi")), ("cpu 0.001", lambda: PodSpec("nginx", cpu=0.001)),
        ("env empty value", lambda: PodSpec("nginx", env={"A": ""})), ("env underscore", lambda: PodSpec("nginx", env={"_a1": "x"})),
        ("env secret", lambda: PodSpec("nginx", env={"A": Secret("s")})), ("command tuple", lambda: PodSpec("nginx", command=("a", "b"))),
        ("health root", lambda: PodSpec("nginx", health="/")), ("health 1024", lambda: PodSpec("nginx", health="/" + "a" * 1023)),
        ("metrics_port different", lambda: PodSpec("nginx", port=80, metrics_port=81)),
        ("handler exact type", lambda: Handler("capacity.needed", pod_spec=P)), ("handler prefix", lambda: Handler("volume.*", pod_spec=P)),
        ("handler every prefix", lambda: [Handler(f"{p}.*", pod_spec=P) for p in ("app", "pod", "machine", "capacity", "volume", "route", "run")]),
        ("handler timeout 1ms", lambda: Handler("app.*", pod_spec=P, timeout="1ms")),
        ("cron interval 1m", lambda: Cron("c", pod_spec=P, schedule="1m")), ("cron interval 5m", lambda: Cron("c", pod_spec=P, schedule="5m")),
        ("cron interval 1d", lambda: Cron("c", pod_spec=P, schedule="1d")), ("cron 60s", lambda: Cron("c", pod_spec=P, schedule="60s")),
        ("cron expr", lambda: Cron("c", pod_spec=P, schedule="0 3 * * *")), ("cron names", lambda: Cron("c", pod_spec=P, schedule="0 0 1 JAN MON-FRI")),
        ("cron steps", lambda: Cron("c", pod_spec=P, schedule="*/15 0-6/2 * * 1,3,5")), ("cron dow 7", lambda: Cron("c", pod_spec=P, schedule="0 0 * * 7")),
        ("cron timezone with expr", lambda: Cron("c", pod_spec=P, schedule="0 3 * * *", timezone="Europe/Madrid")),
        ("cron timezone UTC explicit", lambda: Cron("c", pod_spec=P, schedule="5m", timezone="UTC")),
        ("cron manual", lambda: Cron("c", pod_spec=P)), ("cron retries 0", lambda: Cron("c", pod_spec=P, retries=0)),
        ("cron app_id", lambda: Cron("c", pod_spec=P, app_id="reports")), ("cron timeout", lambda: Cron("c", pod_spec=P, timeout="1h")),
    ]
    return out


def bad_scale_cases() -> list[Case]:
    c: list[Case] = []
    for label, v in {"negative": -1, "bool": True, "float": 1.5, "string": "1", "None": None}.items():
        c.append((f"Autoscale.min {label}", lambda v=v: Autoscale(min=v, max=3), "min"))
    for label, v in {"zero": 0, "negative": -2, "bool": True, "float": 2.5, "string": "3", "None": None}.items():
        c.append((f"Autoscale.max {label}", lambda v=v: Autoscale(max=v), "max"))
    ext = Metric.custom("q", target=1, source="external")
    c += [
        ("Autoscale min above max", lambda: Autoscale(min=5, max=3), "min"),
        ("Autoscale rules not Metric", lambda: Autoscale(max=3, rules=["cpu"]), "rules[0]"),
        ("Autoscale rules empty", lambda: Autoscale(max=3, rules=[]), "rules"),
        ("Autoscale two cpu rules", lambda: Autoscale(max=3, rules=[Metric.cpu(target=50), Metric.cpu(target=60)]), "rules[1].type"),
        ("Autoscale two memory rules", lambda: Autoscale(max=3, rules=[Metric.memory(target=50), Metric.memory(target=60)]), "rules[1].type"),
        ("Autoscale custom twice", lambda: Autoscale(max=3, rules=[ext, ext]), "rules[1].name"),
        ("Autoscale min 0 default rule", lambda: Autoscale(min=0, max=3), "min"),
        ("Autoscale min 0 memory rule", lambda: Autoscale(min=0, max=3, rules=[Metric.memory(target=50)]), "min"),
        ("Autoscale min 0 mean external", lambda: Autoscale(min=0, max=3, rules=[Metric.custom("q", target=1, source="external", aggregation="mean")]), "min"),
        ("Autoscale min 0 total app", lambda: Autoscale(min=0, max=3, rules=[Metric.custom("q", target=1, source="app")]), "min"),
        ("Autoscale up cooldown 0s", lambda: Autoscale(max=3, scale_up_cooldown="0s"), "scale_up_cooldown"),
        ("Autoscale down cooldown int", lambda: Autoscale(max=3, scale_down_cooldown=300), "scale_down_cooldown"),
    ]
    for label, v in {"zero": 0, "100.5": 100.5, "negative": -5, "nan": float("nan"), "bool": True, "string": "70", "inf": float("inf")}.items():
        c.append((f"Metric.cpu target {label}", lambda v=v: Metric.cpu(target=v), "target"))
        c.append((f"Metric.memory target {label}", lambda v=v: Metric.memory(target=v), "target"))
    for label, v in {"empty": "", "space": "a b", "hyphen": "a-b", "digit first": "1a", "129 chars": "a" * 129, "None": None, "int": 5}.items():
        c.append((f"Metric.custom name {label}", lambda v=v: Metric.custom(v, target=1), "name"))
    c += [
        ("Metric.custom target 0", lambda: Metric.custom("q", target=0), "target"),
        ("Metric.custom target negative", lambda: Metric.custom("q", target=-1), "target"),
        ("Metric.custom aggregation", lambda: Metric.custom("q", target=1, aggregation="sum"), "aggregation"),
        ("Metric.custom source", lambda: Metric.custom("q", target=1, source="cluster"), "source"),
        ("Metric.custom max_age 0s", lambda: Metric.custom("q", target=1, max_age="0s"), "max_age"),
        ("Metric type unknown", lambda: Metric("disk", target=1), "type"),
        ("Metric cpu with name", lambda: Metric("cpu", target=50, name="x"), "name"),
        ("Connection source upper", lambda: Connection("Api", "db"), "source"),
        ("Connection target empty", lambda: Connection("api", ""), "target"),
        ("Connection source equals target", lambda: Connection("api", "api"), "target"),
        ("Connection protocol", lambda: Connection("a", "b", protocol="icmp"), "protocol"),
        ("Connection bidirectional string", lambda: Connection("a", "b", bidirectional="yes"), "bidirectional"),
        ("Connection bidirectional int", lambda: Connection("a", "b", bidirectional=1), "bidirectional"),
        ("Connection name upper", lambda: Connection("a", "b", name="Bad"), "name"),
        ("Webhook name upper", lambda: Webhook("Bad", url="https://a.example.com", events=["app.*"], secret=Secret("s")), "name"),
    ]
    for label, v in {"http": "http://a.example.com/x", "no scheme": "a.example.com/x", "userinfo": "https://u:p@a.example.com/x",
                     "no host": "https:///x", "space": "https://a.example.com/a b", "fragment": "https://a.example.com/#f",
                     "ftp": "ftp://a.example.com", "empty": "", "None": None, "bad port": "https://a.example.com:99999/x",
                     "newline": "https://a.example.com/\n"}.items():
        c.append((f"Webhook.url {label}", lambda v=v: Webhook("w", url=v, events=["app.*"], secret=Secret("s")), "url"))
    c += [
        ("Webhook events empty", lambda: Webhook("w", url="https://a.example.com", events=[], secret=Secret("s")), "events"),
        ("Webhook events bad type", lambda: Webhook("w", url="https://a.example.com", events=["nonsense"], secret=Secret("s")), "events[0]"),
        ("Webhook events bad pattern", lambda: Webhook("w", url="https://a.example.com", events=["app.*", "x.*"], secret=Secret("s")), "events[1]"),
        ("Webhook events duplicate", lambda: Webhook("w", url="https://a.example.com", events=["app.*", "app.*"], secret=Secret("s")), "events[1]"),
        ("Webhook events string", lambda: Webhook("w", url="https://a.example.com", events="app.*", secret=Secret("s")), "events"),
        ("Webhook secret plain string", lambda: Webhook("w", url="https://a.example.com", events=["app.*"], secret="plain"), "secret"),
        ("Webhook secret None", lambda: Webhook("w", url="https://a.example.com", events=["app.*"], secret=None), "secret"),
    ]
    for label, v in {"lower": "usd", "two": "US", "four": "USDX", "digit": "U5D", "None": None, "empty": ""}.items():
        c.append((f"PriceSheet.currency {label}", lambda v=v: PriceSheet(currency=v, rules=[Price()]), "currency"))
    c += [
        ("PriceSheet rules empty", lambda: PriceSheet(rules=[]), "rules"),
        ("PriceSheet rule not Price", lambda: PriceSheet(rules=[{"cpu_core_hour": "1"}]), "rules[0]"),
        ("PriceSheet last rule has match", lambda: PriceSheet(rules=[Price(match={"a": "b"})]), "rules[0].match"),
        ("PriceSheet default rule not last", lambda: PriceSheet(rules=[Price(), Price(match={"a": "b"})]), "rules[1].match"),
        ("PriceSheet basis", lambda: PriceSheet(rules=[Price()], basis="peak"), "basis"),
    ]
    for label, v in {"float": 0.5, "negative": "-1", "word": "abc", "empty": "", "exponent": "1e3", "comma": "1,5", "None": None,
                     "int": 1, "19 decimals": "0." + "1" * 19, "space": " 1"}.items():
        for field in ("cpu_core_hour", "memory_gib_hour", "disk_gib_month"):
            c.append((f"Price.{field} {label}", lambda v=v, f=field: Price(**{f: v}), field))
    c += [
        ("Price match value int", lambda: Price(match={"a": 1}), 'match["a"]'),
        ("Price match key upper", lambda: Price(match={"A": "x"}), 'match["A"]'),
    ]
    return c


def good_scale_cases() -> list[tuple[str, Callable[[], Any]]]:
    ext = Metric.custom("q", target=1, source="external")
    return [
        ("Metric target 100", lambda: Metric.cpu(target=100)), ("Metric target 0.001", lambda: Metric.memory(target=0.001)),
        ("Metric custom underscore", lambda: Metric.custom("queue_depth", target=100)), ("Metric custom colon", lambda: Metric.custom("a:b", target=1)),
        ("Metric custom mean", lambda: Metric.custom("q", target=2.5, aggregation="mean")),
        ("Autoscale min==max", lambda: Autoscale(min=3, max=3)), ("Autoscale min 0 external total", lambda: Autoscale(min=0, max=3, rules=[ext])),
        ("Autoscale min 0 plus cpu", lambda: Autoscale(min=0, max=3, rules=[Metric.cpu(target=50), ext])),
        ("Autoscale cpu and memory", lambda: Autoscale(max=3, rules=[Metric.cpu(target=50), Metric.memory(target=60)])),
        ("Autoscale two custom", lambda: Autoscale(max=9, rules=[ext, Metric.custom("r", target=2, source="external")])),
        ("Connection default", lambda: Connection("a", "b")), ("Connection udp named", lambda: Connection("a", "b", protocol="udp", name="n")),
        ("Webhook port", lambda: Webhook("w", url="https://a.example.com:8443/x?y=1", events=["app.*"], secret=Secret("s"))),
        ("Webhook exact events", lambda: Webhook("w", url="https://a.example.com", events=["app.created", "capacity.needed"], secret=Secret("s"))),
        ("PriceSheet one default rule", lambda: PriceSheet(rules=[Price()])), ("PriceSheet currency EUR", lambda: PriceSheet(currency="EUR", rules=[Price()])),
        ("PriceSheet every basis", lambda: [PriceSheet(rules=[Price()], basis=b) for b in ("reserved", "used", "reserved+burst")]),
        ("PriceSheet match then default", lambda: PriceSheet(rules=[Price(match={"a": "b"}, cpu_core_hour="1"), Price()])),
        ("Price decimals", lambda: Price(cpu_core_hour="0.012", memory_gib_hour="0", disk_gib_month="123.456789")),
        ("Price match None", lambda: Price(match=None)), ("Price 18 decimals", lambda: Price(cpu_core_hour="0." + "1" * 18)),
    ]


if __name__ == "__main__":
    unittest.main()
