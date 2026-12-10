"""SDK-01 (single credential) and SDK-02 (single endpoint) against a real cluster."""

from __future__ import annotations

import base64
import json
import os
import unittest

from nabedra_container_apps import AuthenticationError, Cluster, TransportError

from .support import API_KEY, ENDPOINT, OTHER_ENDPOINTS, LiveCase

# A CA certificate that has nothing to do with the cluster (generated once, never used to sign).
UNRELATED_CA = """-----BEGIN CERTIFICATE-----
MIIBjjCCATWgAwIBAgIUUGnKmNhbmvyz0rYRdRA8+b8X43MwCgYIKoZIzj0EAwIw
HDEaMBgGA1UEAwwRdW5yZWxhdGVkLXRlc3QtY2EwIBcNMjYxMjEwMDYwMDQ3WhgP
MjEyNjExMTYwNjAwNDdaMBwxGjAYBgNVBAMMEXVucmVsYXRlZC10ZXN0LWNhMFkw
EwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEj3Vy3Ur5FqIEEbhaPnrYICycheXJoH9W
Olm6BZ+76gyzzueqeEwkfYDoY5EboaGgORReDX7cy3cEzxbt8dII+qNTMFEwHQYD
VR0OBBYEFDlr8/TYX1EhhCPo+IvcyrX+jZG1MB8GA1UdIwQYMBaAFDlr8/TYX1Eh
hCPo+IvcyrX+jZG1MA8GA1UdEwEB/wQFMAMBAf8wCgYIKoZIzj0EAwIDRwAwRAIg
GuFXyryt0IxpS4zR9BBB24MEwmnR3iwc1+vsq8yVZ1UCIA4XeCCXIwLbVttDhskK
MpKBUq7idl4NwndLAw4FGn6f
-----END CERTIFICATE-----
"""


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def rekey(key: str, **changes: str) -> str:
    """The same key with some metadata fields replaced (the secret is kept)."""
    head, meta, secret = key.split(".")
    data = json.loads(base64.urlsafe_b64decode(meta + "=" * (-len(meta) % 4)))
    data.update(changes)
    return ".".join([head, _b64(json.dumps(data, separators=(",", ":")).encode()), secret])


class TestConnect(LiveCase):
    def test_sdk_01_single_credential(self) -> None:
        """URL + key only: no CA file, the CA comes with the key and is verified."""
        with Cluster(ENDPOINT, api_key=API_KEY) as cluster:
            status = cluster.status()
        self.assertTrue(status.quorum_available)
        self.assertTrue(status.id)
        self.assertEqual(Cluster(ENDPOINT, api_key=API_KEY).endpoint.startswith("https://"), True)

    def test_sdk_01_invalid_ca_is_rejected(self) -> None:
        """A key that carries another CA does not verify the cluster's certificate chain."""
        with Cluster(ENDPOINT, api_key=rekey(API_KEY, ca_certificate=UNRELATED_CA)) as cluster:
            with self.assertRaises(TransportError) as caught:
                cluster.status()
        self.assertNotIn(API_KEY.split(".")[2], str(caught.exception))

    def test_sdk_01_invalid_cluster_id_is_rejected(self) -> None:
        """A key whose cluster ID is not the endpoint's cluster is refused (never accepted silently)."""
        other = "00000000-0000-4000-8000-000000000000"
        with Cluster(ENDPOINT, api_key=rekey(API_KEY, cluster_id=other)) as cluster:
            with self.assertRaises(AuthenticationError):
                cluster.status()

    def test_sdk_01_san_mismatch_is_rejected(self) -> None:
        """The endpoint name must be covered by the controller's certificate."""
        endpoint = os.environ.get("NCA_BAD_SAN_ENDPOINT")
        if not endpoint:
            self.skipTest("NCA_BAD_SAN_ENDPOINT is not set")
        with Cluster(endpoint, api_key=API_KEY) as cluster:
            with self.assertRaises(TransportError):
                cluster.status()

    def test_sdk_01_wrong_secret_is_rejected(self) -> None:
        head, meta, secret = API_KEY.split(".")
        with Cluster(ENDPOINT, api_key=".".join([head, meta, _b64(b"x" * 32)])) as cluster:
            with self.assertRaises(AuthenticationError) as caught:
                cluster.status()
        self.assertNotIn(secret, str(caught.exception))

    def test_sdk_02_single_endpoint_any_controller(self) -> None:
        """Every reachable controller accepts reads and writes with the same key; writes made through a
        follower are visible through every other controller (the SDK knows no topology)."""
        endpoints = [ENDPOINT, *OTHER_ENDPOINTS]
        if not OTHER_ENDPOINTS:
            self.skipTest("NCA_OTHER_ENDPOINTS is not set")
        name = self.own_secret(self.name("s02"))
        ids = set()
        for index, endpoint in enumerate(endpoints):
            with Cluster(endpoint, api_key=API_KEY) as cluster:
                status = cluster.status()
                ids.add(status.id)
                self.assertTrue(status.quorum_available, endpoint)
                self.assertEqual(len(cluster.machines.list()), status.machine_count)
                info = cluster.secrets.set(name, f"value-{index}")  # relayed to the leader
                self.assertEqual(info.name, name)
        self.assertEqual(len(ids), 1)
        for endpoint in endpoints:
            with Cluster(endpoint, api_key=API_KEY) as cluster:
                self.assertEqual(cluster.secrets.get(name).version, len(endpoints) if len(endpoints) > 1 else 1)


if __name__ == "__main__":
    unittest.main()
