#!/usr/bin/env python3
"""PYCOR-026: PodSpec, Handler and Cron reject invalid declarations locally (Python SDK, 1.2.2).

    python3 check.py [--out DIR]        SDK under test: $NCA_SDK_SRC, default sdk/python/src

Expectations come from the record and the documents (docs/api/v2.md 1, 7.1, 7.3, 12.2; docs/api/v3.md;
docs/release-1.2.md; docs/release-1.2.2.md; sdk/python/README.md), never from the SDK code.

Reading table (testing/1.2.2-backlog/README.md): PodSpec.x is the flat field x of App or Job, cpu and
memory are reserved_cpu and reserved_memory, Handler is Job(on=[...]), Cron is Job(schedule=...).
Where 1.2 states a rule of the record differently the row carries a mark `1.2:<n>` (quotes in the note).

Every row is a declaration (class App, Job or both). Three runs per row:
  ctor      cls(**kwargs)                                  in process
  from_dict cls.from_dict(wire form of the same values)    in process
  endpoint  cluster.deploy(cls(**kwargs)) against the scripted HTTPS endpoint (shared/endpoint.py),
            one endpoint, one Cluster for all rows; the log is read before and after each row.
Invalid row: ctor, from_dict and the deploy call raise ValidationError whose path names the field
(the field itself, or `field[...]`, `field.…` under it), and the endpoint logged 0 requests.
Valid row: ctor and from_dict are accepted and equal, the deploy call sent exactly one POST /v3/deploy
whose spec equals json(to_dict()).
Row kinds: `rule` (demanded by a sentence of the record or a 1.2 document, counted), `info` (measured and
printed, not demanded: nothing in the record decides it).
Exit 0 when every `rule` row has the expected outcome.
"""

import argparse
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

HEX = "0123456789abcdef" * 4
DEL = object()  # remove this keyword from the base arguments

BASE = {"A": {"id": "t", "image": "nginx"}, "J": {"id": "t", "image": "busybox"}}
CLS = {"A": nca.App, "J": nca.Job}
NAME = {"A": "App", "J": "Job"}
KIND = {"A": "app", "J": "job"}

ROWS = []


def row(rule, cls, kw, expect=None, mark="", kind="rule", ctor=None, note="", asserts=None):
    """expect None: valid; a field name: invalid, ValidationError path names that field.
    ctor: the exception class the constructor raises when it is not ValidationError (Python's own
    TypeError for a keyword the class does not have). asserts: {key: value} of to_dict() of a valid row."""
    for c in cls:
        ROWS.append(dict(n=len(ROWS) + 1, rule=rule, cls=c, kw=kw, expect=expect, mark=mark, kind=kind,
                         ctor=ctor or ValidationError, note=note, asserts=asserts))


def kwargs(r):
    out = dict(BASE[r["cls"]])
    for k, v in r["kw"].items():
        if v is DEL:
            out.pop(k, None)
        else:
            out[k] = v
    return out


def wire_kw(kw):
    """The wire form of keyword arguments: a Secret as {"secret": name}; a numeric Duration in milliseconds (the
    keyword takes seconds); a field the wire omits when it is None left out (there is no null for it)."""
    out = {}
    for k, v in kw.items():
        if k in ("timezone", "retries") and v is None:
            continue
        if k == "timeout" and isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
            v = round(v * 1000)
        out[k] = wire(v)
    return out


