"""The order in which the spec classes report a defect (PYCOR-006; decisions 59 and 63; v2.md 5 and 7).

v2.md 5: "the daemon reports the first error in document order ... The SDK's local validation uses the same paths", and the document
order is "inside an app, the fields in the order of 7.1, list entries by their index in the request, map entries (env, volumes, labels)
by key; a field before the fields inside it". Decision 63: each field's own rule is checked in document order; a rule that relates two
fields is checked after the own rules of both and is reported at the earlier field (``min=1, max=0`` at ``scale.max``, ``min=3, max=2``
at ``scale.min``); a custom metric's ``name`` before its ``target``.

The ORACLE below is written from the JSON examples and tables of v2.md 7 (``TestOracle`` checks it against the document itself, not
against the SDK). Every class is then tested the same way, through the public surface (keyword construction, ``from_dict``, and a class
nested inside its parent read from a dict): a table of *sites* lists, in document order, one defect per field (and a missing required
field), and every pair of sites (an earlier one and a later one) is built together; the error must name the earlier site's path. Both
sites are put into a valid declaration, the later one first, so that where they overlap the earlier survives.

Paths: where a class is read nested in its parent the path carries the parent's prefix (``pod_spec.memory``, ``scale.rules[1].target``,
``handlers[0].pod_spec.env["1X"]``), exactly the path the daemon would report; a standalone class reports paths relative to itself.
A nested object passed already built cannot be defective (its own constructor refused it before the parent saw it); the keyword tables
therefore cover the parent's own fields and what only the parent can see (a duplicate route, a repeated volume name, a rule that needs a
``metrics_port`` the pod spec lacks). Wire-shape errors (a wrong JSON type, an unknown enum value) are not distinguished from value
errors here: v2.md 5 and decision 63 put them first in the daemon, while the SDK reports every defect in document order; only bodies of
well-formed shape are compared.
"""

from __future__ import annotations

import support  # noqa: F401  (makes the package importable and must come first)

import copy
import itertools
import json
import random
import re
import unittest
from pathlib import Path
from typing import Any, Callable, Iterator
from unittest import mock

import nabedra_container_apps as nca
from nabedra_container_apps import (
    App, Autoscale, Connection, Cron, Handler, Metric, PodSpec, Price, PriceSheet, Route, Secret, Volume, Webhook,
)
from nabedra_container_apps import specs as specs_module
from support import AuditRecorder, FakeCase, ok
from support import fixtures as fx

REPO_ROOT = Path(__file__).resolve().parents[3]
V2_MD = REPO_ROOT / "docs" / "api" / "v2.md"

# ══ the oracle: v2.md 7, field by field ═══════════════════════════════════════════════════════════════════════════════

ORACLE: dict[str, tuple[str, ...]] = {
    "Secret": ("secret",),
    "PodSpec": ("image", "port", "cpu", "memory", "max_cpu", "max_memory", "env", "command", "health", "metrics_port"),
    "Metric (cpu, memory)": ("type", "target", "name", "aggregation", "source", "max_age"),  # the last four only a custom rule takes
    "Metric (custom)": ("type", "name", "target", "aggregation", "source", "max_age"),
    "Autoscale": ("min", "max", "rules", "scale_up_cooldown", "scale_down_cooldown"),
    "Route": ("domain", "path", "https"),
    "Volume": ("name", "type", "size", "retain"),
    "Handler": ("event", "pod_spec", "timeout"),
    "App": ("id", "pod_spec", "scale", "routes", "volumes", "labels", "handlers"),
    "Connection": ("source", "target", "protocol", "bidirectional", "name"),
    "Cron": ("cron_id", "pod_spec", "schedule", "timezone", "app_id", "retries", "timeout", "labels"),
    "Webhook": ("name", "url", "events", "secret"),
    "Price": ("match", "cpu_core_hour", "memory_gib_hour", "disk_gib_month"),
    "PriceSheet": ("currency", "basis", "rules"),
}


def v2_section(text: str, number: str) -> str:
    start = text.index(f"### {number} ")
    end = text.find("\n### ", start + 5)
    end2 = text.find("\n## ", start + 5)
    stops = [e for e in (end, end2) if e != -1]
    return text[start : min(stops)] if stops else text[start:]


def first_json_block(section: str) -> Any:
    match = re.search(r"```json\n(.*?)\n```", section, re.S)
    assert match is not None, section[:200]
    return json.loads(match.group(1))


