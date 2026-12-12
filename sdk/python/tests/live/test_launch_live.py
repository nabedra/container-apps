"""Live checks of the launch set that the other files did not cover: the error mapping of PYCMP-002 for conflict, invalid and
unavailable against ``curl``-style raw requests with the request id of the very answer, and the refusals of PYSEC-001 on a real
cluster (a certificate from another CA in front of the real daemon, with every switch that must not widen trust).

Skips without a cluster, the hostctl fault command or the proxy harness."""

from __future__ import annotations

import os
import ssl
import unittest
from typing import Any, Callable
from unittest import mock

import nabedra_container_apps as nca
from nabedra_container_apps import App, Cluster, PodSpec

from . import harness
from .harness import ProxyCase, fault
from .support import API_KEY, ENDPOINT, IMAGE, OTHER_ENDPOINTS, LiveCase, serve_app, wait_until
from .test_gap_a_live import raw_request


def types_namespace(error: BaseException) -> Any:
    import types

    return types.SimpleNamespace(exception=error)


class TestErrorCodes002(ProxyCase):
    """Each provoked code: the class, the ``code`` and the status equal those of a raw request for the same thing, and the
    exception's ``request_id`` is the id of the very answer the SDK received (taken from the proxy's record of that answer:
    its ``X-Request-Id`` header and the body field agree)."""

    def check(self, label: str, call: Callable[[Cluster], Any], raw: tuple[str, str, Any, str | None], klass: type, status: int, code: str, proxy: Any, client: Cluster) -> None:
        before = len(proxy.requests)
        with self.assertRaises(klass, msg=label) as caught:
            call(client)
        error = caught.exception
        self.assertIs(type(error), klass, label)
        sent = [r for r in proxy.requests[before:] if r.get("status") == status]
        self.assertTrue(sent, f"{label}: the proxy saw no {status} answer: {[(r['method'], r['path'], r.get('status')) for r in proxy.requests[before:]]}")
        self.assertEqual(error.request_id, sent[-1]["request_id"], f"{label}: request_id is the id of the very answer (X-Request-Id)")
        self.assertEqual((error.status, error.code), (status, code), label)
        method, path, body, bearer = raw
        got, headers, answer = raw_request(method, path, body=body, bearer=bearer)
        detail = answer.get("error", answer) if isinstance(answer, dict) else {}
        self.assertEqual((got, detail.get("code")), (status, code), f"{label}: the raw request of the same thing answers the same")
        self.assertEqual(detail.get("request_id"), headers.get("x-request-id"), f"{label}: the body field and the header of one answer agree")
        self.assertNotEqual(headers.get("x-request-id"), error.request_id, f"{label}: every request has its own id")

    def test_pycmp_002_unauthenticated_forbidden_not_found_conflict_and_invalid_on_a_real_cluster(self) -> None:
        proxy, client = self.through()
        reader = self.cluster.tokens.create(scope="read")
        self.addCleanup(lambda: self.cluster.tokens.revoke(reader.id))
        revoked = self.cluster.tokens.create(scope="read")
        self.cluster.tokens.revoke(revoked.id)
        missing = self.name("none")
        self.check("not_found", lambda c: c.apps.get(missing), ("GET", f"/v2/apps/{missing}", None, None), nca.NotFoundError, 404, "not_found", proxy, client)
        # a stale expected_revision
        stale = client.status().revision
        other = self.own_app(self.name("e02"))
        self.cluster.apps.deploy(serve_app(other, "x"))
        spec = serve_app(self.own_app(self.name("e02b")), "y")
        with self.assertRaises(nca.ConflictError) as conflict:
            client.apps.deploy(spec, expected_revision=stale)
        seen = [r for r in proxy.requests if r.get("status") == 409]
        self.assertTrue(seen, "the proxy saw the 409")
        self.assertEqual((conflict.exception.status, conflict.exception.code, conflict.exception.request_id), (409, "conflict", seen[-1]["request_id"]))
        status, headers, answer = raw_request("PUT", f"/v2/apps/{spec.id}", body=spec.to_dict(), headers={"If-Match": str(stale)})
        self.assertEqual((status, (answer.get("error") or answer).get("code")), (409, "conflict"), "curl of the same stale write")
        # a value only the server rejects
        bad = App(self.own_app(self.name("e02c")), pod_spec=PodSpec(f"{harness.REGISTRY}/live/pin:no-such-tag-w2", memory="32Mi"))
        with self.assertRaises(nca.ValidationError) as invalid:
            client.apps.deploy(bad)
        seen = [r for r in proxy.requests if r.get("status") in (400, 422)]
        self.assertEqual((invalid.exception.code, invalid.exception.request_id), ("invalid", seen[-1]["request_id"]))
        status, headers, answer = raw_request("POST", "/v2/apps:deploy", body={"apps": [bad.to_dict()]})
        self.assertEqual((status, (answer.get("error") or answer).get("code")), (invalid.exception.status, "invalid"), "curl of the same invalid deploy")
        # forbidden: a read key on a write
        rproxy, rclient = self.through(key=reader.value)
        with self.assertRaises(nca.ForbiddenError) as forbidden:
            rclient.secrets.set(self.name("ro"), "x")
        seen = [r for r in rproxy.requests if r.get("status") == 403]
        self.assertEqual((forbidden.exception.status, forbidden.exception.code, forbidden.exception.request_id), (403, "forbidden", seen[-1]["request_id"]))
        status, _, answer = raw_request("PUT", f"/v2/secrets/{self.name('ro')}", bearer=reader.value, body={"value": "x"})
        self.assertEqual((status, (answer.get("error") or answer).get("code")), (403, "forbidden"))
        # unauthenticated: a revoked key
        uproxy, uclient = self.through(key=revoked.value)
        with self.assertRaises(nca.AuthenticationError) as denied:
            uclient.apps.list()
        seen = [r for r in uproxy.requests if r.get("status") == 401]
        self.assertEqual((denied.exception.status, denied.exception.code, denied.exception.request_id), (401, "unauthenticated", seen[-1]["request_id"]))
        status, _, answer = raw_request("GET", "/v2/apps", bearer=revoked.value)
        self.assertEqual((status, (answer.get("error") or answer).get("code")), (401, "unauthenticated"))

    def test_pycmp_002_unavailable_with_two_of_three_controllers_stopped_and_the_sdk_attached_to_the_third(self) -> None:
        """2 of 3 controllers stopped, the SDK attached to the third (``NCA_LIVE_SURVIVOR``: the index into ``NCA_LIVE_CONTROLLERS`` of the
        controller left running, default 0). Every attempt of the deploy is answered ``503`` and the SDK raises ``UnavailableError``
        carrying the ``code``, the ``status`` and the ``request_id`` of the last answer; the same deploy sent raw answers the same.
        One line ``PYCMP-002 RUN {...}`` records the moment of the stops, the probe answers and every attempt (status, seconds after
        the second stop, request id) for the evidence."""
        import json
        import sys
        import time

        harness.need_hostctl()
        controllers = [c for c in os.environ.get("NCA_LIVE_CONTROLLERS", "").split(",") if c]
        if len(controllers) != 3:
            self.skipTest("NCA_LIVE_CONTROLLERS is not set")
        index = int(os.environ.get("NCA_LIVE_SURVIVOR", "0"))
        survivor = controllers[index]
        victims = [c for i, c in enumerate(controllers) if i != index]
        proxy, client = self.through(f"https://{survivor}", timeout="20s")
        client.status()
        before = self.cluster.status()
        machines = {m.id: m.address for m in self.cluster.machines.list()}
        stop_started = time.time()
        for victim in victims:
            fault("stop", victim)
            self.addCleanup(fault, "start", victim)
        stopped = time.time()
        app = serve_app(self.own_app(self.name("e02u")), "u")
        probe = self.own_secret(self.name("e02p"))
        record: dict[str, Any] = {"survivor": survivor, "victims": victims, "leader_before": before.leader_id, "machines": machines,
                                  "stop_started": stop_started, "stopped": stopped}
        try:
            # the precondition: quorum loss is established (the first write right after the stop may be answered 504, a forwarded
            # proposal that timed out). Wait until the survivor answers the probe write 503; every answer is recorded.
            answers: list[tuple[int, float, float]] = []  # (status, seconds after the stops when sent, seconds it took)

            def settled() -> bool:
                began = time.time()
                code = raw_request("PUT", f"/v2/secrets/{probe}", body={"value": "x"}, endpoint=f"https://{survivor}")[0]
                answers.append((code, round(began - stopped, 2), round(time.time() - began, 2)))
                return code == 503

            wait_until(settled, 120, "the survivor to answer a write 503", every=3.0)
            record["probe"] = answers
            first = len(proxy.requests)
            deploy_started = time.time()
            try:
                client.apps.deploy(app)
            except nca.ContainerAppsError as caught:
                raised = types_namespace(caught)
            else:
                self.fail("deploy with 2 of 3 controllers stopped succeeded")
            attempts = [r for r in proxy.requests[first:] if r["method"] != "GET"]  # the write's attempts (the deploy; reads are not counted)
            record["deploy_started_after_stop"] = round(deploy_started - stopped, 2)
            record["raised"] = type(raised.exception).__name__
            record["deploy_seconds"] = round(time.time() - deploy_started, 2)
            record["attempts"] = [{"request": f"{r['method']} {r['path']}", "status": r.get("status"), "after_stop": round(r["t"] - stopped, 2),
                                   "request_id": r.get("request_id")} for r in attempts]
            print("PYCMP-002 RUN " + json.dumps(record, default=str, sort_keys=True), file=sys.stderr, flush=True)
            self.assertIs(type(raised.exception), nca.UnavailableError, f"raised {record['raised']}, attempts {record['attempts']}")
            self.assertTrue(attempts, "the proxy saw no attempt of the deploy")
            self.assertEqual([r.get("status") for r in attempts], [503] * len(attempts), "every attempt answered 503")
            self.assertEqual((type(raised.exception), raised.exception.status, raised.exception.code, raised.exception.request_id),
                             (nca.UnavailableError, 503, "unavailable", attempts[-1]["request_id"]))
            status, headers, answer = raw_request("POST", "/v2/apps:deploy", body={"apps": [app.to_dict()]}, endpoint=f"https://{survivor}")
            self.assertEqual((status, (answer.get("error") or answer).get("code")), (503, "unavailable"), "curl of the same deploy")
            self.assertEqual((answer.get("error") or answer).get("request_id"), headers.get("x-request-id"))
        finally:
            for victim in victims:
                fault("start", victim)
            wait_until(lambda: len(self.cluster.machines.list()) == 3 and self.cluster.status().leader_id and self.cluster.status().quorum_available,
                       180, "the cluster to be whole again", every=2.0)


