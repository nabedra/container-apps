"""``cluster.certificates`` (plans/1.2.1): the four operations and the wire they send, the ``Certificate``
model, client-side validation, ``bytes`` versus path arguments, the password kept out of errors, the
removal of an unknown ID, and the wire errors mapped to the right exception with the right path.

Records covered: VCERT-001 (client side of the upload and the agreement of the errors), VCERT-004 (the
password and the key never appear in an error or a log)."""

from __future__ import annotations

import support  # noqa: F401  (makes the package importable and must come first)

import base64
import logging
import os
import pathlib
import tempfile
from datetime import datetime, timezone
from typing import Any

import nabedra_container_apps as nca
from support import FakeCase, error
from support import fixtures as fx
from support.case import exception_text, leaks

ID = "3fa91c02d4e7"
OTHER = "a41b77c09e12"
PASSWORD = "s3cret-pfx-password"
KEY_MARK = "KEYBYTES-0123456789"

WIRE: dict[str, Any] = {
    "id": ID,
    "domains": ["*.mapfre.es", "mapfre.es"],
    "issuer": "DigiCert Inc",
    "key_type": "rsa-2048",
    "not_before": 1765238400000,
    "expires_at": 1814140800000,
    "created_at": 1765622400000,
    "routes": ["portal.mapfre.es/"],
}


def ms(value: int) -> datetime:
    return datetime.fromtimestamp(value / 1000, tz=timezone.utc)


class CertCase(FakeCase):
    """A fake that answers the 1.2 handshake (`GET /v3/info`, API version 3). The shared fake still
    describes a 1.1 daemon, so this case sets the daemon's side of the handshake itself and hides
    the handshake from the recorded calls."""

    def setUp(self) -> None:
        super().setUp()
        self.fake.info_doc.update(api_version=3, daemon_version="1.2.1")
        self.fake.on("GET", "/v3/info", self.fake.info_doc)

    def calls(self, **kw: Any) -> list[Any]:
        return [r for r in self.fake.api_requests(**kw) if r.path != "/v3/info"]