@unittest.skipUnless(V2_MD.exists(), "docs/api/v2.md is not next to the SDK (a wheel run)")
class TestOracle(unittest.TestCase):
    """The table above is v2.md 7, not the SDK's ``to_dict()`` (which the last test compares to it)."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.text = V2_MD.read_text(encoding="utf-8")

    def test_the_top_level_field_order_of_every_declaration_is_the_order_of_its_json_example(self) -> None:
        app = first_json_block(v2_section(self.text, "7.1"))
        self.assertEqual(tuple(app), ORACLE["App"])
        self.assertEqual(tuple(first_json_block(v2_section(self.text, "7.2"))), ORACLE["Connection"])
        self.assertEqual(tuple(first_json_block(v2_section(self.text, "7.3"))), ORACLE["Cron"])
        self.assertEqual(tuple(first_json_block(v2_section(self.text, "7.4"))), ORACLE["Webhook"])
        sheet = first_json_block(v2_section(self.text, "7.5"))
        self.assertEqual(tuple(sheet), ORACLE["PriceSheet"])
        self.assertEqual(tuple(sheet["rules"][0]), ORACLE["Price"])

    def test_the_nested_field_order_is_the_order_of_the_json_example(self) -> None:
        app = first_json_block(v2_section(self.text, "7.1"))
        self.assertEqual(tuple(app["pod_spec"]), ORACLE["PodSpec"])
        self.assertEqual(tuple(app["scale"]), ORACLE["Autoscale"])
        self.assertEqual(tuple(app["routes"][0]), ORACLE["Route"])
        self.assertEqual(tuple(app["volumes"]["/var/lib/data"]), ORACLE["Volume"])
        self.assertEqual(tuple(app["handlers"][0]), ORACLE["Handler"])
        self.assertEqual(tuple(app["handlers"][0]["pod_spec"]), ORACLE["PodSpec"])
        rules = app["scale"]["rules"]
        self.assertEqual(tuple(rules[0]), ORACLE["Metric (cpu, memory)"][:2])
        self.assertEqual(tuple(rules[2]), ORACLE["Metric (custom)"])
        self.assertEqual(tuple(first_json_block(v2_section(self.text, "7.3"))["pod_spec"]), ORACLE["PodSpec"])

    def test_the_podspec_table_lists_its_fields_in_the_oracle_order(self) -> None:
        start = self.text.index("**PodSpec (`pod_spec`")
        table = self.text[start : self.text.index("### 7.2")]
        names = re.findall(r"^\| `(\w+)` \|", table, re.M)
        self.assertEqual(tuple(names), ORACLE["PodSpec"])

    def test_the_documents_rule_for_maps_lists_and_fields_inside_a_field(self) -> None:
        """v2.md 5 names the order the tables below assume: lists by index, maps by key, a field before the fields inside it."""
        order = re.search(r"\*\*Document order\*\*.*?(?=\n- Paths index)", self.text, re.S)
        assert order is not None
        text = " ".join(order.group(0).split())
        self.assertIn("list entries (`routes`, `handlers`, `command`) by their index in the request", text)
        self.assertIn("map entries (`env`, `volumes`, `labels`) by key", text)
        self.assertIn("a field before the fields inside it", text)

    def test_the_sdks_to_dict_emits_the_fields_in_the_oracle_order(self) -> None:
        for name, obj in (("App", BASE_OBJECTS["App.autoscale"]), ("PodSpec", POD), ("Autoscale", BASE_OBJECTS["Autoscale"]),
                          ("Route", BASE_OBJECTS["Route"]), ("Volume", BASE_OBJECTS["Volume"]), ("Handler", BASE_OBJECTS["Handler"]),
                          ("Connection", BASE_OBJECTS["Connection"]), ("Cron", BASE_OBJECTS["Cron"]), ("Webhook", BASE_OBJECTS["Webhook"]),
                          ("PriceSheet", BASE_OBJECTS["PriceSheet"]), ("Price", BASE_OBJECTS["Price"])):
            with self.subTest(name):
                self.assertEqual(tuple(obj.to_dict()), ORACLE[name])
        self.assertEqual(tuple(BASE_OBJECTS["Metric.custom"].to_dict()), ORACLE["Metric (custom)"])


# ══ sites: one defect (or one missing field) per field, in document order ═════════════════════════════════════════════

Mut = Callable[[Any], None]


class Site:
    """A way to make one field defective. ``doc``: the change to a ``to_dict()`` document; ``kw``: the change to the keyword arguments
    of the class (``None``: not reachable by keyword, the defect lives inside a nested object that must be built first). ``group``:
    sites of one group are alternatives for the same defect (never put together). ``owns``: the site replaces its whole subtree."""

    def __init__(self, path: str, doc: Mut | None = None, kw: Mut | None = None, *, group: str | None = None, owns: bool = False) -> None:
        self.path = path
        self.doc = doc
        self.kw = kw
        self.group = group or path
        self.owns = owns

    def __repr__(self) -> str:
        return f"Site({self.path})"


def conflict(a: Site, b: Site) -> bool:
    if a.group == b.group:
        return True
    for owner, other in ((a, b), (b, a)):
        if owner.owns and (other.path == owner.path or other.path.startswith((owner.path + ".", owner.path + "["))):
            return True
    return False


def join(prefix: str, rel: str) -> str:
    return prefix + rel if rel.startswith("[") else f"{prefix}.{rel}"


def nav(doc: Any, keys: list[Any]) -> Any:
    for key in keys:
        doc = doc[key]
    return doc


def D(keys: list[Any], value: Any) -> Mut:
    def apply(doc: Any) -> None:
        nav(doc, keys[:-1])[keys[-1]] = copy.deepcopy(value)

    return apply


def X(keys: list[Any]) -> Mut:
    def apply(doc: Any) -> None:
        del nav(doc, keys[:-1])[keys[-1]]

    return apply


def _copy(value: Any) -> Any:
    return list(value) if isinstance(value, list) else dict(value) if isinstance(value, dict) else value


def K(name: str, value: Any) -> Mut:
    def apply(kw: dict[str, Any]) -> None:
        kw[name] = _copy(value)

    return apply


def KI(name: str, key: str, value: Any) -> Mut:
    def apply(kw: dict[str, Any]) -> None:
        kw[name] = {**kw.get(name, {}), key: value}

    return apply


def under(sites: list[Site], prefix: str, keys: list[Any]) -> list[Site]:
    out: list[Site] = []
    for site in sites:
        wrapped = None
        if site.doc is not None:
            wrapped = (lambda inner: lambda doc: inner(nav(doc, keys)))(site.doc)
        out.append(Site(join(prefix, site.path), wrapped, None, group=join(prefix, site.group), owns=site.owns))
    return out


# ── the valid base objects ─────────────────────────────────────────────────────────────────────────────────────────────


def pod_kw(**changes: Any) -> dict[str, Any]:
    return {"image": "ghcr.io/acme/web:1", "port": 8080, "cpu": 0.5, "memory": "256Mi", "max_cpu": None, "max_memory": None,
            "env": {"LOG": "info"}, "command": ["serve"], "health": "/h", "metrics_port": 9100, **changes}


POD = PodSpec(**pod_kw())


def rules_kw(*, scraped: bool) -> list[Metric]:
    rules = [Metric.cpu(target=70), Metric.memory(target=80),
             Metric.custom("queue_depth", target=100, aggregation="total", source="external", max_age="60s"),
             Metric.custom("latency", target=5, aggregation="mean", source="external", max_age="30s")]
    if scraped:
        rules.append(Metric.custom("scraped", target=1, aggregation="total", source="app", max_age="60s"))
    return rules


def autoscale_kw(*, scraped: bool = False) -> dict[str, Any]:
    return {"min": 1, "max": 3, "rules": rules_kw(scraped=scraped), "scale_up_cooldown": "30s", "scale_down_cooldown": "5m"}


def handler_kw(event: str, timeout: str) -> dict[str, Any]:
    return {"event": event, "pod_spec": POD, "timeout": timeout}


def app_kw(flavor: str) -> dict[str, Any]:
    handlers = [Handler(**handler_kw("app.*", "30s")), Handler(**handler_kw("volume.*", "1m"))]
    if flavor == "handlers-only":
        return {"id": "web", "handlers": handlers}
    return {
        "id": "web", "pod_spec": POD, "scale": Autoscale(**autoscale_kw(scraped=True)) if flavor == "autoscale" else 2,
        "routes": [Route("web.example.com"), Route("api.example.com", path="/v1")],
        "volumes": {"/data": Volume("data", type="persistent", size="1Gi"), "/scratch": Volume("scratch")},
        "labels": {"team": "web"}, "handlers": handlers,
    }


KW: dict[str, dict[str, Any]] = {
    "PodSpec": pod_kw(),
    "Metric.cpu": {"type": "cpu", "target": 70},
    "Metric.custom": {"type": "custom", "name": "queue_depth", "target": 100, "aggregation": "total", "source": "external", "max_age": "60s"},
    "Autoscale": autoscale_kw(),
    "Route": {"domain": "web.example.com", "path": "/", "https": True},
    "Volume": {"name": "data", "type": "persistent", "size": "1Gi", "retain": True},
    "Handler": handler_kw("app.*", "30s"),
    "App.autoscale": app_kw("autoscale"),
    "App.fixed": app_kw("fixed"),
    "App.handlers-only": app_kw("handlers-only"),
    "Connection": {"source": "api", "target": "db", "protocol": "tcp", "bidirectional": False, "name": "api-db"},
    "Cron": {"cron_id": "nightly", "pod_spec": POD, "schedule": "0 3 * * *", "timezone": "Europe/Madrid", "app_id": "reports",
             "retries": 2, "timeout": "1h", "labels": {"team": "data"}},
    "Webhook": {"name": "ops", "url": "https://hooks.example.com/x", "events": ["app.*", "run.*"], "secret": Secret("ops-key")},
    "Price": {"match": {"zone": "a"}, "cpu_core_hour": "0.04", "memory_gib_hour": "0.005", "disk_gib_month": "0.1"},
    "PriceSheet": {"currency": "USD", "basis": "reserved",
                   "rules": [Price(match={"tier": "gpu"}, cpu_core_hour="0.04"), Price(match={"zone": "a"}, cpu_core_hour="0.03"), Price()]},
}
CLASS_OF = {"PodSpec": PodSpec, "Metric.cpu": Metric, "Metric.custom": Metric, "Autoscale": Autoscale, "Route": Route, "Volume": Volume,
            "Handler": Handler, "App.autoscale": App, "App.fixed": App, "App.handlers-only": App, "Connection": Connection, "Cron": Cron,
            "Webhook": Webhook, "Price": Price, "PriceSheet": PriceSheet}
BASE_OBJECTS: dict[str, Any] = {name: CLASS_OF[name](**kw) for name, kw in KW.items()}
BASE_OBJECTS["App"] = BASE_OBJECTS["App.autoscale"]
BASE_OBJECTS["Metric"] = BASE_OBJECTS["Metric.cpu"]

# ── the sites of each class, in document order ─────────────────────────────────────────────────────────────────────────


def pod_sites() -> list[Site]:
    return [
        Site("image", D(["image"], "A b"), K("image", "A b")),
        Site("image", X(["image"])),
        Site("port", D(["port"], 0), K("port", 0)),
        Site("cpu", D(["cpu"], 0.0005), K("cpu", 0.0005)),
        Site("memory", D(["memory"], 1048576), K("memory", 1048576)),
        Site("max_cpu", D(["max_cpu"], 0.1), K("max_cpu", 0.1)),
        Site("max_memory", D(["max_memory"], 0), K("max_memory", 0)),
        Site('env["1X"]', D(["env", "1X"], "v"), KI("env", "1X", "v")),
        Site('env["LOG"]', D(["env", "LOG"], "a\x00b"), KI("env", "LOG", "a\x00b")),
        Site('env["ZSEC"].secret', D(["env", "ZSEC"], {"secret": "Bad_N"})),
        Site("command", D(["command"], []), K("command", [])),
        Site("health", D(["health"], "h"), K("health", "h")),
        Site("metrics_port", D(["metrics_port"], 70000), K("metrics_port", 70000)),
    ]


def metric_cpu_sites() -> list[Site]:
    return [
        Site("type", D(["type"], "rate"), K("type", "rate")),
        Site("type", X(["type"])),
        Site("target", D(["target"], 0), K("target", 0)),
        Site("target", X(["target"])),
        Site("name", D(["name"], "x"), K("name", "x")),
        Site("aggregation", D(["aggregation"], "total"), K("aggregation", "total")),
        Site("source", D(["source"], "external"), K("source", "external")),
        Site("max_age", D(["max_age"], 1000), K("max_age", "1s")),
    ]


def metric_custom_sites() -> list[Site]:
    return [
        Site("type", D(["type"], "rate"), K("type", "rate")),
        Site("type", X(["type"])),
        Site("name", D(["name"], "1bad"), K("name", "1bad")),
        Site("name", X(["name"])),
        Site("target", D(["target"], 0), K("target", 0)),
        Site("target", X(["target"])),
        Site("aggregation", D(["aggregation"], "sum"), K("aggregation", "sum")),
        Site("source", D(["source"], "push"), K("source", "push")),
        Site("max_age", D(["max_age"], 0), K("max_age", "0s")),
    ]


def autoscale_parts() -> tuple[list[Site], list[Site], list[Site]]:
    """(the sites before the rules, the sites of rules 0 to 3, the sites after them), paths relative to the Autoscale."""
    head = [
        Site("min", D(["min"], -1), K("min", -1)),
        Site("max", D(["max"], 0), K("max", 0)),
        Site("max", X(["max"])),
    ]
    rules: list[Site] = []
    rules += under(metric_cpu_sites(), "rules[0]", ["rules", 0])
    rules += under([Site("type", D(["type"], "cpu")), Site("target", D(["target"], 0))], "rules[1]", ["rules", 1])  # a second cpu rule
    rules += under(metric_custom_sites(), "rules[2]", ["rules", 2])
    rules += under([Site("name", D(["name"], "queue_depth")), Site("target", D(["target"], 0))], "rules[3]", ["rules", 3])  # a repeated name
    tail = [
        Site("scale_up_cooldown", D(["scale_up_cooldown"], 0), K("scale_up_cooldown", "0s")),
        Site("scale_down_cooldown", D(["scale_down_cooldown"], 0), K("scale_down_cooldown", "0s")),
    ]
    return head, rules, tail


def autoscale_sites() -> list[Site]:
    head, rules, tail = autoscale_parts()
    kw_rules = [
        Site("rules", None, K("rules", []), group="rules"),
        Site("rules[1].type", None, K("rules", [Metric.cpu(target=70), Metric.cpu(target=80)]), group="rules"),
    ]
    return head + kw_rules + rules + tail


def route_sites() -> list[Site]:
    return [
        Site("domain", D(["domain"], "Bad"), K("domain", "Bad")),
        Site("domain", X(["domain"])),
        Site("path", D(["path"], "a"), K("path", "a")),
        Site("https", D(["https"], "yes"), K("https", "yes")),
    ]


def volume_sites() -> list[Site]:
    return [
        Site("name", D(["name"], "Bad_Name"), K("name", "Bad_Name")),
        Site("name", X(["name"])),
        Site("type", D(["type"], "weird"), K("type", "weird")),
        Site("size", D(["size"], 0), K("size", 0)),
        Site("retain", D(["retain"], "yes"), K("retain", "yes")),
    ]


def handler_sites(*, repeated_event: bool = False) -> list[Site]:
    sites = [Site("event", D(["event"], "nope.*"), K("event", "nope.*")), Site("event", X(["event"]))]
    if repeated_event:  # a second handler for "app.*"
        sites.append(Site("event", D(["event"], "app.*")))
    sites.append(Site("pod_spec", X(["pod_spec"]), K("pod_spec", "x"), owns=True))
    sites += under(pod_sites(), "pod_spec", ["pod_spec"])
    sites += [Site("timeout", D(["timeout"], 0), K("timeout", "0s"))]
    return sites


def labels_sites(field: str = "labels") -> list[Site]:
    return [
        Site(f'{field}["Bad"]', D([field, "Bad"], "x"), KI(field, "Bad", "x")),
        Site(f'{field}["team"]', D([field, "team"], "x" * 256), KI(field, "team", "x" * 256)),
    ]


def app_doc_sites(flavor: str) -> list[Site]:
    sites = [Site("id", D(["id"], "Bad_ID"), K("id", "Bad_ID")), Site("id", X(["id"]))]
    if flavor == "handlers-only":
        route = Route("a.example.com").to_dict()
        volume = Volume("v").to_dict()
        sites += [
            Site("scale", D(["scale"], 3), K("scale", 3)),
            Site("routes", D(["routes"], [route]), K("routes", [Route("a.example.com")])),
            Site("volumes", D(["volumes"], {"/d": volume}), K("volumes", {"/d": Volume("v")})),
        ]
        sites += labels_sites()
        for index in (0, 1):
            sites += under(handler_sites(repeated_event=index == 1), f"handlers[{index}]", ["handlers", index])
        return sites
    sites += [Site("pod_spec", None, K("pod_spec", "x"))]
    sites += under(pod_sites(), "pod_spec", ["pod_spec"])
    if flavor == "autoscale":
        head, rules, tail = autoscale_parts()
        scraped = [  # the scraped rule (index 4) needs the pod spec's metrics_port: the check belongs to the rule's own source
            Site("scale.rules[4].source", lambda doc: doc["pod_spec"].__setitem__("metrics_port", None),
                 lambda kw: kw.__setitem__("pod_spec", PodSpec(**pod_kw(metrics_port=None)))),
            Site("scale.rules[4].max_age", D(["scale", "rules", 4, "max_age"], 0)),
        ]
        sites += [Site("scale", None, K("scale", "x"), group="scale-type")]
        sites += under(head, "scale", ["scale"]) + under(rules, "scale", ["scale"]) + scraped + under(tail, "scale", ["scale"])
    else:
        sites += [Site("scale", D(["scale"], -1), K("scale", -1))]
    for index in (0, 1):
        prefix = f"routes[{index}]"
        route_part = under(route_sites()[:2] + route_sites()[2:3], prefix, ["routes", index])
        if index == 1:  # the same domain and path as routes[0]: reported at the route itself, before its https
            route_part.append(Site("routes[1]", lambda doc: doc["routes"][1].update(domain=doc["routes"][0]["domain"], path=doc["routes"][0]["path"]),
                                   K("routes", [Route("web.example.com"), Route("web.example.com")])))
        route_part += under(route_sites()[3:], prefix, ["routes", index])
        sites += route_part
    for mount in ("/data", "/scratch"):
        sites += under(volume_sites(), f'volumes["{mount}"]', ["volumes", mount])
    sites += [  # sorted by key: "/data" < "/scratch" < "/ydup" < "/zeta/"
        Site('volumes["/ydup"].name', D(["volumes", "/ydup"], Volume("data").to_dict()),
             lambda kw: kw.__setitem__("volumes", {**kw["volumes"], "/ydup": Volume("data")})),
        Site('volumes["/zeta/"]', D(["volumes", "/zeta/"], Volume("zeta").to_dict()),
             lambda kw: kw.__setitem__("volumes", {**kw["volumes"], "/zeta/": Volume("zeta")})),
    ]
    sites += labels_sites()
    for index in (0, 1):
        sites += under(handler_sites(repeated_event=index == 1), f"handlers[{index}]", ["handlers", index])
    return sites


def cron_sites() -> list[Site]:
    sites = [Site("cron_id", D(["cron_id"], "Bad_ID"), K("cron_id", "Bad_ID")), Site("cron_id", X(["cron_id"]))]
    sites += [Site("pod_spec", X(["pod_spec"]), K("pod_spec", "x"), owns=True)]
    sites += under(pod_sites(), "pod_spec", ["pod_spec"])
    sites += [
        Site("schedule", D(["schedule"], "30s"), K("schedule", "30s")),
        Site("timezone", D(["timezone"], "not a zone"), K("timezone", "not a zone")),
        Site("app_id", D(["app_id"], "Bad_ID"), K("app_id", "Bad_ID")),
        Site("retries", D(["retries"], -1), K("retries", -1)),
        Site("timeout", D(["timeout"], 0), K("timeout", "0s")),
    ]
    return sites + labels_sites()


def connection_sites() -> list[Site]:
    return [
        Site("source", D(["source"], "Bad_ID"), K("source", "Bad_ID")),
        Site("source", X(["source"])),
        Site("target", D(["target"], "Bad_ID"), K("target", "Bad_ID")),
        Site("target", X(["target"])),
        Site("protocol", D(["protocol"], "icmp"), K("protocol", "icmp")),
        Site("bidirectional", D(["bidirectional"], "yes"), K("bidirectional", "yes")),
        Site("name", D(["name"], "Bad_Name"), K("name", "Bad_Name")),
    ]


def webhook_sites() -> list[Site]:
    return [
        Site("name", D(["name"], "Bad_Name"), K("name", "Bad_Name")),
        Site("name", X(["name"])),
        Site("url", D(["url"], "http://h.example.com/x"), K("url", "http://h.example.com/x")),
        Site("url", X(["url"])),
        Site("events", X(["events"]), K("events", []), group="events"),
        Site("events[0]", D(["events", 0], "nope.*"), K("events", ["nope.*", "run.*"]), group="events"),
        Site("events[1]", D(["events", 1], "app.*"), K("events", ["app.*", "app.*"]), group="events"),  # listed twice
        Site("secret", X(["secret"]), K("secret", "plain"), owns=True),
        Site("secret.secret", D(["secret", "secret"], "Bad_N")),
    ]


def price_sites() -> list[Site]:
    return [
        Site('match["Bad"]', D(["match", "Bad"], "x"), KI("match", "Bad", "x")),
        Site('match["zone"]', D(["match", "zone"], "x" * 256), KI("match", "zone", "x" * 256)),
        Site("cpu_core_hour", D(["cpu_core_hour"], "1e3"), K("cpu_core_hour", "1e3")),
        Site("memory_gib_hour", D(["memory_gib_hour"], "x"), K("memory_gib_hour", "x")),
        Site("disk_gib_month", D(["disk_gib_month"], "-1"), K("disk_gib_month", "-1")),
    ]


def sheet_sites() -> list[Site]:
    sites = [Site("currency", D(["currency"], "usd"), K("currency", "usd")), Site("basis", D(["basis"], "weekly"), K("basis", "weekly"))]
    sites += [Site("rules", X(["rules"]), K("rules", []), group="rules", owns=True), Site("rules", D(["rules"], []), group="rules", owns=True)]
    for index in (0, 1, 2):
        sites += under(price_sites(), f"rules[{index}]", ["rules", index])
    return sites


class Table:
    def __init__(self, name: str, base: str, sites: list[Site]) -> None:
        self.name = name
        self.cls = CLASS_OF[base]
        self.kw = KW[base]
        self.sites = sites

    def base_doc(self) -> dict[str, Any]:
        return copy.deepcopy(BASE_OBJECTS_BY_KEY[self.name].to_dict())

    def doc_sites(self) -> list[Site]:
        return [s for s in self.sites if s.doc is not None]

    def kw_sites(self) -> list[Site]:
        return [s for s in self.sites if s.kw is not None]


TABLES = [
    Table("PodSpec", "PodSpec", pod_sites()),
    Table("Metric (cpu)", "Metric.cpu", metric_cpu_sites()),
    Table("Metric (custom)", "Metric.custom", metric_custom_sites()),
    Table("Autoscale", "Autoscale", autoscale_sites()),
    Table("Route", "Route", route_sites()),
    Table("Volume", "Volume", volume_sites()),
    Table("Handler", "Handler", handler_sites()),
    Table("App (autoscale)", "App.autoscale", app_doc_sites("autoscale")),
    Table("App (fixed scale)", "App.fixed", app_doc_sites("fixed")),
    Table("App (handlers only)", "App.handlers-only", app_doc_sites("handlers-only")),
    Table("Connection", "Connection", connection_sites()),
    Table("Cron", "Cron", cron_sites()),
    Table("Webhook", "Webhook", webhook_sites()),
    Table("Price", "Price", price_sites()),
    Table("PriceSheet", "PriceSheet", sheet_sites()),
]
BASE_OBJECTS_BY_KEY = {
    "PodSpec": BASE_OBJECTS["PodSpec"], "Metric (cpu)": BASE_OBJECTS["Metric.cpu"], "Metric (custom)": BASE_OBJECTS["Metric.custom"],
    "Autoscale": BASE_OBJECTS["Autoscale"], "Route": BASE_OBJECTS["Route"], "Volume": BASE_OBJECTS["Volume"], "Handler": BASE_OBJECTS["Handler"],
    "App (autoscale)": BASE_OBJECTS["App.autoscale"], "App (fixed scale)": BASE_OBJECTS["App.fixed"],
    "App (handlers only)": BASE_OBJECTS["App.handlers-only"], "Connection": BASE_OBJECTS["Connection"], "Cron": BASE_OBJECTS["Cron"],
    "Webhook": BASE_OBJECTS["Webhook"], "Price": BASE_OBJECTS["Price"], "PriceSheet": BASE_OBJECTS["PriceSheet"],
}
TABLE_BY_NAME = {t.name: t for t in TABLES}


# ══ running a table ═══════════════════════════════════════════════════════════════════════════════════════════════════


def outcome(build: Callable[[], Any]) -> str:
    """The path the error names, or what else happened."""
    try:
        build()
    except nca.ValidationError as error:
        if type(error) is not nca.ValidationError:
            return f"{type(error).__name__} instead of ValidationError"
        if error.path is None or not error.message.startswith(f"{error.path}: "):
            return f"path {error.path!r} with message {error.message!r}"
        return error.path
    except Exception as error:  # noqa: BLE001
        return f"{type(error).__name__}: {error}"
    return "accepted"


def doc_build(table: Table, chosen: list[Site]) -> dict[str, Any]:
    doc = table.base_doc()
    for site in reversed(chosen):  # the later site first: where two overlap the earlier one survives
        assert site.doc is not None
        site.doc(doc)
    return doc


def kw_args(table: Table, chosen: list[Site]) -> dict[str, Any]:
    kw = dict(table.kw)
    for site in reversed(chosen):
        assert site.kw is not None
        site.kw(kw)
    return kw


def run_single(table: Table, via: str, site: Site) -> str:
    if via == "from_dict":
        doc = doc_build(table, [site])
        return outcome(lambda: table.cls.from_dict(doc))
    kw = kw_args(table, [site])
    return outcome(lambda: table.cls(**kw))


def pair_results(table: Table, via: str) -> list[tuple[Site, Site, str]]:
    sites = table.doc_sites() if via == "from_dict" else table.kw_sites()
    results = []
    for a, b in itertools.combinations(sites, 2):
        if conflict(a, b):
            continue
        if via == "from_dict":
            doc = doc_build(table, [a, b])
            got = outcome(lambda: table.cls.from_dict(doc))
        else:
            kw = kw_args(table, [a, b])
            got = outcome(lambda: table.cls(**kw))
        results.append((a, b, got))
    return results


def pair_problems(table: Table, via: str, *, reverse: bool = False, skip: frozenset[tuple[str, str]] = frozenset()) -> list[str]:
    problems = []
    for a, b, got in pair_results(table, via):
        if (a.path, b.path) in skip:
            continue
        want = b.path if reverse else a.path
        if got != want:
            problems.append(f"{a.path}  +  {b.path}: wanted {want}, got {got}")
    return problems


def shown(problems: list[str], total: int | None = None) -> str:
    return f"{len(problems)} problem(s):\n  " + "\n  ".join(problems[:25])


# Pairs known to fail because the product is wrong (see the PRODUCT comments of ``KnownDefects``); the main pair tests leave them out so
# that they still guard every other pair, and ``KnownDefects`` runs them with ``expectedFailure``.
KNOWN: dict[tuple[str, str], frozenset[tuple[str, str]]] = {}


def skipped(table: Table, via: str) -> frozenset[tuple[str, str]]:
    return KNOWN.get((table.name, via), frozenset())


class TestSingleDefects(unittest.TestCase):
    """Each site alone: the error names the site's own path (so every pair below puts two real defects together)."""

    def test_every_doc_site_alone_is_refused_at_its_own_path_through_from_dict(self) -> None:
        problems = []
        for table in TABLES:
            self.assertEqual(outcome(lambda: table.cls.from_dict(table.base_doc())), "accepted", f"the base of {table.name} is valid")
            for site in table.doc_sites():
                got = run_single(table, "from_dict", site)
                if got != site.path:
                    problems.append(f"{table.name}: {site.path} -> {got}")
        self.assertEqual(problems, [], shown(problems))

    def test_every_keyword_site_alone_is_refused_at_its_own_path_through_the_constructor(self) -> None:
        problems = []
        for table in TABLES:
            self.assertEqual(outcome(lambda: table.cls(**table.kw)), "accepted", f"the base of {table.name} is valid")
            for site in table.kw_sites():
                got = run_single(table, "kw", site)
                if got != site.path:
                    problems.append(f"{table.name}: {site.path} -> {got}")
        self.assertEqual(problems, [], shown(problems))

    def test_the_tables_hold_the_sites_in_the_oracle_order_of_their_class(self) -> None:
        """The first path segment of each class's own sites follows ORACLE (nested sites are listed under their field)."""
        for table, oracle in (("PodSpec", "PodSpec"), ("Autoscale", "Autoscale"), ("Route", "Route"), ("Volume", "Volume"),
                              ("Handler", "Handler"), ("Connection", "Connection"), ("Cron", "Cron"), ("Webhook", "Webhook"),
                              ("Price", "Price"), ("PriceSheet", "PriceSheet"), ("App (autoscale)", "App"), ("App (fixed scale)", "App")):
            with self.subTest(table):
                fields = [re.match(r"\w+", site.path).group(0) for site in TABLE_BY_NAME[table].sites]  # type: ignore[union-attr]
                seen: list[str] = []
                for name in fields:
                    if not seen or seen[-1] != name:
                        seen.append(name)
                position = [ORACLE[oracle].index(name) for name in seen]
                self.assertEqual(position, sorted(position), f"{seen} is not in the order of {ORACLE[oracle]}")
        for table, oracle in (("Metric (cpu)", "Metric (cpu, memory)"), ("Metric (custom)", "Metric (custom)")):
            seen = []
            for site in TABLE_BY_NAME[table].sites:
                if not seen or seen[-1] != site.path:
                    seen.append(site.path)
            self.assertEqual(seen, [n for n in ORACLE[oracle] if n in seen])


