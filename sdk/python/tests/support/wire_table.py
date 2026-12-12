"""One row per single-request method of the collections: what docs/api/v2.md section 11 says goes on
the wire, the section 9 / 10 / 7 example it answers with, and what the SDK must return.

``kind`` is the write class of section 6.2 / 11 written by hand from the document: ``read`` (a GET,
or a POST the document calls ``read``), ``W`` (repeatable write) or ``N`` (non-repeatable write).
Methods that need more than one request (``tokens.create``, ``machines.invite``, ``machines.drain``,
the waits and the streams) are not rows; their tests are in their own modules.
"""

from __future__ import annotations

import unittest
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Callable

import nabedra_container_apps as nca

from . import fixtures as fx

__all__ = ["NO_BODY", "ROWS", "Row", "by_kind"]

NO_BODY = object()
MACHINE_ID = "00000000000000a1"
VOLUME_ID = "v-3f9a0c1e5b7d2a46"
Check = Callable[[Any, unittest.TestCase], None]


@dataclass
class Row:
    id: str
    call: Callable[[Any], Any]
    method: str
    path: str  # as it must appear on the wire (percent-encoded)
    kind: str  # read | W | N
    response: Any = None
    status: int = 200
    query: dict[str, list[str]] = field(default_factory=dict)
    body: Any = NO_BODY
    if_match: str | None = None
    check: Check | None = None
    rubric: str = ""


def _web(**kw: Any) -> nca.App:
    return nca.App("web", pod_spec=nca.PodSpec(image="ghcr.io/acme/web:1.0", memory="512Mi"), **kw)


def is_a(cls: type) -> Check:
    return lambda result, tc: tc.assertIsInstance(result, cls)


def is_list_of(cls: type, count: int = 1) -> Check:
    def check(result: Any, tc: unittest.TestCase) -> None:
        tc.assertIs(type(result), list)
        tc.assertEqual(len(result), count)
        for item in result:
            tc.assertIsInstance(item, cls)

    return check


def is_none(result: Any, tc: unittest.TestCase) -> None:
    tc.assertIsNone(result)


def _deployment(result: Any, tc: unittest.TestCase) -> None:
    tc.assertIsInstance(result, nca.Deployment)
    tc.assertEqual((result.id, result.kind, result.revision), ("d-1042", "app", 17))


SECRET_DOC = fx.SECRET
SHEET = nca.PriceSheet(rules=[nca.Price(match={"capacity_type": "spot"}, cpu_core_hour="0.012"), nca.Price(cpu_core_hour="0.04")])
CRON = nca.Cron("nightly-report", pod_spec=nca.PodSpec(image="ghcr.io/acme/report:2.1"), schedule="0 3 * * *")
WEBHOOK = nca.Webhook("ops-slack", url="https://hooks.example.com/nca", events=["app.*"], secret=nca.Secret("ops-webhook-key"))
CONNECTION = nca.Connection("api", "db")
STAMP = datetime(2026, 12, 9, 10, 14, 3, tzinfo=timezone.utc)
STAMP_MS = 1796811243000

