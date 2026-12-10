"""The validation rules of docs/api/v2.md sections 1 and 7 that the SDK checks locally, each as a refused case, an accepted
boundary and a request count of zero.

Records covered: PYCOR-025 (routes, volume keys, labels, the secret and registry bodies), PYCOR-026 (PodSpec, Handler
and Cron rules of section 7.1 and 7.3), PYCOR-027 (Autoscale, Webhook and PriceSheet rules of section 7.1, 7.4 and 7.5).
Rules that need the cluster's state (a secret or an app that must exist, a changed volume type, a shrinking size, a
route owned by another app, the handler capacity check, the path id equal to the body id) belong to the daemon and are
not checked here; neither is the existence of a time zone name in the tz database, a registry host in lower case or the
range of its port (the SDK checks their shape only).
"""

from __future__ import annotations

import support  # noqa: F401  (makes the package importable and must come first)

import unittest
from typing import Any, Callable

import nabedra_container_apps as nca
from nabedra_container_apps import App, Autoscale, Connection, Cron, Handler, Metric, PodSpec, Price, PriceSheet, Route, Secret, Volume, Webhook
from support import FakeCase, Reply


def pod(**kw: Any) -> PodSpec:
    return PodSpec(image="ghcr.io/acme/web:1", memory="512Mi", **kw)


def app(**kw: Any) -> App:
    kw.setdefault("pod_spec", pod())
    return App("web", **kw)


def sheet(**price: Any) -> PriceSheet:
    return PriceSheet(currency="USD", basis="reserved", rules=[Price(**price)])


def hook(**kw: Any) -> Webhook:
    kw = {"url": "https://h.example.com/x", "events": ["app.*"], "secret": Secret("s"), **kw}
    return Webhook("w", **kw)