class TestEveryPair(unittest.TestCase):
    """PYCOR-006, decisions 59 and 63: for every pair of defects the error names the earlier field's path, on every construction path."""

    maxDiff = None


def _make_pair_test(table: Table, via: str) -> Callable[[TestEveryPair], None]:
    def test(self: TestEveryPair) -> None:
        results = pair_results(table, via)
        self.assertGreater(len(results), 0)
        problems = pair_problems(table, via, skip=skipped(table, via))
        self.assertEqual(problems, [], f"of {len(results)} pairs: {shown(problems)}")

    return test


for _table in TABLES:
    for _via in ("from_dict", "kw"):
        if _via == "kw" and not _table.kw_sites():
            continue
        _slug = re.sub(r"\W+", "_", _table.name.lower()).strip("_")
        _name = f"test_pycor_006_every_pair_of_defects_{_slug}_{'keywords' if _via == 'kw' else 'from_dict_and_nested_in_its_parent'}"
        setattr(TestEveryPair, _name, _make_pair_test(_table, _via))


class TestPeeling(unittest.TestCase):
    """All defects at once: the first in document order is reported; fixing it shows the next, to the last. The keys of the document and
    of every object in it are given in 20 different random orders: the answer never changes."""

    def test_pycor_006_with_every_defect_in_place_each_next_one_is_reported_in_turn_in_any_key_order(self) -> None:
        problems = []
        for table in TABLES:
            sites = table.doc_sites()
            for start in range(len(sites)):
                chosen = [s for s in sites[start:]]
                doc = doc_build(table, chosen)
                for seed in range(20):
                    got = outcome(lambda: table.cls.from_dict(reshuffled(doc, random.Random(seed))))
                    if got != sites[start].path:
                        problems.append(f"{table.name}: defects from {sites[start].path} on, key order {seed}: got {got}")
                        break
        self.assertEqual(problems, [], shown(problems))

    def test_pycor_006_the_same_by_keyword_in_any_order_of_the_arguments(self) -> None:
        problems = []
        for table in TABLES:
            sites = table.kw_sites()
            for start in range(len(sites)):
                kw = kw_args(table, sites[start:])
                for seed in range(20):
                    names = list(kw)
                    random.Random(seed).shuffle(names)
                    got = outcome(lambda: table.cls(**{n: kw[n] for n in names}))
                    if got != sites[start].path:
                        problems.append(f"{table.name}: defects from {sites[start].path} on, argument order {seed}: got {got}")
                        break
        self.assertEqual(problems, [], shown(problems))


