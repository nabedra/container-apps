"""1.2.3 usage webhook, usage routes and quotas of the Python SDK, checked against ``CONTRACT.md``.

Self-contained: the file starts its own small HTTPS server (standard library only, with the throwaway
certificate authority of ``support.pki`` and a key built by ``support.keys``) and does not use the shared
fake cluster. Nothing here is a real secret: every secret is an obvious dummy.

What is checked:

- ``UsageWebhook`` serialises to the declaration body of the contract, with its defaults, refuses
  ``every`` outside 10 s to 1 h, and is sent as ``{"kind": "usage_webhook", "spec": {...}}``.
- ``webhook.verify_usage`` accepts a body signed as ``X-NCA-Signature: t=<ms>,v1=<hex HMAC-SHA256(secret,
  "<t>.<body>")>`` and returns a ``UsageBatch`` carrying every field of the contract; it refuses a wrong
  secret, a changed body, malformed headers and a stale or future timestamp.
- ``cluster.usage.get/test/remove`` and ``cluster.quotas.set/get/list/remove`` send the method, path and body
  of the contract and parse the answers into ``UsageStatus``, ``CheckResult`` and ``Quota``.
- ``PriceSheet``, ``Price``, ``cluster.prices``, ``usage.costs`` and ``usage.query`` are gone.
"""

from __future__ import annotations

import support  # noqa: F401  (makes the package importable and must come first)

import copy
import dataclasses
import hashlib
import hmac
import importlib
import json
import ssl
import threading
import time
import unittest
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import nabedra_container_apps as nca
from nabedra_container_apps import webhook
from support.keys import CLUSTER_ID, make_key
from support.pki import pki

SECRET = "test-only-dummy-signing-key"
OTHER_SECRET = "test-only-another-dummy-key"
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

HELD_WIRE = {"pods": 3, "reserved_cpu": 1.5, "max_cpu": 6.0, "reserved_memory": 1610612736,
             "max_memory": 3221225472, "disk": 0}
ZERO_HELD_WIRE = {"pods": 0, "reserved_cpu": 0, "max_cpu": 0, "reserved_memory": 0, "max_memory": 0, "disk": 0}


def at(ms: int) -> datetime:
    return EPOCH + timedelta(milliseconds=ms)


def now_ms() -> int:
    return time.time_ns() // 1_000_000


# ── signing, as the contract states it ──────────────────────────────────────────────────────


def v1(secret: str, timestamp: int | str, body: bytes) -> str:
    return hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()


def signed(body: bytes, *, secret: str = SECRET, t: int | None = None) -> dict[str, str]:
    stamp = now_ms() if t is None else t
    return {"Content-Type": "application/json", "X-NCA-Signature": f"t={stamp},v1={v1(secret, stamp, body)}"}


def encode(doc: Any) -> bytes:
    return json.dumps(doc, separators=(",", ":")).encode()


# ── the contract's batches ──────────────────────────────────────────────────────────────────

BATCH_ID = f"{CLUSTER_ID}.1.1842"

APP_RECORD: dict[str, Any] = {
    "id": f"{BATCH_ID}.0", "kind": "app", "resource_id": "api",
    "labels": {"account": "acct_42", "env": "prod"}, "machine_labels": {"capacity_type": "spot"},
    "start": 1797760800000, "end": 1797760860000,
    "usage": {"pod_ms": 180000, "cpu_reserved_core_ms": 90000, "cpu_used_core_ms": 41250,
              "memory_reserved_mib_ms": 92160000, "memory_used_mib_ms": 61440000,
              "ingress_bytes": 1048576, "egress_bytes": 52428800},
    "held": dict(HELD_WIRE),
}
# The remaining usage keys of the contract, spread over the four kinds so that every key is present once.
JOB_RECORD: dict[str, Any] = {
    "id": f"{BATCH_ID}.1", "kind": "job", "resource_id": "nightly-report",
    "labels": {"account": "acct_42"}, "machine_labels": {},
    "start": 1797760800000, "end": 1797760920000,
    "usage": {"pod_ms": 1, "cpu_reserved_core_ms": 2, "cpu_used_core_ms": 3, "cpu_burst_core_ms": 4,
              "memory_reserved_mib_ms": 5, "memory_used_mib_ms": 6, "memory_burst_mib_ms": 7,
              "ingress_bytes": 8, "egress_bytes": 9, "private_bytes": 10},
    "held": {"pods": 1, "reserved_cpu": 0.25, "max_cpu": 0.5, "reserved_memory": 268435456,
             "max_memory": 536870912, "disk": 0},
}
VOLUME_RECORD: dict[str, Any] = {
    "id": f"{BATCH_ID}.2", "kind": "volume", "resource_id": "vol-7f3a",
    "labels": {"account": "acct_42"}, "machine_labels": {},
    "start": 1797760800000, "end": 1797760860000,
    "usage": {"disk_mib_ms": 614400000},
    "held": {"pods": 0, "reserved_cpu": 0, "max_cpu": 0, "reserved_memory": 0, "max_memory": 0, "disk": 10737418240},
}
MACHINE_RECORD: dict[str, Any] = {
    "id": f"{BATCH_ID}.3", "kind": "machine", "resource_id": "m-0a1b2c3d",
    "labels": {}, "machine_labels": {"capacity_type": "spot", "zone": "eu-west-1a"},
    "start": 1797760800000, "end": 1797760860000,
    "usage": {"cpu_capacity_core_ms": 480000, "memory_capacity_mib_ms": 983040000},
    "held": dict(ZERO_HELD_WIRE),
}
ALL_USAGE_KEYS = {
    "pod_ms", "cpu_reserved_core_ms", "cpu_used_core_ms", "cpu_burst_core_ms", "memory_reserved_mib_ms",
    "memory_used_mib_ms", "memory_burst_mib_ms", "ingress_bytes", "egress_bytes", "private_bytes",
    "disk_mib_ms", "cpu_capacity_core_ms", "memory_capacity_mib_ms",
}


def full_batch() -> dict[str, Any]:
    return copy.deepcopy({"id": BATCH_ID, "cluster_id": CLUSTER_ID, "split": "acct_42",
                          "records": [APP_RECORD, JOB_RECORD, VOLUME_RECORD, MACHINE_RECORD]})