# rule -> (refused cases, accepted boundaries); each case is a builder
Case = tuple[str, Callable[[], Any]]
PYCOR_025: dict[str, tuple[list[Case], list[Case]]] = {
    "route domain: lower case, at least two labels, no trailing dot, no wildcard, not an IP literal (7.1)": (
        [("one label", lambda: app(routes=[Route("localhost")])), ("upper case", lambda: app(routes=[Route("Web.Example.com")])),
         ("trailing dot", lambda: app(routes=[Route("web.example.com.")])), ("wildcard", lambda: app(routes=[Route("*.example.com")])),
         ("IPv4 literal", lambda: app(routes=[Route("10.0.0.1")]))],
        [("two labels", lambda: app(routes=[Route("web.example.com")])), ("hyphen inside", lambda: app(routes=[Route("my-web.example.com")]))]),
    "route path: starts with /, no ?, # or //, no trailing / unless it is / (7.1)": (
        [("query", lambda: app(routes=[Route("web.example.com", path="/a?b")])), ("fragment", lambda: app(routes=[Route("web.example.com", path="/a#b")])),
         ("double slash", lambda: app(routes=[Route("web.example.com", path="/a//b")])), ("trailing slash", lambda: app(routes=[Route("web.example.com", path="/a/")])),
         ("relative", lambda: app(routes=[Route("web.example.com", path="a")]))],
        [("root", lambda: app(routes=[Route("web.example.com", path="/")])), ("nested", lambda: app(routes=[Route("web.example.com", path="/a/b")]))]),
    "volume key: absolute, no .. segment, no trailing /, not / (7.1)": (
        [("dot dot", lambda: app(volumes={"/a/../b": Volume("v")})), ("trailing slash", lambda: app(volumes={"/data/": Volume("v")})),
         ("root", lambda: app(volumes={"/": Volume("v")})), ("relative", lambda: app(volumes={"data": Volume("v")}))],
        [("plain", lambda: app(volumes={"/data": Volume("v")})), ("dots in a name", lambda: app(volumes={"/a/..b/c": Volume("v")}))]),
    "volume size is above 0 whenever given (7.1)": (
        [("persistent 0", lambda: Volume("v", type="persistent", size="0")), ("ephemeral 0", lambda: Volume("v", type="ephemeral", size="0")),
         ("shared negative", lambda: Volume("v", type="shared", size="-1"))],
        [("persistent 1", lambda: Volume("v", type="persistent", size="1")), ("ephemeral none", lambda: Volume("v", type="ephemeral"))]),
    "label keys: 1-63 chars of [a-z0-9]([a-z0-9._-]*[a-z0-9])? (section 1)": (
        [("64 chars", lambda: app(labels={"a" * 64: "v"})), ("upper case", lambda: app(labels={"Team": "v"})), ("empty", lambda: app(labels={"": "v"})),
         ("leading dot", lambda: app(labels={".a": "v"})), ("trailing hyphen", lambda: app(labels={"a-": "v"})), ("space", lambda: app(labels={"a b": "v"}))],
        [("63 chars", lambda: app(labels={"a" * 63: "v"})), ("dot underscore hyphen", lambda: app(labels={"a.b_c-d": "v"})), ("one char", lambda: app(labels={"a": "v"}))]),
    "label values: at most 255 characters without control characters (section 1)": (
        [("256 chars", lambda: app(labels={"a": "v" * 256})), ("bell", lambda: app(labels={"a": "x\x07y"})), ("newline", lambda: app(labels={"a": "x\ny"})),
         ("tab", lambda: app(labels={"a": "x\ty"})), ("nul", lambda: app(labels={"a": "x\0y"}))],
        [("255 chars", lambda: app(labels={"a": "v" * 255})), ("empty", lambda: app(labels={"a": ""})), ("non-ASCII", lambda: app(labels={"a": "café ☃"}))]),
}
PYCOR_026: dict[str, tuple[list[Case], list[Case]]] = {
    "image: an OCI reference with a lower-case repository and a well-formed digest (7.1)": (
        [("upper-case repository", lambda: pod_with(image="ghcr.io/Acme/Web:1")), ("short digest", lambda: pod_with(image="web@sha256:zz")),
         ("upper-case digest", lambda: pod_with(image="web@sha256:" + "A" * 64)), ("space", lambda: pod_with(image="a b")), ("empty", lambda: pod_with(image=""))],
        [("bare name", lambda: pod_with(image="nginx")), ("registry port and digest", lambda: pod_with(image="reg:5000/a/b:v1@sha256:" + "a" * 64))]),
    "cpu and max_cpu: a positive multiple of 0.001 (section 1, 7.1)": (
        [("below one millicore", lambda: pod(cpu=0.0005)), ("not a multiple", lambda: pod(cpu=0.0015)), ("max_cpu not a multiple", lambda: pod(cpu=0.25, max_cpu=0.5005)),
         ("zero", lambda: pod(cpu=0))],
        [("one millicore", lambda: pod(cpu=0.001)), ("max_cpu equal", lambda: pod(cpu=0.25, max_cpu=0.25))]),
    "memory: at least 6 MiB (7.1)": (
        [("1Mi", lambda: PodSpec(image="i:1", memory="1Mi")), ("one byte short", lambda: PodSpec(image="i:1", memory=str(6 * 1024 * 1024 - 1)))],
        [("6Mi", lambda: PodSpec(image="i:1", memory="6Mi")), ("one byte over", lambda: PodSpec(image="i:1", memory=str(6 * 1024 * 1024 + 1)))]),
    "command: a non-empty list of strings without NUL (7.1)": (
        [("empty list", lambda: pod(command=[])), ("NUL", lambda: pod(command=["a\0b"])), ("bare string", lambda: pod(command="python app.py"))],
        [("one item", lambda: pod(command=["python"])), ("order kept", lambda: pod(command=["b", "a"]))]),
    "health: a path with no ? or # and at most 1024 characters (7.1)": (
        [("query", lambda: pod(health="/h?x=1")), ("fragment", lambda: pod(health="/h#x")), ("1025 chars", lambda: pod(health="/" + "a" * 1024)),
         ("relative", lambda: pod(health="h"))],
        [("root", lambda: pod(health="/")), ("1024 chars", lambda: pod(health="/" + "a" * 1023))]),
    "metrics_port: 1-65535 and different from port (7.1)": (
        [("equal to port", lambda: pod(port=8080, metrics_port=8080)), ("zero", lambda: pod(metrics_port=0)), ("65536", lambda: pod(metrics_port=65536))],
        [("different", lambda: pod(port=8080, metrics_port=9100)), ("65535", lambda: pod(metrics_port=65535))]),
    "handler event: a type of section 12 or <prefix>.* of a known prefix (7.1)": (
        [("unknown type", lambda: app(handlers=[Handler("nope.thing", pod_spec=pod())])), ("unknown prefix", lambda: app(handlers=[Handler("nope.*", pod_spec=pod())])),
         ("wildcard in the middle", lambda: app(handlers=[Handler("a.*.b", pod_spec=pod())]))],
        [("exact type", lambda: app(handlers=[Handler("app.ready", pod_spec=pod())])), ("known prefix", lambda: app(handlers=[Handler("volume.*", pod_spec=pod())]))]),
    "cron schedule: an interval ^[1-9][0-9]*(s|m|h|d)$ of at least 60 s (7.3)": (
        [("0m", lambda: Cron("c", pod_spec=pod(), schedule="0m")), ("59s", lambda: Cron("c", pod_spec=pod(), schedule="59s")),
         ("leading zero", lambda: Cron("c", pod_spec=pod(), schedule="01m")), ("two spaces", lambda: Cron("c", pod_spec=pod(), schedule="5 m"))],
        [("60s", lambda: Cron("c", pod_spec=pod(), schedule="60s")), ("2d", lambda: Cron("c", pod_spec=pod(), schedule="2d"))]),
    "cron timezone: UTC unless the schedule is a cron expression (7.3)": (
        [("interval", lambda: Cron("c", pod_spec=pod(), schedule="5m", timezone="Europe/Madrid")),
         ("manual only", lambda: Cron("c", pod_spec=pod(), schedule=None, timezone="Europe/Madrid")),
         ("not a zone name", lambda: Cron("c", pod_spec=pod(), schedule="0 3 * * *", timezone="not a zone"))],
        [("expression", lambda: Cron("c", pod_spec=pod(), schedule="0 3 * * *", timezone="Europe/Madrid")),
         ("explicit UTC with an interval", lambda: Cron("c", pod_spec=pod(), schedule="5m", timezone="UTC"))]),
    "cron app_id: a DNS label (7.3)": (
        [("underscore", lambda: Cron("c", pod_spec=pod(), app_id="Bad_ID")), ("empty", lambda: Cron("c", pod_spec=pod(), app_id=""))],
        [("label", lambda: Cron("c", pod_spec=pod(), app_id="reports"))]),
}
PYCOR_027: dict[str, tuple[list[Case], list[Case]]] = {
    "autoscale rules: non-empty, at most one cpu and one memory, custom names unique (7.1)": (
        [("empty", lambda: app(scale=Autoscale(min=1, max=3, rules=[]))),
         ("two cpu", lambda: app(scale=Autoscale(min=1, max=3, rules=[Metric.cpu(target=50), Metric.cpu(target=60)]))),
         ("two memory", lambda: app(scale=Autoscale(min=1, max=3, rules=[Metric.memory(target=50), Metric.memory(target=60)]))),
         ("same custom name", lambda: app(scale=Autoscale(min=1, max=3, rules=[Metric.custom("q", target=1, source="external"), Metric.custom("q", target=2, source="external")])))],
        [("one of each", lambda: app(scale=Autoscale(min=1, max=3, rules=[Metric.cpu(target=50), Metric.memory(target=60)]))),
         ("two custom names", lambda: app(scale=Autoscale(min=1, max=3, rules=[Metric.custom("a", target=1, source="external"), Metric.custom("b", target=2, source="external")])))]),
    "a custom metric with source app needs pod_spec.metrics_port (7.1)": (
        [("no metrics_port", lambda: app(scale=Autoscale(min=1, max=3, rules=[Metric.custom("q", target=1, source="app")])))],
        [("with metrics_port", lambda: app(pod_spec=pod(metrics_port=9100), scale=Autoscale(min=1, max=3, rules=[Metric.custom("q", target=1, source="app")]))),
         ("external needs none", lambda: app(scale=Autoscale(min=1, max=3, rules=[Metric.custom("q", target=1, source="external")])))]),
    "connection: source and target differ (7.2)": (
        [("same app", lambda: Connection(source="a", target="a")), ("bad protocol", lambda: Connection(source="a", target="b", protocol="sctp"))],
        [("two apps", lambda: Connection(source="a", target="b")), ("udp", lambda: Connection(source="a", target="b", protocol="udp"))]),
    "webhook url: https with a host, no userinfo, no fragment (7.4)": (
        [("fragment", lambda: hook(url="https://h.example.com/x#f")), ("userinfo", lambda: hook(url="https://u:p@h.example.com/x")),
         ("http", lambda: hook(url="http://h.example.com/x")), ("no host", lambda: hook(url="https:///x"))],
        [("path and query", lambda: hook(url="https://h.example.com/a/b?c=d")), ("port", lambda: hook(url="https://h.example.com:8443/x"))]),
    "webhook events: non-empty, known types or prefixes, no duplicates (7.4)": (
        [("empty", lambda: hook(events=[])), ("duplicate", lambda: hook(events=["app.*", "app.*"])), ("unknown type", lambda: hook(events=["nope.thing"]))],
        [("two patterns", lambda: hook(events=["app.*", "capacity.needed"]))]),
    "price: decimal strings ^[0-9]+(\\.[0-9]{1,18})?$ (7.5)": (
        [("19 decimals", lambda: sheet(cpu_core_hour="0." + "1" * 19)), ("trailing dot", lambda: sheet(cpu_core_hour="1.")), ("leading dot", lambda: sheet(cpu_core_hour=".5")),
         ("plus sign", lambda: sheet(cpu_core_hour="+1")), ("exponent", lambda: sheet(cpu_core_hour="1e3")), ("float", lambda: sheet(cpu_core_hour=0.5))],
        [("18 decimals", lambda: sheet(cpu_core_hour="0." + "1" * 18)), ("integer", lambda: sheet(cpu_core_hour="3")), ("zero", lambda: sheet(cpu_core_hour="0"))]),
}