def reshuffled(value: Any, rng: random.Random) -> Any:
    if isinstance(value, dict):
        names = list(value)
        rng.shuffle(names)
        return {name: reshuffled(value[name], rng) for name in names}
    if isinstance(value, list):
        return [reshuffled(item, rng) for item in value]
    return value


# ══ the negative controls ═════════════════════════════════════════════════════════════════════════════════════════════


class TestNegativeControls(unittest.TestCase):
    def test_the_same_pairs_with_the_oracle_order_reversed_fail_every_pair(self) -> None:
        """The harness can fail: with each pair's expected path swapped to the later field, every pair the real order passes fails."""
        for table in TABLES:
            for via in ("from_dict", "kw"):
                if via == "kw" and not table.kw_sites():
                    continue
                with self.subTest(table.name, via=via):
                    results = pair_results(table, via)
                    straight = pair_problems(table, via)
                    reverse = pair_problems(table, via, reverse=True)
                    self.assertEqual(len(straight) + len(reverse), len(results) + len([r for r in results if r[2] not in (r[0].path, r[1].path)]),
                                     "every pair is answered at the earlier path, or at neither path, never at the later one")
                    self.assertGreaterEqual(len(reverse), len(results) - len(straight), "reversed: every correct answer is now a failure")

    def test_a_podspec_that_checks_health_before_the_fields_in_front_of_it_is_caught(self) -> None:
        original = PodSpec.__init__

        def health_first(self: Any, image: Any, **kw: Any) -> None:
            health = kw.get("health")
            if health is not None and (not isinstance(health, str) or not health.startswith("/")):
                raise nca.ValidationError("health: must be an HTTP path starting with \"/\"", path="health")
            original(self, image, **kw)

        table = TABLE_BY_NAME["PodSpec"]
        self.assertEqual(pair_problems(table, "from_dict"), [])
        with mock.patch.object(PodSpec, "__init__", health_first):
            caught = pair_problems(table, "from_dict")
            caught_kw = pair_problems(table, "kw")
        self.assertTrue(caught and caught_kw)
        self.assertTrue(all("  +  health:" in p for p in caught), caught[:3])
        self.assertTrue(any("image  +  health:" in p for p in caught))

    def test_a_pricesheet_that_checks_rules_before_basis_is_caught_the_way_the_old_defect_showed(self) -> None:
        original = PriceSheet.__init__

        def rules_first(self: Any, *, currency: Any = "USD", rules: Any, basis: Any = "reserved+burst") -> None:
            if not rules:
                raise nca.ValidationError("rules: must not be empty", path="rules")
            original(self, currency=currency, rules=rules, basis=basis)

        table = TABLE_BY_NAME["PriceSheet"]
        with mock.patch.object(PriceSheet, "__init__", rules_first):
            caught = pair_problems(table, "from_dict")
        self.assertTrue(any(p.startswith("basis  +  rules") for p in caught), caught[:5])