def sparse_batch() -> dict[str, Any]:
    """Zero values are omitted on the wire: a record with only a few usage keys, and a null split."""
    return {"id": f"{CLUSTER_ID}.2.7", "cluster_id": CLUSTER_ID, "split": None, "records": [
        {"id": f"{CLUSTER_ID}.2.7.0", "kind": "app", "resource_id": "web", "labels": {}, "machine_labels": {},
         "start": 1797760860000, "end": 1797761040000, "usage": {"pod_ms": 1000},
         "held": dict(ZERO_HELD_WIRE)},
        {"id": f"{CLUSTER_ID}.2.7.1", "kind": "app", "resource_id": "worker", "labels": {"env": "dev"},
         "machine_labels": {}, "start": 1797760860000, "end": 1797761040000,
         "usage": {"egress_bytes": 5, "private_bytes": 9}, "held": dict(HELD_WIRE)},
    ]}


# ── a small HTTPS server of this file ───────────────────────────────────────────────────────


@dataclass
class Seen:
    method: str
    target: str
    segments: tuple[str, ...]
    query: dict[str, list[str]]
    headers: dict[str, str]
    body: bytes

    def json(self) -> Any:
        return json.loads(self.body)


Answer = Any  # a JSON value (200), a (status, JSON value) pair, or a callable taking ``Seen``


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # silence the access log
        return

    def _serve(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        parts = urlsplit(self.path)
        seen = Seen(
            self.command, self.path, tuple(unquote(s) for s in parts.path.split("/")[1:]),
            parse_qs(parts.query), {k.lower(): v for k, v in self.headers.items()}, body,
        )
        owner: Server = self.server.owner  # type: ignore[attr-defined]
        status, payload = owner.answer(seen)
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_PUT = do_DELETE = _serve


class Server:
    """HTTPS on a random loopback port. ``on(method, "/v3/x/y", answer)`` scripts a route; routes are
    compared segment by segment after percent-decoding, so ``*`` and ``%2A`` are the same segment."""

    def __init__(self) -> None:
        self.seen: list[Seen] = []
        self._routes: dict[tuple[str, tuple[str, ...]], Answer] = {}
        self._lock = threading.Lock()
        self._http = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._http.daemon_threads = True
        self._http.owner = self  # type: ignore[attr-defined]
        leaf = pki().leaves["good"]
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(leaf.cert_path, leaf.key_path)
        self._http.socket = ctx.wrap_socket(self._http.socket, server_side=True)
        self.port: int = self._http.server_address[1]
        self.key = make_key(pki().ca1.pem, cluster_id=CLUSTER_ID)
        self._thread = threading.Thread(target=self._http.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self._thread.start()

    def on(self, method: str, path: str, answer: Answer) -> None:
        segments = tuple(unquote(s) for s in path.split("/")[1:])
        self._routes[(method, segments)] = answer

    def on_segments(self, method: str, segments: tuple[str, ...], answer: Answer) -> None:
        """Like ``on`` for a path whose decoded segments hold ``/``, ``?`` or ``#``."""
        self._routes[(method, segments)] = answer

    def answer(self, seen: Seen) -> tuple[int, Any]:
        with self._lock:
            self.seen.append(seen)
        if seen.method == "GET" and seen.segments == ("v3", "info"):
            return 200, {"api_version": 3, "cluster_id": CLUSTER_ID, "cluster_name": "test",
                         "daemon_version": "1.2.3", "machine_id": "00000000000000a1", "scope": "admin"}
        if not seen.headers.get("authorization", "").startswith("Bearer "):
            return 401, {"error": {"code": "unauthenticated", "message": "no bearer token"}}
        route = self._routes.get((seen.method, seen.segments))
        if route is None:
            return 404, {"error": {"code": "not_found", "message": f"no route {seen.method} {seen.target}"}}
        if callable(route):
            route = route(seen)
        if isinstance(route, tuple):
            return route
        return 200, route

    def calls(self) -> list[Seen]:
        """The requests other than the handshake."""
        with self._lock:
            return [s for s in self.seen if s.segments != ("v3", "info")]

    def close(self) -> None:
        self._http.shutdown()
        self._http.server_close()
        self._thread.join(5)


def not_found(message: str = "no usage webhook is deployed") -> tuple[int, Any]:
    return 404, {"error": {"code": "not_found", "message": message}}


class ServerCase(unittest.TestCase):
    def setUp(self) -> None:
        self.server = Server()
        self.addCleanup(self.server.close)
        self.cluster = nca.Cluster(f"https://127.0.0.1:{self.server.port}", api_key=self.server.key.text, timeout="10s")
        self.addCleanup(self.cluster.close)

    def only_call(self) -> Seen:
        calls = self.server.calls()
        self.assertEqual(len(calls), 1, [(c.method, c.target) for c in calls])
        return calls[0]


# ── UsageWebhook ────────────────────────────────────────────────────────────────────────────

URL = "https://billing.example.com/nca/usage"


def declaration(**kw: Any) -> nca.UsageWebhook:
    return nca.UsageWebhook(**{"url": URL, "secret": nca.Secret("usage-signing-key"), **kw})


class UsageWebhookDeclarationTests(unittest.TestCase):
    def test_full_declaration_serialises_to_the_contract_body(self) -> None:
        spec = declaration(every="60s", split_by="account")
        self.assertEqual(
            spec.to_dict(),
            {"url": URL, "secret": {"secret": "usage-signing-key"}, "every": 60000, "split_by": "account"},
        )

    def test_defaults_are_every_60_seconds_and_no_split(self) -> None:
        spec = declaration()
        self.assertEqual(
            spec.to_dict(),
            {"url": URL, "secret": {"secret": "usage-signing-key"}, "every": 60000, "split_by": None},
        )
        self.assertIsNone(spec.split_by)
        self.assertEqual(spec.every, "1m")
        self.assertEqual(spec.to_dict()["every"], declaration(every="60s").to_dict()["every"])

    def test_every_takes_a_duration_in_any_form_and_sends_milliseconds(self) -> None:
        for every, ms in (("90s", 90000), ("2m", 120000), ("1h", 3600000), ("10s", 10000), ("10000ms", 10000),
                          (timedelta(minutes=5), 300000), (45, 45000), (45.5, 45500)):
            with self.subTest(every=every):
                self.assertEqual(declaration(every=every).to_dict()["every"], ms)

    def test_every_outside_10s_to_1h_is_refused(self) -> None:
        for every in ("9s", "9999ms", "1ms", "0s", "3601s", "3600001ms", "2h", "1d", timedelta(seconds=9), 3601, 9.9):
            with self.subTest(every=every):
                with self.assertRaises(nca.ValidationError) as caught:
                    declaration(every=every)
                self.assertEqual(caught.exception.path, "every")

    def test_every_that_is_not_a_duration_is_refused(self) -> None:
        for every in ("soon", "", "-1m", "1.5m", None, True, [60], {"s": 60}):
            with self.subTest(every=every):
                with self.assertRaises(nca.ValidationError):
                    declaration(every=every)

    def test_url_must_be_https_and_secret_a_secret_reference(self) -> None:
        for url in ("http://billing.example.com/nca/usage", "ftp://billing.example.com/", "billing.example.com", "", None):
            with self.subTest(url=url):
                with self.assertRaises(nca.ValidationError):
                    declaration(url=url)
        for secret in ("usage-signing-key", {"secret": "usage-signing-key"}, None, 1):
            with self.subTest(secret=secret):
                with self.assertRaises(nca.ValidationError):
                    declaration(secret=secret)
        with self.assertRaises(TypeError):
            nca.UsageWebhook(URL, nca.Secret("usage-signing-key"))  # type: ignore[misc]  # keyword-only
        with self.assertRaises(TypeError):
            nca.UsageWebhook(url=URL)  # type: ignore[call-arg]  # the secret is required

    def test_split_by_is_a_label_key_or_none(self) -> None:
        self.assertEqual(declaration(split_by="account").to_dict()["split_by"], "account")
        self.assertIsNone(declaration(split_by=None).to_dict()["split_by"])
        for key in ("", "Bad Key", "a" * 200, 5, ["account"]):
            with self.subTest(split_by=key):
                with self.assertRaises(nca.ValidationError):
                    declaration(split_by=key)

    def test_the_declaration_is_frozen(self) -> None:
        spec = declaration()
        with self.assertRaises(AttributeError):
            spec.every = "2m"  # type: ignore[misc]

    def test_a_declaration_read_back_from_its_wire_form_equals_it(self) -> None:
        wire = {"resources": [{"kind": "usage_webhook", "spec": declaration(every="5m", split_by="account").to_dict()}]}
        [back] = nca.Cluster.resources_from_dict(wire)
        self.assertEqual(back, declaration(every="5m", split_by="account"))
        minimal = {"resources": [{"kind": "usage_webhook", "spec": {"url": URL, "secret": {"secret": "usage-signing-key"}}}]}
        [defaults] = nca.Cluster.resources_from_dict(minimal)
        self.assertEqual(defaults.to_dict()["every"], 60000)
        self.assertIsNone(defaults.to_dict()["split_by"])

    def test_the_repr_names_the_class_and_never_a_secret_value(self) -> None:
        text = repr(declaration(split_by="account"))
        self.assertTrue(text.startswith("UsageWebhook("), text)
        self.assertIn("usage-signing-key", text)  # the secret's name, which is not the secret


class UsageWebhookDeployTests(ServerCase):
    def deployed(self, *resources: Any) -> Seen:
        self.server.on("POST", "/v3/deploy", {"id": "d-1", "kind": "usage_webhook", "resource_id": "usage_webhook",
                                              "app_id": None, "revision": 9, "action": "created", "changes": []})
        receipt = self.cluster.deploy(*resources)
        self.assertEqual(receipt.revision, 9)
        return self.only_call()

    def test_deploy_sends_one_usage_webhook_entry_with_the_contract_spec(self) -> None:
        seen = self.deployed(declaration(every="60s", split_by="account"))
        self.assertEqual((seen.method, seen.segments), ("POST", ("v3", "deploy")))
        self.assertEqual(seen.json()["resources"], [{
            "kind": "usage_webhook",
            "spec": {"url": URL, "secret": {"secret": "usage-signing-key"}, "every": 60000, "split_by": "account"},
        }])

    def test_deploy_with_the_defaults_sends_every_60000_and_split_by_null(self) -> None:
        seen = self.deployed(declaration())
        [entry] = seen.json()["resources"]
        self.assertEqual(entry["kind"], "usage_webhook")
        self.assertEqual(entry["spec"]["every"], 60000)
        self.assertIn("split_by", entry["spec"])
        self.assertIsNone(entry["spec"]["split_by"])

    def test_deploy_beside_another_singleton_keeps_both_entries(self) -> None:
        seen = self.deployed(declaration(), nca.MachineScale(min=0, max=3))
        self.assertEqual([e["kind"] for e in seen.json()["resources"]], ["usage_webhook", "machine_scale"])

    def test_two_usage_webhooks_in_one_deploy_are_refused_before_any_request(self) -> None:
        with self.assertRaises(nca.ValidationError):
            self.cluster.deploy(declaration(), declaration(url="https://other.example.com/usage"))
        self.assertEqual(self.server.calls(), [])


# ── webhook.verify_usage ────────────────────────────────────────────────────────────────────


class VerifyUsageTests(unittest.TestCase):
    def check_record(self, got: nca.UsageRecord, wire: Mapping[str, Any]) -> None:
        self.assertIsInstance(got, nca.UsageRecord)
        self.assertEqual(got.id, wire["id"])
        self.assertEqual(got.kind, wire["kind"])
        self.assertEqual(got.resource_id, wire["resource_id"])
        self.assertEqual(dict(got.labels), wire["labels"])
        self.assertEqual(dict(got.machine_labels), wire["machine_labels"])
        self.assertEqual(got.start, at(wire["start"]))
        self.assertEqual(got.end, at(wire["end"]))
        for stamp in (got.start, got.end):
            self.assertIs(type(stamp), datetime)
            self.assertIsNotNone(stamp.tzinfo)
            self.assertEqual(stamp.utcoffset(), timedelta(0))
        self.assertEqual(dict(got.usage), wire["usage"])
        for value in got.usage.values():
            self.assertIs(type(value), int)
        self.assertIsInstance(got.held, nca.Held)
        held = wire["held"]
        self.assertEqual(
            (got.held.pods, got.held.reserved_cpu, got.held.max_cpu, got.held.reserved_memory,
             got.held.max_memory, got.held.disk),
            (held["pods"], held["reserved_cpu"], held["max_cpu"], held["reserved_memory"],
             held["max_memory"], held["disk"]),
        )
        self.assertIs(type(got.held.pods), int)
        for name in ("reserved_memory", "max_memory", "disk"):
            self.assertIs(type(getattr(got.held, name)), int, name)
        for name in ("reserved_cpu", "max_cpu"):
            self.assertIsInstance(getattr(got.held, name), (int, float), name)

    def test_a_batch_with_every_usage_key_returns_every_field_of_the_contract(self) -> None:
        wire = full_batch()
        self.assertEqual(
            {k for r in wire["records"] for k in r["usage"]}, ALL_USAGE_KEYS, "control: the fixture holds every key"
        )
        body = encode(wire)
        got = webhook.verify_usage(body, signed(body), secret=SECRET)
        self.assertIsInstance(got, nca.UsageBatch)
        self.assertEqual((got.id, got.cluster_id, got.split), (BATCH_ID, CLUSTER_ID, "acct_42"))
        self.assertIs(type(got.records), tuple)
        self.assertEqual(len(got.records), 4)
        for record, record_wire in zip(got.records, wire["records"]):
            self.check_record(record, record_wire)
        self.assertEqual([r.kind for r in got.records], ["app", "job", "volume", "machine"])
        self.assertEqual({k for r in got.records for k in r.usage}, ALL_USAGE_KEYS)
        self.assertEqual(got.records[3].labels, {})

    def test_the_contract_example_record_round_trips_field_by_field(self) -> None:
        body = encode({"id": BATCH_ID, "cluster_id": CLUSTER_ID, "split": "acct_42", "records": [APP_RECORD]})
        [record] = webhook.verify_usage(body, signed(body), secret=SECRET).records
        self.assertEqual(record.id, "3f0c7a52-0d7e-4c1f-9b59-6a3c1a1e9d10.1.1842.0")
        self.assertEqual(record.start, datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc))
        self.assertEqual(record.end - record.start, timedelta(seconds=60))
        self.assertEqual(record.usage["egress_bytes"], 52428800)
        self.assertEqual(record.held.max_memory, 3221225472)
        self.assertEqual(record.held.reserved_cpu, 1.5)

    def test_a_batch_with_only_a_few_usage_keys_carries_exactly_those_keys(self) -> None:
        wire = sparse_batch()
        body = encode(wire)
        got = webhook.verify_usage(body, signed(body), secret=SECRET)
        self.assertIsNone(got.split)
        self.assertEqual(got.id, f"{CLUSTER_ID}.2.7")
        self.assertEqual([dict(r.usage) for r in got.records], [{"pod_ms": 1000}, {"egress_bytes": 5, "private_bytes": 9}])
        for record, record_wire in zip(got.records, wire["records"]):
            self.check_record(record, record_wire)
        self.assertEqual(got.records[0].labels, {})
        self.assertEqual(got.records[0].held.pods, 0)
        self.assertEqual(got.records[0].held.disk, 0)
        self.assertNotIn("cpu_used_core_ms", got.records[0].usage, "a zero value is absent, not filled in")

    def test_a_test_delivery_has_no_records_and_no_split(self) -> None:
        wire = {"id": f"{CLUSTER_ID}.test.{now_ms()}", "cluster_id": CLUSTER_ID, "split": None, "records": []}
        body = encode(wire)
        got = webhook.verify_usage(body, signed(body), secret=SECRET)
        self.assertEqual((got.id, got.split, got.records), (wire["id"], None, ()))

    def test_keys_the_sdk_does_not_know_are_ignored_not_refused(self) -> None:
        wire = copy.deepcopy(full_batch())
        wire["future_field"] = {"x": 1}
        wire["records"][0]["usage"]["gpu_reserved_ms"] = 77
        wire["records"][0]["future_record_field"] = "x"
        body = encode(wire)
        got = webhook.verify_usage(body, signed(body), secret=SECRET)
        self.assertEqual(got.records[0].usage["pod_ms"], 180000)
        self.assertEqual(got.records[0].usage["egress_bytes"], 52428800)

    def test_the_body_may_be_text_and_the_header_name_any_case(self) -> None:
        body = encode(full_batch())
        by_text = webhook.verify_usage(body.decode(), signed(body), secret=SECRET)
        self.assertEqual(by_text.id, BATCH_ID)
        lower = {k.lower(): v for k, v in signed(body).items()}
        self.assertEqual(webhook.verify_usage(bytearray(body), lower, secret=SECRET).id, BATCH_ID)

    def test_a_signature_made_for_any_one_of_several_v1_values_is_enough(self) -> None:
        body = encode(full_batch())
        t = now_ms()
        header = {"X-NCA-Signature": f"t={t},v1={v1(OTHER_SECRET, t, body)},v1={v1(SECRET, t, body)}"}
        self.assertEqual(webhook.verify_usage(body, header, secret=SECRET).id, BATCH_ID)

    # ── refusals ──

    def refuses(self, body: bytes, headers: Mapping[str, str], *, secret: str = SECRET, **kw: Any) -> nca.AuthenticationError:
        with self.assertRaises(nca.AuthenticationError) as caught:
            webhook.verify_usage(body, headers, secret=secret, **kw)
        text = str(caught.exception) + repr(caught.exception)
        self.assertNotIn(secret, text)
        self.assertNotIn(SECRET, text)
        return caught.exception

    def test_a_wrong_secret_is_refused(self) -> None:
        body = encode(full_batch())
        self.refuses(body, signed(body, secret=OTHER_SECRET))
        self.refuses(body, signed(body), secret=OTHER_SECRET)
        self.refuses(body, signed(body), secret=SECRET + "x")

    def test_a_changed_body_is_refused(self) -> None:
        wire = full_batch()
        body = encode(wire)
        headers = signed(body)
        self.assertEqual(webhook.verify_usage(body, headers, secret=SECRET).id, BATCH_ID, "control: the original passes")
        wire["records"][0]["usage"]["egress_bytes"] += 1
        self.refuses(encode(wire), headers)
        self.refuses(body + b" ", headers)
        self.refuses(body.replace(b"acct_42", b"acct_43", 1), headers)
        self.refuses(b"", headers)

    def test_a_signature_over_the_body_alone_or_another_timestamp_is_refused(self) -> None:
        body = encode(full_batch())
        t = now_ms()
        plain = hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
        self.refuses(body, {"X-NCA-Signature": f"t={t},v1={plain}"})
        good = v1(SECRET, t, body)
        self.refuses(body, {"X-NCA-Signature": f"t={t + 1},v1={good}"})
        other_digit = "1" if good[-1] == "0" else "0"
        self.refuses(body, {"X-NCA-Signature": f"t={t},v1={good.upper()[:-1]}{other_digit}"})

    def test_malformed_signature_headers_are_refused(self) -> None:
        body = encode(full_batch())
        t = now_ms()
        good = v1(SECRET, t, body)
        cases = {
            "no header": {},
            "unrelated header only": {"Content-Type": "application/json"},
            "empty": {"X-NCA-Signature": ""},
            "garbage": {"X-NCA-Signature": "garbage"},
            "no timestamp": {"X-NCA-Signature": f"v1={good}"},
            "no v1": {"X-NCA-Signature": f"t={t}"},
            "timestamp not a number": {"X-NCA-Signature": f"t=abc,v1={good}"},
            "negative timestamp": {"X-NCA-Signature": f"t=-5,v1={good}"},
            "two timestamps": {"X-NCA-Signature": f"t={t},t={t},v1={good}"},
            "short hex": {"X-NCA-Signature": f"t={t},v1={good[:62]}"},
            "not hex": {"X-NCA-Signature": f"t={t},v1={'z' * 64}"},
            "wrong scheme": {"X-NCA-Signature": f"t={t},v2={good}"},
            "no equals sign": {"X-NCA-Signature": f"t{t},v1{good}"},
        }
        for name, headers in cases.items():
            with self.subTest(name):
                self.refuses(body, headers)

    def test_a_stale_or_future_timestamp_is_refused_with_the_default_five_minutes(self) -> None:
        body = encode(full_batch())
        now = now_ms()
        for age_ms in (4 * 60_000, -4 * 60_000, 0):
            with self.subTest(accepted_age_ms=age_ms):
                got = webhook.verify_usage(body, signed(body, t=now - age_ms), secret=SECRET)
                self.assertEqual(got.id, BATCH_ID)
        for age_ms in (6 * 60_000, -6 * 60_000, 24 * 3600_000):
            with self.subTest(refused_age_ms=age_ms):
                error = self.refuses(body, signed(body, t=now - age_ms))
                self.assertIn("skew", str(error))

    def test_max_skew_widens_and_narrows_the_window(self) -> None:
        body = encode(full_batch())
        now = now_ms()
        ten_minutes = signed(body, t=now - 10 * 60_000)
        self.refuses(body, ten_minutes)
        self.assertEqual(webhook.verify_usage(body, ten_minutes, secret=SECRET, max_skew="1h").id, BATCH_ID)
        self.assertEqual(webhook.verify_usage(body, ten_minutes, secret=SECRET, max_skew=3600).id, BATCH_ID)
        self.refuses(body, signed(body, t=now - 30_000), max_skew="1s")

    def test_a_validly_signed_body_that_is_not_a_usage_batch_is_a_validation_error(self) -> None:
        for name, doc in {
            "an object of another shape": {"kind": "nothing"},
            "a json list": [1, 2],
            "a webhook event": {"id": 1, "type": "app.ready", "time": 1797760800000, "data": {}},
            "records of the wrong type": {"id": "x", "cluster_id": "y", "split": None, "records": "none"},
            "a record without held": {"id": "x", "cluster_id": "y", "split": None, "records": [
                {k: v for k, v in APP_RECORD.items() if k != "held"}]},
            "usage with a text value": {"id": "x", "cluster_id": "y", "split": None, "records": [
                dict(APP_RECORD, usage={"pod_ms": "many"})]},
        }.items():
            with self.subTest(name):
                body = encode(doc)
                with self.assertRaises(nca.ValidationError):
                    webhook.verify_usage(body, signed(body), secret=SECRET)
        body = b"this is not json"
        with self.assertRaises(nca.ValidationError):
            webhook.verify_usage(body, signed(body), secret=SECRET)

    def test_the_signature_is_checked_before_the_body_is_read(self) -> None:
        body = b"this is not json"
        self.refuses(body, signed(body, secret=OTHER_SECRET))

    def test_bad_arguments_are_validation_errors(self) -> None:
        body = encode(full_batch())
        headers = signed(body)
        for secret in ("", None, b"bytes", 5):
            with self.subTest(secret=secret):
                with self.assertRaises(nca.ValidationError):
                    webhook.verify_usage(body, headers, secret=secret)  # type: ignore[arg-type]
        with self.assertRaises(nca.ValidationError):
            webhook.verify_usage(12345, headers, secret=SECRET)  # type: ignore[arg-type]
        with self.assertRaises(nca.ValidationError):
            webhook.verify_usage(body, headers, secret=SECRET, max_skew="soon")
        with self.assertRaises(nca.ValidationError):
            webhook.verify_usage(body, ["not", "a", "mapping"], secret=SECRET)  # type: ignore[arg-type]

    def test_verify_usage_is_public_and_the_event_verifier_is_still_there(self) -> None:
        self.assertIn("verify_usage", webhook.__all__)
        self.assertIn("verify", webhook.__all__)
        self.assertTrue(callable(webhook.verify_usage))
        for name in ("UsageBatch", "UsageRecord", "Held", "UsageStatus", "Quota", "UsageWebhook"):
            self.assertIn(name, nca.__all__)
            self.assertTrue(hasattr(nca, name), name)


# ── cluster.usage ───────────────────────────────────────────────────────────────────────────

STATUS_WIRE: dict[str, Any] = {
    "url": URL, "secret": {"secret": "usage-signing-key"}, "every": 60000, "split_by": "account",
    "undelivered": 2, "oldest_undelivered": 1797760800000, "last_error": "503 Service Unavailable", "version": 4,
}


class UsageRouteTests(ServerCase):
    def test_get_sends_get_usage_webhook_and_returns_a_usage_status(self) -> None:
        self.server.on("GET", "/v3/usage-webhook", STATUS_WIRE)
        got = self.cluster.usage.get()
        seen = self.only_call()
        self.assertEqual((seen.method, seen.segments, seen.body), ("GET", ("v3", "usage-webhook"), b""))
        self.assertTrue(seen.headers["authorization"].startswith("Bearer "))
        self.assertIsInstance(got, nca.UsageStatus)
        self.assertEqual(got.url, URL)
        self.assertEqual(got.secret, nca.Secret("usage-signing-key"))
        self.assertIsInstance(got.every, str)
        self.assertEqual(got.every, declaration(every="60s").every)
        self.assertEqual(declaration(every=got.every).to_dict()["every"], 60000)
        self.assertEqual(got.split_by, "account")
        self.assertEqual(got.undelivered, 2)
        self.assertEqual(got.oldest_undelivered, at(1797760800000))
        self.assertIsNotNone(got.oldest_undelivered and got.oldest_undelivered.tzinfo)
        self.assertEqual(got.last_error, "503 Service Unavailable")
        self.assertEqual(got.version, 4)

    def test_get_with_nothing_waiting_has_null_fields(self) -> None:
        self.server.on("GET", "/v3/usage-webhook", dict(
            STATUS_WIRE, split_by=None, undelivered=0, oldest_undelivered=None, last_error=None, version=1, every=300000))
        got = self.cluster.usage.get()
        self.assertEqual((got.split_by, got.undelivered, got.oldest_undelivered, got.last_error, got.version),
                         (None, 0, None, None, 1))
        self.assertEqual(declaration(every=got.every).to_dict()["every"], 300000)

    def test_get_without_a_deployed_webhook_is_not_found(self) -> None:
        self.server.on("GET", "/v3/usage-webhook", not_found())
        with self.assertRaises(nca.NotFoundError):
            self.cluster.usage.get()

    def test_get_of_a_malformed_answer_is_not_a_status(self) -> None:
        for name, wire in {
            "undelivered missing": {k: v for k, v in STATUS_WIRE.items() if k != "undelivered"},
            "undelivered is text": dict(STATUS_WIRE, undelivered="2"),
            "url missing": {k: v for k, v in STATUS_WIRE.items() if k != "url"},
            "secret is a bare string": dict(STATUS_WIRE, secret="usage-signing-key"),
        }.items():
            with self.subTest(name):
                self.server.on("GET", "/v3/usage-webhook", wire)
                with self.assertRaises(nca.ContainerAppsError):
                    self.cluster.usage.get()

    def test_test_posts_to_the_test_route_and_returns_a_check_result(self) -> None:
        self.server.on("POST", "/v3/usage-webhook:test", {"ok": True, "message": None})
        got = self.cluster.usage.test()
        seen = self.only_call()
        self.assertEqual((seen.method, seen.segments), ("POST", ("v3", "usage-webhook:test")))
        self.assertIn(seen.body, (b"", b"{}"))
        self.assertIsInstance(got, nca.CheckResult)
        self.assertEqual((got.ok, got.message), (True, None))

    def test_test_reports_a_failed_delivery_without_raising(self) -> None:
        self.server.on("POST", "/v3/usage-webhook:test", {"ok": False, "message": "503 Service Unavailable"})
        got = self.cluster.usage.test()
        self.assertEqual((got.ok, got.message), (False, "503 Service Unavailable"))

    def test_remove_sends_delete_and_returns_none(self) -> None:
        self.server.on("DELETE", "/v3/usage-webhook", {"revision": 9, "removed": True})
        self.assertIsNone(self.cluster.usage.remove())
        seen = self.only_call()
        self.assertEqual((seen.method, seen.segments), ("DELETE", ("v3", "usage-webhook")))
        self.assertNotIn("if-match", seen.headers)

    def test_remove_with_if_version_sends_if_match(self) -> None:
        self.server.on("DELETE", "/v3/usage-webhook", {"revision": 9, "removed": True})
        self.assertIsNone(self.cluster.usage.remove(if_version=4))
        self.assertEqual(self.only_call().headers["if-match"], "4")

    def test_remove_when_nothing_was_deployed_is_still_none(self) -> None:
        self.server.on("DELETE", "/v3/usage-webhook", {"revision": 9, "removed": False})
        self.assertIsNone(self.cluster.usage.remove())

    def test_remove_with_a_stale_version_is_a_conflict(self) -> None:
        self.server.on("DELETE", "/v3/usage-webhook", (409, {"error": {"code": "conflict", "message": "version 5 is current"}}))
        with self.assertRaises(nca.ConflictError):
            self.cluster.usage.remove(if_version=4)

    def test_remove_takes_if_version_by_keyword_only_and_checks_it(self) -> None:
        with self.assertRaises(TypeError):
            self.cluster.usage.remove(4)  # type: ignore[misc]
        for bad in (-1, "4", 1.5, True):
            with self.subTest(if_version=bad):
                with self.assertRaises(nca.ValidationError):
                    self.cluster.usage.remove(if_version=bad)  # type: ignore[arg-type]
        self.assertEqual(self.server.calls(), [])


# ── cluster.quotas ──────────────────────────────────────────────────────────────────────────


def quota_wire(key: str = "account", value: str = "acct_42", **kw: Any) -> dict[str, Any]:
    return {"key": key, "value": value, "cpu_milli": 8000, "memory_bytes": 34359738368, "pods": 50,
            "explicit": True, "held": dict(HELD_WIRE), **kw}


class QuotaRouteTests(ServerCase):
    def test_set_puts_the_three_limits_and_returns_the_quota(self) -> None:
        self.server.on("PUT", "/v3/quotas/account/acct_42", quota_wire())
        got = self.cluster.quotas.set({"account": "acct_42"}, cpu=8, memory="32Gi", pods=50)
        seen = self.only_call()
        self.assertEqual((seen.method, seen.target), ("PUT", "/v3/quotas/account/acct_42"))
        self.assertEqual(seen.json(), {"cpu_milli": 8000, "memory_bytes": 34359738368, "pods": 50})
        self.assertIsInstance(got, nca.Quota)
        self.assertEqual(dict(got.selector), {"account": "acct_42"})
        self.assertEqual((got.cpu, got.memory, got.pods, got.explicit), (8.0, 34359738368, 50, True))
        self.assertIsInstance(got.held, nca.Held)
        self.assertEqual(
            (got.held.pods, got.held.reserved_cpu, got.held.max_cpu, got.held.reserved_memory,
             got.held.max_memory, got.held.disk),
            (3, 1.5, 6.0, 1610612736, 3221225472, 0),
        )

    def test_set_replaces_the_whole_quota_so_an_omitted_limit_is_sent_as_unlimited(self) -> None:
        self.server.on("PUT", "/v3/quotas/account/acct_42", quota_wire(cpu_milli=None, memory_bytes=None, pods=0))
        got = self.cluster.quotas.set({"account": "acct_42"}, pods=0)
        body = self.only_call().json()
        self.assertEqual({name: body.get(name) for name in ("cpu_milli", "memory_bytes", "pods")},
                         {"cpu_milli": None, "memory_bytes": None, "pods": 0})
        self.assertEqual(set(body) - {"cpu_milli", "memory_bytes", "pods"}, set())
        self.assertEqual((got.cpu, got.memory, got.pods), (None, None, 0))

    def test_set_with_no_limit_at_all_sends_all_three_unlimited(self) -> None:
        self.server.on("PUT", "/v3/quotas/account/acct_42", quota_wire(cpu_milli=None, memory_bytes=None, pods=None))
        got = self.cluster.quotas.set({"account": "acct_42"})
        body = self.only_call().json()
        self.assertEqual([body.get(n) for n in ("cpu_milli", "memory_bytes", "pods")], [None, None, None])
        self.assertEqual((got.cpu, got.memory, got.pods), (None, None, None))

    def test_set_converts_cores_to_millicores_and_sizes_to_bytes(self) -> None:
        self.server.on("PUT", "/v3/quotas/account/acct_42", quota_wire())
        for cpu, milli in ((0.5, 500), (2, 2000), (1.25, 1250), (0, 0), (0.001, 1)):
            with self.subTest(cpu=cpu):
                self.cluster.quotas.set({"account": "acct_42"}, cpu=cpu)
                self.assertEqual(self.server.calls()[-1].json()["cpu_milli"], milli)
        for memory, size in (("4Gi", 4 * 2**30), ("512Mi", 512 * 2**20), (1048576, 1048576)):
            with self.subTest(memory=memory):
                self.cluster.quotas.set({"account": "acct_42"}, memory=memory)
                self.assertEqual(self.server.calls()[-1].json()["memory_bytes"], size)

    def test_the_star_value_is_percent_encoded_like_any_segment(self) -> None:
        self.server.on("PUT", "/v3/quotas/account/*", quota_wire(value="*", cpu_milli=2000, memory_bytes=4294967296, pods=4,
                                                                  held=dict(ZERO_HELD_WIRE)))
        got = self.cluster.quotas.set({"account": "*"}, cpu=2, memory="4Gi", pods=4)
        seen = self.only_call()
        self.assertEqual(seen.method, "PUT")
        self.assertEqual(seen.segments, ("v3", "quotas", "account", "*"))
        self.assertNotIn("*", seen.target, "the value is percent-encoded in the path")
        self.assertEqual(dict(got.selector), {"account": "*"})
        self.assertEqual((got.held.pods, got.held.reserved_cpu, got.held.max_memory), (0, 0, 0))

    def test_keys_and_values_with_reserved_characters_are_percent_encoded(self) -> None:
        self.server.on_segments("PUT", ("v3", "quotas", "team.name", "a b/c?d#e"),
                                quota_wire(key="team.name", value="a b/c?d#e"))
        self.cluster.quotas.set({"team.name": "a b/c?d#e"}, pods=1)
        seen = self.only_call()
        self.assertEqual(seen.target, "/v3/quotas/team.name/a%20b%2Fc%3Fd%23e")
        self.assertEqual(seen.query, {})

    def test_set_refuses_what_is_not_exactly_one_pair_before_any_request(self) -> None:
        for selector in ({}, {"account": "a", "env": "b"}, {"account": ""}, {"": "a"}, {"Bad Key": "a"}, "account=acct_42",
                         None, [("account", "a")], {"account": 5}):
            with self.subTest(selector=selector):
                with self.assertRaises(nca.ValidationError):
                    self.cluster.quotas.set(selector, pods=1)  # type: ignore[arg-type]
        self.assertEqual(self.server.calls(), [])

    def test_set_refuses_bad_limits_before_any_request(self) -> None:
        sel = {"account": "acct_42"}
        for kwargs in ({"cpu": -1}, {"cpu": "8"}, {"cpu": float("nan")}, {"cpu": float("inf")}, {"cpu": True},
                       {"memory": "lots"}, {"memory": -1}, {"memory": 1.5}, {"pods": -1}, {"pods": 1.5}, {"pods": "5"},
                       {"pods": True}):
            with self.subTest(**kwargs):
                with self.assertRaises(nca.ValidationError):
                    self.cluster.quotas.set(sel, **kwargs)  # type: ignore[arg-type]
        self.assertEqual(self.server.calls(), [])

    def test_the_limits_are_keyword_only(self) -> None:
        with self.assertRaises(TypeError):
            self.cluster.quotas.set({"account": "acct_42"}, 8)  # type: ignore[misc]

    def test_get_sends_get_and_returns_the_limits_in_force(self) -> None:
        self.server.on("GET", "/v3/quotas/account/acct_42", quota_wire())
        got = self.cluster.quotas.get({"account": "acct_42"})
        seen = self.only_call()
        self.assertEqual((seen.method, seen.target, seen.body), ("GET", "/v3/quotas/account/acct_42", b""))
        self.assertEqual((dict(got.selector), got.cpu, got.memory, got.pods, got.explicit),
                         ({"account": "acct_42"}, 8.0, 34359738368, 50, True))

    def test_get_of_a_value_without_a_quota_of_its_own_says_not_explicit(self) -> None:
        self.server.on("GET", "/v3/quotas/account/acct_99", quota_wire(value="acct_99", cpu_milli=2000, memory_bytes=4294967296,
                                                                       pods=4, explicit=False, held=dict(ZERO_HELD_WIRE)))
        got = self.cluster.quotas.get({"account": "acct_99"})
        self.assertEqual(dict(got.selector), {"account": "acct_99"})
        self.assertEqual((got.cpu, got.memory, got.pods, got.explicit), (2.0, 4294967296, 4, False))

    def test_get_with_no_quota_at_all_has_three_null_limits_and_is_not_explicit(self) -> None:
        self.server.on("GET", "/v3/quotas/account/nobody", quota_wire(value="nobody", cpu_milli=None, memory_bytes=None, pods=None,
                                                                      explicit=False, held=dict(ZERO_HELD_WIRE)))
        got = self.cluster.quotas.get({"account": "nobody"})
        self.assertEqual((got.cpu, got.memory, got.pods, got.explicit), (None, None, None, False))
        self.assertEqual(got.held.pods, 0)

    def test_get_percent_encodes_the_selector_and_refuses_a_bad_one(self) -> None:
        self.server.on("GET", "/v3/quotas/account/*", quota_wire(value="*", held=dict(ZERO_HELD_WIRE)))
        self.cluster.quotas.get({"account": "*"})
        self.assertEqual(self.only_call().segments, ("v3", "quotas", "account", "*"))
        with self.assertRaises(nca.ValidationError):
            self.cluster.quotas.get({"a": "1", "b": "2"})

    def test_get_of_a_malformed_answer_is_not_a_quota(self) -> None:
        for name, wire in {
            "no held": {k: v for k, v in quota_wire().items() if k != "held"},
            "no explicit": {k: v for k, v in quota_wire().items() if k != "explicit"},
            "pods as text": quota_wire(pods="50"),
            "no key": {k: v for k, v in quota_wire().items() if k != "key"},
        }.items():
            with self.subTest(name):
                self.server.on("GET", "/v3/quotas/account/acct_42", wire)
                with self.assertRaises(nca.ContainerAppsError):
                    self.cluster.quotas.get({"account": "acct_42"})

    def test_list_returns_every_quota_following_the_pages(self) -> None:
        first = [quota_wire(), quota_wire(key="account", value="*", cpu_milli=2000, memory_bytes=4294967296, pods=4,
                                          held=dict(ZERO_HELD_WIRE))]
        second = [quota_wire(key="team", value="blue", cpu_milli=None, memory_bytes=None, pods=10, held=dict(ZERO_HELD_WIRE))]

        def page(seen: Seen) -> Any:
            if "page_token" not in seen.query:
                return {"items": first, "next_page_token": "p2"}
            self.assertEqual(seen.query["page_token"], ["p2"])
            return {"items": second}

        self.server.on("GET", "/v3/quotas", page)
        got = self.cluster.quotas.list()
        calls = self.server.calls()
        self.assertEqual([(c.method, c.segments) for c in calls], [("GET", ("v3", "quotas"))] * 2)
        self.assertIs(type(got), list)
        self.assertEqual(len(got), 3)
        for item in got:
            self.assertIsInstance(item, nca.Quota)
        self.assertEqual([dict(q.selector) for q in got],
                         [{"account": "acct_42"}, {"account": "*"}, {"team": "blue"}])
        self.assertEqual([q.pods for q in got], [50, 4, 10])
        self.assertEqual([q.cpu for q in got], [8.0, 2.0, None])
        self.assertEqual(got[1].held, nca.Held(0, 0, 0, 0, 0, 0), "held of a * quota is all zeros")
        self.assertEqual(got[0].held.pods, 3)

    def test_list_of_nothing_is_an_empty_list(self) -> None:
        self.server.on("GET", "/v3/quotas", {"items": []})
        self.assertEqual(self.cluster.quotas.list(), [])

    def test_remove_sends_delete_and_returns_none(self) -> None:
        self.server.on("DELETE", "/v3/quotas/account/acct_42", {"removed": True})
        self.assertIsNone(self.cluster.quotas.remove({"account": "acct_42"}))
        seen = self.only_call()
        self.assertEqual((seen.method, seen.target), ("DELETE", "/v3/quotas/account/acct_42"))

    def test_remove_of_a_missing_quota_is_still_none(self) -> None:
        self.server.on("DELETE", "/v3/quotas/account/acct_42", {"removed": False})
        self.assertIsNone(self.cluster.quotas.remove({"account": "acct_42"}))

    def test_remove_refuses_a_bad_selector_before_any_request(self) -> None:
        for selector in ({}, {"a": "1", "b": "2"}, "account"):
            with self.subTest(selector=selector):
                with self.assertRaises(nca.ValidationError):
                    self.cluster.quotas.remove(selector)  # type: ignore[arg-type]
        self.assertEqual(self.server.calls(), [])

    def test_a_forbidden_billing_or_read_call_is_a_forbidden_error(self) -> None:
        self.server.on("PUT", "/v3/quotas/account/acct_42", (403, {"error": {"code": "forbidden", "message": "scope"}}))
        with self.assertRaises(nca.ForbiddenError):
            self.cluster.quotas.set({"account": "acct_42"}, pods=1)


class QuotaModelTests(unittest.TestCase):
    def test_a_quota_is_a_frozen_value_with_the_contract_fields(self) -> None:
        names = [f.name for f in dataclasses.fields(nca.Quota)]
        self.assertEqual(names, ["selector", "cpu", "memory", "pods", "explicit", "held",
                                 "reserved_cpu", "reserved_memory"])
        self.assertEqual([f.name for f in dataclasses.fields(nca.Held)],
                         ["pods", "reserved_cpu", "max_cpu", "reserved_memory", "max_memory", "disk"])
        self.assertEqual([f.name for f in dataclasses.fields(nca.UsageBatch)], ["id", "cluster_id", "split", "records"])
        self.assertEqual([f.name for f in dataclasses.fields(nca.UsageRecord)],
                         ["id", "kind", "resource_id", "labels", "machine_labels", "start", "end", "usage", "held"])
        self.assertEqual([f.name for f in dataclasses.fields(nca.UsageStatus)],
                         ["url", "secret", "every", "split_by", "undelivered", "oldest_undelivered", "last_error", "version"])
        held = nca.Held(1, 1.0, 2.0, 3, 4, 5)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            held.pods = 2  # type: ignore[misc]


# ── what 1.2.3 removed ──────────────────────────────────────────────────────────────────────


class RemovedSurfaceTests(unittest.TestCase):
    def test_the_removed_names_are_not_importable_from_the_package(self) -> None:
        for name in ("PriceSheet", "Price", "CostRow"):
            with self.subTest(name=name):
                self.assertFalse(hasattr(nca, name))
                self.assertNotIn(name, nca.__all__)
                with self.assertRaises(ImportError):
                    exec(f"from nabedra_container_apps import {name}", {})
        for module in ("nabedra_container_apps.specs", "nabedra_container_apps.status"):
            for name in ("PriceSheet", "Price", "CostRow"):
                with self.subTest(module=module, name=name):
                    self.assertFalse(hasattr(importlib.import_module(module), name))

    def test_the_prices_module_is_gone(self) -> None:
        with self.assertRaises(ModuleNotFoundError):
            importlib.import_module("nabedra_container_apps._prices")

    def test_cluster_has_no_prices_collection(self) -> None:
        endpoint = "https://127.0.0.1:1"
        key = make_key(pki().ca1.pem, cluster_id=CLUSTER_ID).text
        with nca.Cluster(endpoint, api_key=key) as cluster:
            self.assertFalse(hasattr(cluster, "prices"))
            self.assertFalse(hasattr(nca.Cluster, "prices"))
            self.assertFalse(hasattr(cluster.usage, "costs"))
            self.assertFalse(hasattr(cluster.usage, "query"))
            self.assertFalse(hasattr(nca.UsageCollection, "costs"))
            self.assertFalse(hasattr(nca.UsageCollection, "query"))
            for name in ("usage", "quotas"):
                self.assertTrue(hasattr(cluster, name), name)
            self.assertEqual(sorted(n for n in dir(cluster.usage) if not n.startswith("_")), ["get", "remove", "test"])
            self.assertEqual(sorted(n for n in dir(cluster.quotas) if not n.startswith("_")),
                             ["get", "list", "remove", "set"])

    def test_the_price_sheet_is_not_a_declaration_kind(self) -> None:
        with self.assertRaises(nca.ValidationError):
            nca.Cluster.resources_from_dict({"resources": [{"kind": "prices", "spec": {"rules": []}}]})
        with self.assertRaises(nca.ValidationError):
            nca.Cluster.resources_from_dict({"resources": [{"kind": "price_sheet", "spec": {"rules": []}}]})

    def test_the_source_tree_holds_no_prices_module(self) -> None:
        import pathlib
        package = pathlib.Path(nca.__file__).parent
        self.assertFalse((package / "_prices.py").exists())
        for path in sorted(package.glob("*.py")):
            text = path.read_text(encoding="utf-8")
            for word in ("PriceSheet", "CostRow", "/v3/prices", "usage:costs"):
                self.assertNotIn(word, text, f"{path.name} still mentions {word}")


if __name__ == "__main__":
    unittest.main()
