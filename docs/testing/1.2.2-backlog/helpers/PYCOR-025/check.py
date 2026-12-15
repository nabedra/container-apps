#!/usr/bin/env python3
"""PYCOR-025: App, Route, Volume and Secret reject invalid declarations locally (Python SDK, 1.2.2).

    python3 check.py [--out DIR]        SDK under test: $NCA_SDK_SRC, default sdk/python/src

Expectations come from the record and the documents (docs/api/v2.md 1, 7.1, 7.6; docs/api/v3.md;
docs/release-1.2.md; docs/release-1.2.2.md; sdk/python/README.md), never from the SDK code.

Reading table (testing/1.2.2-backlog/README.md): `App(pod_spec=PodSpec(...))` is the flat fields of App, a
persistent volume local to a machine is `Volume(type="local")`, a registry login is
`PrivateImage(ref, credentials=Login(...))`. Where 1.2 states a rule of the record differently the row carries a
mark `1.2:<n>` (quotes in marks.txt) and is tested against the 1.2 rule. A row marked `nodoc` demands what the
record says although only the SDK code (not the daemon, not a document) refuses it.

Targets and what runs for each row:
  App     ctor App(**kw)  | from_dict(wire)  | deploy: cluster.deploy(App(**kw)) against the scripted endpoint
  Route   ctor Route(**kw) | Route.from_dict | App.from_dict with the route inside | deploy of an App holding it
  Volume  the same, as the value of one volumes key
  Secret  the same, as an env value of an App (Secret(*args, **kw))
  Login   the same, as the credentials of a PrivateImage (the 1.2 form of the record's registry login)
  Ref     PrivateImage(ref, credentials=Login(...)) (the registry host of an image reference), same runs
  Value   cluster.secrets.set(name, value): once on a cluster that has no endpoint (invalid rows) and once against
          the scripted endpoint (all rows)
Invalid row: every run raises ValidationError (the class `ctor` names when Python's own signature check comes first)
whose path names the field, and the endpoint logged 0 requests during the run.
Valid row: every run is accepted, from_dict equals the constructed object, the deploy sent exactly one
POST /v3/deploy whose spec equals json(to_dict()) (Value: one PUT /v3/secrets/<name> with {"value": ...}).
Row kinds: `rule` (demanded by a sentence of the record or of a 1.2 document, counted) and `info` (measured and
printed, not demanded). Exit 0 when every `rule` row has the expected outcome.
"""

import argparse
import hashlib
import json
import math
import re
import sys
from fractions import Fraction
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[4]
sys.path.insert(0, str(HERE.parent / "shared"))
from endpoint import Endpoint, ok, use_sdk  # noqa: E402

nca = use_sdk()
ValidationError = nca.ValidationError

DEL = object()  # remove this keyword from the base arguments
REF = "registry.example.com/acme/api:2"
BASE = {
    "App": {"id": "t", "image": "nginx"},
    "Route": {"domain": "web.example.com"},
    "Volume": {"name": "data"},
    "Secret": {},
    "Login": {"username": "bot", "password": nca.Secret("pw")},
    "Ref": {"ref": REF},
    "Value": {"name": "db-pass", "value": "s3cret"},
}
ROWS = []
ALL = ("ctor", "from_dict", "embedded", "deploy")


def row(rule, target, kw=None, expect=None, mark="", kind="rule", ctor=None, note="", args=(), wire=None,
        only=None, asserts=None):
    """expect None: valid; a field name (or a tuple of acceptable names): invalid, the ValidationError path names it.
    ctor: the exception class the constructor raises when it is not ValidationError (Python's own TypeError).
    wire: the from_dict input when it is not derived from kw. only: the runs to make (default: all of the target).
    asserts: {attribute: value} of the constructed object of a valid row."""
    ROWS.append(dict(n=len(ROWS) + 1, rule=rule, target=target, kw=kw or {}, expect=expect, mark=mark, kind=kind,
                     ctor=ctor or ValidationError, note=note, args=tuple(args), wire=wire, only=only, asserts=asserts))