# ══ collections, maps, duplicates, required fields, depths, relating rules ═════════════════════════════════════════════


def app_doc(**changes: Any) -> dict[str, Any]:
    """The valid autoscaled app's document with ``changes`` (dotted names into dicts, ``[i]`` into lists)."""
    doc = copy.deepcopy(BASE_OBJECTS["App.autoscale"].to_dict())
    for dotted, value in changes.items():
        keys: list[Any] = []
        for part in re.findall(r"[^.\[\]]+", dotted):
            keys.append(int(part) if part.isdigit() else part)
        D(keys, value)(doc)
    return doc


class Case(unittest.TestCase):
    def at(self, path: str, build: Callable[[], Any], message: str = "") -> None:
        with self.assertRaises(nca.ValidationError, msg=message) as caught:
            build()
        error = caught.exception
        self.assertEqual(error.path, path, f"{message}: {error.message}")
        self.assertTrue(error.message.startswith(f"{path}: "), error.message)


class TestCollections(Case):
    def test_pycor_006_the_first_defective_item_in_index_order_whatever_its_field(self) -> None:
        # routes[0].https (field 3 of item 0) comes before routes[1].domain (field 1 of item 1); routes[1].path before routes[2].domain
        routes = lambda *docs: app_doc(routes=list(docs))  # noqa: E731
        good = {"domain": "a.example.com", "path": "/", "https": True}
        self.at("routes[0].https", lambda: App.from_dict(routes({**good, "https": "yes"}, {**good, "domain": "Bad"})))
        self.at("routes[1].path", lambda: App.from_dict(routes(good, {**good, "domain": "b.example.com", "path": "x"}, {**good, "domain": "Bad"})))
        self.at("routes[2].domain", lambda: App.from_dict(routes(good, {**good, "domain": "b.example.com"}, {**good, "domain": "Bad"})))
        for position in range(4):
            items = [{**good, "domain": f"r{n}.example.com"} for n in range(4)]
            items[position]["domain"] = "Bad"
            items[(position + 1) % 4]["path"] = "x"
            first = min(position, (position + 1) % 4)
            wanted = f"routes[{first}].domain" if first == position else f"routes[{first}].path"
            self.at(wanted, lambda items=items: App.from_dict(routes(*items)))

    def test_pycor_006_the_first_defective_handler_and_the_first_defective_rule_in_index_order(self) -> None:
        pod = POD.to_dict()
        bad_pod = {**pod, "image": "A b"}
        handlers = lambda *docs: app_doc(handlers=list(docs))  # noqa: E731
        self.at("handlers[0].timeout", lambda: App.from_dict(handlers({"event": "app.*", "pod_spec": pod, "timeout": 0}, {"event": "nope.*", "pod_spec": bad_pod})))
        self.at("handlers[1].event", lambda: App.from_dict(handlers({"event": "app.*", "pod_spec": pod, "timeout": 1000},
                                                                  {"event": "nope.*", "pod_spec": bad_pod, "timeout": 0})))
        rules = lambda *docs: Autoscale.from_dict({"min": 1, "max": 3, "rules": list(docs)})  # noqa: E731
        self.at("rules[0].max_age", lambda: rules({"type": "custom", "name": "a", "target": 1, "source": "external", "max_age": 0},
                                                 {"type": "custom", "name": "1b", "target": 0, "source": "push"}))
        self.at("rules[1].name", lambda: rules({"type": "cpu", "target": 50}, {"type": "custom", "name": "1b", "target": 0, "source": "push"}))
        self.at("events[1]", lambda: Webhook.from_dict({"name": "w", "url": "https://h.example.com", "events": ["app.*", "nope.*", "also.nope"],
                                                        "secret": {"secret": "k"}}))

    def test_pycor_006_a_repeat_is_reported_at_the_later_item_and_at_the_first_repeat_in_index_order(self) -> None:
        good = {"domain": "a.example.com", "path": "/", "https": True}
        other = {"domain": "b.example.com", "path": "/", "https": True}
        self.at("routes[2]", lambda: App.from_dict(app_doc(routes=[good, other, good, other])))
        self.at("routes[2]", lambda: App.from_dict(app_doc(routes=[good, other, other, good])))
        pod = POD.to_dict()
        handler = lambda event: {"event": event, "pod_spec": pod, "timeout": 1000}  # noqa: E731
        self.at("handlers[2].event", lambda: App.from_dict(app_doc(handlers=[handler("app.*"), handler("run.*"), handler("app.*"), handler("run.*")])))
        self.at("events[2]", lambda: Webhook(name="w", url="https://h.example.com", events=["app.*", "run.*", "run.*", "app.*"], secret=Secret("k")))
        self.at("rules[3].name", lambda: Autoscale(max=3, rules=[Metric.custom("a", target=1, source="external"), Metric.custom("b", target=1, source="external"),
                                                                   Metric.custom("c", target=1, source="external"), Metric.custom("b", target=1, source="external")]))
        self.at("rules[2].type", lambda: Autoscale(max=3, rules=[Metric.cpu(target=1), Metric.memory(target=1), Metric.memory(target=2), Metric.cpu(target=3)]))

    def test_pycor_006_a_repeat_is_reported_at_the_items_leading_field_before_its_later_fields(self) -> None:
        pod = POD.to_dict()
        good_route = {"domain": "a.example.com", "path": "/", "https": True}
        # a route: (domain, path) repeated, then https wrong: the route itself, not https
        self.at("routes[1]", lambda: App.from_dict(app_doc(routes=[good_route, {**good_route, "https": "yes"}])))
        # a handler: event repeated, then pod_spec.image and timeout wrong
        self.at("handlers[1].event", lambda: App.from_dict(app_doc(handlers=[{"event": "app.*", "pod_spec": pod, "timeout": 1000},
                                                                              {"event": "app.*", "pod_spec": {**pod, "image": "A b"}, "timeout": 0}])))
        # a volume: name repeated, then type, size and retain wrong
        volume = {"name": "data", "type": "persistent", "size": 1073741824, "retain": True}
        self.at('volumes["/b"].name', lambda: App.from_dict(app_doc(volumes={"/a": volume, "/b": {"name": "data", "type": "weird", "size": 0, "retain": "yes"}})))
        # a rule: a second cpu rule, then its target wrong; a repeated custom name, then its target wrong
        self.at("rules[1].type", lambda: Autoscale.from_dict({"min": 1, "max": 3, "rules": [{"type": "cpu", "target": 50}, {"type": "cpu", "target": 0}]}))
        custom = {"type": "custom", "name": "q", "target": 1, "source": "external"}
        self.at("rules[1].name", lambda: Autoscale.from_dict({"min": 1, "max": 3, "rules": [custom, {**custom, "target": 0, "max_age": 0}]}))
        # an earlier item's defect still comes first
        self.at("handlers[0].timeout", lambda: App.from_dict(app_doc(handlers=[{"event": "app.*", "pod_spec": pod, "timeout": 0},
                                                                                {"event": "app.*", "pod_spec": pod, "timeout": 1000}])))

    def test_pycor_006_a_volume_name_repeated_by_paths_is_reported_at_the_later_path_in_key_order(self) -> None:
        volume = {"name": "data", "type": "ephemeral", "size": None, "retain": True}
        self.at('volumes["/b"].name', lambda: App.from_dict(app_doc(volumes={"/b": volume, "/a": volume})))
        self.at('volumes["/b"].name', lambda: App.from_dict(app_doc(volumes={"/a": volume, "/c": volume, "/b": volume})))
        self.at('volumes["/data2"].name', lambda: App(id="a", pod_spec=POD, volumes={"/data2": Volume("data"), "/data1": Volume("data")}))