class CertificateModelTests(CertCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = self.cluster()

    def test_get_returns_a_frozen_certificate_with_tuples_and_aware_datetimes(self) -> None:
        self.fake.on("GET", f"/v3/certificates/{ID}", WIRE)
        cert = self.client.certificates.get(ID)
        self.assertIsInstance(cert, nca.Certificate)
        self.assertEqual(cert.id, ID)
        self.assertEqual(cert.domains, ("*.mapfre.es", "mapfre.es"))
        self.assertIs(type(cert.domains), tuple)
        self.assertEqual(cert.routes, ("portal.mapfre.es/",))
        self.assertIs(type(cert.routes), tuple)
        self.assertEqual((cert.issuer, cert.key_type), ("DigiCert Inc", "rsa-2048"))
        self.assertEqual(cert.not_before, ms(1765238400000))
        self.assertEqual(cert.expires_at, ms(1814140800000))
        self.assertEqual(cert.created_at, ms(1765622400000))
        for stamp in (cert.not_before, cert.expires_at, cert.created_at):
            self.assertIs(type(stamp), datetime)
            self.assertIsNotNone(stamp.tzinfo)
        with self.assertRaises(Exception):
            cert.id = OTHER  # type: ignore[misc]
        self.assertFalse(hasattr(cert, "key"))
        self.assertFalse(hasattr(cert, "replaced"))
        request = self.calls()[0]
        self.assertEqual((request.method, request.path), ("GET", f"/v3/certificates/{ID}"))

    def test_the_answer_of_add_carries_replaced_that_the_model_does_not_keep(self) -> None:
        self.fake.on("POST", "/v3/certificates", dict(WIRE, replaced=[OTHER]))
        cert = self.client.certificates.add(b"cert", b"key")
        self.assertEqual(cert.id, ID)
        self.assertEqual(cert.domains, ("*.mapfre.es", "mapfre.es"))

    def test_list_follows_every_page(self) -> None:
        self.fake.on("GET", "/v3/certificates", fx.page(WIRE, token="t2"), fx.page(dict(WIRE, id=OTHER, routes=[])))
        certs = self.client.certificates.list()
        self.assertEqual([c.id for c in certs], [ID, OTHER])
        self.assertEqual(certs[1].routes, ())
        paths = [r.path for r in self.calls(method="GET")]
        self.assertEqual(paths, ["/v3/certificates", "/v3/certificates"])
        self.assertEqual(self.calls()[1].query["page_token"], ["t2"])

    def test_a_malformed_answer_is_refused_rather_than_guessed(self) -> None:
        self.fake.on("GET", f"/v3/certificates/{ID}", dict(WIRE, domains="mapfre.es"))
        with self.assertRaises(nca.ContainerAppsError):
            self.client.certificates.get(ID)


class CertificateWireTests(CertCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = self.cluster()

    def test_add_sends_each_file_in_order_as_base64_with_an_idempotency_key(self) -> None:
        self.fake.on("POST", "/v3/certificates", WIRE)
        files = [b"-----BEGIN CERTIFICATE-----\nAAA\n", b"\x00\x01binary\xff", b"third"]
        self.client.certificates.add(*files)
        (request,) = self.calls(method="POST", path="/v3/certificates")
        self.assertEqual(request.json(), {"files": [base64.b64encode(f).decode() for f in files]})
        self.assertNotIn("password", request.json())
        self.assertTrue(request.key)

    def test_add_sends_the_password_only_when_given(self) -> None:
        self.fake.on("POST", "/v3/certificates", WIRE)
        self.client.certificates.add(b"pfx", password=PASSWORD)
        (request,) = self.calls(method="POST")
        self.assertEqual(request.json()["password"], PASSWORD)
        self.assertEqual(request.json()["files"], [base64.b64encode(b"pfx").decode()])

    def test_remove_sends_delete_with_force_only_when_asked(self) -> None:
        self.fake.on("DELETE", f"/v3/certificates/{ID}", {"removed": True})
        self.assertIsNone(self.client.certificates.remove(ID))
        self.assertIsNone(self.client.certificates.remove(ID, force=True))
        first, second = self.calls(method="DELETE")
        self.assertEqual((first.path, first.query), (f"/v3/certificates/{ID}", {}))
        self.assertEqual(second.query, {"force": ["true"]})
        self.assertTrue(first.key and second.key)

    def test_remove_of_an_unknown_id_answers_removed_false_and_returns_none(self) -> None:
        self.fake.on("DELETE", f"/v3/certificates/{OTHER}", {"removed": False})
        self.assertIsNone(self.client.certificates.remove(OTHER))

    def test_the_collection_is_on_the_cluster_and_the_names_are_exported(self) -> None:
        self.assertIsInstance(self.client.certificates, nca.CertificateCollection)
        self.assertIn("Certificate", nca.__all__)
        self.assertIn("CertificateCollection", nca.__all__)


class CertificateArgumentTests(CertCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = self.cluster()
        self.fake.on("POST", "/v3/certificates", WIRE)

    def refused(self, path: str, *files: Any, **kw: Any) -> None:
        with self.assertRaises(nca.ValidationError) as caught:
            self.client.certificates.add(*files, **kw)
        self.assertEqual(caught.exception.path, path)
        self.assertEqual(self.calls(), [])

    def test_one_to_eight_files(self) -> None:
        self.refused("files")
        self.refused("files", *([b"x"] * 9))
        self.client.certificates.add(*([b"x"] * 8))
        self.assertEqual(len(self.calls()[0].json()["files"]), 8)

    def test_each_file_is_one_byte_to_64_kib(self) -> None:
        self.refused("files[0]", b"")
        self.refused("files[1]", b"ok", b"")
        self.refused("files[0]", b"x" * (64 * 1024 + 1))
        self.client.certificates.add(b"x", b"y" * (64 * 1024))
        sent = self.calls()[0].json()["files"]
        self.assertEqual(len(base64.b64decode(sent[1])), 64 * 1024)

    def test_a_file_must_be_a_path_or_bytes(self) -> None:
        for bad in (3, None, 1.5, ["a"], {"a": 1}):
            with self.subTest(bad):
                self.refused("files[0]", bad)

    def test_the_password_is_a_non_empty_string_or_none(self) -> None:
        for bad in ("", 3, b"pw", False):
            with self.subTest(bad):
                self.refused("password", b"pfx", password=bad)
        self.client.certificates.add(b"pfx", password=None)
        self.assertNotIn("password", self.calls()[0].json())

    def test_paths_and_bytes_send_the_same_contents(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            crt, key = pathlib.Path(directory, "site.crt"), pathlib.Path(directory, "site.key")
            crt.write_bytes(b"CERT-BYTES\n")
            key.write_bytes(b"KEY-BYTES\n")
            self.client.certificates.add(str(crt), key)  # str path and os.PathLike
            self.client.certificates.add(b"CERT-BYTES\n", b"KEY-BYTES\n")
            self.client.certificates.add(os.fspath(crt), b"KEY-BYTES\n")
        sent = [r.json() for r in self.calls(method="POST")]
        self.assertEqual(sent[0], sent[1])
        self.assertEqual(sent[1], sent[2])

    def test_a_str_is_always_a_path_never_contents(self) -> None:
        self.refused("files[0]", "-----BEGIN CERTIFICATE-----\nAAA\n-----END CERTIFICATE-----\n")

    def test_an_unreadable_path_is_refused_without_a_request(self) -> None:
        self.refused("files[0]", "/no/such/certificate.crt")

    def test_an_empty_file_on_disk_is_refused_and_an_oversized_one_too(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            empty, big = pathlib.Path(directory, "e"), pathlib.Path(directory, "b")
            empty.write_bytes(b"")
            big.write_bytes(b"x" * (64 * 1024 + 1))
            self.refused("files[0]", empty)
            self.refused("files[1]", b"x", big)

    def test_ids_are_twelve_lowercase_hex_characters(self) -> None:
        bad = ["", "3FA91C02D4E7", "3fa91c02d4e", "3fa91c02d4e7a", "3fa91c02d4eg", "../x", 12, None, "3fa91c02d4e7/"]
        for value in bad:
            for call in (self.client.certificates.get, self.client.certificates.remove):
                with self.subTest(value=value, call=call.__name__):
                    with self.assertRaises(nca.ValidationError) as caught:
                        call(value)  # type: ignore[arg-type]
                    self.assertEqual(caught.exception.path, "id")
        self.assertEqual(self.calls(), [])

    def test_force_must_be_a_bool(self) -> None:
        for bad in ("true", 1, None):
            with self.subTest(bad):
                with self.assertRaises(nca.ValidationError) as caught:
                    self.client.certificates.remove(ID, force=bad)  # type: ignore[arg-type]
                self.assertEqual(caught.exception.path, "force")
        self.assertEqual(self.calls(), [])


class CertificateErrorTests(CertCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = self.cluster()

    def test_each_refusal_maps_to_its_exception_message_and_path(self) -> None:
        table = [
            (400, "invalid", "no private key found: a certificate needs the key it was requested with", None, nca.ValidationError),
            (400, "invalid", "file 1 is encrypted: a password is required", "password", nca.ValidationError),
            (400, "invalid", "wrong password for file 1", "password", nca.ValidationError),
            (400, "invalid", "the certificate expired on 2025-01-01", None, nca.ValidationError),
        ]
        for status, code, message, path, cls in table:
            with self.subTest(message=message):
                self.fake.on("POST", "/v3/certificates", error(status, code, message, path=path))
                with self.assertRaises(cls) as caught:
                    self.client.certificates.add(b"pfx")
                self.assertIs(type(caught.exception), cls)
                self.assertEqual(caught.exception.code, code)
                self.assertEqual(caught.exception.message, message)
                self.assertEqual(caught.exception.path, path)
                self.assertEqual(caught.exception.status, status)

    def test_missing_and_wrong_password_are_validation_errors_at_path_password(self) -> None:
        for message in ("file 1 is encrypted: a password is required", "wrong password for file 1"):
            self.fake.on("POST", "/v3/certificates", error(400, "invalid", message, path="password"))
            with self.assertRaises(nca.ValidationError) as caught:
                self.client.certificates.add(b"pfx", password="whatever")
            self.assertEqual(caught.exception.path, "password")
            self.assertFalse(hasattr(nca, "InvalidError"))

    def test_a_refused_removal_is_a_conflict_and_a_missing_certificate_is_not_found(self) -> None:
        self.fake.on("DELETE", f"/v3/certificates/{ID}", error(409, "conflict", "routes depend on certificate", path="routes"))
        with self.assertRaises(nca.ConflictError) as caught:
            self.client.certificates.remove(ID)
        self.assertEqual((caught.exception.status, caught.exception.path), (409, "routes"))
        self.fake.on("GET", f"/v3/certificates/{ID}", error(404, "not_found", "no certificate"))
        with self.assertRaises(nca.NotFoundError):
            self.client.certificates.get(ID)

    def test_the_wrong_credential_kinds_are_forbidden_or_unauthenticated(self) -> None:
        self.fake.on("POST", "/v3/certificates", error(403, "forbidden", "this key may not add certificates"))
        with self.assertRaises(nca.ForbiddenError):
            self.client.certificates.add(b"x")
        self.fake.on("GET", "/v3/certificates", error(401, "unauthenticated", "bad key"))
        with self.assertRaises(nca.AuthenticationError):
            self.client.certificates.list()

    def test_the_password_is_redacted_from_errors_even_when_the_daemon_echoes_it(self) -> None:
        self.fake.on("POST", "/v3/certificates", error(400, "invalid", f"wrong password {PASSWORD} for file 1", path="password"))
        with self.assertRaises(nca.ValidationError) as caught:
            self.client.certificates.add(b"pfx", password=PASSWORD)
        self.assertEqual(leaks(exception_text(caught.exception), [PASSWORD]), [])

    def test_the_password_is_absent_from_a_transport_failure_and_from_logs(self) -> None:
        self.fake.on("POST", "/v3/certificates", error(503, "unavailable", f"no leader for {PASSWORD}"))
        with self.assertLogs("", level=logging.DEBUG) as logs:
            logging.getLogger("nabedra_container_apps").debug("probe")
            with self.assertRaises(nca.ContainerAppsError) as caught:
                self.client.certificates.add(b"pfx", password=PASSWORD)
        self.assertEqual(leaks(exception_text(caught.exception), [PASSWORD]), [])
        self.assertEqual(leaks("\n".join(logs.output), [PASSWORD]), [])

    def test_the_file_contents_are_not_in_a_validation_error(self) -> None:
        with self.assertRaises(nca.ValidationError) as caught:
            self.client.certificates.add(KEY_MARK.encode() * 20000)
        self.assertEqual(leaks(exception_text(caught.exception), [KEY_MARK]), [])


if __name__ == "__main__":  # pragma: no cover
    import unittest

    unittest.main()