def wire(value):
    if isinstance(value, nca.Secret):
        return {"secret": value.name}
    if isinstance(value, dict):
        return {k: wire(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [wire(v) for v in value]
    return value


# =================================================================================================
# The table. Sources: R = the record, v2 = docs/api/v2.md, v3 = docs/api/v3.md, rel = release notes.
# =================================================================================================

# -- image (R: OCI reference [registry[:port]/]repository[:tag][@sha256:<64 hex>], lower-case repository,
#    64-digit lower-case digest, at most 512 characters; upper-case repository, short digest, whitespace and
#    the empty string are refused)
for v in ["nginx", "nginx:1.27", "acme/api", "acme/api:v2", "reg.io:5000/a/b:v1", "localhost:5000/app:dev",
          "localhost/app", "ghcr.io/acme/web:3", "registry.example.com:5000/acme/web", "Registry.Example.COM/acme/web:3",
          "nginx:V1", f"nginx@sha256:{HEX}", f"ghcr.io/acme/web:3@sha256:{HEX}", f"reg:5000/a/b:v1@sha256:{HEX}",
          "10.0.0.5:5000/team/app:v2", "a", "a/b/c/d/e:1", "my_repo/a.b-c__d:t"]:
    row("image", "AJ", {"image": v})
for v in ["Nginx", "acme/Api", "ghcr.io/Acme/web:3", "ACME/api", "nginx@sha256:abc", f"nginx@sha256:{HEX[:63]}",
          f"nginx@sha256:{HEX}0", f"nginx@sha256:{HEX.upper()}", "ngi nx", " nginx", "nginx ", "nginx\n", "ng\tinx",
          "", "nginx:", ":1", "/nginx", "nginx/", "a//b", "-nginx", "x" * 513, f"{'a' * 300}:{'t' * 212}",
          "nginx:" + "t" * 129, 1, None, b"nginx", ["nginx"]]:
    row("image", "AJ", {"image": v}, "image")
row("image", "AJ", {"image": DEL}, "image", ctor=TypeError, note="image missing")
# 1.2.2: image may be a PrivateImage (v3.md "image ... is either a reference string or an object with ref and credentials")
row("image", "AJ", {"image": nca.PrivateImage("acme/api:2", credentials=nca.Login(username="u", password=nca.Secret("pw")))},
    mark="1.2:7")
row("image", "AJ", {"image": "x" * 512}, "image", kind="info",
    note="512 characters of one component: refused (a repository name longer than 255 is refused); the longest "
         "grammar-valid reference is 455 characters, so the 512-character boundary cannot be reached from the valid side")
row("image", "AJ", {"image": "a" * 255}, kind="info", note="255-character name")
row("image", "AJ", {"image": "a" * 256}, "image", kind="info", note="256-character name")
row("image", "AJ", {"image": "a" * 300}, "image", kind="info",
    note="300-character repository (within 512): the record does not name a shorter limit")
row("image", "AJ", {"image": f"{'a' * 255}:{'t' * 128}@sha256:{HEX}"}, kind="info", note="455-character reference")

# -- port (R: int 1..65535). 1.2:1 port=None
for v in [1, 80, 8080, 65535]:
    row("port", "A", {"port": v})
for v in [0, 65536, -1, 70000, 1.5, "80", True, False, 2 ** 32, float("nan")]:
    row("port", "A", {"port": v}, "port")
row("port", "A", {}, mark="1.2:2", asserts={"port": 8080}, note="default port")
row("port", "A", {"port": None}, mark="1.2:1")
row("port", "A", {"port": None, "health": "/h"}, "health", mark="1.2:1")
row("port", "A", {"port": None, "routes": ["web.example.com"]}, "routes", mark="1.2:1", kind="info",
    note="not a rule of the record; v3.md: a null port excludes health and routes")
row("port", "A", {"port": None, "metrics_port": 9100}, kind="info", note="no document states this combination")

# -- metrics_port (R: int 1..65535 when set; differs from port)
for kw in [{"metrics_port": None}, {"metrics_port": 1}, {"metrics_port": 9100}, {"metrics_port": 65535},
           {"port": 9000, "metrics_port": 9100}, {"port": 65535, "metrics_port": 65534}]:
    row("metrics_port", "A", kw)
for kw in [{"metrics_port": 0}, {"metrics_port": 65536}, {"metrics_port": -5}, {"metrics_port": 8080},
           {"port": 9000, "metrics_port": 9000}, {"port": 1, "metrics_port": 1}, {"metrics_port": True},
           {"metrics_port": "9100"}, {"metrics_port": 9100.5}]:
    row("metrics_port", "A", kw, "metrics_port")

# -- reserved_cpu (R: finite number > 0, a multiple of 0.001; 0.0005 and 0.0015 refused, 0.001 accepted)
for v in [0.001, 0.002, 0.25, 0.5, 1, 1.5, 2, 16, 0.999, 1.234, 128]:
    row("reserved_cpu", "AJ", {"reserved_cpu": v})
for v in [0, 0.0, 0.0005, 0.0015, 0.0001, -1, -0.001, 1.0005, 0.25001, float("nan"), float("inf"), -float("inf"),
          True, False, "1", None, [1]]:
    row("reserved_cpu", "AJ", {"reserved_cpu": v}, "reserved_cpu")
# max_cpu (R: when set at least cpu and a multiple of 0.001)
for kw in [{"max_cpu": None}, {"reserved_cpu": 0.25, "max_cpu": 0.25}, {"reserved_cpu": 0.25, "max_cpu": 0.251},
           {"reserved_cpu": 0.001, "max_cpu": 0.001}, {"reserved_cpu": 1, "max_cpu": 4}, {"reserved_cpu": 0.5, "max_cpu": 0.5}]:
    row("max_cpu", "AJ", kw)
for kw in [{"reserved_cpu": 0.25, "max_cpu": 0.249}, {"reserved_cpu": 0.25, "max_cpu": 0.1}, {"reserved_cpu": 1, "max_cpu": 0.999},
           {"reserved_cpu": 0.001, "max_cpu": 0.0005}, {"reserved_cpu": 0.25, "max_cpu": 0.2505},
           {"reserved_cpu": 0.25, "max_cpu": 0.5005}, {"max_cpu": 0}, {"max_cpu": -1}, {"max_cpu": float("nan")},
           {"max_cpu": float("inf")}, {"max_cpu": True}, {"max_cpu": "1"}, {"reserved_cpu": 0.001, "max_cpu": 0.0015}]:
    row("max_cpu", "AJ", kw, "max_cpu")

# -- reserved_memory (R: size string >= 6 MiB = 6,291,456 bytes: 1Mi refused, 6Mi accepted)
for v in ["6Mi", "7Mi", "256Mi", "512Mi", "1Gi", "2Gi", "1.5Gi", "6291456", 6291456, "6144Ki", "7M", "100000k", "1Ti"]:
    row("reserved_memory", "AJ", {"reserved_memory": v})
for v in ["1Mi", "5Mi", "0Mi", "0", "", "Mi", "-1Gi", "10XB", "5.99Mi", "6291455", 6291455, 0, -1, True, None, 1.5,
          "1 Gi", "256 Mi", "6144Ki".replace("6144", "6143"), [1]]:
    row("reserved_memory", "AJ", {"reserved_memory": v}, "reserved_memory")
# max_memory (R: when set at least memory)
for kw in [{"max_memory": None}, {"reserved_memory": "256Mi", "max_memory": "256Mi"}, {"reserved_memory": "256Mi", "max_memory": "257Mi"},
           {"reserved_memory": "256Mi", "max_memory": "512Mi"}, {"reserved_memory": "6Mi", "max_memory": "6Mi"},
           {"reserved_memory": "1Gi", "max_memory": "2Gi"}, {"reserved_memory": "1Gi", "max_memory": 1073741824}]:
    row("max_memory", "AJ", kw)
for kw in [{"reserved_memory": "256Mi", "max_memory": "255Mi"}, {"reserved_memory": "256Mi", "max_memory": "128Mi"},
           {"reserved_memory": "1Gi", "max_memory": "1023Mi"}, {"reserved_memory": "1Gi", "max_memory": 1073741823},
           {"reserved_memory": "6Mi", "max_memory": "5Mi"}, {"max_memory": "1Mi"}, {"max_memory": "0"}, {"max_memory": ""},
           {"max_memory": "abc"}, {"max_memory": True}, {"max_memory": -5}, {"max_memory": 0}]:
    row("max_memory", "AJ", kw, "max_memory")

# -- env (R: names [A-Za-z_][A-Za-z0-9_]*; PORT, METRICS_PORT and NCA_* reserved; values strings without NUL or Secret)
for v in [{}, {"_A1": "x"}, {"A": ""}, {"abc": "v"}, {"A_B9": "x"}, {"_": "x"}, {"X": nca.Secret("db-password")},
          {"X": "é"}, {"nca_x": "x"}, {"NCA": "x"}, {"PORTS": "1"}, {"METRICS_PORT2": "1"}, {"MY_PORT": "1"},
          {"port": "1"}, {"A": "x" * 1000}, {"A": "a b=c"}, {"A": "line1\nline2"}]:
    row("env", "AJ", {"env": v})
for v in [{"": "x"}, {"1X": "x"}, {"9": "x"}, {"A=B": "x"}, {"A\x00B": "x"}, {"\x00": "x"}, {"PORT": "1"}, {"METRICS_PORT": "1"},
          {"NCA_X": "x"}, {"NCA_": "x"}, {"NCA_SLOT": "1"}, {"A-B": "x"}, {"A B": "x"}, {"A.B": "x"}, {"é": "x"}, {"A\n": "x"},
          {"X": 1}, {"X": None}, {"X": b"x"}, {"X": "a\x00b"}, {"X": True}, {"X": 1.5}, {"X": ["a"]}, {"X": {"a": "b"}},
          {1: "x"}, "A=1", ["A=1"], 5]:
    row("env", "AJ", {"env": v}, "env")

row("env", "AJ", {"env": {"A": "x" * 131069}}, kind="info", note="v2.md 7.1: NAME=value plus its terminating byte at most 131072 bytes: 131072 exactly")
row("env", "AJ", {"env": {"A": "x" * 131070}}, "env", kind="info", note="v2.md 7.1: 131073 bytes, not in the record")

# -- command (R: non-empty sequence of strings without NUL; a bare string or an empty list is refused)
for v in [None, ["echo"], ["sh", "-c", "echo hi"], ("a", "b"), [""], ["a", ""], ["é"], ["a b"], ["--flag=1"]]:
    row("command", "AJ", {"command": v})
for v in ["echo hi", "echo", "", [], (), ["a\x00b"], ["\x00"], [1], [None], ["a", 1], [b"a"], b"echo", 5, True, {"a": "b"}, [["a"]]]:
    row("command", "AJ", {"command": v}, "command")

# -- health (R: None or HTTP path starting with /, no ? or #, at most 1024 characters). 1.2:1 port=None excludes health
for v in [None, "/", "/health", "/a/b/c", "/healthz/ready", "/" + "a" * 1023, "/a.b-c_d", "/%20", "/é"]:
    row("health", "A", {"health": v})
for v in ["health", "", "h", "/h?x=1", "/h#f", "/?", "/#", "/" + "a" * 1024, "/" + "a" * 5000, 1, True, b"/h", ["/h"], "http://x/h"]:
    row("health", "A", {"health": v}, "health")

# -- Handler (R: event is a v2.md 12 type or prefix.* with prefix app pod machine capacity volume route run) = Job(on=[...])
V2 = (ROOT / "docs" / "api" / "v2.md").read_text(encoding="utf-8")
sect = V2[V2.index("### 12.2 Types and `data`"):V2.index("Plan-payload details")]
TYPES = []
for line in sect.splitlines():
    if line.startswith("| `"):
        first = line.split("|")[1]
        TYPES += re.findall(r"`([a-z]+\.[a-z]+)`", first)
assert len(TYPES) == len(set(TYPES)) and len(TYPES) >= 30, TYPES
JOB_TYPES = [t for t in TYPES if t != "webhook.test"]
for t in JOB_TYPES:
    row("on.type", "J", {"on": [t]})
for p in ["app", "pod", "machine", "capacity", "volume", "route", "run"]:
    row("on.prefix", "J", {"on": [f"{p}.*"]})
row("on.list", "J", {"on": ["app.created", "pod.failed", "run.*"]})
row("on.list", "J", {"on": ["volume.*", "machine.idle"]})
row("on.list", "J", {"on": ("capacity.needed",)})
for v in ["*", "a.*.b", "*.x", "nope.*", "nope.created", "", "app.", "app.nope", "app", ".*", "app.*.*", "APP.*", "app.Created",
          "app.created ", " app.created", "app.*x", "app*", "app.cre*", "**", "*.*", "pod.*.*", "app..created", "capacity.needed.*",
          "daemon.started", "cell.created", "blueprint.created", "machine.cordoned", "route.created", "route.deleted",
          "volume.created", "volume.attached", "volume.detached", "volume.failed", "volume.deleted", "capacity.required",
          "capacity.requested", "capacity.available", "capacity.failed", "job.*", "job.started", "run.*.*", "pod.scheduled.x",
          "webhook.*", "event.*", "cluster.*", "secret.*", "deployment.*", "job.run", 1, None, True, b"app.*", ["app.*"]]:
    row("on.invalid", "J", {"on": [v]}, "on", mark="1.2:4" if v in ("capacity.required", "capacity.requested",
        "capacity.available", "capacity.failed", "job.*", "job.started", "machine.cordoned", "route.created", "route.deleted",
        "volume.created", "volume.attached", "volume.detached", "volume.failed", "volume.deleted") else "")
row("on.invalid", "J", {"on": ["app.created", "nope.*"]}, "on")
row("on.invalid", "J", {"on": ["app.created", ""]}, "on")
row("on.invalid", "J", {"on": "app.created"}, "on")
row("on.invalid", "J", {"on": 5}, "on")
# two handlers with the same event (1.2:5: the handlers of one app are the on list of one Job)
row("on.duplicate", "J", {"on": ["app.created", "app.created"]}, "on", mark="1.2:5")
row("on.duplicate", "J", {"on": ["volume.*", "volume.*"]}, "on", mark="1.2:5")
row("on.duplicate", "J", {"on": ["pod.failed", "app.ready", "pod.failed"]}, "on", mark="1.2:5")
row("on.duplicate", "J", {"on": ["capacity.needed", "capacity.needed"]}, "on", mark="1.2:5")
row("on.overlap", "J", {"on": ["volume.*", "volume.create"]}, "on", kind="info",
    note="a pattern and an event it contains: not named by the record")
row("on.overlap", "J", {"on": ["app.created", "app.*"]}, "on", kind="info", note="same, pattern after the event")
row("on.empty", "J", {"on": []}, "on", kind="info", note="empty list: not named by the record")
# 1.2:3 handler PodSpec port, health, metrics_port "accepted and ignored": a Job has none of these fields
for f, v in [("port", 80), ("health", "/h"), ("metrics_port", 9100), ("port", None)]:
    row("job.port-fields", "J", {"on": ["app.*"], f: v}, f, mark="1.2:3", ctor=TypeError)
# 1.2:4 certificate.* events (1.2.1)
for v in ["certificate.*", "certificate.added", "certificate.removed", "certificate.expiring", "certificate.expired"]:
    row("on.certificate", "J", {"on": [v]}, mark="1.2:4")
row("on.type", "J", {"on": ["webhook.test"]}, "on", kind="info",
    note="v2.md 12.2 lists webhook.test but says 'sent only by :test, never committed'; the record reads it literally as a type")

# Handler.timeout = Job.timeout (R: positive duration string such as 30s or 5m; 0s, -1m, 5, '5 m' refused)
for v in ["1ms", "250ms", "1s", "30s", "5m", "1h", "2d", "300s", 5, 30, 1.5, 0.001]:
    row("timeout", "J", {"on": ["app.*"], "timeout": v})
    row("timeout", "J", {"timeout": v})
for v in ["0s", "-1m", "5", "5 m", "", "0", "0ms", "abc", "1x", "1.5s", "s", "m5", " 5m", "5m ", "1M", "-5", 0, 0.0, -1, -0.5,
          True, False, float("nan"), float("inf"), b"5s", [5]]:
    row("timeout", "J", {"on": ["app.*"], "timeout": v}, "timeout")
    row("timeout", "J", {"timeout": v}, "timeout")
row("timeout", "J", {"timeout": None}, "timeout", mark="1.2:6")
row("timeout", "J", {"on": ["app.*"], "timeout": None}, "timeout", mark="1.2:6")

# -- Cron.cron_id = Job.id, App.id (R: DNS label)
for v in ["a", "a1", "0a", "9", "nightly-report", "a-b-c", "a" * 63, "x0"]:
    row("id", "AJ", {"id": v})
for v in ["", "A", "a_b", "-a", "a-", "a" * 64, "a b", "a.b", "é", "a/b", "a\n", "UPPER", 5, None, True, b"a"]:
    row("id", "AJ", {"id": v}, "id")
row("id", "AJ", {"id": DEL}, "id", ctor=TypeError)

# -- Cron.pod_spec is required (1.2: the flat image) and Cron.app_id (1.2:8: no such field on Job)
row("pod_spec", "J", {"image": DEL}, "image", ctor=TypeError, note="Job without image", mark="1.2:8")
for v in ["reports", "x", None]:
    row("app_id", "J", {"app_id": v}, "app_id", mark="1.2:8", ctor=TypeError)

# -- schedule (R: None, interval >= 1m: 5m 1h 1d, 30s refused; five-field cron; 4 or 6 fields and out-of-range fields refused;
#    intervals ^[1-9][0-9]*(s|m|h|d)$: 0m and 01m refused)
for v in [None, "1m", "5m", "1h", "1d", "60s", "90s", "120s", "10m", "24h", "100d", "3600s", "999999m",
          "0 3 * * *", "*/5 * * * *", "0 0 29 2 *", "0   3 * * *", " 0 3 * * * ", "0 3 * * MON-FRI", "0 3 * jan *", "59 23 31 12 7",
          "0 0 1 1 0", "0,30 8-18 * * 1-5", "*/15 */2 * * *", "0 0 * * sun", "5-7 0 * * *", "0\t3\t*\t*\t*", "* * * * *",
          "0 0 1-31/2 * *", "0 0 * * 5-7", "0 0 * * */2", "0 0 31 1 *"]:
    row("schedule", "J", {"schedule": v})
for v in ["30s", "59s", "1s", "0m", "01m", "00m", "0s", "0h", "0d", "1x", "m", "5", "5 m", "1M", "1w", "-5m", "+5m", "1.5m", "1e3s",
          "1m ", "", " ", "5ms", "1 m",
          "0 3 * *", "0 3 *", "* * * *", "0 0 3 * * *", "0 0 0 3 * * *", "0 3 * * * *", "60 * * * *", "* 24 * * *", "* * 32 * *",
          "* * 0 * *", "* * * 13 *", "* * * 0 *", "* * * * 8", "-1 * * * *", "0-60 * * * *", "5-1 * * * *", "*/0 * * * *", "0 0 30 2 *",
          "0 0 31 4 *", "@daily", "@hourly", "? * * * *", "0 0 L * *", "0 0 * * 1#2", "MON * * * *", "0 0 * * MON-5", "0 0 * * MON/2",
          "5/15 * * * *", "0 0 * JANUARY *", "0 0 * * monday", "a b c d e", "* * * * x", "0 3 * * * # c", "*/ * * * *", "0 3,, * * *",
          0, 5, True, b"5m", ["5m"], 60]:
    row("schedule", "J", {"schedule": v}, "schedule")

# -- timezone (R: a non-UTC timezone with an interval or with no schedule is refused; one not shaped like an IANA name is refused;
#    whether a well-formed name exists is the daemon's check)
for tz in [None, "UTC", "Europe/Madrid", "America/Argentina/Buenos_Aires", "Asia/Kolkata", "Etc/GMT+5", "Mars/Olympus", "Nowhere"]:
    row("timezone", "J", {"schedule": "0 3 * * *", "timezone": tz})
row("timezone", "J", {"schedule": "0 3 * * *"})
for sched in [None, "5m", "1h", "1d", "60s"]:
    for tz in ["Europe/Madrid", "America/New_York", "Asia/Tokyo"]:
        row("timezone", "J", {"schedule": sched, "timezone": tz}, "timezone")
for v in ["", "Europe Madrid", "/Europe", "Europe/", "123", "Europe//Madrid", "a" * 300, "Europe/Mad rid", "Europe/Madrid\n", "Eu!rope",
          "../etc/passwd", "Europe/Madrid/", 5, True, b"UTC", ["UTC"], "Zone$"]:
    row("timezone", "J", {"schedule": "0 3 * * *", "timezone": v}, "timezone")
row("timezone", "J", {"schedule": "0 3 * * *", "timezone": "UTC+"}, kind="info",
    note="observed: accepted. The name ends in '+'; the record does not define 'shaped like an IANA name' beyond "
         "its form, and whether the name exists in the tz database is the daemon's check")
row("timezone", "J", {"schedule": "5m", "timezone": "UTC"}, "timezone", kind="info", mark="1.2:9",
    note="the record demands only that a non-UTC timezone is refused with an interval; v2.md 7.3 says it must be UTC, v3.md says "
         "'A calendar schedule can include timezone'")
row("timezone", "J", {"timezone": "UTC"}, "timezone", kind="info", mark="1.2:9", note="same, no schedule")

# -- retries (R: int >= 0)
for v in [None, 0, 1, 2, 5, 100, 4294967295]:
    row("retries", "J", {"retries": v})
    row("retries", "J", {"schedule": "5m", "retries": v})
for v in [-1, -100, 1.5, 1.0, "1", "", True, False, float("nan"), b"1", [1], 2 ** 40]:
    row("retries", "J", {"retries": v}, "retries")
    row("retries", "J", {"schedule": "5m", "retries": v}, "retries")
row("retries", "J", {"retries": 4294967296}, "retries", kind="info", note="2**32: the record names no upper bound")
row("retries", "J", {"on": ["app.*"], "retries": 1}, "retries", mark="1.2:10", kind="info",
    note="v3.md: 'Manual and scheduled jobs accept retries'")

# -- labels (R: map strings to strings)
for v in [{}, {"team": "data"}, {"a.b_c-d": "v"}, {"a": ""}, {"a": "x" * 255}, {"k1": "v1", "k2": "v2"}, {"a": "é"}]:
    row("labels", "AJ", {"labels": v})
for v in [{"a": 1}, {1: "a"}, {"a": None}, {"a": True}, {"a": b"x"}, {"a": ["x"]}, {None: "a"}, "team=data", [("a", "b")], 5, {"a": 1.5}]:
    row("labels", "AJ", {"labels": v}, "labels")
for v in [{"A": "x"}, {"": "x"}, {"a": "x" * 256}, {"a b": "x"}, {"-a": "x"}, {"a": "x\x00"}, {"a": "x\n"}, {"k" * 64: "x"}]:
    row("labels", "AJ", {"labels": v}, "labels", kind="info", note="v2.md 1 'Labels' rules (key and value form), not in the record")

# -- booleans are never numbers (R), already above for port, metrics_port, cpu, max_cpu, memory, max_memory, retries, timeout

# -- 1.2: schedule and on together (v3.md: "Choose either schedule or on")
row("schedule+on", "J", {"schedule": "5m", "on": ["app.*"]}, "schedule", mark="1.2:11", kind="info")
row("schedule+on", "J", {"schedule": "0 3 * * *", "on": ["app.*"]}, "schedule", mark="1.2:11", kind="info")

# =================================================================================================
QUOTES = {
    "1.2:1": ('release-1.2.md "What changes in application code": "Use `port=None` for a worker without a listener." '
              'v3.md Declarations, App row: "Null selects process readiness and excludes health and routes." '
              'The record says port is an int from 1 to 65535 and health None or a path.'),
    "1.2:2": 'v3.md App row: "`port` defaults to 8080." (v2.md 7.1 PodSpec: 8080.) The record names no default; unchanged.',
    "1.2:3": ('v3.md App row: "`health`, `metrics_port`, `scale`, `routes`, `volumes` and `max_runtime` apply to apps." The Job row lists '
              'none of port, health, metrics_port. The record says a port, health or metrics_port on a handler\'s PodSpec is accepted and ignored.'),
    "1.2:4": ('v3.md Certificates, Events: the table lists `certificate.added`, `certificate.removed`, `certificate.expiring` and '
              '`certificate.expired` as event types (1.2.1). v2.md 12.2 "Removed 1.0.0 types ... `capacity.required|requested|available|failed`, '
              '`machine.cordoned`, `route.created|deleted`, the past-tense `volume.created|attached|detached|failed|deleted`, and `job.*`" and v3.md '
              '"The 1.0.0 machine autoscaling surface is gone from every build: ... the events `capacity.required`, `capacity.requested`, '
              '`capacity.available` and `capacity.failed`." The record names the prefixes app, pod, machine, capacity, volume, route, run only.'),
    "1.2:5": ('release-1.2.md: "Use `Job` for manual runs, schedules and event subscriptions." A handler is no member of an app: the '
              'handlers of the record are the `on` list of one Job. The record: "two handlers of one app with the same `event` are refused".'),
    "1.2:6": ('v3.md Job row: "`timeout` defaults to one hour per attempt." release-1.2.md: "Manual and scheduled attempts have a one-hour default timeout." '
              'The record: Cron `timeout` is `None` or a positive duration. Accepted as the 1.2 rule (plans/1.2.0/jobs.md): '
              '"Manual and scheduled jobs default to `timeout=\"1h\"` per attempt and `retries=0`. Allow explicit positive timeouts." and '
              '"The default timeout is one hour per attempt in every mode." So `timeout=None` is refused (daemon too, v3.rs).'),
    "1.2:7": 'release-1.2.2.md: "`image` on an `App` or a `Job` is a string or a `PrivateImage` that carries its own credentials."',
    "1.2:8": ('v3.md Job row and "App and job" row list no `app_id` and no `pod_spec`: the image is flat and required ("Required `id` and `image`"). '
              'The record: Cron `pod_spec` is required, `app_id` when set is a DNS label. Nothing replaces `app_id`.'),
    "1.2:9": ('v3.md Job row: "A calendar schedule can include `timezone`." v2.md 7.3: "with an interval or `null` schedule it must be `"UTC"`". '
              'The record: a non-UTC `timezone` with an interval or with no schedule is refused.'),
    "1.2:10": 'v3.md Job row: "Manual and scheduled jobs accept `retries`." The record: `retries` is an int of at least 0.',
    "1.2:11": 'v3.md Job row: "Manual by default. Choose either `schedule` or `on`."',
}


def tree_hash(src: Path) -> str:
    h = hashlib.sha256()
    for path in sorted(src.rglob("*.py")):
        h.update(str(path.relative_to(src)).encode() + b"\0" + path.read_bytes() + b"\0")
    return h.hexdigest()


def names_field(path, field):
    return path is not None and (path == field or path.startswith(field + "[") or path.startswith(field + "."))


def short(value, n=70):
    text = repr(value)
    return text if len(text) <= n else text[: n - 12] + f"...({len(text)} chars)"


def show_kw(kw):
    return ", ".join(f"{k}={'<removed>' if v is DEL else short(v, 90)}" for k, v in kw.items()) or "(defaults)"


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
    parser.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "PYCOR-026"))
    out = Path(parser.parse_args().out)
    out.mkdir(parents=True, exist_ok=True)
    src = Path(nca.__file__).parent
    print(f"sdk {nca.__version__} from {src} tree sha256 {tree_hash(src)}")
    rules = [r for r in ROWS if r["kind"] == "rule"]
    infos = [r for r in ROWS if r["kind"] == "info"]
    invalid_rules = [r for r in rules if r["expect"]]
    print(f"table: {len(ROWS)} rows ({len(rules)} rule rows: {len(invalid_rules)} invalid, {len(rules) - len(invalid_rules)} valid; "
          f"{len(infos)} info rows); distinct (class, values) {len({(r['cls'], repr(r['kw'])) for r in ROWS})}; "
          f"classes App {sum(r['cls'] == 'A' for r in ROWS)}, Job {sum(r['cls'] == 'J' for r in ROWS)}; "
          f"rules {len({r['rule'] for r in ROWS})}")

    deployment = {"id": "dep-1", "kind": "batch", "resource_id": "t", "app_id": "t", "revision": 3, "action": "created", "changes": []}
    results = []
    failures = 0
    with Endpoint() as ep:
        ep.on("POST", "/v3/deploy", ok(deployment))
        with nca.Cluster(ep.url, api_key=ep.api_key) as cluster:
            for r in ROWS:
                cls, kw = CLS[r["cls"]], kwargs(r)
                problems = []
                # ctor
                obj, cexc = attempt(lambda: cls(**kw))
                # from_dict
                wired = wire_kw(kw)
                back, fexc = attempt(lambda: cls.from_dict(wired))
                # endpoint (build and deploy in one call)
                before = len(ep.log)
                dep, dexc = attempt(lambda: cluster.deploy(cls(**kw)))
                sent = ep.log[before:]
                posts = [q for q in sent if q.method == "POST" and q.path == "/v3/deploy"]
                if r["expect"]:
                    field = r["expect"]
                    if cexc is None or not isinstance(cexc, r["ctor"]) or (r["ctor"] is ValidationError and not names_field(cexc.path, field)):
                        problems.append(f"ctor gave {outcome(cexc)}, wanted {r['ctor'].__name__} naming {field}")
                    if not isinstance(fexc, ValidationError) or not names_field(fexc.path, field):
                        problems.append(f"from_dict gave {outcome(fexc)}, wanted ValidationError naming {field}")
                    if dexc is None or not isinstance(dexc, r["ctor"]) or (r["ctor"] is ValidationError and not names_field(dexc.path, field)):
                        problems.append(f"deploy gave {outcome(dexc)}, wanted {r['ctor'].__name__} naming {field}")
                    if sent:
                        problems.append(f"{len(sent)} request(s) reached the endpoint: " + ", ".join(f"{q.method} {q.path}" for q in sent))
                else:
                    if cexc is not None:
                        problems.append(f"ctor refused: {outcome(cexc)}: {getattr(cexc, 'message', cexc)}")
                    if fexc is not None:
                        problems.append(f"from_dict refused: {outcome(fexc)}: {getattr(fexc, 'message', fexc)}")
                    if dexc is not None:
                        problems.append(f"deploy refused: {outcome(dexc)}: {getattr(dexc, 'message', dexc)}")
                    if cexc is None and fexc is None and dexc is None:
                        d = obj.to_dict()
                        if back != obj:
                            problems.append("from_dict(kwargs) != ctor result")
                        if cls.from_dict(json.loads(json.dumps(d))) != obj:
                            problems.append("from_dict(to_dict()) != object")
                        if len(posts) != 1:
                            problems.append(f"{len(posts)} POST /v3/deploy logged")
                        else:
                            body = json.loads(posts[0].body)
                            entry = body["resources"][0]
                            if len(body["resources"]) != 1 or entry["kind"] != KIND[r["cls"]]:
                                problems.append(f"body kind/size {entry['kind']} x{len(body['resources'])}")
                            if entry["spec"] != json.loads(json.dumps(d)):
                                problems.append("body spec != to_dict()")
                        for k, v in (r["asserts"] or {}).items():
                            if d.get(k) != v:
                                problems.append(f"to_dict()[{k!r}] is {d.get(k)!r}, wanted {v!r}")
                state = "ok" if not problems else "MISMATCH"
                results.append((r, state, outcome(cexc), outcome(fexc), outcome(dexc), len(sent), problems))
                if problems and r["kind"] == "rule":
                    failures += 1
                    print(f"FAIL row {r['n']} {r['rule']} {NAME[r['cls']]}({show_kw(r['kw'])}){' [' + r['mark'] + ']' if r['mark'] else ''}: "
                          + "; ".join(problems))
                elif problems:
                    print(f"INFO row {r['n']} {r['rule']} {NAME[r['cls']]}({show_kw(r['kw'])}){' [' + r['mark'] + ']' if r['mark'] else ''}: "
                          f"not as the note expects ({'; '.join(problems)})")
        if ep.failed_connections:
            failures += 1
            print(f"FAIL connections: {ep.failed_connections} failed {ep.failed}")
        total_requests = len(ep.log)
        posts_total = sum(1 for q in ep.log if q.method == "POST" and q.path == "/v3/deploy")
        valid_rows = sum(1 for r in ROWS if not r["expect"])
    print(f"endpoint log: {total_requests} requests in all, {posts_total} POST /v3/deploy for {valid_rows} valid rows "
          f"(every invalid row logged 0 requests)")

    with open(out / "table.tsv", "w", encoding="utf-8") as handle:
        handle.write("row\trule\tclass\tkind\tmark\texpected\targuments\tctor\tfrom_dict\tdeploy call\trequests logged\tresult\tnote\n")
        for r, state, c, f, d, n, problems in results:
            handle.write("\t".join([
                str(r["n"]), r["rule"], NAME[r["cls"]], r["kind"], r["mark"],
                ("invalid at " + r["expect"]) if r["expect"] else "valid",
                show_kw(r["kw"]).replace("\t", " ").replace("\n", " "), c, f, d, str(n),
                state if not problems else "MISMATCH: " + " | ".join(problems), r["note"]]) + "\n")
    with open(out / "marks.txt", "w", encoding="utf-8") as handle:
        for key, text in QUOTES.items():
            handle.write(f"{key}\t{text}\n")
    by_mark = {}
    for r, state, *_ in results:
        if r["mark"]:
            by_mark.setdefault(r["mark"], []).append(state)
    print("rows marked 1.2: " + ", ".join(f"{k} {len(v)} ({v.count('ok')} as expected)" for k, v in sorted(by_mark.items(), key=lambda kv: int(kv[0].split(':')[1]))))
    n_info_mismatch = sum(1 for r, s, *_ in results if r["kind"] == "info" and s != "ok")
    print(f"{'PASS' if not failures else 'FAIL'}: {failures} rule rows with another outcome than demanded "
          f"({sum(1 for r, s, *_ in results if r['kind'] == 'rule' and s == 'ok')} of {len(rules)} rule rows as demanded; "
          f"info rows {len(infos)}, {n_info_mismatch} not as noted)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