class TestMaps(Case):
    """v2.md 5: map entries (``env``, ``volumes``, ``labels``) by key. The daemon's maps are ordered by key (ascending, by code point), so
    the first defective entry is the smallest key, whatever the order the caller built the map in."""

    def test_pycor_006_env_by_name_in_any_insertion_order(self) -> None:
        entries = {"Z_NUL": "a\x00", "1BAD": "v", "PORT": "1", "NCA_X": "1", "M_NUL": "b\x00", "OK": "fine"}
        sorted_first = sorted(entries)[0]
        self.assertEqual(sorted_first, "1BAD")
        for perm in itertools.islice(itertools.permutations(entries), 0, 720, 7):
            given = {name: entries[name] for name in perm}
            self.at('env["1BAD"]', lambda given=given: PodSpec("nginx", env=given))
            self.at('pod_spec.env["1BAD"]', lambda given=given: App.from_dict(app_doc(**{"pod_spec.env": given})))
        for removed in ("1BAD", "NCA_X", "M_NUL", "PORT", "Z_NUL"):
            entries.pop(removed)
            first = sorted(set(entries) - {"OK"})
            if not first:
                break
            self.at(f'env["{first[0]}"]', lambda given=dict(reversed(entries.items())): PodSpec("nginx", env=given))

    def test_pycor_006_env_names_are_ordered_by_code_point(self) -> None:
        self.at('env["ß"]', lambda: PodSpec("nginx", env={"é": "v", "ß": "v"}))
        self.at('env["9"]', lambda: PodSpec("nginx", env={"_": "v", "A": "v", "9": "v", "a": "v", "ß": "v"}))

    def test_pycor_006_within_one_env_entry_the_name_rules_come_before_the_value(self) -> None:
        with self.assertRaises(nca.ValidationError) as name_first:
            PodSpec("nginx", env={"1BAD": "a\x00"})
        self.assertEqual(name_first.exception.path, 'env["1BAD"]')
        self.assertIn("name", name_first.exception.message)
        self.assertNotIn("NUL", name_first.exception.message)
        with self.assertRaises(nca.ValidationError) as reserved_first:
            PodSpec("nginx", env={"PORT": "a\x00"})
        self.assertIn("PORT", reserved_first.exception.message)
        self.assertNotIn("NUL", reserved_first.exception.message)
        with self.assertRaises(nca.ValidationError) as value:
            PodSpec("nginx", env={"OK": "a\x00"})
        self.assertIn("NUL", value.exception.message)
        # a bad Secret reference: the name rules first, then the reference
        with self.assertRaises(nca.ValidationError) as ref:
            PodSpec.from_dict({"image": "nginx", "env": {"1BAD": {"secret": "Bad_N"}}})
        self.assertEqual(ref.exception.path, 'env["1BAD"]')

    def test_pycor_006_labels_by_key_in_any_insertion_order_for_an_app_a_cron_and_a_price(self) -> None:
        labels = {"zz": "x" * 256, "Bad": "v", "mid": "a\x01", "aa": "ok"}
        self.assertEqual(sorted(labels)[0], "Bad")
        for perm in itertools.permutations(labels):
            given = {name: labels[name] for name in perm}
            self.at('labels["Bad"]', lambda given=given: App("a", pod_spec=POD, labels=given))
            self.at('labels["Bad"]', lambda given=given: Cron("c", pod_spec=POD, labels=given))
            self.at('match["Bad"]', lambda given=given: Price(match=given))
            self.at('labels["Bad"]', lambda given=given: App.from_dict(app_doc(labels=given)))
        self.at('labels["mid"]', lambda: App("a", pod_spec=POD, labels={"zz": "x" * 256, "mid": "a\x01", "aa": "ok"}))
        self.at('labels["zz"]', lambda: App("a", pod_spec=POD, labels={"zz": "x" * 256, "aa": "ok"}))

    def test_pycor_006_volumes_by_path_first_the_path_then_the_name_then_the_volume(self) -> None:
        vol = Volume("data").to_dict()
        bad_name = {**vol, "name": "Bad_N"}
        bad_type = {**vol, "name": "other", "type": "weird"}
        for mounts in itertools.permutations(["/c", "/a", "/b"]):
            docs = {"/c": bad_type, "/a": vol, "/b": bad_name}
            self.at('volumes["/b"].name', lambda mounts=mounts: App.from_dict(app_doc(volumes={m: docs[m] for m in mounts})))
        # the key "x" (not absolute) before the path "/x": "/x" < "x" by code point
        self.at('volumes["/x"].name', lambda: App.from_dict(app_doc(volumes={"x": vol, "/x": bad_name})))
        self.at('volumes["/a/"]', lambda: App.from_dict(app_doc(volumes={"/b/": bad_name, "/a/": vol})))

    def test_pycor_006_a_map_defect_comes_before_the_next_field_and_after_the_one_before(self) -> None:
        pod = {"image": "nginx", "env": {"1BAD": "v"}, "command": [], "health": "h", "metrics_port": 0}
        self.at('env["1BAD"]', lambda: PodSpec.from_dict(pod))
        self.at("max_memory", lambda: PodSpec.from_dict({**pod, "max_memory": 0}))
        self.at("command", lambda: PodSpec.from_dict({**pod, "env": {"OK": "v"}}))
        self.at('labels["Bad"]', lambda: App.from_dict(app_doc(labels={"Bad": "x"}, handlers=[{"event": "nope.*", "pod_spec": POD.to_dict()}])))
        self.at('volumes["/data"].size', lambda: App.from_dict(app_doc(volumes={"/data": {"name": "data", "type": "persistent", "size": 0, "retain": True}},
                                                                       labels={"Bad": "x"})))

    def test_pycor_006_a_key_that_is_not_a_string_is_a_defect_of_the_map_itself(self) -> None:
        self.at("env", lambda: PodSpec("nginx", env={1: "v", "A": "x\x00"}))  # type: ignore[dict-item]
        self.at("labels", lambda: App("a", pod_spec=POD, labels={1: "v", "Bad": "x"}))  # type: ignore[dict-item]


class TestRequiredFields(Case):
    """A missing required field is a defect at its own place in the order: an earlier defect wins over it, it wins over a later one."""

    def test_pycor_006_each_required_field_by_hand(self) -> None:
        pod = POD.to_dict()
        self.at("id", lambda: App.from_dict({"pod_spec": {"image": "A b"}}))
        self.at("pod_spec.image", lambda: App.from_dict({"id": "web", "pod_spec": {"port": 0}}))
        self.at("id", lambda: App.from_dict({"scale": -1}))
        self.at("scale", lambda: App.from_dict({"id": "web", "pod_spec": pod, "scale": -1, "routes": [{"domain": "Bad"}]}))
        self.at("max", lambda: Autoscale.from_dict({"min": -0, "rules": [{"type": "cpu", "target": 0}]}))
        self.at("min", lambda: Autoscale.from_dict({"min": -1, "rules": []}))
        self.at("domain", lambda: Route.from_dict({"path": "a", "https": "yes"}))
        self.at("path", lambda: Route.from_dict({"domain": "a.example.com", "path": "a"}))
        self.at("name", lambda: Volume.from_dict({"type": "weird"}))
        self.at("event", lambda: Handler.from_dict({"pod_spec": {"image": "A b"}}))
        self.at("pod_spec", lambda: Handler.from_dict({"event": "app.*", "timeout": 0}))
        self.at("source", lambda: Connection.from_dict({"target": "Bad_ID", "protocol": "icmp"}))
        self.at("target", lambda: Connection.from_dict({"source": "api", "protocol": "icmp"}))
        self.at("cron_id", lambda: Cron.from_dict({"pod_spec": {"image": "A b"}, "retries": -1}))
        self.at("pod_spec", lambda: Cron.from_dict({"cron_id": "c", "retries": -1}))
        self.at("name", lambda: Webhook.from_dict({"url": "http://x", "events": [], "secret": "plain"}))
        self.at("url", lambda: Webhook.from_dict({"name": "w", "events": [], "secret": "plain"}))
        self.at("events", lambda: Webhook.from_dict({"name": "w", "url": "https://h.example.com", "secret": {"secret": "Bad_N"}}))
        self.at("secret", lambda: Webhook.from_dict({"name": "w", "url": "https://h.example.com", "events": ["app.*"]}))
        self.at("secret", lambda: Secret.from_dict({}))
        self.at("image", lambda: PodSpec.from_dict({"port": 0}))
        self.at("rules", lambda: PriceSheet.from_dict({"currency": "USD"}))
        self.at("basis", lambda: PriceSheet.from_dict({"currency": "USD", "basis": "weekly"}))
        self.at("currency", lambda: PriceSheet.from_dict({"currency": "usd"}))
        self.at("type", lambda: Metric.from_dict({"target": 0}))
        self.at("target", lambda: Metric.from_dict({"type": "cpu", "name": "x"}))
        self.at("name", lambda: Metric.from_dict({"type": "custom", "target": 0, "source": "push"}))

    def test_pycor_006_a_missing_field_inside_a_nested_object_has_the_parents_prefix_and_the_parents_order(self) -> None:
        pod = POD.to_dict()
        self.at("pod_spec.image", lambda: App.from_dict({"id": "web", "pod_spec": {}, "scale": -1}))
        self.at("scale.max", lambda: App.from_dict({"id": "web", "pod_spec": pod, "scale": {"min": 1}, "labels": {"Bad": "x"}}))
        self.at("routes[0].domain", lambda: App.from_dict({"id": "web", "pod_spec": pod, "routes": [{"path": "a"}], "labels": {"Bad": "x"}}))
        self.at('volumes["/d"].name', lambda: App.from_dict({"id": "web", "pod_spec": pod, "volumes": {"/d": {"type": "weird"}}}))
        self.at("handlers[0].pod_spec", lambda: App.from_dict({"id": "web", "pod_spec": pod, "handlers": [{"event": "app.*", "timeout": 0}]}))
        self.at("handlers[1].event", lambda: App.from_dict({"id": "web", "pod_spec": pod, "handlers": [{"event": "app.*", "pod_spec": pod}, {"pod_spec": {}}]}))
        self.at("scale.rules[0].type", lambda: App.from_dict({"id": "web", "pod_spec": pod, "scale": {"max": 3, "rules": [{"target": 0}]}}))
        self.at("scale.rules[0].target", lambda: App.from_dict({"id": "web", "pod_spec": pod, "scale": {"max": 3, "rules": [{"type": "cpu"}, {"type": "x"}]}}))
        self.at('pod_spec.env["K"].secret', lambda: App.from_dict({"id": "web", "pod_spec": {"image": "nginx", "env": {"K": {}}}}))
        self.at("secret.secret", lambda: Webhook.from_dict({"name": "w", "url": "https://h.example.com", "events": ["app.*"], "secret": {}}))