class TestTlsRefusal001(ProxyCase):
    """A TLS-terminating proxy that presents a certificate of another CA in front of the real daemon, with the key of the real
    cluster: refused on the first call, nothing sent (the proxy sees no request, so no Authorization), whatever the switches."""

    def refused(self, label: str) -> None:
        tls = harness.tcpproxy()
        from urllib.parse import urlsplit

        parts = urlsplit(ENDPOINT)
        proxy = tls.Proxy((parts.hostname, parts.port or 7400), pki_dir=harness.PROXY_PKI, cluster_ca_pem=harness.key_ca()).start()
        self.addCleanup(proxy.stop)
        with Cluster(proxy.endpoint, api_key=API_KEY, timeout="10s") as client:
            with self.assertRaises(nca.TransportError, msg=label):
                client.status()
            with self.assertRaises(nca.TransportError, msg=label + " (a later call)"):
                client.apps.list()
        self.assertEqual(proxy.requests, [], f"{label}: no request, so no Authorization header, reached the server")

    def test_pysec_001_a_certificate_of_another_ca_is_refused_on_a_real_cluster(self) -> None:
        self.refused("another CA")

    def test_pysec_001_no_switch_turns_verification_off_or_widens_trust(self) -> None:
        pki = harness.PROXY_PKI
        wrong = f"{pki}/ca.crt"
        with mock.patch.dict(os.environ, {"PYTHONHTTPSVERIFY": "0"}):
            self.refused("PYTHONHTTPSVERIFY=0")
        with mock.patch.dict(os.environ, {"SSL_CERT_FILE": wrong, "SSL_CERT_DIR": pki}):
            self.refused("SSL_CERT_FILE and SSL_CERT_DIR name the proxy's CA")
        with mock.patch.object(ssl, "_create_default_https_context", ssl._create_unverified_context):
            self.refused("ssl._create_default_https_context replaced by the unverified one")
        with mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://127.0.0.1:9", "https_proxy": "http://127.0.0.1:9"}):
            self.refused("proxy variables")

    def test_pysec_001_the_forged_key_of_the_proxys_own_ca_is_accepted_as_the_positive_control(self) -> None:
        proxy, client = self.through()
        self.assertTrue(client.status().id)
        self.assertGreaterEqual(len(proxy.requests), 1)

    def test_pysec_001_a_certificate_that_does_not_name_the_host_is_refused_on_a_real_cluster(self) -> None:
        bad = os.environ.get("NCA_BAD_SAN_ENDPOINT")
        if not bad:
            self.skipTest("NCA_BAD_SAN_ENDPOINT is not set")
        with Cluster(bad, api_key=API_KEY, timeout="10s") as client:
            with self.assertRaises(nca.TransportError):
                client.status()
            with self.assertRaises(nca.TransportError):
                client.apps.list()
        # negative control: the same endpoint through its IP (named in the certificate) works
        with Cluster(ENDPOINT, api_key=API_KEY, timeout="10s") as client:
            client.status()


if __name__ == "__main__":
    unittest.main()
