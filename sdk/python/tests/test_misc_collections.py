"""Secrets, registries, connections, volumes, images, webhooks and the cluster reads:
local validation, exact numbers, id encoding and the documented return shapes.

Records covered (launch blockers marked *): PYCOR-013 (pages are followed, ``limit`` is the page size and the cap),
PYEDGE-003*/PYEDGE-004* (ids), PYEDGE-008, PYCOR-017, PYCOR-025/027 (invalid declarations never reach the wire),
PYCMP-002*; plan acceptance SDK-15, SDK-17, SDK-18. (1.2.3 retired PYCOR-030, PYCOR-031 and PYCOR-040 with
``usage.costs``, ``prices`` and ``usage.query``: their tests were deleted from this file.)
"""

from __future__ import annotations

import support  # noqa: F401  (makes the package importable and must come first)

import unittest
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

import nabedra_container_apps as nca
from support import FakeCase, Reply, error
from support import fixtures as fx

D1, D2 = date(2026, 12, 1), date(2026, 12, 9)


class SecretAndRegistryTests(FakeCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = self.cluster()

    def test_pycor_025_secret_names_are_dns_labels_and_values_non_empty_strings(self) -> None:
        for name in ("", "DB", "db_password", "-a", "a-", "x" * 64, None, 5, "a/b"):
            with self.subTest(repr(name)):
                with self.assertRaises(nca.ValidationError):
                    self.client.secrets.set(name, "v")  # type: ignore[arg-type]
                with self.assertRaises(nca.ValidationError):
                    self.client.secrets.get(name)  # type: ignore[arg-type]
        for value in ("", None, b"x", 5, "x" * (1024 * 1024 + 1)):
            with self.subTest(repr(value)[:20]):
                with self.assertRaises(nca.ValidationError) as caught:
                    self.client.secrets.set("db", value)  # type: ignore[arg-type]
                self.assertEqual(caught.exception.path, "value")
        self.assertEqual(self.fake.api_requests(), [])

    def test_pycor_025_a_secret_at_the_limits_is_accepted_and_sent_whole(self) -> None:
        self.fake.on("PUT", "/v2/secrets/" + "a" * 63, fx.SECRET)
        big = "é" * 524288  # exactly 1 MiB of UTF-8
        self.client.secrets.set("a" * 63, big)
        self.assertEqual(self.fake.api_requests()[0].json(), {"value": big})

    def test_pycor_017_secret_info_has_no_value_attribute(self) -> None:
        self.fake.on("GET", "/v2/secrets/db-password", dict(fx.SECRET, value="oops"))
        info = self.client.secrets.get("db-password")
        self.assertIsInstance(info, nca.SecretInfo)
        self.assertFalse(hasattr(info, "value"))
        self.assertEqual((info.name, info.version), ("db-password", 3))


class ConnectionVolumeTests(FakeCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = self.cluster()

    def test_pyedge_004_a_connection_id_is_one_path_segment(self) -> None:
        """PYEDGE-004*: ``api->db/tcp`` is ``api-%3Edb%2Ftcp``; the answer's ``id`` property round-trips it."""
        connection = nca.Connection("api", "db")
        self.assertEqual(connection.id, "api->db/tcp")
        self.fake.on("GET", "/v2/connections/api-%3Edb%2Ftcp", fx.CONNECTION_DOC)
        got = self.client.connections.get(connection.id)
        self.assertEqual(got.id, connection.id)
        self.assertEqual(self.fake.api_requests()[0].target.split("?")[0], "/v2/connections/api-%3Edb%2Ftcp")

    def test_pyedge_003_empty_and_non_text_ids_are_refused_for_every_collection(self) -> None:
        calls = [
            lambda b: self.client.connections.get(b), lambda b: self.client.connections.remove(b),
            lambda b: self.client.volumes.get(b, "pgdata"), lambda b: self.client.volumes.get("postgres", b),
            lambda b: self.client.volumes.status(b, "pgdata"), lambda b: self.client.volumes.detached(b),
            lambda b: self.client.webhooks.get(b), lambda b: self.client.webhooks.test(b), lambda b: self.client.webhooks.deliveries(b),
            lambda b: self.client.crons.get(b), lambda b: self.client.crons.pause(b), lambda b: self.client.crons.runs.trigger(b),
            lambda b: self.client.crons.runs.get(b), lambda b: self.client.machines.get(b), lambda b: self.client.machines.remove(b),
            lambda b: self.client.apps.get(b), lambda b: self.client.apps.status(b), lambda b: self.client.secrets.get(b),
            lambda b: self.client.tokens.revoke(b),
        ]
        for index, call in enumerate(calls):
            for bad in ("", None, 3):
                with self.subTest(call=index, value=repr(bad)):
                    with self.assertRaises(nca.ValidationError):
                        call(bad)
        self.assertEqual(self.fake.api_requests(), [])

    def test_pycor_025_volume_answers_report_and_validate(self) -> None:
        self.fake.on("POST", "/v2/volumes/v-3f9a0c1e5b7d2a46:failed", {})
        self.assertIsNone(self.client.volumes.failed("v-3f9a0c1e5b7d2a46", "no space"))
        for message in ("", None, 5):
            with self.subTest(repr(message)):
                with self.assertRaises(nca.ValidationError) as caught:
                    self.client.volumes.failed("v-3f9a0c1e5b7d2a46", message)  # type: ignore[arg-type]
                self.assertEqual(caught.exception.path, "message")
        for kwargs in ({"external_id": ""}, {"external_id": "vol-1", "nfs": "no-colon"}, {"external_id": "vol-1", "device": "sdf"}):
            with self.subTest(kwargs):
                with self.assertRaises(nca.ValidationError):
                    self.client.volumes.ready("v-3f9a0c1e5b7d2a46", **kwargs)
        self.assertEqual(len(self.fake.api_requests()), 1)


class WebhooksImagesTests(FakeCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = self.cluster()

    def test_pycor_027_a_wrong_type_is_refused_before_any_request(self) -> None:
        with self.assertRaises(nca.ValidationError):
            self.client.webhooks.deploy("ops-slack")  # type: ignore[arg-type]
        with self.assertRaises(nca.ValidationError):
            self.client.connections.deploy({"source": "a", "target": "b"})  # type: ignore[arg-type]
        with self.assertRaises(nca.ValidationError):
            self.client.crons.deploy("nightly")  # type: ignore[arg-type]
        with self.assertRaises(nca.ValidationError):
            self.client.apps.deploy("web")  # type: ignore[arg-type]
        self.assertEqual(self.fake.api_requests(), [])

    def test_pycor_013_limit_validation_applies_to_every_paged_listing(self) -> None:
        for call in (lambda b: self.client.apps.history("web", limit=b), lambda b: self.client.apps.deliveries("web", limit=b),
                     lambda b: self.client.webhooks.deliveries("ops-slack", limit=b), lambda b: self.client.crons.runs.list(limit=b)):
            for bad in (0, -1, True, 1.5, "5"):
                with self.subTest(bad=repr(bad)):
                    with self.assertRaises(nca.ValidationError) as caught:
                        call(bad)
                    self.assertEqual(caught.exception.path, "limit")
        self.assertEqual(self.fake.api_requests(), [])

    def test_pycor_036_images_resolve_returns_the_reference_string_and_is_a_read(self) -> None:
        digest = "ghcr.io/acme/web@sha256:" + "ab" * 32
        self.fake.on("POST", "/v2/images:resolve", {"image": digest})
        got = self.client.images.resolve("ghcr.io/acme/web:1.0")
        self.assertEqual(got, digest)
        self.assertIs(type(got), str)
        for bad in ("", "has space", None, 5, "UPPER/case:1"):
            with self.subTest(repr(bad)):
                with self.assertRaises(nca.ValidationError):
                    self.client.images.resolve(bad)  # type: ignore[arg-type]
        self.assertEqual(len(self.fake.api_requests()), 1)

    def test_pycor_039_metrics_push_validates_before_sending(self) -> None:
        naive = datetime(2026, 12, 9, 10, 0, 0)
        for kwargs, path in [({"timestamp": naive}, "timestamp"), ({"value": "12"}, "value"), ({"value": True}, "value"),
                             ({"value": float("nan")}, "value"), ({"name": ""}, "name")]:
            with self.subTest(kwargs):
                args: dict[str, Any] = {"name": "queue_depth", "value": 12.0, **kwargs}
                with self.assertRaises(nca.ValidationError) as caught:
                    self.client.apps.metrics_push("web", args.pop("name"), args.pop("value"), **args)
                self.assertEqual(caught.exception.path, path)
        self.assertEqual(self.fake.api_requests(), [])
        self.fake.on("POST", "/v2/apps/web/metrics", {})
        aware = datetime(2026, 12, 9, 10, 0, 0, tzinfo=timezone.utc)
        self.client.apps.metrics_push("web", "queue_depth", 250, pod_id="web:0:1", timestamp=aware)
        body = self.fake.api_requests()[0].json()
        self.assertEqual(body["name"], "queue_depth")
        self.assertEqual(body["value"], 250)
        self.assertEqual(body["pod_id"], "web:0:1")
        self.assertEqual(body["timestamp"], int(aware.timestamp() * 1000))
        self.assertIs(type(body["timestamp"]), int)


class ClusterReadTests(FakeCase):
    def test_pycor_017_status_resources_and_metrics_are_one_get_each(self) -> None:
        client = self.cluster()
        self.fake.on("GET", "/v2/cluster/status", fx.CLUSTER_STATUS)
        self.fake.on("GET", "/v2/cluster/resources", fx.RESOURCES)
        self.fake.on("GET", "/v2/cluster/metrics", fx.METRICS)
        self.assertIsInstance(client.status(), nca.ClusterStatus)
        self.assertIsInstance(client.resources(), nca.ClusterResources)
        self.assertIsInstance(client.metrics(), nca.Metrics)
        self.assertEqual([(r.method, r.path) for r in self.fake.api_requests()],
                         [("GET", "/v2/cluster/status"), ("GET", "/v2/cluster/resources"), ("GET", "/v2/cluster/metrics")])
        self.assertTrue(all(r.key is None for r in self.fake.api_requests()))

    def test_pycor_017_a_malformed_answer_is_a_typed_error_that_never_returns_a_half_object(self) -> None:
        client = self.cluster()
        for body in ({}, {"id": 5}, [], "x", None):
            with self.subTest(repr(body)):
                self.fake.on("GET", "/v2/cluster/status", Reply(200, body))
                with self.assertRaises(nca.ContainerAppsError):
                    client.status()


if __name__ == "__main__":
    unittest.main()