ROWS: list[Row] = [
    # ── cluster ──
    Row("cluster.status", lambda c: c.status(), "GET", "/v2/cluster/status", "read", fx.CLUSTER_STATUS, check=is_a(nca.ClusterStatus), rubric="PYCOR-016 PYCOR-017"),
    Row("cluster.resources", lambda c: c.resources(), "GET", "/v2/cluster/resources", "read", fx.RESOURCES, check=is_a(nca.ClusterResources), rubric="PYCOR-016"),
    Row("cluster.metrics", lambda c: c.metrics(), "GET", "/v2/cluster/metrics", "read", fx.METRICS, check=is_a(nca.Metrics), rubric="PYCOR-016"),
    Row("cluster.deploy", lambda c: c.deploy(_web(), nca.App("api", pod_spec=nca.PodSpec(image="ghcr.io/acme/api:1.0"), scale=3), refresh_images=True, expected_revision=5),
        "POST", "/v2/apps:deploy", "W", fx.DEPLOYMENT, query={"refresh_images": ["true"]},
        body={"apps": [_web().to_dict(), nca.App("api", pod_spec=nca.PodSpec(image="ghcr.io/acme/api:1.0"), scale=3).to_dict()]},
        if_match="5", check=_deployment, rubric="PYCOR-010 PYEDGE-005"),
    # ── apps ──
    Row("apps.list", lambda c: c.apps.list(labels={"tier": "b", "team": "a"}), "GET", "/v2/apps", "read", fx.page(fx.APP_DOC),
        query={"label": ["team=a", "tier=b"]}, check=is_list_of(nca.App), rubric="PYCOR-013 PYCOR-016"),
    Row("apps.get", lambda c: c.apps.get("web"), "GET", "/v2/apps/web", "read", fx.APP_DOC, check=is_a(nca.App), rubric="PYCOR-016 SDK-09"),
    Row("apps.deploy", lambda c: c.apps.deploy(_web(), refresh_images=True, expected_revision=7), "PUT", "/v2/apps/web", "W", fx.DEPLOYMENT,
        query={"refresh_images": ["true"]}, body=_web().to_dict(), if_match="7", check=_deployment, rubric="PYCOR-010 PYEDGE-005"),
    Row("apps.deploy.defaults", lambda c: c.apps.deploy(_web()), "PUT", "/v2/apps/web", "W", fx.DEPLOYMENT, body=_web().to_dict(), check=_deployment, rubric="PYCOR-010"),
    Row("apps.remove", lambda c: c.apps.remove("web", expected_revision=3), "DELETE", "/v2/apps/web", "W", {"revision": 18, "removed": True}, if_match="3", check=is_none, rubric="PYCOR-037 PYEDGE-005"),
    Row("apps.remove.missing", lambda c: c.apps.remove("ghost"), "DELETE", "/v2/apps/ghost", "W", {"revision": 18, "removed": False}, check=is_none, rubric="PYEDGE-009"),
    Row("apps.start", lambda c: c.apps.start("web"), "POST", "/v2/apps/web:start", "W", {}, body={}, check=is_none, rubric="PYCOR-018"),
    Row("apps.stop", lambda c: c.apps.stop("web"), "POST", "/v2/apps/web:stop", "W", {}, body={}, check=is_none, rubric="PYCOR-018"),
    Row("apps.restart", lambda c: c.apps.restart("web"), "POST", "/v2/apps/web:restart", "N", dict(fx.DEPLOYMENT, action="restarted", changes=[]), body={},
        check=lambda r, tc: (tc.assertIsInstance(r, nca.Deployment), tc.assertEqual((r.action, r.changes), ("restarted", []))) and None, rubric="PYCOR-018 PYFT-011"),
    Row("apps.rollback", lambda c: c.apps.rollback("web", 12, expected_revision=9), "POST", "/v2/apps/web:rollback", "N", fx.DEPLOYMENT, body={"revision": 12},
        if_match="9", check=_deployment, rubric="PYCOR-011 PYFT-011"),
    Row("apps.status", lambda c: c.apps.status("web"), "GET", "/v2/apps/web/status", "read", fx.APP_STATUS, check=is_a(nca.AppStatus), rubric="PYCOR-016"),
    Row("apps.metrics", lambda c: c.apps.metrics("web"), "GET", "/v2/apps/web/metrics", "read", fx.METRICS, check=is_a(nca.Metrics), rubric="PYCOR-016"),
    Row("apps.pods", lambda c: c.apps.pods("web"), "GET", "/v2/apps/web/pods", "read", fx.page(fx.POD), check=is_list_of(nca.Pod), rubric="PYCOR-013 SDK-09"),
    Row("apps.deliveries", lambda c: c.apps.deliveries("web", limit=5), "GET", "/v2/apps/web/deliveries", "read", fx.page(fx.DELIVERY), query={"limit": ["5"]},
        check=is_list_of(nca.Delivery), rubric="PYCOR-013"),
    Row("apps.history", lambda c: c.apps.history("web", limit=3), "GET", "/v2/apps/web/history", "read", fx.page(fx.REVISION), query={"limit": ["3"]},
        check=is_list_of(nca.Revision), rubric="PYCOR-011 PYCOR-013"),
    Row("apps.metrics_push", lambda c: c.apps.metrics_push("web", "queue_depth", 120, pod_id="api:0:4711", timestamp=STAMP), "POST", "/v2/apps/web/metrics", "W", {},
        body={"name": "queue_depth", "value": 120.0, "pod_id": "api:0:4711", "timestamp": STAMP_MS}, check=is_none, rubric="PYCOR-039"),
    Row("apps.metrics_push.defaults", lambda c: c.apps.metrics_push("web", "queue_depth", 1.5), "POST", "/v2/apps/web/metrics", "W", {},
        body={"name": "queue_depth", "value": 1.5, "pod_id": None, "timestamp": None}, check=is_none, rubric="PYCOR-039"),
    # ── images ──
    Row("images.resolve", lambda c: c.images.resolve("postgres:16"), "POST", "/v2/images:resolve", "read",
        {"image": "docker.io/library/postgres@sha256:" + "ab" * 32, "architectures": ["amd64", "arm64"]}, body={"image": "postgres:16"},
        check=lambda r, tc: tc.assertEqual(r, "docker.io/library/postgres@sha256:" + "ab" * 32), rubric="PYCOR-036"),
    # ── machines ──
    Row("machines.list", lambda c: c.machines.list(labels={"capacity_type": "spot"}, status="active"), "GET", "/v2/machines", "read", fx.page(fx.MACHINE),
        query={"label": ["capacity_type=spot"], "status": ["active"]}, check=is_list_of(nca.Machine), rubric="PYCOR-013 PYCOR-016"),
    Row("machines.get", lambda c: c.machines.get(MACHINE_ID), "GET", f"/v2/machines/{MACHINE_ID}", "read", fx.MACHINE, check=is_a(nca.Machine), rubric="PYCOR-016"),
    Row("machines.status", lambda c: c.machines.status(MACHINE_ID), "GET", f"/v2/machines/{MACHINE_ID}", "read", fx.MACHINE, check=is_a(nca.Machine), rubric="PYCOR-016"),
    Row("machines.resources", lambda c: c.machines.resources(MACHINE_ID), "GET", f"/v2/machines/{MACHINE_ID}/resources", "read", fx.RESOURCES, check=is_a(nca.ClusterResources), rubric="PYCOR-016"),
    Row("machines.metrics", lambda c: c.machines.metrics(MACHINE_ID), "GET", f"/v2/machines/{MACHINE_ID}/metrics", "read", fx.METRICS, check=is_a(nca.Metrics), rubric="PYCOR-016"),
    Row("machines.pods", lambda c: c.machines.pods(MACHINE_ID), "GET", f"/v2/machines/{MACHINE_ID}/pods", "read", fx.page(fx.POD), check=is_list_of(nca.Pod), rubric="PYCOR-013"),
    Row("machines.label", lambda c: c.machines.label(MACHINE_ID, {"tier": "gold", "old": None}), "POST", f"/v2/machines/{MACHINE_ID}:label", "W", fx.MACHINE,
        body={"labels": {"tier": "gold", "old": None}}, check=is_none, rubric="PYCOR-016"),
    Row("machines.remove", lambda c: c.machines.remove(MACHINE_ID), "DELETE", f"/v2/machines/{MACHINE_ID}", "W", {"removed": True}, check=is_none, rubric="PYFT-011"),
    Row("machines.remove.force", lambda c: c.machines.remove(MACHINE_ID, force=True), "DELETE", f"/v2/machines/{MACHINE_ID}", "W", {"removed": True},
        query={"force": ["true"]}, check=is_none, rubric="PYFT-011"),
    # ── volumes ──
    Row("volumes.list", lambda c: c.volumes.list(app_id="postgres"), "GET", "/v2/volumes", "read", fx.page({"app_id": "postgres", "path": "/data", "volume": fx.VOLUME_DOC}),
        query={"app_id": ["postgres"]}, check=is_list_of(nca.Volume), rubric="PYCOR-013"),
    Row("volumes.get", lambda c: c.volumes.get("postgres", "pgdata"), "GET", "/v2/apps/postgres/volumes/pgdata", "read", {"app_id": "postgres", "path": "/data", "volume": fx.VOLUME_DOC},
        check=is_a(nca.Volume), rubric="PYCOR-016"),
    Row("volumes.status", lambda c: c.volumes.status("postgres", "pgdata"), "GET", "/v2/apps/postgres/volumes/pgdata/status", "read", fx.page(fx.VOLUME_STATUS),
        check=is_list_of(nca.VolumeStatus), rubric="PYCOR-013 SDK-14"),
    Row("volumes.ready", lambda c: c.volumes.ready(VOLUME_ID, external_id="vol-0def456"), "POST", f"/v2/volumes/{VOLUME_ID}:ready", "W", {"applied": True},
        body={"external_id": "vol-0def456", "nfs": None, "device": None}, check=is_none, rubric="PYFT-011"),
    Row("volumes.ready.nfs", lambda c: c.volumes.ready(VOLUME_ID, external_id="fsap-0123", nfs="fs-0123.efs.eu-west-1.amazonaws.com:/"), "POST", f"/v2/volumes/{VOLUME_ID}:ready", "W",
        {"applied": True}, body={"external_id": "fsap-0123", "nfs": "fs-0123.efs.eu-west-1.amazonaws.com:/", "device": None}, check=is_none, rubric="PYFT-011"),
    Row("volumes.ready.device", lambda c: c.volumes.ready(VOLUME_ID, external_id="vol-0def456", device="/dev/sdf"), "POST", f"/v2/volumes/{VOLUME_ID}:ready", "W",
        {"applied": True}, body={"external_id": "vol-0def456", "nfs": None, "device": "/dev/sdf"}, check=is_none, rubric="PYFT-011"),
    Row("volumes.detached", lambda c: c.volumes.detached(VOLUME_ID), "POST", f"/v2/volumes/{VOLUME_ID}:detached", "W", {"applied": False}, body={}, check=is_none, rubric="PYFT-011"),
    Row("volumes.resized", lambda c: c.volumes.resized(VOLUME_ID), "POST", f"/v2/volumes/{VOLUME_ID}:resized", "W", {"applied": True}, body={}, check=is_none, rubric="PYFT-011"),
    Row("volumes.deleted", lambda c: c.volumes.deleted(VOLUME_ID), "POST", f"/v2/volumes/{VOLUME_ID}:deleted", "W", {"applied": True}, body={}, check=is_none, rubric="PYFT-011"),
    Row("volumes.failed", lambda c: c.volumes.failed(VOLUME_ID, "quota exceeded"), "POST", f"/v2/volumes/{VOLUME_ID}:failed", "W", {"applied": True},
        body={"message": "quota exceeded"}, check=is_none, rubric="PYFT-011"),
    # ── tokens, secrets, registries ──
    Row("tokens.list", lambda c: c.tokens.list(), "GET", "/v2/tokens", "read", fx.page(fx.TOKEN_LISTED), check=is_list_of(nca.Token), rubric="PYCOR-032"),
    Row("tokens.revoke", lambda c: c.tokens.revoke("4b1d0c9e7a21"), "DELETE", "/v2/tokens/4b1d0c9e7a21", "W", {"revoked": True}, check=is_none, rubric="PYFT-011"),
    Row("secrets.list", lambda c: c.secrets.list(), "GET", "/v2/secrets", "read", fx.page(SECRET_DOC), check=is_list_of(nca.SecretInfo), rubric="PYCOR-013"),
    Row("secrets.get", lambda c: c.secrets.get("db-password"), "GET", "/v2/secrets/db-password", "read", SECRET_DOC, check=is_a(nca.SecretInfo), rubric="PYSEC-006"),
    Row("secrets.set", lambda c: c.secrets.set("db-password", "s3cret"), "PUT", "/v2/secrets/db-password", "W", SECRET_DOC, body={"value": "s3cret"},
        check=lambda r, tc: tc.assertEqual((r.name, r.version), ("db-password", 3)), rubric="PYSEC-006 PYFT-013"),
    Row("secrets.rotate", lambda c: c.secrets.rotate("db-password", "s3cret"), "POST", "/v2/secrets/db-password:rotate", "N", SECRET_DOC, body={"value": "s3cret"},
        check=lambda r, tc: tc.assertEqual((r.name, r.version), ("db-password", 3)), rubric="PYSEC-006 PYFT-011"),
    Row("secrets.remove", lambda c: c.secrets.remove("db-password"), "DELETE", "/v2/secrets/db-password", "W", {"removed": True}, check=is_none, rubric="PYFT-011"),
    Row("registries.set", lambda c: c.registries.set("ghcr.io", username="acme-bot", password="ghp_x"), "PUT", "/v2/registries/ghcr.io", "W", fx.REGISTRY,
        body={"username": "acme-bot", "password": "ghp_x"}, check=is_a(nca.RegistryInfo), rubric="PYSEC-006"),
    Row("registries.list", lambda c: c.registries.list(), "GET", "/v2/registries", "read", fx.page(fx.REGISTRY), check=is_list_of(nca.RegistryInfo), rubric="PYCOR-013"),
    Row("registries.get", lambda c: c.registries.get("ghcr.io"), "GET", "/v2/registries/ghcr.io", "read", fx.REGISTRY, check=is_a(nca.RegistryInfo), rubric="PYSEC-006"),
    Row("registries.remove", lambda c: c.registries.remove("ghcr.io"), "DELETE", "/v2/registries/ghcr.io", "W", {"removed": True}, check=is_none, rubric="PYEDGE-009"),
    Row("registries.test", lambda c: c.registries.test("ghcr.io"), "POST", "/v2/registries/ghcr.io:test", "read", fx.CHECK_FAIL, body={},
        check=lambda r, tc: tc.assertEqual((r.ok, r.message), (False, "authentication failed for ghcr.io")), rubric="PYCOR-016"),
    # ── connections ──
    Row("connections.list", lambda c: c.connections.list(app_id="db"), "GET", "/v2/connections", "read", fx.page(fx.CONNECTION_DOC), query={"app_id": ["db"]},
        check=is_list_of(nca.Connection), rubric="PYCOR-013"),
    Row("connections.get", lambda c: c.connections.get("api->db/tcp"), "GET", "/v2/connections/api-%3Edb%2Ftcp", "read", fx.CONNECTION_DOC, check=is_a(nca.Connection), rubric="PYCOR-016"),
    Row("connections.deploy", lambda c: c.connections.deploy(CONNECTION, expected_revision=4), "PUT", "/v2/connections/api-%3Edb%2Ftcp", "W",
        dict(fx.DEPLOYMENT, kind="connection", app_id=None, resource_id="api->db/tcp"), body=CONNECTION.to_dict(), if_match="4",
        check=lambda r, tc: tc.assertEqual((r.kind, r.app_id), ("connection", None)), rubric="PYEDGE-005"),
    Row("connections.remove", lambda c: c.connections.remove("api->db/tcp", expected_revision=4), "DELETE", "/v2/connections/api-%3Edb%2Ftcp", "W",
        {"revision": 18, "removed": True}, if_match="4", check=is_none, rubric="PYEDGE-005"),
    # ── crons and runs ──
    Row("crons.list", lambda c: c.crons.list(), "GET", "/v2/crons", "read", fx.page(fx.CRON_DOC), check=is_list_of(nca.Cron), rubric="PYCOR-013"),
    Row("crons.get", lambda c: c.crons.get("nightly-report"), "GET", "/v2/crons/nightly-report", "read", fx.CRON_DOC, check=is_a(nca.Cron), rubric="PYCOR-016"),
    Row("crons.deploy", lambda c: c.crons.deploy(CRON, expected_revision=2), "PUT", "/v2/crons/nightly-report", "W", dict(fx.DEPLOYMENT, kind="cron", app_id=None, resource_id="nightly-report"),
        body=CRON.to_dict(), if_match="2", check=lambda r, tc: tc.assertEqual(r.kind, "cron"), rubric="PYEDGE-005"),
    Row("crons.remove", lambda c: c.crons.remove("nightly-report", expected_revision=2), "DELETE", "/v2/crons/nightly-report", "W", {"revision": 18, "removed": True},
        if_match="2", check=is_none, rubric="PYEDGE-005"),
    Row("crons.pause", lambda c: c.crons.pause("nightly-report"), "POST", "/v2/crons/nightly-report:pause", "W", {}, body={}, check=is_none, rubric="PYCOR-021"),
    Row("crons.resume", lambda c: c.crons.resume("nightly-report"), "POST", "/v2/crons/nightly-report:resume", "W", {}, body={}, check=is_none, rubric="PYCOR-021"),
    Row("crons.runs.trigger", lambda c: c.crons.runs.trigger("migrate"), "POST", "/v2/crons/migrate/runs", "N", dict(fx.CRON_RUN, id="r-42", cron_id="migrate"), status=201, body={},
        check=lambda r, tc: tc.assertEqual((r.id, r.cron_id), ("r-42", "migrate")), rubric="PYCOR-021 PYFT-011"),
    Row("crons.runs.list", lambda c: c.crons.runs.list("migrate", state="running", limit=5), "GET", "/v2/runs", "read", fx.page(fx.CRON_RUN),
        query={"cron_id": ["migrate"], "state": ["running"], "limit": ["5"]}, check=is_list_of(nca.CronRun), rubric="PYCOR-021"),
    Row("crons.runs.get", lambda c: c.crons.runs.get("r-0001f3"), "GET", "/v2/runs/r-0001f3", "read", fx.CRON_RUN, check=is_a(nca.CronRun), rubric="PYCOR-021"),
    Row("crons.runs.cancel", lambda c: c.crons.runs.cancel("r-0001f3"), "POST", "/v2/runs/r-0001f3:cancel", "W", fx.CRON_RUN, body={}, check=is_none, rubric="PYCOR-021"),
    # ── webhooks ──
    Row("webhooks.list", lambda c: c.webhooks.list(), "GET", "/v2/webhooks", "read", fx.page(fx.WEBHOOK_DOC), check=is_list_of(nca.Webhook), rubric="PYCOR-033"),
    Row("webhooks.get", lambda c: c.webhooks.get("ops-slack"), "GET", "/v2/webhooks/ops-slack", "read", fx.WEBHOOK_DOC, check=is_a(nca.Webhook), rubric="PYCOR-033"),
    Row("webhooks.deploy", lambda c: c.webhooks.deploy(WEBHOOK, expected_revision=6), "PUT", "/v2/webhooks/ops-slack", "W", dict(fx.DEPLOYMENT, kind="webhook", app_id=None, resource_id="ops-slack"),
        body=WEBHOOK.to_dict(), if_match="6", check=lambda r, tc: tc.assertEqual(r.kind, "webhook"), rubric="PYEDGE-005"),
    Row("webhooks.remove", lambda c: c.webhooks.remove("ops-slack", expected_revision=6), "DELETE", "/v2/webhooks/ops-slack", "W", {"revision": 18, "removed": True}, if_match="6", check=is_none, rubric="PYEDGE-005"),
    Row("webhooks.test", lambda c: c.webhooks.test("ops-slack"), "POST", "/v2/webhooks/ops-slack:test", "read", fx.CHECK_OK, body={}, check=lambda r, tc: tc.assertTrue(r.ok), rubric="PYCOR-033"),
    Row("webhooks.deliveries", lambda c: c.webhooks.deliveries("ops-slack", limit=2), "GET", "/v2/webhooks/ops-slack/deliveries", "read", fx.page(fx.DELIVERY), query={"limit": ["2"]},
        check=is_list_of(nca.Delivery), rubric="PYCOR-013"),
    # ── usage and prices ──
    Row("usage.query", lambda c: c.usage.query(date(2026, 12, 1), date(2026, 12, 9), group_by=["cron", "label:team"], labels={"team": "x"}, daily=True), "GET", "/v2/usage", "read",
        fx.page(fx.USAGE_ROW), query={"start": ["2026-12-01"], "end": ["2026-12-09"], "group_by": ["cron,label:team"], "label": ["team=x"], "daily": ["true"]},
        check=is_list_of(nca.UsageRow), rubric="PYCOR-040"),
    Row("usage.query.defaults", lambda c: c.usage.query(date(2026, 12, 1), date(2026, 12, 9)), "GET", "/v2/usage", "read", fx.page(fx.USAGE_ROW),
        query={"start": ["2026-12-01"], "end": ["2026-12-09"], "group_by": ["app_id"]}, check=is_list_of(nca.UsageRow), rubric="PYCOR-040"),
    Row("usage.costs", lambda c: c.usage.costs(date(2026, 12, 1), date(2026, 12, 9), group_by=("app_id",), labels={"team": "x"}, daily=True, prices=SHEET), "POST", "/v2/usage:costs", "read",
        fx.page(fx.COST_ROW), body={"start": "2026-12-01", "end": "2026-12-09", "group_by": ["app_id"], "labels": {"team": "x"}, "daily": True, "prices": SHEET.to_dict()},
        check=is_list_of(nca.CostRow), rubric="PYCOR-030 PYCOR-031"),
    Row("usage.costs.defaults", lambda c: c.usage.costs(date(2026, 12, 1), date(2026, 12, 9)), "POST", "/v2/usage:costs", "read", fx.page(fx.COST_ROW),
        body={"start": "2026-12-01", "end": "2026-12-09", "group_by": ["app_id"], "labels": {}, "daily": False, "prices": None}, check=is_list_of(nca.CostRow), rubric="PYCOR-030"),
    Row("prices.get", lambda c: c.prices.get(), "GET", "/v2/prices", "read", fx.PRICES_DOC, check=is_a(nca.PriceSheet), rubric="PYCOR-031 SDK-19"),
    Row("prices.deploy", lambda c: c.prices.deploy(SHEET, expected_revision=8), "PUT", "/v2/prices", "W", dict(fx.DEPLOYMENT, kind="prices", app_id=None, resource_id="prices"),
        body=SHEET.to_dict(), if_match="8", check=lambda r, tc: tc.assertEqual((r.kind, r.resource_id), ("prices", "prices")), rubric="PYEDGE-005"),
    Row("prices.remove", lambda c: c.prices.remove(expected_revision=8), "DELETE", "/v2/prices", "W", {"revision": 18, "removed": True}, if_match="8", check=is_none, rubric="PYEDGE-005"),
]


def by_kind(*kinds: str) -> list[Row]:
    return [row for row in ROWS if row.kind in kinds]
