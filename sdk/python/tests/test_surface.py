"""The public surface of ``Cluster`` and ``Deployment``.

Records covered (launch blockers marked *): PYCOR-012* (the constructor and the ``Deployment`` methods with
the parameter names, order, kinds and defaults), PYCOR-014 (results have no remote methods).

Each value of the table is a parameter list written as a Python lambda header so ``inspect`` can compare
kinds (``*`` keyword-only) and defaults.
"""

from __future__ import annotations

import support  # noqa: F401  (makes the package importable and must come first)

import inspect
import unittest
from typing import Any

import nabedra_container_apps as nca
from support import make_key, pki

DEPLOYMENT = {"status": "", "wait_ready": "*, timeout='5m', share=None"}


def signature_of(params: str) -> list[tuple[str, Any, Any]]:
    """The plan's parameter list as ``(name, kind, default)`` triples."""
    function = eval(f"lambda {params}: None")  # noqa: S307 - the table above is ours
    return [(p.name, p.kind, p.default) for p in inspect.signature(function).parameters.values()]


def actual(callable_: Any) -> list[tuple[str, Any, Any]]:
    return [(p.name, p.kind, p.default) for p in inspect.signature(callable_).parameters.values()]


class SurfaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.cluster = nca.Cluster("127.0.0.1:7400", api_key=make_key(pki().ca1.pem).text)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.cluster.close()

    def test_pycor_012_the_constructor_and_the_deployment_methods(self) -> None:
        self.assertEqual(actual(nca.Cluster), signature_of("endpoint, *, api_key, timeout='30s'"))
        for name, params in DEPLOYMENT.items():
            with self.subTest(name):
                self.assertEqual([(n, k, d) for n, k, d in actual(getattr(nca.Deployment, name))][1:], signature_of(params))

    def test_pycor_014_result_objects_have_no_methods_that_could_reach_the_network(self) -> None:
        """PYCOR-012*, PYCOR-014*: no remote handle: only ``Deployment`` (and ``Watch``) send requests."""
        for name in ["ClusterStatus", "ClusterResources", "Quantity", "Metrics", "Log", "CheckResult", "AppStatus", "Pod", "Machine",
                     "DeploymentStatus", "Change", "Revision", "Delivery", "Token", "SecretInfo", "Certificate",
                     "VolumeStatus", "UsageRow"]:
            with self.subTest(name):
                cls = getattr(nca, name)
                methods = {n for n, v in vars(cls).items() if not n.startswith("_") and callable(v)}
                self.assertEqual(methods, set())
        self.assertEqual({n for n, v in vars(nca.Event).items() if not n.startswith("_") and (callable(v) or isinstance(v, classmethod))}, {"from_env"})


if __name__ == "__main__":
    unittest.main()