class TestThreeDepths(Case):
    """Defects at three depths: the parent's own field, a field of an object inside it, a field of an object inside that. The first in
    document order wins; a parent's earlier field wins over a nested object's field, a nested object's field wins over the parent's later
    one."""

    # (path, document change) at depth 0 (the app), 1 (an object of the app) and 2 (an object of that object)
    DEPTH0 = [("id", {"id": "Bad_ID"}), ("scale", {"scale": -1}), ("labels[\"Bad\"]", {"labels": {"Bad": "x"}})]
    DEPTH1 = [("pod_spec.port", {"pod_spec.port": 0}), ("routes[0].domain", {"routes[0].domain": "Bad"}),
              ('volumes["/data"].name', {'volumes./data.name': "Bad_Name"})]
    DEPTH2 = [("handlers[0].pod_spec.image", {"handlers[0].pod_spec.image": "A b"}), ('pod_spec.env["1X"]', {"pod_spec.env": {"1X": "v"}}),
              ("handlers[1].pod_spec.env[\"1X\"]", {"handlers[1].pod_spec.env": {"1X": "v"}})]

    ORDER = ["id", "pod_spec.port", 'pod_spec.env["1X"]', "scale", "routes[0].domain", 'volumes["/data"].name', 'labels["Bad"]',
             "handlers[0].pod_spec.image", 'handlers[1].pod_spec.env["1X"]']

    def test_pycor_006_every_triple_of_one_defect_from_each_depth_reports_the_first_in_document_order(self) -> None:
        problems = []
        triples = 0
        for d0, d1, d2 in itertools.product(self.DEPTH0, self.DEPTH1, self.DEPTH2):
            chosen = sorted([d0, d1, d2], key=lambda item: self.ORDER.index(item[0]) if item[0] in self.ORDER else -1)
            doc = app_doc()
            for _, changes in (d2, d1, d0):
                for dotted, value in changes.items():
                    D(_keys(dotted), value)(doc)
            wanted = min((d0, d1, d2), key=lambda item: self.ORDER.index(item[0]))[0]
            got = outcome(lambda: App.from_dict(doc))
            triples += 1
            if got != wanted:
                problems.append(f"{d0[0]} + {d1[0]} + {d2[0]}: wanted {wanted}, got {got}")
        self.assertEqual(triples, 27)
        self.assertEqual(problems, [], shown(problems))

    def test_pycor_006_a_parents_earlier_field_wins_over_a_nested_objects_field_by_keyword_too(self) -> None:
        pod = POD
        self.at("id", lambda: App(id="Bad_ID", pod_spec=pod, scale=-1, labels={"Bad": "x"}))
        self.at("scale", lambda: App(id="web", pod_spec=pod, scale=-1, routes=[Route("a.example.com"), Route("a.example.com")], labels={"Bad": "x"}))
        self.at("routes[1]", lambda: App(id="web", pod_spec=pod, routes=[Route("a.example.com"), Route("a.example.com")], labels={"Bad": "x"}))
        self.at("scale.rules[0].source", lambda: App(id="web", pod_spec=PodSpec("nginx"), scale=Autoscale(max=3, rules=[Metric.custom("q", target=1)]),
                                                     labels={"Bad": "x"}))
        self.at("pod_spec", lambda: App(id="web", pod_spec="x", scale=-1))  # type: ignore[arg-type]

    def test_pycor_006_the_same_in_a_cron_a_handler_and_a_webhook(self) -> None:
        bad_pod = {**POD.to_dict(), "memory": 1048576}
        cron = BASE_OBJECTS["Cron"].to_dict()
        self.at("cron_id", lambda: Cron.from_dict({**cron, "cron_id": "Bad_ID", "pod_spec": bad_pod, "labels": {"Bad": "x"}}))
        self.at("pod_spec.memory", lambda: Cron.from_dict({**cron, "pod_spec": bad_pod, "schedule": "30s", "labels": {"Bad": "x"}}))
        self.at("schedule", lambda: Cron.from_dict({**cron, "schedule": "30s", "labels": {"Bad": "x"}}))
        handler = BASE_OBJECTS["Handler"].to_dict()
        self.at("event", lambda: Handler.from_dict({**handler, "event": "nope.*", "pod_spec": bad_pod, "timeout": 0}))
        self.at("pod_spec.memory", lambda: Handler.from_dict({**handler, "pod_spec": bad_pod, "timeout": 0}))
        webhook = BASE_OBJECTS["Webhook"].to_dict()
        self.at("name", lambda: Webhook.from_dict({**webhook, "name": "Bad_Name", "events": [], "secret": {"secret": "Bad_N"}}))
        self.at("events", lambda: Webhook.from_dict({**webhook, "events": [], "secret": {"secret": "Bad_N"}}))
        self.at("secret.secret", lambda: Webhook.from_dict({**webhook, "secret": {"secret": "Bad_N"}}))


def _keys(dotted: str) -> list[Any]:
    return [int(part) if part.isdigit() else part for part in re.findall(r"[^.\[\]]+", dotted)]


class TestRelatingRules(Case):
    """Decision 63 and the table rows of v2.md 7 that relate two fields."""

    def test_pycor_006_min_1_max_0_is_reported_at_max_and_min_3_max_2_at_min(self) -> None:
        for build, prefix in ((lambda **kw: Autoscale(**kw), ""), (lambda **kw: Autoscale.from_dict(dict(kw)), ""),
                              (lambda **kw: App.from_dict(app_doc(scale=dict(kw))), "scale."),
                              # a built Autoscale refused itself before the App saw it: its own path, without the parent's prefix
                              (lambda **kw: App(id="web", pod_spec=POD, scale=Autoscale(**kw)), "")):
            with self.subTest(prefix=prefix or "(none)", kind=getattr(build, "__name__", "")):
                self.at(f"{prefix}max", lambda: build(min=1, max=0))
                self.at(f"{prefix}max", lambda: build(min=0, max=0, rules=[Metric.custom("q", target=1, source="external")] if prefix == "" else
                                                      [{"type": "cpu", "target": 50}]))
                self.at(f"{prefix}min", lambda: build(min=3, max=2))
                self.at(f"{prefix}min", lambda: build(min=2, max=1))
                self.at(f"{prefix}min", lambda: build(min=-1, max=0))

    def test_pycor_006_min_below_zero_and_max_below_one_each_at_their_own_field_min_first(self) -> None:
        self.at("min", lambda: Autoscale(min=-1, max=0))
        self.at("max", lambda: Autoscale(min=0, max=0, rules=[Metric.custom("q", target=1, source="external")]))
        self.at("scale.min", lambda: App.from_dict(app_doc(scale={"min": -1, "max": 0})))
        self.at("scale.max", lambda: App.from_dict(app_doc(scale={"min": 1, "max": 0, "rules": []})))

    def test_pycor_006_min_above_max_is_checked_after_the_own_rules_of_both_and_before_the_rules_field(self) -> None:
        self.at("min", lambda: Autoscale.from_dict({"min": 3, "max": 2, "rules": [{"type": "cpu", "target": 0}]}))
        self.at("min", lambda: Autoscale.from_dict({"min": 3, "max": 2, "rules": []}))
        self.at("min", lambda: Autoscale.from_dict({"min": 3, "max": 2, "scale_up_cooldown": 0}))
        self.at("scale.min", lambda: App.from_dict(app_doc(scale={"min": 3, "max": 2, "rules": [{"type": "cpu", "target": 0}]})))
        # the fields in front of scale still come first
        self.at("pod_spec.image", lambda: App.from_dict(app_doc(**{"scale": {"min": 3, "max": 2}, "pod_spec.image": "A b"})))
        self.at("id", lambda: App.from_dict(app_doc(**{"scale": {"min": 3, "max": 2}, "id": "Bad_ID"})))
        # and the fields after it come later
        self.at("scale.min", lambda: App.from_dict(app_doc(**{"scale": {"min": 3, "max": 2}, "routes[0].domain": "Bad", "labels": {"Bad": "x"}})))

    def test_pycor_006_a_custom_metrics_name_is_checked_before_its_target(self) -> None:
        self.at("name", lambda: Metric.custom("1bad", target=0))
        self.at("name", lambda: Metric("custom", name="1bad", target=0, source="external"))
        self.at("name", lambda: Metric("custom", target=0))
        self.at("target", lambda: Metric.custom("ok_name", target=0))
        self.at("name", lambda: Metric.from_dict({"type": "custom", "name": "1bad", "target": 0}))
        self.at("name", lambda: Metric.from_dict({"type": "custom", "name": 5, "target": 0}))
        self.at("rules[0].name", lambda: Autoscale.from_dict({"min": 1, "max": 3, "rules": [{"type": "custom", "name": "1bad", "target": 0}]}))
        self.at("scale.rules[1].name", lambda: App.from_dict(app_doc(scale={"min": 1, "max": 3, "rules": [
            {"type": "cpu", "target": 50}, {"type": "custom", "name": "1bad", "target": 0, "source": "external"}]})))
        # the type comes before the name; the name before the target; the target before aggregation, source and max_age
        self.at("type", lambda: Metric.from_dict({"type": "rate", "name": "1bad", "target": 0}))
        self.at("target", lambda: Metric.from_dict({"type": "custom", "name": "ok", "target": 0, "aggregation": "sum"}))
        self.at("aggregation", lambda: Metric.from_dict({"type": "custom", "name": "ok", "target": 1, "aggregation": "sum", "source": "push"}))
        self.at("source", lambda: Metric.from_dict({"type": "custom", "name": "ok", "target": 1, "source": "push", "max_age": 0}))

    def test_pycor_006_min_0_needs_an_external_total_rule_and_is_reported_at_min_after_the_rules_own_rules(self) -> None:
        cpu = {"type": "cpu", "target": 50}
        self.at("min", lambda: Autoscale(min=0, max=3, rules=[Metric.cpu(target=70)]))
        self.at("min", lambda: Autoscale(min=0, max=3, rules=[Metric.custom("q", target=1, aggregation="mean", source="external")]))
        self.at("min", lambda: Autoscale(min=0, max=3, rules=[Metric.custom("q", target=1, aggregation="total", source="app")]))
        self.at("scale.min", lambda: App.from_dict(app_doc(scale={"min": 0, "max": 3, "rules": [cpu]})))
        self.at("rules[0].target", lambda: Autoscale.from_dict({"min": 0, "max": 3, "rules": [{"type": "cpu", "target": 0}]}))
        self.at("rules[1].type", lambda: Autoscale.from_dict({"min": 0, "max": 3, "rules": [cpu, {"type": "cpu", "target": 1}]}))
        self.at("rules", lambda: Autoscale.from_dict({"min": 0, "max": 3, "rules": []}))
        self.at("min", lambda: Autoscale.from_dict({"min": 0, "max": 3, "rules": [cpu], "scale_up_cooldown": 0}))  # relates min and rules: before the cooldowns
        self.assertEqual(Autoscale(min=0, max=3, rules=[Metric.custom("q", target=1, aggregation="total", source="external")]).min, 0)

    def test_pycor_006_a_scraped_rule_needs_the_pod_specs_metrics_port_and_is_reported_at_the_rules_own_source(self) -> None:
        bare = {"image": "nginx"}
        scraped = {"type": "custom", "name": "q", "target": 1, "max_age": 0}
        self.at("scale.rules[0].source", lambda: App.from_dict({"id": "a", "pod_spec": bare, "scale": {"max": 3, "rules": [scraped]}}))
        self.at("scale.rules[0].source", lambda: App.from_dict({"id": "a", "pod_spec": bare, "scale": {"max": 3, "rules": [scraped, {"type": "cpu", "target": 0}]}}))
        self.at("scale.rules[0].target", lambda: App.from_dict({"id": "a", "pod_spec": bare, "scale": {"max": 3, "rules": [{**scraped, "target": 0}]}}))
        self.at("scale.rules[0].aggregation", lambda: App.from_dict({"id": "a", "pod_spec": bare, "scale": {"max": 3, "rules": [{**scraped, "aggregation": "sum"}]}}))
        self.at("scale.rules[0].max_age", lambda: App.from_dict({"id": "a", "pod_spec": bare, "scale": {"max": 3, "rules": [{**scraped, "source": "external"}]}}))
        self.at("pod_spec.port", lambda: App.from_dict({"id": "a", "pod_spec": {**bare, "port": 0}, "scale": {"max": 3, "rules": [scraped]}}))
        self.at("scale.rules[0].source", lambda: App(id="a", pod_spec=PodSpec("nginx"), scale=Autoscale(max=3, rules=[Metric.custom("q", target=1)]), labels={"Bad": "x"}))
        self.assertEqual(App(id="a", pod_spec=PodSpec("nginx", metrics_port=9100), scale=Autoscale(max=3, rules=[Metric.custom("q", target=1)])).id, "a")

    def test_pycor_006_the_last_price_rule_must_match_every_machine_and_that_is_checked_after_the_rules_own_fields(self) -> None:
        last = {"match": {"a": "b"}}
        self.at("rules[0].match", lambda: PriceSheet.from_dict({"rules": [last]}))
        self.at("rules[0].cpu_core_hour", lambda: PriceSheet.from_dict({"rules": [{**last, "cpu_core_hour": "x"}]}))
        self.at("rules[0].match[\"Bad\"]", lambda: PriceSheet.from_dict({"rules": [{"match": {"Bad": "x"}}]}))
        self.at("rules[0].disk_gib_month", lambda: PriceSheet.from_dict({"rules": [{"cpu_core_hour": "1", "disk_gib_month": "x"}, last]}))
        self.at("rules[1].match", lambda: PriceSheet.from_dict({"rules": [{"cpu_core_hour": "1"}, last]}))
        self.at("rules[0].match", lambda: PriceSheet(rules=[Price(match={"a": "b"})]))
        self.at("basis", lambda: PriceSheet.from_dict({"basis": "weekly", "rules": [last]}))

    def test_pycor_006_rules_that_relate_a_field_to_one_before_it_are_reported_at_the_later_field_as_the_daemon_does(self) -> None:
        """v2.md 7 rows: ``max_cpu >= cpu`` (at ``max_cpu``), ``max_memory >= memory`` (at ``max_memory``), ``metrics_port`` different from
        ``port`` (at ``metrics_port``), ``target`` different from ``source`` of a connection (at ``target``, ``connection.rs``), a
        ``timezone`` other than UTC needs a cron expression (at ``timezone``), a persistent volume needs a ``size`` (at ``size``).
        Decision 63's wording ("reported at the earlier field") is about ``min``/``max`` and the like; these rows name the later field and
        the daemon agrees. They still come after every field in front of them."""
        self.at("max_cpu", lambda: PodSpec("nginx", cpu=0.5, max_cpu=0.25))
        self.at("max_memory", lambda: PodSpec("nginx", memory="64Mi", max_memory="32Mi"))
        self.at("metrics_port", lambda: PodSpec("nginx", port=8080, metrics_port=8080))
        self.at("image", lambda: PodSpec("A b", cpu=0.5, max_cpu=0.25))
        self.at("memory", lambda: PodSpec("nginx", memory="1Mi", max_memory="32Ki"))
        self.at("max_cpu", lambda: PodSpec("nginx", cpu=0.5, max_cpu=0.25, max_memory=0))
        self.at("target", lambda: Connection("api", "api", protocol="icmp"))
        self.at("source", lambda: Connection("Bad_ID", "Bad_ID"))
        self.at("timezone", lambda: Cron("c", pod_spec=POD, schedule="5m", timezone="Europe/Madrid", retries=-1))
        self.at("timezone", lambda: Cron("c", pod_spec=POD, timezone="Europe/Madrid", app_id="Bad_ID"))
        self.at("schedule", lambda: Cron("c", pod_spec=POD, schedule="30s", timezone="Europe/Madrid"))
        self.at("size", lambda: Volume("data", type="persistent", retain="yes"))  # type: ignore[arg-type]
        self.at("type", lambda: Volume("data", type="weird", size=0))

    def test_pycor_006_a_handler_only_app_takes_no_scale_routes_or_volumes_each_reported_at_its_own_field_in_order(self) -> None:
        handler = Handler("app.*", pod_spec=POD)
        self.at("pod_spec", lambda: App("a", labels={"Bad": "x"}))
        self.at("pod_spec", lambda: App("a", scale=3, labels={"Bad": "x"}))
        self.at("scale", lambda: App("a", handlers=[handler], scale=3, routes=[Route("a.example.com")]))
        self.at("routes", lambda: App("a", handlers=[handler], routes=[Route("a.example.com")], volumes={"/d": Volume("v")}))
        self.at("volumes", lambda: App("a", handlers=[handler], volumes={"/d": Volume("v")}, labels={"Bad": "x"}))
        self.at("labels[\"Bad\"]", lambda: App("a", handlers=[handler], labels={"Bad": "x"}))
        self.at("id", lambda: App("Bad_ID", handlers=[handler], scale=3))
        doc = {"id": "a", "pod_spec": None, "scale": None, "routes": [], "volumes": {}, "labels": {}, "handlers": [{"event": "app.*", "pod_spec": POD.to_dict()}]}
        self.at("scale", lambda: App.from_dict({**doc, "scale": 3, "routes": [Route("a.example.com").to_dict()]}))
        self.at("pod_spec", lambda: App.from_dict({**doc, "handlers": [], "labels": {"Bad": "x"}}))

    def test_pycor_006_empty_collections_are_reported_at_their_field_before_the_fields_after_it(self) -> None:
        self.at("rules", lambda: Autoscale.from_dict({"max": 3, "rules": [], "scale_up_cooldown": 0}))
        self.at("events", lambda: Webhook.from_dict({"name": "w", "url": "https://h.example.com", "events": [], "secret": {"secret": "Bad_N"}}))
        self.at("command", lambda: PodSpec.from_dict({"image": "nginx", "command": [], "health": "h"}))
        self.at("rules", lambda: PriceSheet(rules=[]))


