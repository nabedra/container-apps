#!/usr/bin/env python3
"""PYCOR-027: Autoscale, Metric, Connection, Webhook and PriceSheet reject invalid declarations locally
(Python SDK, 1.2.2).

    python3 check.py [--out DIR]        SDK under test: $NCA_SDK_SRC, default sdk/python/src

Expectations come from the record and the documents (docs/api/v2.md 1, 7.1, 7.2, 7.4, 7.5, 12.2; docs/api/v3.md;
docs/release-1.2.md; docs/release-1.2.2.md; plans/1.2.0/*.md; sdk/python/README.md), never from the SDK code.

Reading table (testing/1.2.2-backlog/README.md): Connection(a, b) is `connects_to` on the source app (here also on a job),
and every deploy goes through cluster.deploy(...). Where 1.2 states a rule of the record differently, or removed it,
the row carries a mark `1.2:<n>` (quotes in marks.txt) and is tested against the 1.2 rule.

Every row is one declaration. Three runs per row:
  ctor      the class (or the App that holds the Autoscale)             in process
  from_dict the wire form of the same values                            in process
  endpoint  cluster.deploy(<built declaration>) against the scripted HTTPS endpoint (shared/endpoint.py), one
            endpoint and one Cluster for all rows; the log is read before and after each row.
Invalid row: ctor, from_dict and the deploy call raise ValidationError whose path names the field (the last named
segment of the path, indices ignored) and the endpoint logged 0 requests.
Valid row: ctor and from_dict are accepted and equal, the deploy call sent exactly one POST /v3/deploy whose spec
equals json(to_dict()) of what was deployed.
Row kinds: `rule` (demanded by the record or a 1.2 document, counted) and `info` (measured and printed, not demanded:
nothing in the record or the documents decides it, or the documents contradict each other).
Exit 0 when every `rule` row has the expected outcome.
"""

import argparse
import datetime
import hashlib
import json
import math
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[4]
sys.path.insert(0, str(HERE.parent / "shared"))
from endpoint import Endpoint, ok, use_sdk  # noqa: E402

nca = use_sdk()
ValidationError = nca.ValidationError
TD = datetime.timedelta
NAN, INF = float("nan"), float("inf")
DEL = object()  # remove this keyword from the base arguments
PLAIN_KEY = "whsec-plain-key-never-send-0123456789"

ROWS = []


# -- descriptors (built when a run needs them: an invalid object must not be built at import) ------------------------
def to_ms(v):
    """The wire form of a duration keyword: milliseconds. Anything that is not a valid duration passes unchanged."""
    if isinstance(v, bool):
        return v
    if isinstance(v, TD):
        ms = v / TD(milliseconds=1)
        return int(ms) if ms == int(ms) else v
    if isinstance(v, int):
        return v * 1000
    if isinstance(v, float) and math.isfinite(v):
        ms = v * 1000
        return int(ms) if ms == int(ms) else v  # a sub-millisecond number has no wire form: it stays as it is
    if isinstance(v, str):
        m = re.fullmatch(r"([0-9]+)(ms|s|m|h|d)", v)
        if m:
            return int(m.group(1)) * {"ms": 1, "s": 1000, "m": 60_000, "h": 3_600_000, "d": 86_400_000}[m.group(2)]
    return v


