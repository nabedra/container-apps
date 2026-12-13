"""The public surface of ``Cluster``, the collections and ``Deployment`` against the plan's signature blocks.

Records covered (launch blockers marked *): PYCOR-012* (every method with the plan's parameter names,
order, kinds and defaults; no extra public method; nothing the plan removed), PYCOR-023* (the root
exports), PYCOR-014 (results have no remote methods), SDK-09 (`apps.list/get` return `App`; no pod
declaration, no handles); the part of SDK-15 that is about the API shape.

The table is transcribed by hand from ``plans/1.1.0/cluster.md`` and ``plans/1.1.0/cluster/*.md``
("signature blocks"): each value is the parameter list the plan prints after ``self``, written as a
Python lambda header so ``inspect`` can compare kinds (``*`` keyword-only) and defaults.
"""

from __future__ import annotations

import support  # noqa: F401  (makes the package importable and must come first)

import inspect
import unittest
from typing import Any

import nabedra_container_apps as nca
from support import make_key, pki

# dotted path from ``cluster`` -> {method name: parameters as the plan prints them}
PLAN: dict[str, dict[str, str]] = {
    "": {
        "status": "", "resources": "", "metrics": "",
        "deploy": "*apps, refresh_images=False, expected_revision=None",
        "watch": "*, events=None, cursor=None", "close": "", "from_env": "",
        "__enter__": "", "__exit__": "exc_type, exc_value, traceback",
    },
    "apps": {
        "list": "*, labels=None", "get": "app_id", "deploy": "app, *, refresh_images=False, expected_revision=None",
        "remove": "app_id, *, expected_revision=None", "start": "app_id", "stop": "app_id", "restart": "app_id",
        "status": "app_id", "metrics": "app_id", "pods": "app_id", "deliveries": "app_id, *, limit=None",
        "logs": "app_id, *, follow=False, pod_id=None, tail=None, stream='all'",
        "history": "app_id, *, limit=None", "rollback": "app_id, revision, *, expected_revision=None",
        "metrics_push": "app_id, name, value, *, pod_id=None, timestamp=None",
    },
    "machines": {
        "list": "*, labels=None, status=None", "get": "machine_id", "status": "machine_id", "resources": "machine_id",
        "metrics": "machine_id", "pods": "machine_id",
        "invite": "*, role='worker', labels=None, expires_in='15m', max_uses=1",
        "label": "machine_id, labels", "drain": "machine_id, *, timeout='10m'", "remove": "machine_id, *, force=False",
    },
    "secrets": {"list": "", "get": "name", "set": "name, value", "rotate": "name, value", "remove": "name"},
    "registries": {
        "set": "host, *, username, password", "list": "", "get": "host", "remove": "host", "test": "host",
    },
    "certificates": {
        "add": "*files, password=None", "list": "", "get": "id", "remove": "id, *, force=False",
    },
    "images": {"resolve": "image"},
    "connections": {
        "list": "*, app_id=None", "get": "connection_id", "deploy": "connection, *, expected_revision=None",
        "remove": "connection_id, *, expected_revision=None",
    },
    "volumes": {
        "list": "*, app_id=None", "get": "app_id, name", "status": "app_id, name",
        "ready": "volume_id, *, external_id, nfs=None, device=None", "detached": "volume_id", "resized": "volume_id",
        "deleted": "volume_id", "failed": "volume_id, message",
    },
    "crons": {
        "list": "", "get": "cron_id", "deploy": "cron, *, expected_revision=None",
        "remove": "cron_id, *, expected_revision=None", "pause": "cron_id", "resume": "cron_id",
    },
    "crons.runs": {
        "trigger": "cron_id", "list": "cron_id=None, *, state=None, limit=None", "get": "run_id", "cancel": "run_id",
        "wait": "run_id, *, timeout='5m'", "logs": "run_id, *, follow=False, tail=None",
    },
    "tokens": {
        "create": "*, scope, expires_in=None, max_uses=None, labels=None", "list": "", "revoke": "token_id",
    },
    "usage": {
        "query": "start, end, *, group_by=('app_id',), labels=None, daily=False",
        "costs": "start, end, *, group_by=('app_id',), labels=None, daily=False, prices=None",
    },
    "prices": {"get": "", "deploy": "sheet, *, expected_revision=None", "remove": "*, expected_revision=None"},
    "webhooks": {
        "list": "", "get": "name", "deploy": "webhook, *, expected_revision=None",
        "remove": "name, *, expected_revision=None", "test": "name", "deliveries": "name, *, limit=None",
    },
}
DEPLOYMENT = {"status": "", "wait_ready": "*, timeout='5m'"}
COLLECTION_CLASSES = {
    "apps": "AppCollection", "machines": "MachineCollection", "secrets": "SecretCollection",
    "registries": "RegistryCollection", "certificates": "CertificateCollection", "images": "ImageCollection", "connections": "ConnectionCollection",
    "volumes": "VolumeCollection", "crons": "CronCollection", "crons.runs": "CronRunCollection",
    "tokens": "TokenCollection", "usage": "UsageCollection", "prices": "PriceCollection",
    "webhooks": "WebhookCollection",
}


