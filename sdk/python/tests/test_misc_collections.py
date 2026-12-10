"""Usage and costs, secrets, registries, connections, volumes, prices, images, webhooks and the cluster reads:
local validation, exact numbers, id encoding and the documented return shapes.

Records covered (launch blockers marked *): PYCOR-030* (exact ``Decimal`` costs), PYCOR-031* (``prices=`` sends
the sheet in its order and persists nothing), PYCOR-040* (exact integer usage rows, arguments as given),
PYCOR-013 (pages are followed, ``limit`` is the page size and the cap), PYEDGE-003*/PYEDGE-004* (ids), PYEDGE-008,
PYCOR-017, PYCOR-025/027 (invalid declarations never reach the wire), PYCMP-002*; plan acceptance SDK-15, SDK-17,
SDK-18, SDK-19.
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


class UsageTests(FakeCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = self.cluster()

    def test_pycor_040_integer_counters_above_2_53_arrive_exactly(self) -> None:
        big = [2**53 + 1, 2**62, 2**63 - 1, 0]
        rows = [dict(fx.USAGE_ROW, pod_ms=n, disk_mib_ms=n, cpu_used_core_ms=n) for n in big]
        self.fake.on("GET", "/v2/usage", fx.page(*rows))
        got = self.client.usage.query(D1, D2)
        self.assertEqual([r.pod_ms for r in got], big)
        self.assertEqual([r.disk_mib_ms for r in got], big)
        for row in got:
            self.assertIs(type(row.pod_ms), int)
            self.assertIs(type(row.complete), bool)

    def test_pycor_040_day_is_a_date_only_when_daily_and_groups_keep_none(self) -> None:
        daily = dict(fx.USAGE_ROW, day="2026-12-03", group={"kind": "machine", "app_id": None})
        self.fake.on("GET", "/v2/usage", fx.page(daily))
        row = self.client.usage.query(D1, D2, group_by=["kind", "app_id"], daily=True)[0]
        self.assertEqual(row.day, date(2026, 12, 3))
        self.assertIs(type(row.day), date)
        self.assertEqual(row.group, {"kind": "machine", "app_id": None})
        self.fake.on("GET", "/v2/usage", fx.page(fx.USAGE_ROW))
        self.assertIsNone(self.client.usage.query(D1, D2)[0].day)

    def test_pycor_040_each_group_key_and_label_filter_is_on_the_wire_as_given(self) -> None:
        keys = ["kind", "app_id", "cron", "volume", "machine_id", "instance_type", "label:team", "machine_label:zone"]
        self.fake.on("GET", "/v2/usage", fx.page())
        self.client.usage.query(D1, D2, group_by=keys, labels={"team": "a", "tier": "b"})
        request = self.fake.api_requests()[0]
        self.assertEqual(request.query["group_by"], [",".join(keys)])
        self.assertEqual(sorted(request.query["label"]), ["team=a", "tier=b"])
        self.assertEqual(request.query["start"], ["2026-12-01"])
        self.assertEqual(request.query["end"], ["2026-12-09"])
        self.assertNotIn("daily", request.query)

    def test_pycor_040_invalid_arguments_raise_before_any_request(self) -> None:
        bad = [
            ({"start": D2, "end": D1}, "end"), ({"start": "2026-12-01", "end": D2}, "start"), ({"start": D1, "end": None}, "end"),
            ({"start": datetime(2026, 12, 1, tzinfo=timezone.utc), "end": D2}, "start"),
            ({"group_by": []}, "group_by"), ({"group_by": "app_id"}, "group_by"), ({"group_by": ["colour"]}, "group_by[0]"),
            ({"group_by": ["app_id", "label:"]}, "group_by[1]"), ({"group_by": [3]}, "group_by[0]"),
            ({"labels": {"a": 1}}, 'labels["a"]'), ({"daily": "yes"}, "daily"),
        ]
        for kwargs, path in bad:
            with self.subTest(kwargs):
                args = {"start": D1, "end": D2, **kwargs}
                with self.assertRaises(nca.ValidationError) as caught:
                    self.client.usage.query(args.pop("start"), args.pop("end"), **args)
                self.assertEqual(caught.exception.path, path)
        self.assertEqual(self.fake.api_requests(), [])

    def test_pycor_030_costs_are_exact_decimals_never_floats(self) -> None:
        values = ["0.1", "0.2", "0.000000000000000001", "123456789012345678.123456789", "1" * 40, "0.30"]
        for text in values:
            with self.subTest(text):
                row = dict(fx.COST_ROW, cpu=text, memory="0.2", disk="0", total=text)
                self.fake.on("POST", "/v2/usage:costs", fx.page(row))
                got = self.client.usage.costs(D1, D2)[0]
                self.assertIs(type(got.cpu), Decimal)
                self.assertEqual(got.cpu, Decimal(text))
                self.assertEqual(format(got.cpu, "f"), text, "no rounding, no float on the way")

    def test_pycor_030_total_is_the_sum_of_the_parts_exactly(self) -> None:
        self.fake.on("POST", "/v2/usage:costs", fx.page(dict(fx.COST_ROW, cpu="0.1", memory="0.2", disk="0", total="0.3")))
        row = self.client.usage.costs(D1, D2)[0]
        self.assertEqual(row.total, row.cpu + row.memory + row.disk)
        self.assertEqual(row.cpu + row.memory, Decimal("0.3"), "0.1 + 0.2 stays 0.3")
        self.assertNotEqual(0.1 + 0.2, 0.3, "control: floats would not")

    def test_pycor_030_costs_follow_the_pages_with_the_same_body(self) -> None:
        self.fake.on("POST", "/v2/usage:costs", fx.page(dict(fx.COST_ROW, total="1"), token="p2"), fx.page(dict(fx.COST_ROW, total="2")))
        rows = self.client.usage.costs(D1, D2, daily=True, labels={"team": "x"})
        self.assertEqual([r.total for r in rows], [Decimal("1"), Decimal("2")])
        first, second = self.fake.api_requests()
        self.assertEqual(first.json(), second.json())
        self.assertEqual(second.query["page_token"], ["p2"])
        self.assertEqual(first.json()["labels"], {"team": "x"})
        self.assertTrue(first.json()["daily"])

    def test_pycor_030_invalid_costs_arguments_raise_before_any_request(self) -> None:
        sheet = nca.PriceSheet(rules=[nca.Price(cpu_core_hour="0.04")])
        for kwargs in ({"prices": {"rules": []}}, {"prices": "sheet"}, {"group_by": []}, {"daily": 1}):
            with self.subTest(kwargs):
                with self.assertRaises(nca.ValidationError):
                    self.client.usage.costs(D1, D2, **kwargs)  # type: ignore[arg-type]
        with self.assertRaises(nca.ValidationError):
            self.client.usage.costs(D2, D1, prices=sheet)
        self.assertEqual(self.fake.api_requests(), [])

    def test_pycor_030_without_a_sheet_the_not_found_answer_is_not_found_error(self) -> None:
        self.fake.on("POST", "/v2/usage:costs", error(404, "not_found", "no price sheet is deployed"))
        with self.assertRaises(nca.NotFoundError):
            self.client.usage.costs(D1, D2)

    def test_pycor_031_a_sheet_given_per_call_is_sent_in_rule_order_and_nothing_else_is_written(self) -> None:
        """PYCOR-031*: the request carries ``sheet.to_dict()`` with the rules in the order given; no ``PUT /v2/prices``."""
        spot = nca.Price(match={"capacity_type": "spot"}, cpu_core_hour="0.012")
        big = nca.Price(match={"instance_type": "m5.xlarge"}, cpu_core_hour="0.02")
        sheet = nca.PriceSheet(rules=[spot, big, nca.Price(cpu_core_hour="0.04")])
        self.fake.on("POST", "/v2/usage:costs", fx.page(fx.COST_ROW))
        self.client.usage.costs(D1, D2, prices=sheet)
        reversed_sheet = nca.PriceSheet(rules=[big, spot, nca.Price(cpu_core_hour="0.04")])
        self.client.usage.costs(D1, D2, prices=reversed_sheet)
        first, second = self.fake.api_requests()
        self.assertEqual(first.json()["prices"], sheet.to_dict())
        self.assertEqual(second.json()["prices"], reversed_sheet.to_dict())
        self.assertNotEqual(first.json()["prices"]["rules"], second.json()["prices"]["rules"], "control: order is kept, not sorted")
        self.assertEqual([r.method for r in self.fake.api_requests()], ["POST", "POST"])
        self.assertEqual(self.fake.api_requests(method="PUT"), [])
        self.client.usage.costs(D1, D2)
        self.assertIsNone(self.fake.api_requests()[-1].json()["prices"], "a following call without prices= uses the deployed sheet")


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

    def test_pyedge_004_registry_hosts_are_lower_cased_and_ports_are_kept(self) -> None:
        self.fake.on("GET", "/v2/registries/ghcr.io", fx.REGISTRY)
        self.fake.on("GET", "/v2/registries/registry.local%3A5000", dict(fx.REGISTRY, host="registry.local:5000"))
        self.client.registries.get("GHCR.IO")
        self.client.registries.get("registry.local:5000")
        self.assertEqual([r.path for r in self.fake.api_requests()], ["/v2/registries/ghcr.io", "/v2/registries/registry.local%3A5000"])

    def test_pyedge_004_bad_hosts_are_refused_before_any_request(self) -> None:
        for host in ("", "https://ghcr.io", "ghcr.io/acme", "user@ghcr.io", "ghcr io", "a..b", "-a.io", None, 5, "x" * 300, "ghcr.io:99999999"):
            with self.subTest(repr(host)):
                with self.assertRaises(nca.ValidationError):
                    self.client.registries.get(host)  # type: ignore[arg-type]
        self.assertEqual(self.fake.api_requests(), [])

    def test_pycor_025_registry_login_needs_non_empty_strings(self) -> None:
        for kwargs, path in [({"username": "", "password": "p"}, "username"), ({"username": "u", "password": ""}, "password"),
                             ({"username": 3, "password": "p"}, "username"), ({"username": "u", "password": None}, "password"),
                             ({"username": "u" * 257, "password": "p"}, "username")]:
            with self.subTest(kwargs):
                with self.assertRaises(nca.ValidationError) as caught:
                    self.client.registries.set("ghcr.io", **kwargs)  # type: ignore[arg-type]
                self.assertEqual(caught.exception.path, path)
        self.assertEqual(self.fake.api_requests(), [])

    def test_pycor_017_registry_info_never_has_a_password(self) -> None:
        self.fake.on("GET", "/v2/registries", fx.page(dict(fx.REGISTRY, password="oops")))
        info = self.client.registries.list()[0]
        self.assertFalse(hasattr(info, "password"))
        self.assertEqual(info.host, "ghcr.io")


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


class PricesWebhooksImagesTests(FakeCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = self.cluster()

    def test_pycor_031_prices_get_returns_a_sheet_that_deploys_to_itself(self) -> None:
        self.fake.on("GET", "/v2/prices", fx.PRICES_DOC)
        sheet = self.client.prices.get()
        self.assertIsInstance(sheet, nca.PriceSheet)
        self.assertEqual(sheet.to_dict(), fx.PRICES_DOC)
        self.assertEqual([r.to_dict() for r in sheet.rules], fx.PRICES_DOC["rules"])

    def test_pycor_027_a_wrong_type_is_refused_before_any_request(self) -> None:
        with self.assertRaises(nca.ValidationError):
            self.client.prices.deploy({"rules": []})  # type: ignore[arg-type]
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