# ══ a batch ═══════════════════════════════════════════════════════════════════════════════════════════════════════════


class TestBatch(FakeCase):
    """``cluster.deploy(a, b)``: a defective declaration cannot be built, so the first argument's defect is the one raised and the call is
    never made; the arguments the call itself checks (not an ``App``, an app id passed twice) are reported in argument order. In every
    case nothing is sent: the local fake endpoint counts zero requests."""

    def setUp(self) -> None:
        super().setUp()
        self.client = self.cluster()
        self.fake.on("POST", "/v2/apps:deploy", ok(fx.DEPLOYMENT))

    def good(self, app_id: str) -> App:
        return App(app_id, pod_spec=PodSpec("nginx:1", memory="64Mi"))

    def test_pycor_006_the_first_arguments_defect_is_the_one_reported_and_no_request_is_sent(self) -> None:
        first = app_doc(**{"pod_spec.image": "A b"})  # at pod_spec.image
        second = app_doc(id="Bad_ID")  # at id: earlier in document order, but the second argument
        with self.assertRaises(nca.ValidationError) as caught:
            self.client.deploy(App.from_dict(first), App.from_dict(second))
        self.assertEqual(caught.exception.path, "pod_spec.image")
        with self.assertRaises(nca.ValidationError) as caught:
            self.client.deploy(*[App.from_dict(doc) for doc in (second, first)])
        self.assertEqual(caught.exception.path, "id")
        self.assertEqual(self.fake.requests, [])

    def test_pycor_006_a_good_first_app_is_not_sent_when_the_second_cannot_be_built(self) -> None:
        with self.assertRaises(nca.ValidationError) as caught:
            self.client.deploy(self.good("a"), App.from_dict(app_doc(id="b", **{"scale.max": 0})))
        self.assertEqual(caught.exception.path, "scale.max")
        self.assertEqual(self.fake.requests, [])
        self.client.apps.deploy  # the client still works
        self.client.deploy(self.good("a"), self.good("b"))
        self.assertEqual(len(self.fake.api_requests()), 1)

    def test_pycor_006_arguments_the_call_checks_itself_are_reported_in_argument_order(self) -> None:
        a = self.good("a")
        cases = [
            ("apps[1]", (a, {"id": "b"}, a)),  # a dict at 1, the repeated id at 2
            ("apps[1].id", (a, a, "not an app")),  # the repeated id at 1, a string at 2
            ("apps[0]", (5, a, a)),
            ("apps[2]", (a, self.good("b"), None)),
            ("apps[3].id", (a, self.good("b"), self.good("c"), self.good("b"))),
            ("apps[2].id", (a, self.good("b"), self.good("a"), self.good("b"))),
        ]
        for path, args in cases:
            with self.subTest(path=path), self.assertRaises(nca.ValidationError) as caught:
                self.client.deploy(*args)  # type: ignore[arg-type]
            self.assertEqual(caught.exception.path, path)
        with self.assertRaises(nca.ValidationError) as caught:
            self.client.deploy()
        self.assertEqual(caught.exception.path, "apps")
        self.assertEqual(self.fake.requests, [])

    def test_pycor_006_a_valid_batch_is_one_request_with_the_documents_in_argument_order(self) -> None:
        apps = [self.good(name) for name in ("zeta", "alpha", "mid")]
        self.client.deploy(*apps)
        (request,) = self.fake.api_requests()
        self.assertEqual([doc["id"] for doc in request.json()["apps"]], ["zeta", "alpha", "mid"])

    def test_pycor_006_local_rejection_of_every_class_makes_no_network_call_and_no_request(self) -> None:
        with AuditRecorder("socket.") as audit:
            for table in TABLES:
                for site in table.doc_sites()[:6]:
                    with self.assertRaises(nca.ValidationError):
                        table.cls.from_dict(doc_build(table, [site]))
                for site in table.kw_sites()[:6]:
                    with self.assertRaises(nca.ValidationError):
                        table.cls(**kw_args(table, [site]))
        self.assertEqual(audit.names, [])
        self.assertEqual(self.fake.requests, [])


if __name__ == "__main__":
    unittest.main()