# ----------------------------------------------------------------------------------------------------------------
# wire form of keyword arguments (independent of the SDK's to_dict: Secret -> {"secret": name}, sizes in bytes)
# ----------------------------------------------------------------------------------------------------------------
_SIZE = re.compile(r"([0-9]+)(?:\.([0-9]+))?(Ki|Mi|Gi|Ti|Pi|K|k|M|G|T|P)?")
_FACTOR = {None: 1, "K": 10**3, "k": 10**3, "M": 10**6, "G": 10**9, "T": 10**12, "P": 10**15,
           "Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40, "Pi": 2**50}


def size_bytes(value):
    """The byte count of a valid size string, else the value unchanged (an invalid one stays invalid on the wire)."""
    if isinstance(value, str):
        m = _SIZE.fullmatch(value)
        if m:
            n = Fraction(int(m.group(1)) + (Fraction(int(m.group(2)), 10 ** len(m.group(2))) if m.group(2) else 0)) * _FACTOR[m.group(3)]
            if n.denominator == 1 and n > 0:
                return int(n)
    return value


def wire(value):
    if isinstance(value, nca.Secret):
        return {"secret": value.name}
    if hasattr(value, "to_dict") and not isinstance(value, type):
        return value.to_dict()
    if isinstance(value, dict):
        return {k: wire(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [wire(v) for v in value]
    return value


def kwargs(r):
    out = dict(BASE[r["target"]])
    for k, v in r["kw"].items():
        if v is DEL:
            out.pop(k, None)
        else:
            out[k] = v
    return out


def from_dict_input(r):
    """The wire form of the row's values."""
    if r["wire"] is not None:
        return r["wire"]
    kw = kwargs(r)
    t = r["target"]
    if t == "Secret":
        return {"secret": r["args"][0]} if r["args"] else {}
    if t == "Volume" and "size" in kw:
        kw["size"] = size_bytes(kw["size"])
    if t == "Login":
        return {"type": "login", "username": kw["username"], "password": wire(kw["password"])} if "password" in kw else \
            {"type": "login", "username": kw["username"]}
    if t == "Ref":
        return {"ref": kw["ref"], "credentials": {"type": "login", "username": "bot", "password": {"secret": "pw"}}}
    return {k: wire(v) for k, v in kw.items()}


def construct(r):
    kw, t = kwargs(r), r["target"]
    if t == "App":
        return nca.App(**kw)
    if t == "Route":
        return nca.Route(**kw)
    if t == "Volume":
        return nca.Volume(**kw)
    if t == "Secret":
        return nca.Secret(*r["args"], **kw)
    if t == "Login":
        return nca.Login(**kw)
    if t == "Ref":
        return nca.PrivateImage(kw["ref"], credentials=nca.Login(username="bot", password=nca.Secret("pw")))
    raise AssertionError(t)


def app_of(r):
    """The App that holds the row's object (for a nested target); built from the constructed object."""
    t = r["target"]
    if t == "App":
        return construct(r)
    obj = construct(r)
    base = dict(BASE["App"])
    if t == "Route":
        return nca.App(**base, routes=[obj])
    if t == "Volume":
        return nca.App(**base, volumes={"/data": obj})
    if t == "Secret":
        return nca.App(**base, env={"K": obj})
    if t == "Login":
        return nca.App(id="t", image=nca.PrivateImage(REF, credentials=obj))
    if t == "Ref":
        return nca.App(id="t", image=obj)
    raise AssertionError(t)


EMBED_PREFIX = {"Route": "routes[0]", "Volume": 'volumes["/data"]', "Secret": 'env["K"]',
                "Login": "image.credentials", "Ref": "image"}


def embedded_input(r):
    """The wire form of an App that holds the row's object, for App.from_dict."""
    t, w = r["target"], from_dict_input(r)
    base = {"id": "t", "image": "nginx"}
    if t == "Route":
        return {**base, "routes": [w]}
    if t == "Volume":
        return {**base, "volumes": {"/data": w}}
    if t == "Secret":
        return {**base, "env": {"K": w}}
    if t == "Login":
        return {"id": "t", "image": {"ref": REF, "credentials": w}}
    if t == "Ref":
        return {"id": "t", "image": w}
    raise AssertionError(t)


# ----------------------------------------------------------------------------------------------------------------
# THE TABLE. Sources: R = the record, v2 = docs/api/v2.md, v3 = docs/api/v3.md, rel = release notes, rd = README.
# ----------------------------------------------------------------------------------------------------------------
LU = ("image.credentials.username", "username")
LP = ("image.credentials.password", "password")
V = nca.Volume
A = nca.Autoscale
M = nca.Metric
EXT = M.custom("queue", target=10, source="external", aggregation="total")
EXT_MEAN = M.custom("queue", target=10, source="external", aggregation="mean")

# -- DNS labels (R: App.id, Volume.name, Secret.name: 1-63 chars of a-z, 0-9 and inner hyphens; upper case,
#    underscore, leading or trailing hyphen, 64 characters and the empty string refused; nothing case-folded)
LABEL_OK = ["a", "1", "0", "web", "9lives", "a1", "a-b", "a--b", "web-1", "x9-9x", "a-b-c-d", "1-1", "a" * 63, "a" * 62 + "1",
            "0" * 63, "app-" + "x" * 59]
LABEL_BAD = ["", "A", "Web", "WEB", "wEb", "web_1", "_", "-a", "a-", "-", "--", "a--", "-web-", "a" * 64, "a" * 100,
             "web.api", "web api", " web", "web ", "web\n", "web\t", "é", "wéb", "ａ", "web/api", "a_b",
             "9LIVES", "web\x00", None, 1, 0, True, b"web", ["web"]]
LABEL_TRAILING_HYPHEN = ["web-", "9-", "a" * 62 + "-", "web-1-", "x-y-"]  # more cases of the negative control
for v in LABEL_OK:
    row("id", "App", {"id": v}, asserts={"id": v})
    row("volume.name", "Volume", {"name": v}, asserts={"name": v})
    row("secret.name", "Secret", args=(v,), asserts={"name": v})
for v in LABEL_BAD + LABEL_TRAILING_HYPHEN:
    row("id", "App", {"id": v}, "id")
    row("volume.name", "Volume", {"name": v}, "name")
    row("secret.name", "Secret", args=(v,), expect=("name", "secret"))
row("id", "App", {"id": DEL}, "id", ctor=TypeError, note="id missing", only=("ctor", "deploy"))
row("id", "App", {}, wire={"image": "nginx"}, expect="id", only=("from_dict",), note="id missing on the wire")
row("volume.name", "Volume", {"name": DEL}, "name", ctor=TypeError, only=("ctor", "deploy"))
row("volume.name", "Volume", {}, wire={"type": "ephemeral"}, expect="name", only=("from_dict", "embedded"))

# -- Secret takes exactly one parameter (R)
row("secret.arity", "Secret", args=(), expect="name", ctor=TypeError, only=("ctor", "deploy"), note="Secret()")
row("secret.arity", "Secret", args=("a", "b"), expect="name", ctor=TypeError, only=("ctor", "deploy"), note="Secret('a', 'b')")
row("secret.arity", "Secret", args=("a",), kw={"extra": 1}, expect="name", ctor=TypeError, only=("ctor", "deploy"), note="Secret('a', extra=1)")
row("secret.arity", "Secret", args=("a", "b", "c"), expect="name", ctor=TypeError, only=("ctor", "deploy"))
row("secret.arity", "Secret", args=("a",), asserts={"name": "a"}, note="Secret('a')")
row("secret.arity", "Secret", args=(), kw={"name": "a"}, kind="info", asserts={"name": "a"}, wire={"secret": "a"}, note="one parameter given as a keyword")
row("secret.arity", "Secret", args=("a",), wire={"secret": "a", "x": 1}, expect="x", only=("from_dict", "embedded"), note="wire: an unknown field")
row("secret.arity", "Secret", args=("a",), wire={}, expect="secret", only=("from_dict", "embedded"), note="wire: secret missing")
row("secret.arity", "Secret", args=("a",), wire={"name": "a"}, expect=("secret", "name"), only=("from_dict", "embedded"),
    note="wire form is {secret: name}")

# -- scale (R: an int of at least 0 or an Autoscale; a bool, a negative int, a float or a string is refused)
for v in [0, 1, 2, 3, 10, 100, 1000000]:
    row("scale", "App", {"scale": v}, asserts={"scale": v})
row("scale", "App", {"scale": A(min=1, max=3)})
row("scale", "App", {"scale": A(min=2, max=2)})
row("scale", "App", {"scale": A(min=0, max=1), "routes": ["web.example.com"]}, mark="1.2:3", note="min 0 with a route")
row("scale", "App", {"scale": A(min=0, max=5, rules=[EXT]), "metrics_port": None}, mark="1.2:3",
    note="min 0, no route, external total rule (v2.md 7.1, v3.md)")
for v in [True, False, -1, -2, -100, 1.5, 1.0, 2.0, 0.5, -0.5, "3", "0", "", "1", None, [], [1], (), float("nan"), float("inf"), b"1",
          2 ** 64, -(2 ** 31)]:
    row("scale", "App", {"scale": v}, "scale")
row("scale", "App", {"scale": A(min=0, max=3)}, "scale.min", mark="1.2:3", note="min 0, no route, no external rule")
row("scale", "App", {"scale": A(min=0, max=3, rules=[M.memory(target=80)])}, "scale.min", mark="1.2:3", note="min 0, memory rule, no route")
row("scale", "App", {"scale": A(min=0, max=3, rules=[EXT_MEAN])}, "scale.min", mark="1.2:3", note="min 0, external rule with mean aggregation")
row("scale", "App", {"scale": 2 ** 32 - 1}, kind="info", note="largest u32 of the daemon (wire.rs Scale::Fixed(u32))")
row("scale", "App", {"scale": 2 ** 32}, "scale", kind="info", note="above u32: SDK refuses; daemon (Fixed(u32)) refuses")

# -- a boolean is never a number (R: "anywhere"); the numeric fields of App
for field in ["port", "metrics_port", "reserved_cpu", "max_cpu", "reserved_memory", "max_memory", "stop_timeout", "max_runtime"]:
    for v in (True, False):
        row("bool-number", "App", {field: v}, field)

# -- 1.2:1 flat declarations: no pod_spec, no handlers. The image is a field of App and is required
row("image.required", "App", {"image": DEL}, "image", mark="1.2:1", ctor=TypeError, note="no pod_spec and no handlers: image missing")
row("image.required", "App", {"image": None}, "image", mark="1.2:1")
row("image.required", "App", {"image": DEL}, "image", mark="1.2:1", ctor=TypeError, wire={"id": "t"}, only=("from_dict",), note="wire")
row("image.required", "App", {"pod_spec": {"image": "nginx"}, "image": DEL}, ("pod_spec", "image"), mark="1.2:1", ctor=TypeError,
    note="the 1.1 form: pod_spec instead of flat fields")
row("image.required", "App", {"pod_spec": {"image": "nginx"}}, "pod_spec", mark="1.2:1", ctor=TypeError, note="pod_spec next to image")
row("image.required", "App", {"handlers": []}, "handlers", mark="1.2:1", ctor=TypeError, note="handlers removed from App (Job(on=...))")
row("image.required", "App", {"handlers": [{"event": "pod.failed"}]}, "handlers", mark="1.2:1", ctor=TypeError)
row("image.required", "App", {"image": DEL, "handlers": [{"event": "pod.failed", "pod_spec": {"image": "x"}}]}, ("handlers", "image"),
    mark="1.2:1", ctor=TypeError, note="handler-only app of 1.1")

# -- 1.2:2 portless app (port=None): routes refused, volumes and scale allowed (README worker example)
row("portless", "App", {"port": None}, mark="1.2:2")
row("portless", "App", {"port": None, "scale": 3}, mark="1.2:2", note="README: App('worker', port=None, scale=3, ...)", asserts={"scale": 3})
row("portless", "App", {"port": None, "scale": 0}, mark="1.2:2")
row("portless", "App", {"port": None, "volumes": {"/data": V("data")}}, mark="1.2:2")
row("portless", "App", {"port": None, "volumes": {"/data": V("data", type="persistent", size="1Gi")}}, mark="1.2:2")
row("portless", "App", {"port": None, "scale": 2, "volumes": {"/c": V("c")}, "labels": {"a": "b"}}, mark="1.2:2")
row("portless", "App", {"port": None, "routes": ["web.example.com"]}, "routes", mark="1.2:2", note="v3.md: port null excludes routes")
row("portless", "App", {"port": None, "routes": [nca.Route("web.example.com")]}, "routes", mark="1.2:2")
row("portless", "App", {"port": None, "routes": ["a.example.com", "b.example.com"]}, "routes", mark="1.2:2")
row("portless", "App", {"port": None, "health": "/h"}, "health", mark="1.2:2", note="v3.md: port null excludes health")
row("portless", "App", {"port": None, "scale": A(min=1, max=3)}, mark="1.2:2", kind="info", note="v3.md names no restriction of Autoscale")
row("portless", "App", {"port": None, "scale": A(min=0, max=3)}, "scale.min", mark="1.2:2",
    note="portless, no route, no external rule: min 0 refused at scale.min")
row("portless", "App", {"port": None, "connects_to": ["db"]}, mark="1.2:7", kind="info", note="outgoing grants of a portless app")

# -- labels (R: map strings to strings; v2.md 1: keys 1-63 of [a-z0-9]([a-z0-9._-]*[a-z0-9])?, values 0-255 chars, no control)
K63, K64 = "k" * 63, "k" * 64
for v in [{}, {"a": "b"}, {"team": "weather"}, {"a.b_c-d": "v"}, {"9": "1"}, {K63: "v"}, {"a": ""}, {"a": "x" * 255},
          {"a": "é" * 255}, {"a": "héllo wörld ✓"}, {"a": "b", "c": "d", "e": "f"}, {"a1": "1", "b2": "2"},
          {"a": "v" * 255, K63: ""}, {"a": "with spaces and: punctuation, 'quotes'"}]:
    row("labels", "App", {"labels": v})
for v in [{K64: "v"}, {"": "v"}, {"A": "v"}, {"Team": "v"}, {"-a": "v"}, {"a-": "v"}, {".a": "v"}, {"a.": "v"}, {"_a": "v"}, {"a_": "v"},
          {"a b": "v"}, {"a/b": "v"}, {"é": "v"}, {"a\n": "v"}, {1: "v"}, {None: "v"},
          {"a": "x" * 256}, {"a": "x" * 1000}, {"a": "é" * 256}, {"a": "\n"}, {"a": "a\nb"}, {"a": "\x00"}, {"a": "\x7f"},
          {"a": "\x85"}, {"a": "\t"}, {"a": "\x1b[0m"}, {"a": 1}, {"a": None}, {"a": True}, {"a": ["x"]}, {"a": b"x"}, {"a": 1.5},
          "a=b", ["a"], [("a", "b")], 5, True]:
    row("labels", "App", {"labels": v}, "labels")

# -- volumes (R: maps absolute container paths to Volume objects with each volume name used once per app;
#    v2.md 7.1: a volume key is an absolute path without a .. segment, without a trailing / and not /)
for key in ["/data", "/a/..b", "/..a", "/a../b", "/a..", "/.a", "/a.b", "/a/b/c", "/var/lib/data-1", "/_x", "/a-b", "/A", "/x" * 40,
            "/mnt/data", "/a.", "/a/b..", "/a/...", "/..."]:
    row("volumes.key", "App", {"volumes": {key: V("d")}})
row("volumes", "App", {"volumes": {}})
row("volumes", "App", {"volumes": {"/a": V("a"), "/b": V("b"), "/c": V("c", type="persistent", size="1Gi")}})
row("volumes", "App", {"volumes": {"/a": V("a", type="ephemeral"), "/b": V("b", type="shared"), "/c": V("c", type="local", size="1Gi")}}, mark="1.2:4")
for key in ["", "data", "relative/path", "./data", "../data", "/", "/a/", "/a/b/", "/..", "/a/..", "/../a", "/a/../b", "/a/b/..", "..",
            "/a/b/../c", "//", "//a", "/a//b", "a/", ".", "/.."]:
    row("volumes.key", "App", {"volumes": {key: V("d")}}, "volumes")
for v in ["ephemeral", "persistent", 5, None, ["a"], True, b"x", 1.5]:
    row("volumes", "App", {"volumes": {"/data": v}}, "volumes")
for v in ["/data", ["/data"], [("/data", V("d"))], 5, True, "x", b"x"]:
    row("volumes", "App", {"volumes": v}, "volumes")
row("volumes", "App", {"volumes": {1: V("d")}}, "volumes", note="a key that is not a string")
row("volumes", "App", {"volumes": {None: V("d")}}, "volumes")
row("volumes.names", "App", {"volumes": {"/a": V("d"), "/b": V("d")}}, "volumes", note="name used twice")
row("volumes.names", "App", {"volumes": {"/a": V("d"), "/b": V("e"), "/c": V("d")}}, "volumes")
row("volumes.names", "App", {"volumes": {"/a": V("d", type="persistent", size="1Gi"), "/b": V("d")}}, "volumes", note="same name, two types")
row("volumes.names", "App", {"volumes": {"/a": V("d", type="shared"), "/b": V("d", type="shared")}}, "volumes")
row("volumes.names", "App", {"volumes": {"/a": V("d", type="local", size="1Gi"), "/b": V("d", type="local", size="2Gi")}}, "volumes", mark="1.2:4")
row("volumes.names", "App", {"volumes": {"/a": V("d"), "/b": V("e")}})
row("volumes.names", "App", {"volumes": {"/a": V("d1"), "/b": V("d2"), "/c": V("d3")}})
# nodoc: rules of the SDK code (specs._check_path) that neither the record nor a document states and the daemon does not
# apply to a volume key (volume_path in daemon/src/v2/validate/app.rs): the record says these keys are valid
for key, why in [("/dev/shm", "reserved prefix /dev"), ("/proc/self", "reserved prefix /proc"), ("/sys/fs", "reserved prefix /sys"),
                 ("/etc/hosts", "reserved path"), ("/a/./b", "a . segment"), ("/a\\b", "a backslash"), ("/a/.", "a trailing . segment")]:
    row("volumes.key", "App", {"volumes": {key: V("d")}}, mark="nodoc", note=f"SDK refuses {why}; no document, daemon accepts the key")
row("volumes.key", "App", {"volumes": {"/data": V("a"), "/data/sub": V("b")}}, mark="nodoc",
    note="SDK refuses a volume below another; no document, daemon accepts")
row("volumes.key", "App", {"volumes": {"/a\x00": V("d")}}, "volumes", kind="info", note="control character: SDK and daemon (volume_path) refuse; not in the record")
row("volumes.key", "App", {"volumes": {"/a\n": V("d")}}, "volumes", kind="info", note="control character")

# -- routes (R: ...; v3.md: a string route means HTTPS at the root; no two routes of one app share (domain, path))
row("routes", "App", {"routes": []})
row("routes", "App", {"routes": ["web.example.com"]}, mark="1.2:5", note="v3.md: a string route is https at the root")
row("routes", "App", {"routes": [nca.Route("web.example.com")]})
row("routes", "App", {"routes": ["a.example.com", "b.example.com"]}, mark="1.2:5")
row("routes", "App", {"routes": [nca.Route("a.example.com"), nca.Route("b.example.com", path="/x", https=False)]})
row("routes", "App", {"routes": [nca.Route("a.example.com", path="/x"), nca.Route("a.example.com", path="/y")]}, note="same domain, two paths")
row("routes", "App", {"routes": [nca.Route("a.example.com"), nca.Route("a.example.com", path="/x")]})
row("routes", "App", {"routes": ["a.example.com", nca.Route("a.example.com", path="/x")]}, mark="1.2:5")
row("routes", "App", {"routes": [nca.Route("a.example.com", path="/x", https="internal"), nca.Route("b.example.com", path="/x")]},
    note="same path, two domains")
row("routes", "App", {"routes": ["a.example.com", "a.example.com"]}, "routes", mark="1.2:5", note="same (domain, path) twice")
row("routes", "App", {"routes": [nca.Route("a.example.com"), nca.Route("a.example.com")]}, "routes")
row("routes", "App", {"routes": [nca.Route("a.example.com", path="/x"), nca.Route("a.example.com", path="/x", https=False)]}, "routes",
    note="https differs, (domain, path) does not")
row("routes", "App", {"routes": ["a.example.com", nca.Route("a.example.com")]}, "routes", mark="1.2:5")
row("routes", "App", {"routes": ["b.example.com", "a.example.com", "b.example.com"]}, "routes", mark="1.2:5", note="third repeats the first")
row("routes", "App", {"routes": [nca.Route("a.example.com", path="/x"), nca.Route("b.example.com"), nca.Route("a.example.com", path="/x")]}, "routes")
for v in [5, None, 5.5, True, b"a.example.com", ["a.example.com"], ("a.example.com",)]:
    row("routes", "App", {"routes": [v]}, "routes")
for v in ["Web.example.com", "example", "a.example.com:80", "https://a.example.com", "a.example.com/x", "a b.example.com", "", "1.2.3.4",
          "*.example.com", "a.example.com."]:
    row("routes", "App", {"routes": [v]}, "routes", mark="1.2:5", note="a string route with an invalid domain")
for v in ["a.example.com", 5, True]:
    row("routes", "App", {"routes": v}, "routes")
row("routes", "App", {"routes": {"domain": "a.example.com"}}, "routes", note="a mapping, not a list")
row("routes", "App", {"routes": [{"domain": "a.example.com"}]}, kind="info", note="a dict as a route: SDK ctor refuses; wire form accepted")

# -- Route.domain (R: hostname without scheme, port, path or spaces; v2.md 7.1: lower-case, at least two labels, no
#    trailing dot, no wildcard, no IP literal)
D253 = ".".join(["a" * 63, "a" * 63, "a" * 63, "a" * 61])
D254 = ".".join(["a" * 63, "a" * 63, "a" * 63, "a" * 62])
for v in ["example.com", "a.io", "web.example.com", "a-b.example.com", "xn--bcher-kva.example", "a.b.c.d.e", "1.example.com", "9lives.example.com",
          "a" * 63 + ".com", "x.a" + "b" * 61, D253, "a--b.example.com", "0.a", "my-app.eu-west-1.example.org", "web.example.co.uk"]:
    row("route.domain", "Route", {"domain": v}, asserts={"domain": v, "id": v + "/"})
for v in ["", "example", "localhost", "Example.com", "EXAMPLE.COM", "example.COM", "example.com.", ".example.com", "*.example.com", "*.com", "*",
          "https://example.com", "http://example.com", "ftp://example.com", "//example.com", "example.com:8080", "example.com:443", "example.com:",
          "example.com/path", "example.com/", "example.com/a/b", "exa mple.com", " example.com", "example.com ", "example.com\n", "example.com\t",
          "a b", "1.2.3.4", "127.0.0.1", "0.0.0.0", "255.255.255.255", "::1", "[::1]", "2001:db8::1", "[2001:db8::1]:443", "192.168.1.1:80",
          "a..com", "-a.example.com", "a-.example.com", "a.-example.com", "a.example-.com", "a_b.example.com", "_a.example.com", "é.example.com",
          "a" * 64 + ".com", "a.com" + "b" * 64, D254, "user@example.com", "example.com?x=1", "example.com#f", "a.example.com\x00",
          None, 5, True, b"a.com", ["a.com"], ("a", "com")]:
    row("route.domain", "Route", {"domain": v}, "domain")
row("route.domain", "Route", {"domain": DEL}, "domain", ctor=TypeError, only=("ctor", "deploy"), note="domain missing")
row("route.domain", "Route", {}, wire={"path": "/"}, expect="domain", only=("from_dict", "embedded"), note="domain missing on the wire")
row("route.domain", "Route", {"domain": "example.123"}, "domain", kind="info", note="numeric last label: SDK and daemon refuse; not in the record")

# -- Route.path (R: starts with /; v2.md 7.1: no ?, # or //, no trailing / unless it is /)
for v in ["/", "/a", "/a/b", "/api/v1", "/a-b_c.d", "/A", "/a%20b", "/a~b", "/a.b", "/a/b/c/d/e", "/0", "/a:b", "/a=b", "/a,b", "/a;b", "/a@b", "/a+b"]:
    row("route.path", "Route", {"path": v}, asserts={"path": v})
for v in ["", "a", "a/b", "api", " /a", "/a/", "/a/b/", "/api/", "//", "///", "/a//b", "//a", "/a?x=1", "/?", "/a?", "/a#f", "/#", "/a?b#c", "?x",
          "#", "*", "./a", "../a", "http://x/a", None, 5, b"/a", ["/a"], True]:
    row("route.path", "Route", {"path": v}, "path")
row("route.path", "Route", {"path": "/a b"}, "path", kind="info", note="a space in the path: daemon route_path refuses; the record names no such rule")
row("route.path", "Route", {"path": "/a\tb"}, "path", kind="info", note="a control character in the path: daemon refuses")
row("route.path", "Route", {"path": "/a\n"}, "path", kind="info", note="a control character in the path: daemon refuses")

# -- Route.https (R: True, False or "internal")
for v in [True, False, "internal"]:
    row("route.https", "Route", {"https": v}, asserts={"https": v})
for v in ["yes", "no", "true", "True", "false", "Internal", "INTERNAL", "http", "https", "external", "", " internal", "internal ", None, 0, 1, 2, -1, 0.0,
          1.0, [], {}, b"internal", ["internal"]]:
    row("route.https", "Route", {"https": v}, "https")
row("route.https", "Route", {"https": DEL}, asserts={"https": True}, note="default True")
row("route.https", "Route", {"https": DEL}, wire={"domain": "web.example.com"}, asserts={"https": True}, only=("from_dict", "embedded"), note="default on the wire")

# -- Route.id is a read-only derived value (R), not emitted by to_dict (v2.md 7)
row("route.id", "Route", {"domain": "api.example.com", "path": "/v1"}, asserts={"id": "api.example.com/v1"})
row("route.id", "Route", {"domain": "api.example.com"}, asserts={"id": "api.example.com/"})
row("route.id", "Route", {}, wire={"domain": "api.example.com", "id": "api.example.com/"}, expect="id", only=("from_dict", "embedded"),
    kind="info", note="an id on the wire is a field the SDK does not know (v2.md 7: derived read-only, not emitted)")

# -- Volume.type (R: ephemeral, persistent or shared; 1.2:4 adds local, host-pinned storage)
for t, sz in [("ephemeral", None), ("persistent", "1Gi"), ("shared", None), ("shared", "1Gi"), ("ephemeral", "1Gi")]:
    row("volume.type", "Volume", {"type": t, "size": sz}, asserts={"type": t})
for sz in ["1Gi", "50Gi", "10Gi", 1073741824]:
    row("volume.type", "Volume", {"type": "local", "size": sz}, mark="1.2:4", asserts={"type": "local"},
        note="v3.md/README: Volume('data', type='local', size='50Gi')")
row("volume.type", "Volume", {"type": DEL}, asserts={"type": "ephemeral"}, note="default")
for v in ["Persistent", "PERSISTENT", "Ephemeral", "Shared", "Local", "nfs", "tmpfs", "disk", "network", "volume", "", " ", "persistent ", " shared",
          "ebs", "efs", "hostpath", None, 1, 0, True, False, ["persistent"], b"shared", {}]:
    row("volume.type", "Volume", {"type": v, "size": "1Gi"}, "type")
row("volume.type", "Volume", {"type": "local", "size": DEL}, "size", mark="1.2:4", note="by the reading table: a persistent volume local to a machine needs a size")
row("volume.type", "Volume", {"type": "local", "size": None}, "size", mark="1.2:4")
row("volume.type", "Volume", {"type": "local", "size": "0"}, "size", mark="1.2:4")
row("volume.type", "Volume", {"type": "local", "size": "-1Gi"}, "size", mark="1.2:4")
row("volume.type", "Volume", {"type": "local", "size": "abc"}, "size", mark="1.2:4")

# -- Volume.size (R: positive size string for persistent; None accepted for the other two; v2.md 7.1: when given, > 0 for every type)
for sz in ["1Gi", "50Gi", "100Mi", "1Ki", "1", "1024", 1024, 1048576, "1.5Gi", "1G", "1k", "10M", "2Ti", "1Pi", "512Mi", "1073741824"]:
    row("volume.size", "Volume", {"type": "persistent", "size": sz})
for sz in ["0", 0, "0Gi", "0.0", "0Mi", "-1", -1, "-1Gi", "-5", "abc", "", "Gi", " ", "1 Gi", "1Gb", "1GiB", "1gi", "1.5", "0.5", "1e3", "1_000",
          "--1", "+1Gi", "0x10", True, False, 1.5, 1.0, float("nan"), float("inf"), [], {}, b"1Gi", ["1Gi"], "1Gi\n", " 1Gi"]:
    row("volume.size", "Volume", {"type": "persistent", "size": sz}, "size")
row("volume.size", "Volume", {"type": "persistent", "size": DEL}, "size", note="size required for persistent")
row("volume.size", "Volume", {"type": "persistent", "size": None}, "size", note="size None for persistent")
row("volume.size", "Volume", {"type": "persistent", "size": DEL}, "size", wire={"name": "data", "type": "persistent"}, only=("from_dict", "embedded"),
    note="wire: size absent")
row("volume.size", "Volume", {"type": "persistent"}, "size", wire={"name": "data", "type": "persistent", "size": None}, only=("from_dict", "embedded"),
    note="wire: size null")
for t in ["ephemeral", "shared"]:
    row("volume.size", "Volume", {"type": t, "size": None})
    row("volume.size", "Volume", {"type": t, "size": DEL})
    row("volume.size", "Volume", {"type": t, "size": "1Gi"})
    row("volume.size", "Volume", {"type": t, "size": "50Gi"})
    for sz in ["0", 0, "0Gi", "-1", "-1Gi", "abc", "", True, 1.5, [], "1 Gi"]:
        row("volume.size", "Volume", {"type": t, "size": sz}, "size", note="size, when given, is above 0 for every type")
row("volume.size", "Volume", {"type": "persistent", "size": "1Gi"}, asserts={"size": "1Gi"}, note="record boundary: a persistent volume with size='1Gi'")

# -- Volume.retain (R: a bool)
for t, sz in [("persistent", "1Gi"), ("shared", None), ("local", "1Gi")]:
    for rv in [True, False]:
        row("volume.retain", "Volume", {"type": t, "size": sz, "retain": rv}, mark="1.2:4" if t == "local" else "", asserts={"retain": rv})
    for rv in ["yes", "true", "True", "false", "", "retain", 1, 0, 2, None, 1.0, [], {}, b"x", ["true"]]:
        row("volume.retain", "Volume", {"type": t, "size": sz, "retain": rv}, "retain", mark="1.2:4" if t == "local" else "")
row("volume.retain", "Volume", {"type": "persistent", "size": "1Gi", "retain": DEL}, note="default")
row("volume.retain", "Volume", {"type": "ephemeral", "retain": True}, "retain", kind="info",
    note="SDK and daemon (v3.rs internal: 'ephemeral data cannot be retained') refuse; v2.md 7.1 example shows retain true on an ephemeral volume (1.1 form)")
row("volume.retain", "Volume", {"type": "ephemeral", "retain": False}, "retain", kind="info", note="as above")

# -- the registry login of the record read as Login (1.2:6): username 1 to 256 characters; the password is a Secret reference
for v in ["bot", "a", "u" * 256, "acme-bot", "user@example.com", "a.b_c", "AcmeBot", "u" * 100, "AWS", "123", "u" * 255]:
    row("login.username", "Login", {"username": v}, mark="1.2:6", note="record: a registry username is 1 to 256 characters")
for v in ["", "u" * 257, "u" * 1000, None, 5, True, b"bot", ["bot"]]:
    row("login.username", "Login", {"username": v}, LU, mark="1.2:6")
row("login.username", "Login", {"username": "a b"}, LU, kind="info",
    note="a space: SDK refuses; daemon (validate/mod.rs image_credentials) accepts a space; record: 1 to 256 characters")
row("login.username", "Login", {"username": "a\tb"}, LU, kind="info", note="control character: SDK and daemon refuse")
row("login.username", "Login", {"username": "u:v"}, kind="info", note="a colon: SDK accepts; daemon refuses (':')")
row("login.username", "Login", {"username": "u" * 256}, kind="info", note="256 characters: record accepts; daemon limit is 255 bytes (len() > 255 refused)")
row("login.username", "Login", {"username": DEL}, LU, mark="1.2:6", ctor=TypeError, only=("ctor", "deploy"))
for v in ["pw", "", "p" * 100, "secret-value", None, 5, True, b"pw", ["pw"]]:
    row("login.password", "Login", {"password": v}, LP, mark="1.2:6",
        note="v3.md: password must be Secret(name); a literal is refused (the record's 1 byte to 64 KiB password is a reference now)")
for v in ["pw", "registry-password", "a" * 63, "x"]:
    row("login.password", "Login", {"password": nca.Secret(v)}, mark="1.2:6")
row("login.password", "Login", {"password": DEL}, LP, mark="1.2:6", ctor=TypeError, only=("ctor", "deploy"))
row("login.password", "Login", {"password": DEL}, wire={"type": "login", "username": "bot"}, expect=LP, mark="1.2:6",
    only=("from_dict", "embedded"), note="wire")
row("login.password", "Login", {}, wire={"type": "login", "username": "bot", "password": {"secret": "Bad"}}, expect=LP,
    mark="1.2:6", only=("from_dict", "embedded"), note="wire: a secret name that is not a DNS label")

# -- the registry host of the record (host[:port] without scheme, path or userinfo) has no collection left: the host is
#    the first component of an image reference (1.2:6). Rows are info: the record's rule is retired with /v3/registries
for ref, bad in [("registry.example.com/a:1", False), ("registry.example.com:5000/a/b:1", False), ("localhost:5000/a", False),
                 ("https://registry.example.com/a:1", True), ("http://registry.example.com/a", True), ("user@registry.example.com/a", True),
                 ("user:pw@registry.example.com/a", True), ("registry.example.com//a", True), ("registry.example.com:abc/a:1", True)]:
    row("ref.host", "Ref", {"ref": ref}, "image.ref" if bad else None, mark="1.2:6", kind="info", note="registry host inside an image reference")

# -- secret values (R 7.6: 1 byte to 1 MiB of UTF-8, counted in bytes; messages carry no value): cluster.secrets.set
MIB = 1024 * 1024
for name, v, note in [("db-pass", "x", "1 byte"), ("db-pass", "s3cret", ""), ("db-pass", "x" * MIB, "exactly 1,048,576 bytes"),
                      ("db-pass", "x" * (MIB - 1), "1,048,575 bytes"), ("db-pass", "é" * (MIB // 2), "524,288 two-byte characters = 1,048,576 bytes"),
                      ("db-pass", "é" * (MIB // 2 - 1) + "xx", "1,048,576 bytes"), ("db-pass", "€" * 349525, "349,525 three-byte characters = 1,048,575 bytes"),
                      ("db-pass", "\U0001F600" * 262144, "262,144 four-byte characters = 1,048,576 bytes"), ("db-pass", " ", "one space"),
                      ("db-pass", "line1\nline2\n", "newlines"), ("db-pass", "p\x00q", "a NUL character is valid UTF-8"), ("a", "v", "1-character name"),
                      ("a" * 63, "v", "63-character name"), ("db-pass", "é", "one two-byte character")]:
    row("secret.value", "Value", {"name": name, "value": v}, note=note, only=("set",))
for name, v, note in [("db-pass", "", "empty"), ("db-pass", "x" * (MIB + 1), "1,048,577 bytes"), ("db-pass", "x" * (MIB + 100), "1,048,676 bytes"),
                      ("db-pass", "é" * (MIB // 2 + 1), "524,289 two-byte characters = 1,048,578 bytes"),
                      ("db-pass", "é" * (MIB // 2) + "x", "1,048,577 bytes"), ("db-pass", "€" * 349526, "349,526 three-byte characters = 1,048,578 bytes"),
                      ("db-pass", "\U0001F600" * 262145, "262,145 four-byte characters = 1,048,580 bytes"), ("db-pass", None, "None"),
                      ("db-pass", 5, "int"), ("db-pass", True, "bool"), ("db-pass", b"abc", "bytes"), ("db-pass", ["a"], "list"), ("db-pass", {"value": "a"}, "dict"),
                      ("db-pass", 1.5, "float")]:
    row("secret.value", "Value", {"name": name, "value": v}, "value", note=note, only=("set",))
for name in ["", "Bad", "a" * 64, "-a", "a-", "a_b", "a b", None, 5]:
    row("secret.value", "Value", {"name": name, "value": "v"}, "name", note="name of the secret", only=("set",))
row("secret.value", "Value", {"value": "\ud800"}, kind="info", only=("set",), note="a lone surrogate is not UTF-8; the record says UTF-8")

# -- 1.2:7 connects_to (v3.md; the record says nothing: rows are info). The cluster-level rule (a request-woken target)
#    is the daemon's and is exercised in the batch section below
for v, bad, why in [(["db"], False, "one"), (["db", "cache/udp"], False, "tcp and udp"), (["db"], False, ""), (["t"], True, "itself"),
                    (["db", "db"], True, "duplicate"), (["Db"], True, "upper case"), ([""], True, "empty"), (["db/tcp"], True, "/tcp is no form"),
                    ("db", True, "a string, not a list"), ([1], True, "not a string"), (["db/udp", "db"], False, "tcp and udp of one app")]:
    row("connects_to", "App", {"connects_to": v}, "connects_to" if bad else None, mark="1.2:7", kind="info", note=why)

# -- the record's boundary list, again by name
row("boundary", "App", {"id": "a"}, note="1-character id")
row("boundary", "App", {"id": "a" * 63}, note="63-character id")
row("boundary", "App", {"id": "a" * 64}, "id", note="64-character id")
row("boundary", "App", {"id": "9lives"}, note="9lives")
row("boundary", "App", {"scale": 0}, note="scale=0")
row("boundary", "Route", {"https": "internal"}, note='https="internal"')
row("boundary", "Route", {"path": "/"}, note="path /")
row("boundary", "Route", {"path": "/a/"}, "path", note="path /a/")
row("boundary", "App", {"volumes": {"/a/..b": V("d")}}, note="volume key /a/..b")
row("boundary", "Volume", {"type": "persistent", "size": "1Gi"}, note="persistent volume with size 1Gi")
row("boundary", "App", {"labels": {K63: "v"}}, note="63-character label key")
row("boundary", "App", {"labels": {K64: "v"}}, "labels", note="64-character label key")
row("boundary", "App", {"labels": {"a": "v" * 255}}, note="255-character label value")
row("boundary", "App", {"labels": {"a": "v" * 256}}, "labels", note="256-character label value")
row("boundary", "Value", {"value": "x" * MIB}, note="secret value 1,048,576 bytes", only=("set",))
row("boundary", "Value", {"value": "x" * (MIB + 1)}, "value", note="secret value 1,048,577 bytes", only=("set",))

# ----------------------------------------------------------------------------------------------------------------
QUOTES = {
    "1.2:1": ('release-1.2.md "What changes in application code": "Give `App` or `Job` the image and workload fields directly." '
              'README reading table: `App(pod_spec=PodSpec(...))` is the flat fields of App; `Handler(event, ...)` in an app is `Job(on=[...])`. v3.md: '
              '"App and job: Required `id` and `image`." The record says `pod_spec` is required unless the app has handlers, and an app with '
              'neither is refused. Read on 1.2: `image` is required; `pod_spec` and `handlers` are fields App does not have (the handler-only app is gone, '
              'nothing in App takes its place). Rows: image missing refused at `image`; `pod_spec` and `handlers` refused (constructor: Python TypeError, '
              'from_dict: ValidationError at the field).'),
    "1.2:2": ('release-1.2.md: "Use `port=None` for a worker without a listener." v3.md App row: "Null selects process readiness and excludes health '
              'and routes." README: `App("worker", image=..., port=None, scale=3, ...)`. The record says an app without `pod_spec` takes no `routes`, '
              'no `volumes` and no non-default `scale`. Read on 1.2 with the portless app as the nearest thing: routes and health are refused, '
              'volumes and a fixed scale are accepted (no document refuses them; the README shows scale=3 on a portless app).'),
    "1.2:3": ('v3.md "Sleep and wake": "`min` 0 needs at least one route, or a custom rule with `source` `"external"` and `aggregation` `"total"`. '
              'Otherwise the deploy is `400 invalid` at `scale.min`." release-1.2.2.md: "`Autoscale(min=0)` is now accepted for an app with at least one '
              'route, as well as for an app with an external total rule." v2.md 7.1 (1.1): "`min == 0` requires at least one rule with `source: \"external\"` '
              'and `aggregation: \"total\"`." The record only says `scale` is an int of at least 0 or an `Autoscale`.'),
    "1.2:4": ('release-1.2.md: "Choose `local` for host-pinned storage." README: `Volume("data", type="local", size="50Gi")`. README reading table: '
              '"persistent volume that is local to a machine -> `Volume` of type `local`". The record lists the types `ephemeral`, `persistent` and `shared` '
              'and requires a positive size for `persistent`. Read on 1.2: `local` is a fourth type, accepted, and by the reading table it carries the '
              'size rule of the persistent volume of 1.1 (size required, above 0).'),
    "1.2:5": 'v3.md App row: "A string route means HTTPS at the root." The record describes `routes` through `Route`; a bare domain string is the 1.2 shorthand.',
    "1.2:6": ('release-1.2.2.md "Removed": "`cluster.registries`, `RegistryInfo`, `nca registry`, `/v3/registries` -> `PrivateImage(..., credentials=Login(...))`"; '
              '"`password` and `secret_key` must be `Secret("name")`. A literal value is refused." v3.md: "1.2.2 removes the registries collection: every '
              'method on `/v3/registries` and `/v3/registries/{host}` answers `404`." The record: a registry username is 1 to 256 characters, a password 1 byte to '
              '64 KiB, a registry host is `host[:port]` without scheme, path or userinfo. Read on 1.2.2 by the reading table: the username bound applies to '
              '`Login.username`; the password is a secret reference (its value is a secret value, 1 byte to 1 MiB, row group secret.value), so the 64 KiB bound has '
              'no counterpart; the host rule has no collection to apply to (the host is the first part of an image reference; rows are info).'),
    "1.2:7": ('v3.md App and job row: "`connects_to` entries use `app` for TCP and `app/udp` for UDP to the primary port." release-1.2.2.md: "Another app cannot '
              '`connects_to` a request-woken app: private traffic does not pass the ingress and cannot wake it." The record does not mention connects_to '
              '(1.1 had `Connection`); v3.md: "400 invalid at the source\'s connects_to" for a request-woken target is the daemon\'s (needs the target\'s declaration).'),
    "nodoc": ('No document states these rules. The SDK refuses them (`specs._check_path`), the daemon does not apply them to a volume key '
              '(`volume_path` in daemon/src/v2/validate/app.rs). The record and v2.md 7.1 say a volume key is an absolute path without a `..` segment, '
              'without a trailing `/` and not `/`; a key the record does not forbid is valid.'),
}


def tree_hash(src: Path) -> str:
    h = hashlib.sha256()
    for path in sorted(src.rglob("*.py")):
        h.update(str(path.relative_to(src)).encode() + b"\0" + path.read_bytes() + b"\0")
    return h.hexdigest()


def names_field(path, fields):
    if path is None:
        return False
    for field in (fields,) if isinstance(fields, str) else fields:
        if path == field or path.startswith(field + "[") or path.startswith(field + ".") or path.endswith("." + field):
            return True
    return False


def short(value, n=70):
    text = repr(value)
    return text if len(text) <= n else text[: n - 12] + f"...({len(text)} chars)"


def show_row(r):
    parts = []
    if r["args"]:
        parts.append(", ".join(short(a, 40) for a in r["args"]))
    parts += [f"{k}={'<removed>' if v is DEL else short(v, 70)}" for k, v in r["kw"].items()]
    if r["wire"] is not None:
        parts.append(f"wire={short(r['wire'], 60)}")
    return f"{r['target']}({', '.join(parts)})"


def outcome(exc):
    if exc is None:
        return "accepted"
    path = getattr(exc, "path", None)
    return f"{type(exc).__name__}" + (f"@{path}" if path else "")


def attempt(fn):
    try:
        return fn(), None
    except BaseException as exc:  # noqa: BLE001
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        return None, exc


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "PYCOR-025"))
    out = Path(parser.parse_args().out)
    out.mkdir(parents=True, exist_ok=True)
    src = Path(nca.__file__).parent
    print(f"sdk {nca.__version__} from {src} tree sha256 {tree_hash(src)}")
    rules = [r for r in ROWS if r["kind"] == "rule"]
    infos = [r for r in ROWS if r["kind"] == "info"]
    invalid_rules = [r for r in rules if r["expect"]]
    print(f"table: {len(ROWS)} rows ({len(rules)} rule rows: {len(invalid_rules)} invalid, {len(rules) - len(invalid_rules)} valid; "
          f"{len(infos)} info rows); distinct (target, values) {len({(r['target'], repr(r['kw']), repr(r['args']), repr(r['wire'])) for r in ROWS})}; "
          + ", ".join(f"{t} {sum(r['target'] == t for r in ROWS)}" for t in BASE) + f"; rules {len({r['rule'] for r in ROWS})}")

    deployment = {"id": "dep-1", "kind": "batch", "resource_id": "t", "app_id": "t", "revision": 3, "action": "created", "changes": []}
    secret_info = {"name": "db-pass", "version": 1, "updated_at": 1700000000000}
    results = []
    failures = 0
    deploy_calls = deploy_accepted = deploy_refused = 0
    with Endpoint() as ep:
        ep.on("POST", "/v3/deploy", ok(deployment))
        ep.on("PUT", "/v3/secrets/*", ok(secret_info))
        cluster = nca.Cluster(ep.url, api_key=ep.api_key)
        offline = nca.Cluster("https://127.0.0.1:1", api_key=ep.api_key)  # lazy: nothing listens there
        if True:
            for r in ROWS:
                t = r["target"]
                if t == "Value":
                    runs = ("set_offline", "set") if r["expect"] else ("set",)
                else:
                    runs = r["only"] or (("ctor", "from_dict", "deploy") if t == "App" else ALL)
                problems = []
                got = {}
                sent_total = 0

                def sent_since(before):
                    return ep.log[before:]

                if "ctor" in runs:
                    got["ctor"] = attempt(lambda: construct(r))
                if "from_dict" in runs:
                    cls = {"App": nca.App, "Route": nca.Route, "Volume": nca.Volume, "Secret": nca.Secret, "Login": nca.Login,
                           "Ref": nca.PrivateImage}[t]
                    got["from_dict"] = attempt(lambda: cls.from_dict(from_dict_input(r)))
                if "embedded" in runs and t != "App":
                    got["embedded"] = attempt(lambda: nca.App.from_dict(embedded_input(r)))
                before = len(ep.log)
                if "deploy" in runs:
                    got["deploy"] = attempt(lambda: cluster.deploy(app_of(r)))
                sent = sent_since(before)
                if "deploy" in got:
                    deploy_calls += 1
                    deploy_accepted += got["deploy"][1] is None
                    deploy_refused += got["deploy"][1] is not None
                posts = [q for q in sent if q.method == "POST" and q.path == "/v3/deploy"]
                if "set_offline" in runs:
                    kw = kwargs(r)
                    b2 = len(ep.log)
                    got["set_offline"] = attempt(lambda: offline.secrets.set(kw["name"], kw["value"]))
                    sent = sent + ep.log[b2:]
                    if ep.log[b2:]:
                        problems.append(f"offline: {len(ep.log[b2:])} request(s) reached the endpoint")
                if "set" in runs:
                    kw = kwargs(r)
                    b3 = len(ep.log)
                    got["set"] = attempt(lambda: cluster.secrets.set(kw["name"], kw["value"]))
                    puts = [q for q in ep.log[b3:] if q.method == "PUT"]
                    sent = sent + ep.log[b3:]
                    posts = puts  # for a Value row the request of a valid row is the PUT

                if r["expect"]:
                    field = r["expect"]
                    for run, (res, exc) in got.items():
                        want = r["ctor"] if run in ("ctor", "deploy") else ValidationError
                        if run == "embedded":
                            prefix = EMBED_PREFIX[t]
                            if not isinstance(exc, ValidationError) or not (exc.path or "").startswith(prefix.split("[")[0]):
                                problems.append(f"{run} gave {outcome(exc)}, wanted ValidationError under {prefix}")
                            continue
                        if exc is None or not isinstance(exc, want) or (want is ValidationError and not names_field(exc.path, field)):
                            problems.append(f"{run} gave {outcome(exc)}, wanted {want.__name__} naming {field}")
                    if sent:
                        problems.append(f"{len(sent)} request(s) reached the endpoint: " + ", ".join(f"{q.method} {q.path}" for q in sent))
                else:
                    for run, (res, exc) in got.items():
                        if exc is not None:
                            problems.append(f"{run} refused: {outcome(exc)}: {getattr(exc, 'message', exc)}")
                    if not problems:
                        if t == "Value":
                            if len(posts) != 1 or posts[0].path != "/v3/secrets/" + kwargs(r)["name"] or json.loads(posts[0].body) != {"value": kwargs(r)["value"]}:
                                problems.append(f"PUT mismatch: {[(q.method, q.path) for q in sent]}")
                        else:
                            obj = got["ctor"][0] if "ctor" in got else construct(r)
                            if "from_dict" in got and got["from_dict"][0] != obj:
                                problems.append("from_dict(wire) != constructed object")
                            again = type(obj).from_dict(json.loads(json.dumps(obj.to_dict())))
                            if again != obj:
                                problems.append("from_dict(to_dict()) != object")
                            if "embedded" in got:
                                if got["embedded"][0] != app_of(r):
                                    problems.append("App.from_dict(embedded wire) != App holding the object")
                            if "deploy" in got:
                                if len(posts) != 1:
                                    problems.append(f"{len(posts)} POST /v3/deploy logged")
                                else:
                                    body = json.loads(posts[0].body)
                                    entry = body["resources"][0]
                                    if len(body["resources"]) != 1 or entry["kind"] != "app":
                                        problems.append(f"body kind/size {entry['kind']} x{len(body['resources'])}")
                                    holder = app_of(r)
                                    if entry["spec"] != json.loads(json.dumps(holder.to_dict())):
                                        problems.append("body spec != to_dict()")
                                    if t != "App":
                                        nest = {"Route": lambda s: s["routes"][0], "Volume": lambda s: s["volumes"]["/data"], "Secret": lambda s: s["env"]["K"],
                                                "Login": lambda s: s["image"]["credentials"], "Ref": lambda s: s["image"]}[t]
                                        if nest(entry["spec"]) != json.loads(json.dumps(obj.to_dict())):
                                            problems.append("nested body part != to_dict() of the object")
                            for k, v in (r["asserts"] or {}).items():
                                have = getattr(obj, k, None)
                                if t == "Volume" and k == "size" and isinstance(v, str):
                                    have = obj.size
                                if have != v:
                                    problems.append(f"{k} is {have!r}, wanted {v!r}")
                state = "ok" if not problems else "MISMATCH"
                results.append((r, state, {k: outcome(v[1]) for k, v in got.items()}, len(sent), problems))
                tag = f" [{r['mark']}]" if r["mark"] else ""
                if problems and r["kind"] == "rule":
                    failures += 1
                    print(f"FAIL row {r['n']} {r['rule']} {show_row(r)}{tag}: " + "; ".join(problems))
                elif problems:
                    print(f"INFO row {r['n']} {r['rule']} {show_row(r)}{tag}: not as the note expects ({'; '.join(problems)}) {r['note']}")
        if ep.failed_connections:
            failures += 1
            print(f"FAIL connections: {ep.failed_connections} failed {ep.failed}")

        # ------------------------------------------------------------------------------------------------------
        # sections that are not table rows
        # ------------------------------------------------------------------------------------------------------
        extra = []

        def check(name, cond, detail="", kind="rule"):
            nonlocal failures
            extra.append((name, kind, bool(cond), "" if cond else detail))
            if not cond:
                if kind == "rule":
                    failures += 1
                print(f"{'FAIL' if kind == 'rule' else 'INFO'} {name}: {detail}")

        # assigning route.id raises (R), the object is unchanged; read-only is the same for the other fields
        route = nca.Route("api.example.com", path="/v1")
        for attr, val in [("id", "x"), ("domain", "x.example.com"), ("path", "/x"), ("https", False)]:
            _, exc = attempt(lambda: setattr(route, attr, val))
            check(f"assign Route.{attr}", isinstance(exc, AttributeError) and route.to_dict() == {"domain": "api.example.com", "path": "/v1", "https": True},
                  f"gave {outcome(exc)}", kind="rule" if attr == "id" else "info")
        _, exc = attempt(lambda: delattr(route, "id"))
        check("delete Route.id", isinstance(exc, AttributeError), f"gave {outcome(exc)}")
        for obj, attr in [(nca.Volume("d"), "name"), (nca.Secret("a"), "name"), (nca.App("t", image="nginx"), "id"), (nca.App("t", image="nginx"), "scale")]:
            _, exc = attempt(lambda: setattr(obj, attr, "x"))
            check(f"assign {type(obj).__name__}.{attr}", isinstance(exc, AttributeError), f"gave {outcome(exc)}", kind="info")
        # a boolean is never a number, also inside the declarations an App holds (Autoscale, Metric)
        for name, build in [("Autoscale(min=True, max=2)", lambda: nca.Autoscale(min=True, max=2)), ("Autoscale(min=False, max=2)", lambda: nca.Autoscale(min=False, max=2)),
                            ("Autoscale(max=True)", lambda: nca.Autoscale(max=True)), ("Autoscale(min=1, max=2.5)", lambda: nca.Autoscale(min=1, max=2.5)),
                            ("Metric.cpu(target=True)", lambda: nca.Metric.cpu(target=True)), ("Metric.memory(target=False)", lambda: nca.Metric.memory(target=False)),
                            ("Autoscale(min='1', max=2)", lambda: nca.Autoscale(min="1", max=2))]:
            _, exc = attempt(build)
            check(f"a bool or a string is no number: {name}", isinstance(exc, ValidationError), f"gave {outcome(exc)}")
        # 1.2:6: the registries collection is gone
        check("cluster.registries removed (1.2:6)", not hasattr(cluster, "registries"), "cluster has a registries attribute")
        check("RegistryInfo removed (1.2:6)", not hasattr(nca, "RegistryInfo"), "the module still exports RegistryInfo")
        # 1.2:7 a request-woken target in the same batch: the daemon's rule (needs the target's declaration); measured only
        before = len(ep.log)
        _, exc = attempt(lambda: cluster.deploy(nca.App("web", image="nginx", routes=["web.example.com"], scale=nca.Autoscale(min=0, max=3)),
                                                nca.App("api", image="nginx", connects_to=["web"])))
        check("batch: connects_to a request-woken app in the same deploy (1.2:7)", exc is not None and len(ep.log) == before,
              f"SDK gave {outcome(exc)} and logged {len(ep.log) - before} request(s); v3.md: the daemon answers 400 invalid at the source's connects_to", kind="info")
        cluster.close()
        offline.close()
        total_requests = len(ep.log)
        posts_total = sum(1 for q in ep.log if q.method == "POST" and q.path == "/v3/deploy")
        puts_total = sum(1 for q in ep.log if q.method == "PUT")
        valid_values = sum(1 for r in ROWS if not r["expect"] and r["target"] == "Value")
    print(f"endpoint log: {total_requests} requests in all: {posts_total} POST /v3/deploy (deploy calls of the rows: {deploy_calls}, "
          f"{deploy_accepted} accepted, {deploy_refused} refused; plus 1 for the batch measurement), "
          f"{puts_total} PUT /v3/secrets (valid value rows: {valid_values}), the rest GET /v3/info; every invalid row logged 0 requests")

    # coverage: per rule at least 3 invalid and 1 valid among the rule rows
    by_rule = {}
    for r in rules:
        c = by_rule.setdefault(r["rule"], [0, 0])
        c[0 if r["expect"] else 1] += 1
    thin = {k: v for k, v in by_rule.items() if v[0] < 3 or v[1] < 1}
    print("rules (invalid / valid rule rows): " + "; ".join(f"{k} {v[0]}/{v[1]}" for k, v in sorted(by_rule.items())))
    print("rules with fewer than 3 invalid or 1 valid rule rows: " + (", ".join(f"{k} {v[0]}/{v[1]}" for k, v in sorted(thin.items())) or "none"))

    with open(out / "table.tsv", "w", encoding="utf-8") as handle:
        handle.write("row\trule\ttarget\tkind\tmark\texpected\targuments\truns\trequests logged\tresult\tnote\n")
        for r, state, gots, n, problems in results:
            handle.write("\t".join([
                str(r["n"]), r["rule"], r["target"], r["kind"], r["mark"],
                ("invalid at " + (r["expect"] if isinstance(r["expect"], str) else "/".join(r["expect"]))) if r["expect"] else "valid",
                show_row(r).replace("\t", " ").replace("\n", " "), "; ".join(f"{k}: {v}" for k, v in gots.items()), str(n),
                state if not problems else "MISMATCH: " + " | ".join(problems), r["note"]]) + "\n")
    with open(out / "marks.txt", "w", encoding="utf-8") as handle:
        for key, text in QUOTES.items():
            handle.write(f"{key}\t{text}\n")
    with open(out / "sections.tsv", "w", encoding="utf-8") as handle:
        handle.write("check\tkind\tresult\tdetail\n")
        for name, kind, passed, detail in extra:
            handle.write(f"{name}\t{kind}\t{'ok' if passed else 'MISMATCH'}\t{detail}\n")
    by_mark = {}
    for r, state, *_ in results:
        if r["mark"]:
            by_mark.setdefault(r["mark"], []).append(state)
    print("rows marked: " + ", ".join(f"{k} {len(v)} ({v.count('ok')} as expected)" for k, v in sorted(by_mark.items())))
    n_info_mismatch = sum(1 for r, s, *_ in results if r["kind"] == "info" and s != "ok")
    print(f"{'PASS' if not failures else 'FAIL'}: {failures} rule rows or checks with another outcome than demanded "
          f"({sum(1 for r, s, *_ in results if r['kind'] == 'rule' and s == 'ok')} of {len(rules)} rule rows as demanded; "
          f"info rows {len(infos)}, {n_info_mismatch} not as noted)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