def pod_with(**kw: Any) -> PodSpec:
    return PodSpec(**{"image": "ghcr.io/acme/web:1", "memory": "512Mi", **kw})


def built(build: Callable[[], Any]) -> Any:
    obj = build()
    if hasattr(obj, "to_dict"):
        obj.to_dict()
    return obj


class RuleTables(unittest.TestCase):
    def run_table(self, table: dict[str, tuple[list[Case], list[Case]]], record: str) -> None:
        refused = accepted = 0
        for rule, (bad, good) in table.items():
            self.assertGreaterEqual(len(bad), 1, rule)
            self.assertGreaterEqual(len(good), 1, rule)
            for label, build in bad:
                with self.subTest(record=record, rule=rule[:40], refused=label), self.assertRaises(nca.ValidationError) as raised:
                    built(build)
                self.assertIs(type(raised.exception), nca.ValidationError)
                self.assertTrue(raised.exception.path, "the error names the field")
                refused += 1
            for label, build in good:
                with self.subTest(record=record, rule=rule[:40], accepted=label):
                    built(build)
                    accepted += 1
        self.assertGreaterEqual(refused, 3 * len(table) - 3)
        self.assertGreaterEqual(accepted, len(table))

    def test_pycor_025_routes_volume_keys_and_labels_follow_the_rules_of_v2_md(self) -> None:
        """PYCOR-025: 6 rules, at least 3 refused cases and 2 accepted boundaries each; every refusal names a field path."""
        self.run_table(PYCOR_025, "PYCOR-025")

    def test_pycor_026_podspec_handler_and_cron_follow_the_rules_of_v2_md(self) -> None:
        """PYCOR-026: 10 rules of sections 7.1 and 7.3, refused cases and accepted boundaries."""
        self.run_table(PYCOR_026, "PYCOR-026")

    def test_pycor_027_autoscale_connection_webhook_and_prices_follow_the_rules_of_v2_md(self) -> None:
        """PYCOR-027: 6 rules of sections 7.1 to 7.5, refused cases and accepted boundaries."""
        self.run_table(PYCOR_027, "PYCOR-027")

    def test_negative_control_the_table_runner_fails_on_a_rule_that_is_not_enforced(self) -> None:
        """A case that is accepted but listed as refused is reported: the runner would catch a dropped check."""
        loose: dict[str, tuple[list[Case], list[Case]]] = {"x": ([("valid", lambda: pod())] * 3, [("valid", lambda: pod())])}
        with self.assertRaises(AssertionError):
            RuleTables("run_table").run_table(loose, "none")