def wire(v):
    if isinstance(v, nca.Secret):
        return {"secret": v.name}
    if isinstance(v, (nca.Route, nca.Price, nca.Metric)):
        return v.to_dict()
    if isinstance(v, (M, P)):
        return v.wire()
    if isinstance(v, dict):
        return {k: wire(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [wire(x) for x in v]
    return v


class M:
    """A Metric to build later: M("cpu", target=70), M("custom", "queue_depth", target=1, source="external")."""

    def __init__(self, kind, name=None, **kw):
        self.kind, self.name, self.kw = kind, name, kw

    def build(self):
        if self.kind == "cpu":
            return nca.Metric.cpu(**self.kw)
        if self.kind == "memory":
            return nca.Metric.memory(**self.kw)
        if self.kind == "custom":
            return nca.Metric.custom(self.name, **self.kw)
        return nca.Metric(**self.kw)  # "raw": the type is given in kw

    def wire(self):
        if self.kind == "custom":
            out = {"type": "custom", "name": self.name}
        elif self.kind in ("cpu", "memory"):
            out = {"type": self.kind}
        else:
            out = {}
        for k, v in self.kw.items():
            out[k] = to_ms(v) if k == "max_age" else v
        return out

    def __repr__(self):
        inner = ", ".join(([repr(self.name)] if self.kind == "custom" else []) + [f"{k}={v!r}" for k, v in self.kw.items()])
        return f"M.{self.kind}({inner})"


class P:
    """A Price to build later."""

    def __init__(self, **kw):
        self.kw = kw

    def build(self):
        return nca.Price(**self.kw)

    def wire(self):
        return {k: wire(v) for k, v in self.kw.items()}

    def __repr__(self):
        return "P(" + ", ".join(f"{k}={v!r}" for k, v in self.kw.items()) + ")"


def built(v):
    return v.build() if isinstance(v, (M, P)) else v


def rules_in(v):
    if isinstance(v, (M, P)):
        return v.build()
    if isinstance(v, (list, tuple)):
        return type(v)(built(i) for i in v)
    return v


def rules_wire(v):
    if isinstance(v, (M, P)):
        return v.wire()
    if isinstance(v, (list, tuple)):
        return [i.wire() if isinstance(i, (M, P)) else wire(i) for i in v]
    return v


def as_kwargs(kw):
    return {k: (rules_in(v) if k == "rules" else v) for k, v in kw.items()}


def as_wire(kw):
    out = {}
    for k, v in kw.items():
        if k == "rules":
            out[k] = rules_wire(v)
        elif k in ("scale_up_cooldown", "scale_down_cooldown"):
            out[k] = to_ms(v)
        else:
            out[k] = v
    return out


def app_wire(app):
    out = {}
    for k, v in app.items():
        out[k] = wire(v)
    return out


def base_kw(base, kw):
    out = dict(base)
    for k, v in kw.items():
        if v is DEL:
            out.pop(k, None)
        else:
            out[k] = v
    return out


# -- the kinds ---------------------------------------------------------------------------------------------------------
WRAP_APP = {"metrics_port": 9100}


def _wrapper(row, obj):
    extra = row["app"] if row["app"] is not None else WRAP_APP
    return nca.App("t", image="nginx", scale=obj, **extra)


KINDS = {}


def kind(name):
    def deco(cls):
        KINDS[name] = cls
        return cls
    return deco


@kind("AS")  # Autoscale on its own
class AS:
    resource = "app"

    @staticmethod
    def build(r):
        return nca.Autoscale(**as_kwargs(r["kw"]))

    @staticmethod
    def fromd(r):
        return nca.Autoscale.from_dict(as_wire(r["kw"]))

    @staticmethod
    def wrap(r, obj):
        return _wrapper(r, obj)

    @staticmethod
    def part(r, spec):
        return spec["scale"]


@kind("AA")  # Autoscale inside an App (a rule that relates the policy to the app: routes, metrics_port)
class AA:
    resource = "app"

    @staticmethod
    def build(r):
        return nca.App("t", image="nginx", scale=nca.Autoscale(**as_kwargs(r["kw"])), **(r["app"] or {}))

    @staticmethod
    def fromd(r):
        return nca.App.from_dict({"id": "t", "image": "nginx", "scale": as_wire(r["kw"]), **app_wire(r["app"] or {})})

    @staticmethod
    def wrap(r, obj):
        return obj

    @staticmethod
    def part(r, spec):
        return spec


@kind("ME")  # Metric on its own
class ME:
    resource = "app"

    @staticmethod
    def build(r):
        return r["kw"].build()

    @staticmethod
    def fromd(r):
        return nca.Metric.from_dict(r["kw"].wire())

    @staticmethod
    def wrap(r, obj):
        return nca.App("t", image="nginx", metrics_port=9100, scale=nca.Autoscale(max=5, rules=[obj]))

    @staticmethod
    def part(r, spec):
        return spec["scale"]["rules"][0]


def _resource_kind(cls_name, base):
    class K:
        resource = {"App": "app", "Job": "job", "Webhook": "webhook", "PriceSheet": "prices"}[cls_name]

        @staticmethod
        def build(r):
            return getattr(nca, cls_name)(**as_kwargs_for(cls_name, base_kw(base, r["kw"])))

        @staticmethod
        def fromd(r):
            return getattr(nca, cls_name).from_dict(wire_kw(cls_name, base_kw(base, r["kw"])))

        @staticmethod
        def wrap(r, obj):
            return obj

        @staticmethod
        def part(r, spec):
            return spec
    return K


def as_kwargs_for(cls_name, kw):
    if cls_name == "PriceSheet" and "rules" in kw:
        return {**kw, "rules": rules_in(kw["rules"])}
    return kw


def wire_kw(cls_name, kw):
    out = {}
    for k, v in kw.items():
        if cls_name == "PriceSheet" and k == "rules":
            out[k] = rules_wire(v)
        else:
            out[k] = wire(v)
    return out


KINDS["APP"] = _resource_kind("App", {"id": "t", "image": "nginx"})
KINDS["JOB"] = _resource_kind("Job", {"id": "t", "image": "busybox"})
KINDS["WH"] = _resource_kind("Webhook", {"id": "hook", "url": "https://hooks.example.com/nca", "events": ["app.created"],
                                         "secret": nca.Secret("hook-key")})
KINDS["PS"] = _resource_kind("PriceSheet", {"currency": "USD", "basis": "used", "rules": [P()]})


@kind("PR")  # Price on its own, deployed as the rule of a sheet
class PR:
    resource = "prices"

    @staticmethod
    def build(r):
        return nca.Price(**r["kw"])

    @staticmethod
    def fromd(r):
        return nca.Price.from_dict(wire(r["kw"]))

    @staticmethod
    def wrap(r, obj):
        return nca.PriceSheet(currency="USD", basis="used", rules=[obj] if not obj.match else [obj, nca.Price()])

    @staticmethod
    def part(r, spec):
        return spec["rules"][0]


@kind("PAIR")  # apps that declare each other: what `bidirectional` became ("Two initiators need two declarations")
class PAIR:
    resource = "app"

    @staticmethod
    def build(r):
        return [nca.App(i, image="nginx", connects_to=c) for i, c in r["kw"]["apps"]]

    @staticmethod
    def fromd(r):
        return [nca.App.from_dict({"id": i, "image": "nginx", "connects_to": c}) for i, c in r["kw"]["apps"]]

    @staticmethod
    def wrap(r, obj):
        return obj

    @staticmethod
    def part(r, spec):
        return spec


def row(rule, kind_, kw, expect=None, mark="", info=False, ctor=None, note="", app=None, nofd=False, asserts=None):
    """expect None: valid; a field name: invalid, the last named segment of the ValidationError path is that name.
    ctor: the exception the constructor raises when it is Python's own TypeError (a missing or unknown keyword).
    nofd: no from_dict run (the wire form of the same values would be valid). asserts: [(path in the part, value)]."""
    ROWS.append(dict(n=len(ROWS) + 1, rule=rule, kind=kind_, kw=kw, expect=expect, mark=mark or "", info=info,
                     ctor=ctor or ValidationError, note=note, app=app, nofd=nofd, asserts=asserts or []))


def invalid(rule, kind_, values, field, **kw):
    for v in values:
        row(rule, kind_, v, field, **kw)


# =================================================================================================================
# The table. Sources: R = the record, v2 = docs/api/v2.md, v3 = docs/api/v3.md, rel = release notes, plan = plans/1.2.0
# =================================================================================================================
ROUTE = ["web.example.com"]
EXT = M("custom", "queue", target=10, source="external", aggregation="total")
APP9 = {"metrics_port": 9100}
APP_R = {"metrics_port": 9100, "routes": ROUTE}

# -- Autoscale.min (R: an int of at least 0; a bool is refused) ---------------------------------------------------
for kw in [{"min": 1, "max": 3}, {"min": 2, "max": 10}, {"min": 5, "max": 100}, {"min": 1, "max": 1}, {"min": 7, "max": 7},
           {"min": 100, "max": 100}, {"max": 4}, {"min": 1000, "max": 2000}]:
    row("min", "AS", kw)
for v in [-1, -100, 1.5, 1.0, 0.0, "1", "0", True, False, None, NAN, INF, [1], b"1", -(2 ** 40)]:
    row("min", "AS", {"min": v, "max": 3}, "min")
# -- Autoscale.max (R: a positive int, at least min, a real int) --------------------------------------------------
for v in [1, 2, 3, 20, 100, 10_000]:
    row("max", "AS", {"min": 1, "max": v})
for v in [0, -1, -50, 1.5, 2.0, 3.0, "3", "", True, False, None, NAN, INF, [3], b"3"]:
    row("max", "AS", {"min": 1, "max": v}, "max")
row("max", "AS", {"min": 1}, "max", ctor=TypeError, note="max is required: a missing keyword is Python's TypeError; from_dict names `max`")
row("max", "AS", {}, "max", ctor=TypeError, note="no argument at all")
row("min<=max", "AS", {"min": 3, "max": 2}, "min", note="v2.md section 5: min=3, max=2 is reported at scale.min")
row("min<=max", "AS", {"min": 2, "max": 1}, "min")
row("min<=max", "AS", {"min": 10, "max": 9}, "min")
row("min<=max", "AS", {"min": 100, "max": 1}, "min")
row("min<=max", "AS", {"min": 1, "max": 0}, "max", note="v2.md section 5: min=1, max=0 is reported at scale.max")
row("min<=max", "AS", {"min": 5, "max": 0}, "max")
row("min<=max", "AS", {"min": 0, "max": 0}, "max")
row("min", "AS", {"min": 4294967295, "max": 4294967295}, info=True, note="the daemon's wire type is u32; the record names no upper bound")
row("max", "AS", {"min": 1, "max": 4294967296}, "max", info=True, note="2**32: above the daemon's u32")
row("min", "AS", {"min": 4294967296, "max": 4294967296}, "min", info=True, note="2**32: above the daemon's u32")
row("min<=max", "AS", {"min": -1, "max": -2}, "min", info=True, note="two defects at once: which field is named is not in the record")

# -- Autoscale.min = 0 (R: refused unless some rule is an external, total-aggregation custom metric)
#    1.2:1 an app with at least one route accepts min=0 too (v3.md, release-1.2.2.md)
EXT_MEAN = M("custom", "queue", target=10, source="external", aggregation="mean")
APP_TOTAL = M("custom", "queue", target=10, source="app", aggregation="total")
APP_MEAN = M("custom", "queue", target=10, source="app", aggregation="mean")
for rules, label in [(None, "default CPU rule"), ([M("memory", target=80)], "Metric.memory only"), ([M("cpu", target=70)], "CPU only"),
                     ([M("cpu", target=70), M("memory", target=80)], "CPU and memory"), ([EXT_MEAN], "external mean"),
                     ([M("cpu", target=50), EXT_MEAN], "CPU and external mean")]:
    kw = {"min": 0, "max": 3} if rules is None else {"min": 0, "max": 3, "rules": rules}
    row("min=0", "AA", kw, "min", mark="1.2:1", app=APP9, note=f"no route: {label}")
for rules, label in [([APP_TOTAL], "app total"), ([APP_MEAN], "app mean"), ([M("cpu", target=70), APP_TOTAL], "CPU and app total")]:
    row("min=0", "AA", {"min": 0, "max": 3, "rules": rules}, "min", mark="1.2:1", app=APP9, note=f"no route: {label} (metrics_port set)")
for rules, label in [([EXT], "external total"), ([M("cpu", target=70), EXT], "CPU and external total"),
                     ([EXT, M("custom", "other", target=5, source="external", aggregation="mean")], "external total and mean"),
                     ([M("custom", "queue", target=10, source="external")], "external, aggregation by default (total)"),
                     ([M("custom", "queue", target=10, source="external", aggregation="total", max_age="5m")], "external total, max_age 5m")]:
    row("min=0", "AA", {"min": 0, "max": 3, "rules": rules}, app=None, note=f"no route: {label}")
row("min=0", "AA", {"min": 0, "max": 1, "rules": [EXT]}, note="min=0, max=1 and an external total rule: boundary")
row("min=0", "AA", {"min": 0, "max": 3, "rules": [EXT]}, app=APP9, note="with metrics_port as well")
for rules, label in [(None, "default CPU rule"), ([M("memory", target=80)], "Metric.memory only"), ([EXT_MEAN], "external mean"),
                     ([APP_MEAN], "app mean"), ([M("cpu", target=70), M("memory", target=80)], "CPU and memory")]:
    kw = {"min": 0, "max": 3} if rules is None else {"min": 0, "max": 3, "rules": rules}
    row("min=0", "AA", kw, mark="1.2:1", app={**APP9, "routes": ROUTE}, note=f"a route: {label}")
row("min=0", "AA", {"min": 0, "max": 3}, mark="1.2:1", app={"routes": [nca.Route("web.example.com", path="/api", https="internal")]},
    note="a Route object")
row("min=0", "AA", {"min": 0, "max": 3}, mark="1.2:1", app={"routes": ["a.example.com", "b.example.com"]}, note="two routes")
row("min=0", "AA", {"min": 0, "max": 20}, mark="1.2:1", app={"routes": ROUTE, "port": 80}, note="release-1.2.2.md example: max 20, a route")
row("min=0", "AS", {"min": 0, "max": 3}, mark="1.2:2", info=True, app=APP_R,
    note="Autoscale alone knows no routes: the rule is the app's (v3.md path scale.min); the object is accepted")
row("min=0", "AS", {"min": 0, "max": 3, "rules": [M("memory", target=80)]}, mark="1.2:2", info=True, app=APP_R, note="same, memory rule")
row("min=0", "AS", {"min": 0, "max": 3, "rules": [EXT_MEAN]}, mark="1.2:2", info=True, app=APP_R, note="same, mean rule")

# -- Autoscale.rules (R: Metric objects, not empty when given, at most one cpu and one memory, unique custom names)
C1, C2 = M("custom", "a", target=5, source="external"), M("custom", "b", target=7, source="external", aggregation="mean")
for rules in [None, [M("cpu", target=70)], [M("memory", target=80)], [M("cpu", target=70), M("memory", target=80)], [C1],
              [C1, C2], [M("cpu", target=70), M("memory", target=80), C1, C2], (M("cpu", target=60),),
              [M("custom", "a", target=1, source="external"), M("custom", "A", target=1, source="external")],
              [M("cpu", target=100)], [M("custom", "q1", target=1), M("custom", "q2", target=2, aggregation="mean")]]:
    row("rules", "AS", {"min": 1, "max": 5} if rules is None else {"min": 1, "max": 5, "rules": rules})
row("rules", "AS", {"min": 1, "max": 5, "rules": [M("custom", "cpu", target=1, source="external"), M("cpu", target=50)]}, info=True,
    note="a custom rule named like a type: not in the record")
row("rules", "AS", {"min": 1, "max": 5, "rules": []}, "rules", note="not empty when given")
row("rules", "AS", {"min": 1, "max": 5, "rules": ()}, "rules")
invalid("rules", "AS", [{"min": 1, "max": 5, "rules": v} for v in [M("cpu", target=70), "cpu", 5, True, b"x"]], "rules", nofd=True,
        note="not a list of rules")
row("rules", "AS", {"min": 1, "max": 5, "rules": {"type": "cpu", "target": 70}}, "rules", note="a dict is no list of rules")
invalid("rules", "AS", [{"min": 1, "max": 5, "rules": v} for v in [["cpu"], [None], [5], [[M("cpu", target=70)]], [object]]],
        "rules", nofd=True, note="an item that is no Metric")
row("rules", "AS", {"min": 1, "max": 5, "rules": [{"type": "cpu", "target": 70}]}, "rules", nofd=True,
    note="a dict where a Metric belongs (as from_dict input it is the wire form and valid)")
row("rules", "AS", {"min": 1, "max": 5, "rules": [M("cpu", target=70), M("cpu", target=50)]}, "type", note="two cpu rules")
row("rules", "AS", {"min": 1, "max": 5, "rules": [M("cpu", target=70), M("cpu", target=70)]}, "type", note="two equal cpu rules")
row("rules", "AS", {"min": 1, "max": 5, "rules": [M("memory", target=70), M("memory", target=50)]}, "type", note="two memory rules")
row("rules", "AS", {"min": 1, "max": 5, "rules": [M("cpu", target=70), M("memory", target=50), M("cpu", target=10)]}, "type")
row("rules", "AS", {"min": 1, "max": 5, "rules": [C1, M("custom", "a", target=9, source="external", aggregation="mean")]}, "name",
    note="two custom rules with one name")
row("rules", "AS", {"min": 1, "max": 5, "rules": [C1, C1]}, "name")
row("rules", "AS", {"min": 1, "max": 5, "rules": [C1, C2, M("custom", "b", target=1, source="external")]}, "name")
row("rules", "AS", {"min": 1, "max": 5, "rules": [M("cpu", target=70), C1, M("custom", "a", target=1, source="external")]}, "name")
row("rules", "AS", {"min": 1, "max": 5, "rules": [M("cpu", target=70), M("memory", target=0)]}, "target",
    note="an invalid rule inside the list (Metric.memory(target=0) is refused when it is built; from_dict names rules[1].target)")

# -- a custom rule with source app needs the app's metrics_port (R); here the flat metrics_port of the app
for kw, app, label in [({"rules": [APP_TOTAL]}, {}, "app total"), ({"rules": [APP_MEAN]}, {}, "app mean"),
                       ({"rules": [M("custom", "queue", target=10)]}, {}, "source by default (app)"),
                       ({"rules": [M("cpu", target=70), APP_TOTAL]}, {}, "CPU then app"),
                       ({"rules": [EXT, M("custom", "other", target=3, source="app")]}, {}, "external then app (second rule)"),
                       ({"rules": [APP_TOTAL]}, {"routes": ROUTE}, "a route does not give a metrics port"),
                       ({"rules": [APP_TOTAL]}, {"port": 9100}, "port 9100 is not a metrics port")]:
    row("source=app", "AA", {"min": 1, "max": 5, **kw}, "source", app=app, note=f"no metrics_port: {label}")
for kw, app, label in [({"rules": [APP_TOTAL]}, APP9, "app total"), ({"rules": [APP_MEAN]}, APP9, "app mean"),
                       ({"rules": [M("custom", "queue", target=10)]}, {"metrics_port": 9100, "port": 80}, "source by default (app)"),
                       ({"rules": [EXT]}, {}, "external needs none"), ({"rules": [EXT, M("custom", "o", target=3, source="external")]}, {}, "two external"),
                       ({"rules": [M("cpu", target=70)]}, {}, "cpu needs none"), ({"rules": [APP_TOTAL]}, {"metrics_port": 1}, "metrics_port 1"),
                       ({"rules": [APP_TOTAL]}, {"metrics_port": 65535}, "metrics_port 65535")]:
    row("source=app", "AA", {"min": 1, "max": 5, **kw}, app=app, note=f"{label}")

# -- cooldowns (R: positive duration strings; 1.2:3 numeric seconds and timedelta are accepted too)
DUR_OK = [("1ms", None), ("250ms", None), ("30s", None), ("90s", None), ("5m", None), ("1h", None), ("2d", None), ("1000d", None),
          (30, "1.2:3"), (0.5, "1.2:3"), (1.5, "1.2:3"), (TD(seconds=45), "1.2:3"), (TD(milliseconds=1), "1.2:3")]
DUR_BAD = [("0s", ""), ("0ms", ""), ("0d", ""), ("-1s", ""), ("-5m", ""), ("", ""), (" ", ""), ("abc", ""), ("5", ""), ("5 m", ""),
           ("1.5s", ""), ("1x", ""), (" 5m", ""), ("5m ", ""), ("1M", ""), ("s", ""), ("1w", ""), ("+5s", ""), ("1e3s", ""), ("5ms5", ""),
           (0, "1.2:3"), (0.0, "1.2:3"), (-1, "1.2:3"), (-0.5, "1.2:3"), (0.0005, "1.2:3"), (1.0005, "1.2:3"), (TD(0), "1.2:3"),
           (TD(seconds=-1), "1.2:3"), (TD(microseconds=1), "1.2:3"), (TD(microseconds=1500), "1.2:3"), (True, ""), (False, ""),
           (NAN, "1.2:3"), (INF, "1.2:3"), (-INF, "1.2:3"), (None, ""), (b"5s", ""), (["5s"], ""), ({"s": 5}, "")]
for key in ("scale_up_cooldown", "scale_down_cooldown"):
    ok_list = DUR_OK if key == "scale_up_cooldown" else [d for d in DUR_OK if d[0] in ("1ms", "30s", "5m", "2d", 30, TD(seconds=45))]
    bad_list = DUR_BAD if key == "scale_up_cooldown" else [d for d in DUR_BAD if d[0] in ("0s", "-1s", "", "abc", "5", "1.5s", 0, -1,
                                                                                         0.0005, True, NAN, None, TD(0))]
    for v, mark in ok_list:
        exp = [] if not isinstance(v, (int, float, TD)) or isinstance(v, bool) else [((key,), to_ms(v))]
        row(key, "AS", {"min": 1, "max": 3, key: v}, mark=mark, asserts=exp)
    for v, mark in bad_list:
        row(key, "AS", {"min": 1, "max": 3, key: v}, key, mark=mark)

# -- Metric.cpu and Metric.memory (R: target above 0 and at most 100: 0, 100.5, negative, NaN and a bool refused, 100 accepted)
for t in [0.001, 0.5, 1, 10, 50, 70, 99.99, 100, 100.0, 1e-9, 5e-324]:
    row("cpu.target", "ME", M("cpu", target=t))
for t in [0, 0.0, -0.0, -1, -0.1, -100, 100.5, 100.0001, 100.000000001, 101, 1000, 1e9, NAN, INF, -INF, True, False, "70", "", None, [70], b"70",
          {"v": 70}, 1 + 0j]:
    row("cpu.target", "ME", M("cpu", target=t), "target")
for t in [0.5, 1, 80, 99.9, 100]:
    row("memory.target", "ME", M("memory", target=t))
for t in [0, -1, 100.5, 101, NAN, INF, True, "80", None]:
    row("memory.target", "ME", M("memory", target=t), "target")
# -- Metric.custom name (R: a metric name that allows underscores; the empty string, spaces and '-' refused)
for n in ["queue_depth", "q", "Q", "_x", "a_b_c", "a:b", "queue:depth", "q1", "x" * 128, "A9_:", "queue_depth_total", "__", "q_" + "9" * 20]:
    row("custom.name", "ME", M("custom", n, target=1))
for n in ["", " ", "queue depth", "queue-depth", "-", "-a", "1abc", "9", "x" * 129, "a.b", "a/b", "é", "a b", " a", "a ", "a\n", "a\x00", "a-b",
          "a*", "a$", None, 5, True, b"q", ["q"]]:
    row("custom.name", "ME", M("custom", n, target=1), "name")
# -- Metric.custom target (R: positive)
for t in [0.001, 1, 10, 100, 100.5, 1e9, 5e-324]:
    row("custom.target", "ME", M("custom", "q", target=t))
for t in [0, 0.0, -1, -0.5, NAN, INF, -INF, True, False, "10", "", None, [1], b"1"]:
    row("custom.target", "ME", M("custom", "q", target=t), "target")
# -- aggregation, source, max_age
for a in ["total", "mean"]:
    row("custom.aggregation", "ME", M("custom", "q", target=1, aggregation=a))
for a in ["sum", "Total", "TOTAL", "avg", "average", "", " total", "total ", "max", 5, True, ["total"], b"total"]:
    row("custom.aggregation", "ME", M("custom", "q", target=1, aggregation=a), "aggregation")
for s in ["app", "external"]:
    row("custom.source", "ME", M("custom", "q", target=1, source=s))
for s in ["internal", "App", "EXTERNAL", "", "pod", " app", "app ", "cluster", 5, True, ["app"], b"app"]:
    row("custom.source", "ME", M("custom", "q", target=1, source=s), "source")
for v, mark in [("1ms", ""), ("60s", ""), ("90s", ""), ("2h", ""), ("1d", ""), (30, "1.2:3"), (1.5, "1.2:3"), (TD(minutes=2), "1.2:3")]:
    exp = [] if isinstance(v, str) else [(("max_age",), to_ms(v))]
    row("custom.max_age", "ME", M("custom", "q", target=1, max_age=v), mark=mark, asserts=exp)
for v, mark in [("0s", ""), ("0ms", ""), ("-1s", ""), ("", ""), ("abc", ""), ("5", ""), ("1.5s", ""), ("1x", ""), (" 1m", ""), ("1M", ""),
                (0, "1.2:3"), (-1, "1.2:3"), (0.0005, "1.2:3"), (TD(0), "1.2:3"), (True, ""), (False, ""), (NAN, "1.2:3"), (INF, "1.2:3"),
                (b"5s", ""), (["5s"], "")]:
    row("custom.max_age", "ME", M("custom", "q", target=1, max_age=v), "max_age", mark=mark)
# -- not in the record: the other fields of a cpu or memory rule, and the type
for kw in [{"name": "x"}, {"aggregation": "total"}, {"source": "app"}, {"max_age": "60s"}]:
    raw = M("raw")
    raw.kw = {"type": "cpu", "target": 70, **kw}
    row("cpu.fields", "ME", raw, next(iter(kw)), info=True, note="v2.md section 7.1: a cpu or memory rule is {type, target}")
for t in ["disk", "CPU", "", "gpu", None, 5]:
    raw = M("raw")
    raw.kw = {"type": t, "target": 70}
    row("type", "ME", raw, "type", info=True, note="the three types are cpu, memory and custom (v2.md section 7.1)")

# -- Connection = connects_to on the source app (1.2:6). R: source and target DNS labels and different, protocol tcp or udp
#    (here `app` for TCP and `app/udp` for UDP), connection.id derived (removed, see marks)
for ct, label in [(["db"], "one TCP grant"), (["db", "cache"], "two targets"), (["db/udp"], "one UDP grant"), (["db", "db/udp"], "TCP and UDP to one target"),
                  (["a"], "one-letter label"), (["0db"], "digit first"), (["9"], "digits only"), (["a-b-c"], "hyphens inside"), (["a" * 63], "63 characters"),
                  (["a" * 63 + "/udp"], "63 characters, UDP"), (["a-b/udp"], "hyphen, UDP"), (("db", "cache/udp"), "a tuple"), ([], "none"),
                  (["x1", "x2", "x3", "x4/udp"], "four targets"), (["tcp"], "a target called tcp"), (["udp"], "a target called udp"), (DEL, "omitted"),
                  (["db/udp", "cache/udp"], "two UDP grants")]:
    row("connects_to", "APP", {"connects_to": ct}, mark="1.2:6", note=label)
row("connects_to", "APP", {"connects_to": None}, mark="1.2:6", nofd=True, note="None is the Python default; null on the wire is not stated")
for ct, label in [(["db"], "TCP"), (["db/udp"], "UDP"), (["db", "cache/udp"], "both")]:
    row("connects_to", "JOB", {"connects_to": ct}, mark="1.2:6", note=f"a job as the source: {label}")
# -- target a DNS label
for v in ["", "A", "DB", "d_b", "-db", "db-", "a" * 64, "a" * 64 + "/udp", "d b", "d.b", "db.internal", "é", "db:80", "http://db", "db\n", " db", "db ", "*",
          "d$b", "0.db", "db/", "/db"]:
    row("connects_to.target", "APP", {"connects_to": [v]}, "connects_to", mark="1.2:6")
for v in ["DB", "d_b", "a" * 64, "d b"]:
    row("connects_to.target", "JOB", {"connects_to": [v]}, "connects_to", mark="1.2:6")
row("connects_to.target", "APP", {"connects_to": ["db", "D_B"]}, "connects_to", mark="1.2:6", note="the second entry is the bad one: connects_to[1]")
row("connects_to.target", "APP", {"connects_to": ["db/udp", "-x/udp"]}, "connects_to", mark="1.2:6")
# -- source and target differ (self-grant)
for ct in [["t"], ["t/udp"], ["db", "t"], ["t", "db"], ["db/udp", "t/udp"], ["db", "db/udp", "t"]]:
    row("connects_to.self", "APP", {"connects_to": ct}, "connects_to", mark="1.2:6", note="source equals target")
row("connects_to.self", "APP", {"id": "a" * 63, "connects_to": ["a" * 63]}, "connects_to", mark="1.2:6", note="63 characters")
row("connects_to.self", "JOB", {"connects_to": ["t"]}, mark="1.2:6", info=True,
    note="a job is not an app: its id is no app id, so the grant names another workload; not in the record, the daemon accepts it")
# -- protocol tcp or udp: the only suffix is /udp
for v in ["db/UDP", "db/Udp", "db/sctp", "db/", "db//udp", "db/udp/udp", "/udp", "db/ udp", "db/udp ", "db/tcp/udp", "db/icmp", "db/0", "db/udp\n"]:
    row("connects_to.protocol", "APP", {"connects_to": [v]}, "connects_to", mark="1.2:6")
row("connects_to.protocol", "APP", {"connects_to": ["db/tcp"]}, "connects_to", mark="1.2:6", info=True,
    note="v3.md: `app` for TCP and `app/udp` for UDP; whether an explicit /tcp spelling is accepted is not stated")
# -- duplicates (plan: reject duplicates)
for ct in [["db", "db"], ["db/udp", "db/udp"], ["a", "b", "a"], ["db", "cache", "db"], ["db/udp", "x", "db/udp"]]:
    row("connects_to.duplicate", "APP", {"connects_to": ct}, "connects_to", mark="1.2:6", note="plans/1.2.0/networking-and-storage.md rejects duplicates")
# -- types
for v in [5, True, b"db", 1.5]:
    row("connects_to.type", "APP", {"connects_to": v}, "connects_to", mark="1.2:6", note="not a list")
row("connects_to.type", "APP", {"connects_to": "db"}, "connects_to", mark="1.2:6", info=True, note="a bare string is no list of apps; not in the record")
for v in [[5], [None], [True], [b"db"], [["db"]], [{"a": "b"}], ["db", 1], [None, "db"]]:
    row("connects_to.type", "APP", {"connects_to": v}, "connects_to", mark="1.2:6", note="an item that is no string")
# -- source a DNS label (the app that holds the grant)
for v in ["a", "a1", "0a", "9", "a-b", "a" * 63, "x" * 62 + "9"]:
    row("source", "APP", {"id": v, "connects_to": ["db"]}, mark="1.2:6", note="the source is the app's id")
for v in ["", "A", "A1", "a_b", "-a", "a-", "a" * 64, "a b", "a.b", "é", "a/b", "a\n", "UPPER", 5, None, True, b"a", ["a"]]:
    row("source", "APP", {"id": v, "connects_to": ["db"]}, "id", mark="1.2:6", note="the source is the app's id")
for v in ["A", "a_b", "a" * 64, ""]:
    row("source", "JOB", {"id": v, "connects_to": ["db"]}, "id", mark="1.2:6")
# -- bidirectional: two declarations (valid), and the removed keywords (info)
row("bidirectional", "PAIR", {"apps": [("a", ["b"]), ("b", ["a"])]}, mark="1.2:6", note="a bidirectional connection is two grants, one per source")
row("bidirectional", "PAIR", {"apps": [("a", ["b/udp"]), ("b", ["a/udp"])]}, mark="1.2:6", note="the same over UDP")
row("bidirectional", "PAIR", {"apps": [("a", ["b", "b/udp"]), ("b", ["a"])]}, mark="1.2:6", note="TCP and UDP one way, TCP back")
row("bidirectional", "PAIR", {"apps": [("a", ["b", "c"]), ("b", ["a", "c/udp"]), ("c", ["a/udp"])]}, mark="1.2:6", note="three apps, a ring of grants")
row("bidirectional", "APP", {"bidirectional": True}, "bidirectional", ctor=TypeError, mark="1.2:6", info=True,
    note="the keyword is gone (implementation.md: 'Move each direction to its source'): refused as an unknown argument")
row("bidirectional", "APP", {"bidirectional": False}, "bidirectional", ctor=TypeError, mark="1.2:6", info=True, note="same, False")
row("name", "APP", {"connection_name": "web-api"}, "connection_name", ctor=TypeError, mark="1.2:6", info=True,
    note="a connection's name is gone (implementation.md: 'Report old names for audit')")
row("protocol", "APP", {"protocol": "udp"}, "protocol", ctor=TypeError, mark="1.2:6", info=True, note="the protocol is the suffix of the entry")

# -- Webhook (1.2:4: the first argument is `id`, was `name`). R: name a DNS label; url https with a host; events nonempty,
#    event types of v2.md 12 or prefix.* without duplicates; secret must be a Secret
for v in ["a", "ops-slack", "a" * 63, "0a", "9", "alerts", "x-y-z"]:
    row("id", "WH", {"id": v}, mark="1.2:4")
for v in ["", "A", "Ops", "a_b", "-a", "a-", "a" * 64, "a b", "a.b", "é", "a/b", "a\n", 5, None, True, b"a", ["a"]]:
    row("id", "WH", {"id": v}, "id", mark="1.2:4")
row("id", "WH", {"id": DEL}, "id", ctor=TypeError, mark="1.2:4", note="no id")
row("id", "WH", {"id": DEL, "name": "ops"}, "id", ctor=TypeError, mark="1.2:4", info=True,
    note="the old keyword `name`: Python's TypeError (the daemon says 'name: use id'); from_dict reports the missing `id` first")
# -- url
for v in ["https://hooks.example.com/nca", "https://a.b", "https://h.example.com:8443/p", "https://h.example.com/p?x=1&y=2", "https://10.0.0.5/x",
          "https://example.com", "https://example.com/", "https://a-b.example.com/x/y/z", "https://EXAMPLE.com/x", "https://example.com:443/x",
          "https://[2001:db8::1]:8443/x", "https://h.example.com/a%20b", "https://xn--bcher-kva.example/x", "https://h/x"]:
    row("url", "WH", {"url": v})
for v in ["http://hooks.example.com/nca", "HTTP://h.example.com", "ftp://h.example.com", "ws://h.example.com", "h.example.com/x", "//h.example.com/x",
          "/x", "", " ", "https://", "https:///x", "https:/h.example.com", "https//h.example.com", "https://u@h.example.com/x",
          "https://u:p@h.example.com/x", "https://:p@h.example.com/x", "https://h.example.com/x#f", "https://h.example.com/#", "https://h.example.com#f",
          "https://h.example.com/ x", "https://h .example.com/x", "https://h.example.com/x\n", "https://h.example.com:99999/x", "https://h.example.com:abc/x",
          "https://h.example.com:-1/x", "https://[::1/x", "mailto:a@b.c", "javascript:alert(1)",
          5, None, True, b"https://h.example.com", ["https://h.example.com"]]:
    row("url", "WH", {"url": v}, "url")
row("url", "WH", {"url": DEL}, "url", ctor=TypeError, note="no url")
for v, why in [("https://169.254.169.254/latest", "link-local: cloud metadata"), ("https://0.0.0.0/x", "the unspecified address"),
               ("https://[fe80::1]/x", "link-local IPv6"), ("https://127.1/x", "IPv4 not in dotted decimal"),
               ("https://2130706433/x", "IPv4 as one number"), ("https://localhost/x", "localhost"), ("https://127.0.0.1/x", "loopback"),
               ("https://app.localhost/x", "under .localhost"), ("https://h.example.com:0/x", "port 0")]:
    row("url.target", "WH", {"url": v}, "url", info=True, note=f"v2.md section 7.4: invalid at url ({why}); decided by the daemon at the API node")
row("url", "WH", {"url": "https://h\u200b.example.com/x"}, "url", info=True, note="a zero-width space in the host: the daemon refuses a bad host name")
for v in ["https://h_x.example.com/x", "https://-a.example.com/x", "https://a..example.com/x", "https://" + "a" * 64 + ".example.com/x",
          "https://example.com./x"]:
    row("url.host", "WH", {"url": v}, "url", info=True, note="a host the daemon refuses as a bad host name (validate/webhook.rs); not in the record")
row("url", "WH", {"url": "HTTPS://h.example.com/x"}, info=True, note="scheme in capitals: the daemon accepts it (RFC 3986: case-insensitive)")
# -- events: every type of v2.md 12.2, every prefix pattern
V2 = (ROOT / "docs" / "api" / "v2.md").read_text(encoding="utf-8")
sect = V2[V2.index("### 12.2 Types and `data`"):V2.index("Plan-payload details")]
TYPES = []
for line in sect.splitlines():
    if line.startswith("| `"):
        TYPES += re.findall(r"`([a-z]+\.[a-z]+)`", line.split("|")[1])
assert len(TYPES) == len(set(TYPES)) and len(TYPES) >= 30, TYPES
HOOK_TYPES = [t for t in TYPES if t != "webhook.test"]
for t in HOOK_TYPES:
    row("events.type", "WH", {"events": [t]})
for p in ["app", "pod", "machine", "capacity", "volume", "route", "run"]:
    row("events.prefix", "WH", {"events": [f"{p}.*"]})
for ev in [["app.created", "pod.failed", "run.*"], ["volume.*", "machine.idle"], ("capacity.needed",), ["app.created", "app.ready", "app.degraded"],
           ["pod.scheduled", "pod.started", "pod.ready", "pod.draining", "pod.stopped", "pod.failed"], ["app.*", "pod.*", "machine.*", "capacity.*"]]:
    row("events.list", "WH", {"events": ev})
row("events.empty", "WH", {"events": []}, "events", note="nonempty")
row("events.empty", "WH", {"events": ()}, "events")
row("events.empty", "WH", {"events": None}, "events")
for v in ["*", "a.*.b", "*.x", "nope.*", "nope.created", "", "app.", "app.nope", "app", ".*", "app.*.*", "APP.*", "app.Created", "app.created ", " app.created",
          "app.*x", "app*", "app.cre*", "**", "*.*", "pod.*.*", "app..created", "capacity.needed.*", "daemon.started", "cell.created", "blueprint.created",
          "machine.cordoned", "route.created", "route.deleted", "volume.created", "volume.attached", "volume.detached", "volume.failed", "volume.deleted",
          "capacity.required", "capacity.requested", "capacity.available", "capacity.failed", "job.*", "job.started", "run.*.*", "pod.scheduled.x",
          "webhook.*", "event.*", "cluster.*", "secret.*", "deployment.*", 1, None, True, b"app.*", ["app.*"]]:
    removed = v in ("capacity.required", "capacity.requested", "capacity.available", "capacity.failed", "machine.cordoned", "route.created",
                    "route.deleted", "volume.created", "volume.attached", "volume.detached", "volume.failed", "volume.deleted", "job.*", "job.started")
    row("events.invalid", "WH", {"events": [v]}, "events", mark="1.2:7" if removed else "")
row("events.invalid", "WH", {"events": ["app.created", "nope.*"]}, "events", note="the second item is the bad one: events[1]")
row("events.invalid", "WH", {"events": ["app.created", ""]}, "events")
row("events.invalid", "WH", {"events": "app.created"}, "events", nofd=False, note="a bare string is no sequence")
row("events.invalid", "WH", {"events": 5}, "events")
for ev in [["app.created", "app.created"], ["app.*", "app.*"], ["pod.failed", "app.ready", "pod.failed"], ["capacity.needed", "capacity.needed"],
           ["run.*", "volume.*", "run.*"]]:
    row("events.duplicate", "WH", {"events": ev}, "events", note="no duplicates")
for ev in [["app.*", "app.created"], ["app.created", "app.*"], ["volume.*", "volume.create"], ["pod.*", "pod.failed", "app.*"]]:
    row("events.overlap", "WH", {"events": ev},
        note="a pattern and an event it covers: v2.md 7.4 says 'no duplicates' (an exact repeat); an ordinary webhook accepts the overlap")
# an infrastructure webhook and a job refuse any overlap (jobs.md:36 'overlapping patterns within one job'; daemon v3.rs validate_patterns)
for ev in [["volume.*"], ["volume.create", "volume.attach"], ["machine.idle"], ["volume.*", "machine.idle"]]:
    row("events.infra", "WH", {"infrastructure": True, "events": ev}, note="an infrastructure webhook with actionable events")
for ev in [["volume.*", "volume.create"], ["volume.create", "volume.*"], ["volume.attach", "volume.attach"], ["volume.*", "volume.*"]]:
    row("events.infra", "WH", {"infrastructure": True, "events": ev}, "events", note="an infrastructure webhook refuses any overlap and any repeat")
row("events.infra", "WH", {"infrastructure": True, "events": ["app.created"]}, "events", info=True,
    note="infrastructure needs actionable events (v3.md Job row, 'Only actionable event subscriptions accept infrastructure=true'); not in the record")
for ev in [["app.*", "app.created"], ["app.created", "app.*"], ["volume.*", "volume.create"], ["app.created", "app.created"]]:
    row("events.job", "JOB", {"on": ev}, "on", note="a job refuses overlapping patterns within its `on` (plans/1.2.0/jobs.md:36)")
for ev in [["app.*", "pod.*"], ["app.created", "pod.failed", "run.*"]]:
    row("events.job", "JOB", {"on": ev}, note="a job with patterns that do not overlap")
row("events.type", "WH", {"events": ["webhook.test"]}, "events", info=True,
    note="v2.md 12.2: 'sent only by :test, never committed'; the record reads 'event types of section 12'")
# -- secret (R: must be a Secret; a plain string is refused and never reaches a request)
row("secret", "WH", {"secret": nca.Secret("hook-key")})
row("secret", "WH", {"secret": nca.Secret("a")})
row("secret", "WH", {"secret": nca.Secret("a" * 63)})
for v in [PLAIN_KEY, "hook-key", "", " ", "s3cret", None, 5, True, b"key", {"secret": "hook-key"}, ["hook-key"], PLAIN_KEY.encode()]:
    row("secret", "WH", {"secret": v}, "secret", nofd=v in ({"secret": "hook-key"},),
        note="a string where a Secret belongs" if isinstance(v, str) else "")
row("secret", "WH", {"secret": DEL}, "secret", ctor=TypeError, mark="1.2:5",
    note="v3.md (after the fix): the webhook's `secret` is required; a missing secret is TypeError for the constructor, ValidationError at `secret` from from_dict")
row("infrastructure", "WH", {"infrastructure": False}, note="explicit False")
for v in ["yes", 1, 0, None, "true"]:
    row("infrastructure", "WH", {"infrastructure": v}, "infrastructure", info=True, note="not in the record: the flag is a bool")

# -- PriceSheet (v3.md keeps currency, basis and rules from v2). R: currency 3 upper-case letters; basis reserved, used or
#    reserved+burst; rules nonempty with Price items, ends with a default rule (match empty or None)
for v in ["USD", "EUR", "GBP", "JPY", "XYZ", "AAA", "ZZZ"]:
    row("currency", "PS", {"currency": v})
for v in ["usd", "Usd", "US", "USDD", "", "U1D", "US$", "U D", " USD", "USD ", "USD\n", "éUR", "1", "ÜSD", 5, None, True, b"USD", ["USD"]]:
    row("currency", "PS", {"currency": v}, "currency")
for v in ["reserved", "used", "reserved+burst"]:
    row("basis", "PS", {"basis": v})
for v in ["Reserved", "USED", "used+burst", "burst", "reserved+", "+burst", "reserved +burst", "reserved + burst", "", " used", "used ", "reserved,burst",
          "reserved+burst+used", None, 5, True, ["used"], b"used"]:
    row("basis", "PS", {"basis": v}, "basis")
DEF = P()
SPEC = P(match={"tier": "gpu"}, cpu_core_hour="0.012")
for rules, label in [([DEF], "a one-rule sheet that is the default rule"), ([SPEC, DEF], "a specific rule, then the default"),
                     ([SPEC, P(match={"zone": "a"}), DEF], "two specific rules, then the default"),
                     ([P(match={}, cpu_core_hour="0.04", memory_gib_hour="0.005", disk_gib_month="0.10")], "a one-rule sheet, match {} spelled out"),
                     ([P(match=None, cpu_core_hour="0.04")], "a one-rule sheet, match None"),
                     ([DEF, DEF], "two default rules"), ([DEF, SPEC, DEF], "a default rule first"),
                     ((SPEC, DEF), "a tuple of rules"), ([P(match={"a": "b", "c": "d"}), DEF], "two labels in match")]:
    row("rules", "PS", {"rules": rules}, note=label)
row("rules", "PS", {"rules": []}, "rules", note="nonempty")
row("rules", "PS", {"rules": ()}, "rules")
row("rules", "PS", {"rules": None}, "rules", note="rules None")
row("rules", "PS", {"rules": DEL}, "rules", ctor=TypeError, note="rules is required")
for v in [DEF, "x", 5, True, b"x"]:
    row("rules", "PS", {"rules": v}, "rules", nofd=False, note="not a list of Price")
for v in [["x"], [None], [5], [[SPEC]], [DEF, "x"]]:
    row("rules", "PS", {"rules": v}, "rules", note="an item that is no Price")
row("rules", "PS", {"rules": [{"match": {}}]}, "rules", nofd=True, note="a dict where a Price belongs (as from_dict input: the wire form, valid)")
for rules, label in [([SPEC], "only a specific rule"), ([SPEC, P(match={"zone": "a"})], "two specific rules"), ([DEF, SPEC], "the default rule is not last"),
                     ([P(match={"a": "b"}, cpu_core_hour="1")], "a one-rule sheet that is not the default"),
                     ([DEF, DEF, P(match={"a": "b"})], "a specific rule after two defaults")]:
    row("rules.last", "PS", {"rules": rules}, "match", note=label)
# -- Price decimals (R: ^[0-9]+(\.[0-9]{1,18})?$)
GOOD = ["0.012", "0", "1", "0.0016", "0.040", "123456.5", "007", "00.5", "0." + "0" * 17 + "1", "0." + "9" * 18, "1" * 18, "10.10", "9" * 17 + ".5", "100",
        "0.10", "3.141592653589793238"]
BAD = [0.012, 1, 0, 0.0, True, False, None, "-1", "-0.5", "abc", "", " ", "1.", ".5", "+1", "1e3", "1E3", "0." + "1" * 19, "1." + "0" * 19, " 1", "1 ", "1\n",
       "1,5", "1.5.5", "1..5", "0x10", "1_000", "NaN", "Infinity", "-0", "٣", "１", "1.５", b"1", ["1"], {"v": "1"}, "1/2", "1 000", "$1", "1e-3", ".", "-", "--1"]
for v in GOOD:
    row("price.cpu_core_hour", "PR", {"cpu_core_hour": v})
for v in BAD:
    row("price.cpu_core_hour", "PR", {"cpu_core_hour": v}, "cpu_core_hour")
for field in ("memory_gib_hour", "disk_gib_month"):
    for v in ["0.0016", "0", "5", "0." + "0" * 17 + "1", "0.10"]:
        row(f"price.{field}", "PR", {field: v})
    for v in [0.0016, 1, True, None, "-1", "abc", "", "1.", ".5", "+1", "1e3", "0." + "1" * 19, b"1"]:
        row(f"price.{field}", "PR", {field: v}, field)
row("price.fields", "PR", {"cpu_core_hour": "0.012", "memory_gib_hour": "0.0016", "disk_gib_month": "0.10"}, note="all three at once")
row("price.fields", "PR", {"cpu_core_hour": "0.012", "memory_gib_hour": "bad", "disk_gib_month": "0.10"}, "memory_gib_hour", note="the middle one is bad")
row("price.fields", "PR", {"cpu_core_hour": 0.012, "memory_gib_hour": "bad"}, "cpu_core_hour", note="two bad: the first in document order")
row("price.fields", "PR", {}, note="no price at all: the defaults are \"0\"")
row("price.big", "PR", {"cpu_core_hour": "1" + "0" * 18}, info=True,
    note="19 integer digits: the record's regex allows it; the daemon refuses more than 18 integer digits (validate/prices.rs)")
# -- Price.match (R: maps strings to strings)
for m in [{}, {"tier": "gpu"}, {"capacity_type": "spot"}, {"a": ""}, {"k1": "v1", "k2": "v2"}, {"a.b_c-d": "v"}, {"a": "é"}, {"a": "x" * 255}, None]:
    row("price.match", "PR", {"match": m})
for m in [{"a": 1}, {"a": None}, {"a": True}, {"a": b"x"}, {"a": ["x"]}, {"a": 1.5}, {1: "a"}, {None: "a"}, {True: "a"}, "a=b", [("a", "b")], 5, ["a"], True]:
    row("price.match", "PR", {"match": m}, "match")
for m in [{"A": "x"}, {"": "x"}, {"a b": "x"}, {"-a": "x"}, {"a": "x" * 256}, {"a": "x\n"}, {"k" * 64: "x"}]:
    row("price.match", "PR", {"match": m}, "match", info=True, note="v2.md section 1 'Labels' rules (the match is a label map); not in the record")


# =================================================================================================================
QUOTES = {
    "1.2:1": ('v3.md:32 (App row): "An `Autoscale` `scale` with `min` 0 needs a route or an external total rule (see Sleep and wake)." '
              'v3.md:285: "`min` 0 needs at least one route, or a custom rule with `source` `\\"external\\"` and `aggregation` `\\"total\\"`. Otherwise the deploy '
              'is `400 invalid` at `scale.min`." release-1.2.2.md:49: "`Autoscale(min=0)` is now accepted for an app with at least one route, as well as for '
              'an app with an external total rule." The record: `min=0` is refused unless some rule is an external, total-aggregation custom metric, so '
              '`min=0` with the default CPU rule, `Metric.memory` or a mean metric is refused. Tested: refused without a route, accepted with one.'),
    "1.2:2": ('v3.md:329: the condition is `scale.min` of the app ("`Autoscale` `min` 0 with no route and no external total rule", path `scale.min`); '
              'sdk/python/README.md:94: "otherwise `App()` raises `ValidationError` at `scale.min`". An `Autoscale` alone has no routes, so the rule '
              'is the app\'s; the record says `Autoscale` refuses it. Measured as `info`.'),
    "1.2:3": ('plans/1.2.0/cluster.md:123: "Accept positive duration strings, numeric seconds or `timedelta` in duration arguments, normalized to exact '
              'integer milliseconds. Reject non-finite, boolean and sub-millisecond inputs." The record: cooldowns and `max_age` are positive duration '
              'strings. v2.md:36 limits numeric seconds to `Timeout`. Tested against the 1.2 rule: a number or timedelta of whole milliseconds is accepted.'),
    "1.2:4": ('v3.md:34 (Webhook row): "Use `id`, `url` and `events`"; plans/1.2.0/cluster.md:105: `Webhook("alerts", url=..., events=[...], secret=Secret(...))`; '
              'plans/1.2.0/README.md:54: "Standardize `id`". The record calls the DNS label `name`; on 1.2.2 it is `id` and the path is `id`.'),
    "1.2:5": ('v3.md:34 as first read (first run): "Use `id`, `url` and `events` with optional signing key reference". After the fix of the documents: '
              '"Required `id`, `url`, `events` and `secret` (the signing key reference). The infrastructure designation is explicit and optional." '
              'The record: `secret` must be a `Secret`. A missing secret is refused (the first run measured it as info; it is a rule row now).'),
    "1.2:6": ('v3.md:81: "The separate connections collection ... have been removed." release-1.2.md:14: "Declare outgoing access with `connects_to`." '
              'plans/1.2.0/networking-and-storage.md:21: "`\\"db\\"` means TCP to the target app\'s primary port. `\\"statsd/udp\\"` means UDP to that port ... Reject malformed '
              'protocols, duplicates, self-grants, missing targets and targets with `port=None`." :22: "Only a source app or ordinary job owns grants. Replies work '
              'automatically. Two initiators need two declarations." implementation.md:37: "Named or bidirectional connection | Move each direction to its source. '
              'Report old names for audit." README.md of this run: `Connection(a, b)` is `connects_to` on the source app. So: source = the declaring app, target = the '
              'entry, protocol = the `/udp` suffix (TCP bare); `bidirectional` = two declarations; `name` and `connection.id` (v2.md:355) no longer exist: the part of the '
              'record about the derived `connection.id` in 12 combinations of protocol and name has no 1.2 counterpart (the read-only `Source` of `apps.sources()` has '
              '`kind`, `id`, `protocol`) and is not observed.'),
    "1.2:7": ('v3.md:281: "The 1.0.0 machine autoscaling surface is gone from every build: ... the events `capacity.required`, `capacity.requested`, '
              '`capacity.available` and `capacity.failed`." The record names only the types of v2.md 12 and the prefixes; v2.md 12.2 lists none of the removed '
              'types. The same refusal as the record; marked because 1.2 names them.'),
}


def tree_hash(src: Path) -> str:
    h = hashlib.sha256()
    for path in sorted(src.rglob("*.py")):
        h.update(str(path.relative_to(src)).encode() + b"\0" + path.read_bytes() + b"\0")
    return h.hexdigest()


def last_name(path):
    if not path:
        return None
    names = re.findall(r"[A-Za-z_][A-Za-z0-9_]*", re.sub(r"\[[^\]]*\]", "", path))
    return names[-1] if names else None


def short(value, n=60):
    text = repr(value)
    return text if len(text) <= n else text[: n - 14] + f"...({len(text)} chars)"


def show(r):
    kw = r["kw"]
    if isinstance(kw, M):
        return repr(kw)
    parts = []
    for k, v in kw.items():
        parts.append(f"{k}=<removed>" if v is DEL else f"{k}={short(v, 110)}")
    text = ", ".join(parts) or "(defaults)"
    if r["app"]:
        text += "  | app: " + ", ".join(f"{k}={short(v)}" for k, v in r["app"].items())
    return text


def outcome(exc):
    if exc is None:
        return "accepted"
    path = getattr(exc, "path", None)
    return type(exc).__name__ + (f"@{path}" if path else "")


def attempt(fn):
    try:
        return fn(), None
    except BaseException as exc:  # noqa: BLE001
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        return None, exc


def dig(data, path):
    for step in path:
        data = data[step]
    return data


def jsonable(d):
    return json.loads(json.dumps(d))


def run_row(r, cluster, ep):
    K = KINDS[r["kind"]]
    problems = []
    obj, cexc = attempt(lambda: K.build(r))
    if r["nofd"]:
        back, fexc = None, None
    else:
        back, fexc = attempt(lambda: K.fromd(r))
    holder = {}

    def deploy():
        o = K.build(r)
        res = K.wrap(r, o)
        holder["res"], holder["obj"] = res, o
        return cluster.deploy(*res) if isinstance(res, list) else cluster.deploy(res)

    before = len(ep.log)
    dep, dexc = attempt(deploy)
    sent = ep.log[before:]
    posts = [q for q in sent if q.method == "POST" and q.path == "/v3/deploy"]
    if r["expect"]:
        field = r["expect"]
        want = r["ctor"]

        def names(exc):
            return isinstance(exc, ValidationError) and last_name(exc.path) == field

        for what, exc in (("ctor", cexc), ("deploy", dexc)):
            if exc is None or not isinstance(exc, want) or (want is ValidationError and not names(exc)):
                problems.append(f"{what} gave {outcome(exc)}, wanted {want.__name__} naming {field}")
        if not r["nofd"] and not names(fexc):
            problems.append(f"from_dict gave {outcome(fexc)}, wanted ValidationError naming {field}")
        if sent:
            problems.append(f"{len(sent)} request(s) reached the endpoint: " + ", ".join(f"{q.method} {q.path}" for q in sent))
    else:
        for what, exc in (("ctor", cexc), ("from_dict", fexc), ("deploy", dexc)):
            if exc is not None:
                problems.append(f"{what} refused: {outcome(exc)}: {getattr(exc, 'message', exc)}")
        if cexc is None and dexc is None:
            objs = obj if isinstance(obj, list) else [obj]
            backs = back if isinstance(back, list) else [back]
            if not r["nofd"] and fexc is None and backs != objs:
                problems.append("from_dict(kwargs) != ctor result")
            for o in objs:
                if type(o).from_dict(jsonable(o.to_dict())) != o:
                    problems.append("from_dict(to_dict()) != object")
            if len(posts) != 1:
                problems.append(f"{len(posts)} POST /v3/deploy logged")
            else:
                body = json.loads(posts[0].body)
                res = holder["res"] if isinstance(holder["res"], list) else [holder["res"]]
                if len(body["resources"]) != len(res):
                    problems.append(f"body holds {len(body['resources'])} resources, {len(res)} deployed")
                else:
                    for entry, x in zip(body["resources"], res):
                        if entry["kind"] != K.resource:
                            problems.append(f"body kind {entry['kind']}, wanted {K.resource}")
                        if entry["spec"] != jsonable(x.to_dict()):
                            problems.append("body spec != to_dict()")
                    if not isinstance(holder["res"], list):
                        part = K.part(r, body["resources"][0]["spec"])
                        if part != jsonable(holder["obj"].to_dict()):
                            problems.append("the declaration in the body != to_dict() of the object")
                        for path, value in r["asserts"]:
                            got = dig(part, path)
                            if got != value:
                                problems.append(f"to_dict {path} is {got!r}, wanted {value!r}")
    return obj, cexc, fexc, dexc, len(sent), problems


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "PYCOR-027"))
    out = Path(parser.parse_args().out)
    out.mkdir(parents=True, exist_ok=True)
    src = Path(nca.__file__).parent
    print(f"sdk {nca.__version__} from {src} tree sha256 {tree_hash(src)}")
    keys = [(r["kind"], r["rule"], show(r)) for r in ROWS]
    dupes = len(keys) - len(set(keys))
    rules = [r for r in ROWS if not r["info"]]
    infos = [r for r in ROWS if r["info"]]
    invalid_rules = [r for r in rules if r["expect"]]
    by_kind = {}
    for r in ROWS:
        by_kind[r["kind"]] = by_kind.get(r["kind"], 0) + 1
    print(f"table: {len(ROWS)} rows ({len(rules)} rule rows: {len(invalid_rules)} invalid, {len(rules) - len(invalid_rules)} valid; "
          f"{len(infos)} info rows); distinct (kind, rule, values) {len(set(keys))}, repeated {dupes}; by kind {by_kind}; "
          f"rules {len({r['rule'] for r in ROWS})}; marked {sum(1 for r in ROWS if r['mark'])}")

    deployment = {"id": "dep-1", "kind": "batch", "resource_id": "t", "app_id": "t", "revision": 3, "action": "created", "changes": []}
    results, failures = [], 0
    with Endpoint() as ep:
        ep.on("POST", "/v3/deploy", ok(deployment))
        with nca.Cluster(ep.url, api_key=ep.api_key) as cluster:
            for r in ROWS:
                obj, c, f, d, n, problems = run_row(r, cluster, ep)
                state = "ok" if not problems else "MISMATCH"
                results.append((r, state, outcome(c), outcome(f) if not r["nofd"] else "-", outcome(d), n, problems))
                tag = f" [{r['mark']}]" if r["mark"] else ""
                if problems and not r["info"]:
                    failures += 1
                    print(f"FAIL row {r['n']} {r['rule']} {r['kind']}({show(r)}){tag}: " + "; ".join(problems))
                elif problems:
                    print(f"INFO row {r['n']} {r['rule']} {r['kind']}({show(r)}){tag}: not as the note expects ({'; '.join(problems)})")
        if ep.failed_connections:
            failures += 1
            print(f"FAIL connections: {ep.failed_connections} failed {ep.failed}")
        leaked = [q for q in ep.log if PLAIN_KEY.encode() in q.body or PLAIN_KEY.encode() in b"".join(f"{k}: {v}".encode() for k, v in q.headers)]
        if leaked:
            failures += 1
            print(f"FAIL secret: the plain signing key was sent in {len(leaked)} request(s)")
        posts_total = sum(1 for q in ep.log if q.method == "POST" and q.path == "/v3/deploy")
        other = [q for q in ep.log if not (q.method == "POST" and q.path == "/v3/deploy")]
        valid_rows = sum(1 for r, s, *_ in results if not r["expect"])
        sent_invalid = sum(1 for r, s, c, f, d, n, p in results if r["expect"] and not r["info"] and n)
        sent_info = sum(1 for r, s, c, f, d, n, p in results if r["expect"] and r["info"] and n)
        print(f"endpoint log: {len(ep.log)} requests in all: {posts_total} POST /v3/deploy for {valid_rows} rows built as valid (PAIR rows send "
              f"one request for two apps) and {sent_info} info rows expected invalid that the SDK accepted, {len(other)} other "
              f"({', '.join(sorted({q.method + ' ' + q.path for q in other}))}); rule rows expected invalid that sent a request: {sent_invalid}; "
              f"the plain signing key text appears in {len(leaked)} logged requests")

    with open(out / "table.tsv", "w", encoding="utf-8") as handle:
        handle.write("row\trule\tkind\trow type\tmark\texpected\targuments\tctor\tfrom_dict\tdeploy call\trequests logged\tresult\tnote\n")
        for r, state, c, f, d, n, problems in results:
            handle.write("\t".join([
                str(r["n"]), r["rule"], r["kind"], "info" if r["info"] else "rule", r["mark"],
                ("invalid at " + r["expect"]) if r["expect"] else "valid",
                show(r).replace("\t", " ").replace("\n", " "), c, f, d, str(n),
                state if not problems else "MISMATCH: " + " | ".join(problems), r["note"]]) + "\n")
    with open(out / "marks.txt", "w", encoding="utf-8") as handle:
        for key, text in QUOTES.items():
            handle.write(f"{key}\t{text}\n")
    by_mark = {}
    for r, state, *_ in results:
        if r["mark"]:
            by_mark.setdefault(r["mark"], []).append((state, r["info"]))
    print("rows marked 1.2: " + ", ".join(f"{k} {len(v)} ({sum(1 for s, i in v if s == 'ok')} as expected)"
                                         for k, v in sorted(by_mark.items(), key=lambda kv: int(kv[0].split(':')[1]))))
    n_info_bad = sum(1 for r, s, *_ in results if r["info"] and s != "ok")
    print(f"{'PASS' if not failures else 'FAIL'}: {failures} rule rows with another outcome than demanded "
          f"({sum(1 for r, s, *_ in results if not r['info'] and s == 'ok')} of {len(rules)} rule rows as demanded; "
          f"info rows {len(infos)}, {n_info_bad} not as noted)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