def signature_of(params: str) -> list[tuple[str, Any, Any]]:
    """The plan's parameter list as ``(name, kind, default)`` triples."""
    function = eval(f"lambda {params}: None")  # noqa: S307 - the table above is ours
    return [(p.name, p.kind, p.default) for p in inspect.signature(function).parameters.values()]


def actual(callable_: Any) -> list[tuple[str, Any, Any]]:
    return [(p.name, p.kind, p.default) for p in inspect.signature(callable_).parameters.values()]


def walk(root: Any, path: str) -> Any:
    for part in [p for p in path.split(".") if p]:
        root = getattr(root, part)
    return root


class SurfaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.cluster = nca.Cluster("127.0.0.1:7400", api_key=make_key(pki().ca1.pem).text)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.cluster.close()

    def test_pycor_012_every_method_has_the_plans_signature(self) -> None:
        """PYCOR-012*: names, order, kinds (``*`` keyword-only) and defaults of ``Cluster`` and the 13 collections."""
        checked = 0
        for path, methods in PLAN.items():
            owner = walk(self.cluster, path)
            for name, params in methods.items():
                with self.subTest(f"cluster.{path}.{name}" if path else f"cluster.{name}"):
                    member = getattr(owner, name)
                    self.assertEqual(actual(member), signature_of(params))
                    checked += 1
        self.assertGreaterEqual(checked, 80)

    def test_pycor_012_the_constructor_and_the_deployment_methods(self) -> None:
        self.assertEqual(actual(nca.Cluster), signature_of("endpoint, *, api_key, timeout='30s'"))
        for name, params in DEPLOYMENT.items():
            with self.subTest(name):
                self.assertEqual([(n, k, d) for n, k, d in actual(getattr(nca.Deployment, name))][1:], signature_of(params))

    def test_negative_control_the_comparison_notices_each_kind_of_difference(self) -> None:
        """The comparison is not vacuous: a keyword-only marker, a default, a name and an order each differ."""
        real = actual(self.cluster.apps.deploy)
        self.assertEqual(real, signature_of(PLAN["apps"]["deploy"]))
        for wrong in [
            "app, refresh_images=False, expected_revision=None",      # not keyword-only
            "app, *, refresh_images=True, expected_revision=None",    # another default
            "app, *, refresh=False, expected_revision=None",          # another name
            "app, *, expected_revision=None, refresh_images=False",   # another order
            "app, *, refresh_images=False",                           # a parameter missing
        ]:
            with self.subTest(wrong):
                self.assertNotEqual(real, signature_of(wrong))

    def test_pycor_012_there_are_no_extra_public_methods(self) -> None:
        """PYCOR-012*: 0 missing and 0 extra public names on ``Cluster``, the collections and ``Deployment``."""
        for path, methods in PLAN.items():
            owner = walk(self.cluster, path)
            public = {n for n in dir(owner) if not n.startswith("_")}
            expected = {n for n in methods if not n.startswith("_")}
            attributes = {"endpoint", "apps", "machines", "secrets", "registries", "certificates", "images", "connections",
                          "volumes", "crons", "tokens", "usage", "prices", "webhooks"} if path == "" else ({"runs"} if path == "crons" else set())
            with self.subTest(path or "cluster"):
                self.assertEqual(public, expected | attributes)
        public = {n for n in dir(nca.Deployment) if not n.startswith("_")}
        self.assertEqual(public - {"id", "kind", "resource_id", "app_id", "revision", "action", "changes"}, {"status", "wait_ready"})

    def test_pycor_012_the_collections_are_the_classes_the_plan_names(self) -> None:
        for path, class_name in COLLECTION_CLASSES.items():
            with self.subTest(path):
                self.assertIs(type(walk(self.cluster, path)), getattr(nca, class_name))
        self.assertIsInstance(inspect.getattr_static(nca.Cluster, "from_env"), classmethod)
        self.assertIsInstance(inspect.getattr_static(nca.Cluster, "endpoint"), property)

    def test_pycor_012_what_the_plan_removed_or_deferred_is_absent(self) -> None:
        """PYCOR-012*, SDK-09: no declarable pod, handle, cell, placement, job, exec, role or snapshot; no
        create/update/delete on declarative collections (deploy and remove only)."""
        for name in ["apply", "connect", "blueprint", "plan", "diff", "prune", "cells", "cell", "jobs", "job", "pods", "pod",
                     "routes", "roles", "role", "exec", "snapshots", "autoscaling", "capacity", "credentials", "rollback", "cordon"]:
            with self.subTest(f"cluster.{name}"):
                self.assertFalse(hasattr(self.cluster, name))
        for path in ["apps", "connections", "crons", "webhooks", "prices", "secrets", "registries", "volumes", "machines"]:
            owner = walk(self.cluster, path)
            for name in ["create", "update", "delete", "exec", "cordon", "uncordon", "snapshot", "scale"]:
                with self.subTest(f"cluster.{path}.{name}"):
                    self.assertFalse(hasattr(owner, name))
        for name in ["Blueprint", "Credentials", "Job", "Cell", "Placement", "MachineSelector", "HealthCheck", "Lifecycle", "Registry",
                     "Image", "Role", "Snapshot", "Mount", "StorageDriver", "VolumeScope", "PodHandle", "AppHandle", "Capacity",
                     "MachineAutoscaling", "Resources", "Instance"]:
            with self.subTest(f"nabedra_container_apps.{name}"):
                self.assertFalse(hasattr(nca, name))
        # Control: hasattr does see names that exist.
        self.assertTrue(hasattr(self.cluster.tokens, "create"))
        self.assertTrue(hasattr(nca, "Cron"))

    def test_pycor_014_result_objects_have_no_methods_that_could_reach_the_network(self) -> None:
        """PYCOR-012*, PYCOR-014*: no remote handle: only ``Deployment`` (and ``Watch``) send requests."""
        for name in ["ClusterStatus", "ClusterResources", "Quantity", "Metrics", "Log", "CheckResult", "AppStatus", "Pod", "Machine",
                     "DeploymentStatus", "Change", "Revision", "Delivery", "Token", "SecretInfo", "RegistryInfo", "Certificate",
                     "VolumeStatus", "CronRun", "UsageRow", "CostRow"]:
            with self.subTest(name):
                cls = getattr(nca, name)
                methods = {n for n, v in vars(cls).items() if not n.startswith("_") and callable(v)}
                self.assertEqual(methods, set())
        self.assertEqual({n for n, v in vars(nca.Event).items() if not n.startswith("_") and (callable(v) or isinstance(v, classmethod))}, {"from_env"})

    def test_sdk_09_apps_list_and_get_return_app_declarations(self) -> None:
        """SDK-09: the wire tests return ``App`` (and ``list[App]``); the type of ``pod_spec`` is ``PodSpec``."""
        app = nca.App.from_dict({"id": "web", "pod_spec": {"image": "nginx"}})
        self.assertIsInstance(app.pod_spec, nca.PodSpec)
        self.assertFalse(hasattr(app, "pods"))
        self.assertEqual(sorted(inspect.signature(nca.App).parameters), ["handlers", "id", "labels", "pod_spec", "routes", "scale", "volumes"])


if __name__ == "__main__":
    unittest.main()