class BodyLimitTests(FakeCase):
    """Section 7.6: the write-only bodies of secrets and registry logins are checked before any request."""

    def attempt(self, call: Callable[[], Any]) -> tuple[str, int]:
        before = len(self.fake.api_requests())
        try:
            call()
            outcome = "sent"
        except nca.ValidationError as raised:
            outcome = f"refused:{raised.path}"
        except (nca.TransportError, nca.UnknownOutcomeError):
            outcome = "sent"  # the fake's answer is not a SecretInfo; the request left the client
        return outcome, len(self.fake.api_requests()) - before

    def test_pycor_025_secret_values_of_1_byte_to_1_mib_of_utf8_are_the_only_ones_sent(self) -> None:
        """PYCOR-025: ``secrets.set`` and ``secrets.rotate``: empty, 1 MiB + 1 byte (by characters and by UTF-8 bytes) are refused at ``value``
        with 0 requests; 1 byte and exactly 1 MiB are sent."""
        client = self.cluster()
        self.fake.on("PUT", "/v2/secrets/s", Reply(200, {}))
        self.fake.on("POST", "/v2/secrets/s:rotate", Reply(200, {}))
        limit = 1 << 20
        for label, call in (("set", lambda v: client.secrets.set("s", v)), ("rotate", lambda v: client.secrets.rotate("s", v))):
            for value, expect in (("", "refused:value"), ("x" * (limit + 1), "refused:value"), ("é" * (limit // 2) + "x", "refused:value"),
                                  ("x", "sent"), ("x" * limit, "sent"), ("é" * (limit // 2), "sent")):
                with self.subTest(call=label, length=len(value), expect=expect):
                    outcome, requests = self.attempt(lambda v=value: call(v))
                    self.assertEqual(outcome, expect)
                    self.assertEqual(requests, 0 if expect.startswith("refused") else 1)

    def test_pycor_025_registry_logins_follow_the_length_rules(self) -> None:
        """PYCOR-025: username and password non-empty, username at most 256 characters, password at most 64 KiB."""
        client = self.cluster()
        self.fake.on("PUT", "/v2/registries/ghcr.io", Reply(200, {}))
        cases = [("", "p", "refused:username"), ("u", "", "refused:password"), ("u" * 257, "p", "refused:username"), ("u", "p" * 65537, "refused:password"),
                 ("u" * 256, "p", "sent"), ("u", "p" * 65536, "sent")]
        for user, password, expect in cases:
            with self.subTest(user=len(user), password=len(password), expect=expect):
                outcome, requests = self.attempt(lambda: client.registries.set("ghcr.io", username=user, password=password))
                self.assertEqual(outcome, expect)
                self.assertEqual(requests, 0 if expect.startswith("refused") else 1)

    def test_pycor_025_registry_host_is_host_and_optional_port_without_scheme_path_or_userinfo(self) -> None:
        client = self.cluster()
        for host in ("https://ghcr.io", "ghcr.io/path", "u@ghcr.io", "", "ghcr.io:"):
            with self.subTest(host=host):
                outcome, requests = self.attempt(lambda h=host: client.registries.set(h, username="u", password="p"))
                self.assertEqual((outcome, requests), ("refused:host", 0))


if __name__ == "__main__":
    unittest.main()
