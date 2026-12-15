#!/usr/bin/env python3
"""PYEDGE-010: unknown response fields are tolerated (Python SDK, 1.2.2).

    python3 check.py [--rec DIR] [--out DIR] [--only ROUTES|SHAPE|DECL|MAPS]     SDK under test: $NCA_SDK_SRC

Expectations come from the record (PYEDGE-010) and docs/api/v3.md, not from the SDK source. The answers replayed are
the raw bodies recorded from the live cluster by record.py (``--rec``); the SDK talks to the scripted HTTPS endpoint of
shared/endpoint.py, which logs every request. Four sections, each with PASS or FAIL:

  ROUTES  every recorded read route (result classes, not declarations) is replayed unmutated and with three mutations made
          by program: M1 an added top-level field, M2 an added field in every nested object, M3 a state string
          ("Hibernating") wherever the answer has a ``state`` key. A route whose answer has no state string takes an
          enumerated string instead ("new-value", M3e) when it has one, and is counted apart when it has none. Pass: the call
          returns, every public attribute of the result, compared recursively, equals the unmutated answer's (the
          only allowed difference is the mutated state), every mutated state string is returned as given.
  SHAPE   for every result class and every field of it (nested ones too): the field missing, and the field with a value of
          the wrong type (null for a field that may not be null). Pass: exactly TransportError (a nullable field
          that is missing may also read as None); never KeyError, TypeError, AttributeError, ValueError or another class.
  DECL    the declarations a read returns (App, Job, Webhook, PriceSheet): an unknown field at the top and in each nested
          object, one location at a time; a missing or wrong-typed known field. Reported as measured (the specification
          names "app objects" among those that must tolerate unknown fields).
  MAPS    maps whose keys are user data (labels, env, files, volumes by path, custom metrics, usage group, ...): an added key
          is data and must come back.

Exit code: the number of sections that fail.
"""

import argparse
import copy
import datetime
import decimal
import json
import sys
import threading
import time
from collections import Counter, OrderedDict
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
from endpoint import Endpoint, error, ok, stream, use_sdk  # noqa: E402

ROOT = HERE.parents[4]
nca = use_sdk()
errors = nca.errors
SECTIONS: dict[str, bool] = {}
OUT_LINES: dict[str, list[str]] = {}

parser = argparse.ArgumentParser()
parser.add_argument("--rec", default=str(ROOT / "docs/testing/1.2.2-backlog/evidence/assets/PYEDGE-010/recordings"))
parser.add_argument("--out", default=None)
parser.add_argument("--only", choices=["ROUTES", "SHAPE", "DECL", "MAPS"], default=None)
ARGS = parser.parse_args()
REC = Path(ARGS.rec)
MANIFEST = json.loads((REC / "manifest.json").read_text())
FILES = {f["name"]: f for f in MANIFEST["files"]}


def say(text=""):
    print(text, flush=True)


def table(name, line):
    OUT_LINES.setdefault(name, []).append(line)


# -- recordings --------------------------------------------------------------------------------------------------
def raw_bytes(name):
    ext = "ndjson" if name in ("app_logs", "run_logs") else "json"
    return (REC / f"{name}.{ext}").read_bytes()


def load(name):
    data = raw_bytes(name)
    if name in ("app_logs", "run_logs"):
        return [json.loads(line) for line in data.decode().splitlines() if line.strip()]
    return json.loads(data)


def path_of(name):
    return urlsplit(FILES[name]["target"]).path


def last_segment(name, index=-1):
    return path_of(name).split("/")[index]


DAY0 = datetime.date(2026, 12, 13)
DAY1 = datetime.date(2026, 12, 15)
APP = nca.App("api", image="busybox")
MID = last_segment("machine_get")
RID = last_segment("run_get")
VID = last_segment("volume_get")
CID = last_segment("certificate_get")


def take(watch, n):
    got = []
    try:
        for _ in range(n):
            got.append(next(watch))
    finally:
        watch.close()
    return got


def deploy_status(cluster):
    return cluster.deploy(APP).status()


def events_n(doc):
    return len(doc["items"])


# name -> (kind, template, call, extra script). kind: result | decl | raw. Streams are recorded as .ndjson.
ROUTES = OrderedDict()


def route(name, call, kind="result", also=None):
    ROUTES[name] = dict(name=name, call=call, kind=kind, also=also or [])


route("cluster_status", lambda c: c.status())
route("cluster_resources", lambda c: c.resources())
route("cluster_metrics", lambda c: c.metrics())
route("apps_list", lambda c: c.apps.list(), "decl")
route("app_get", lambda c: c.apps.get("web"), "decl")
route("app_status", lambda c: c.apps.status("web"))
route("app_pods", lambda c: c.apps.pods("web"))
route("app_history", lambda c: c.apps.history("web"))
route("app_metrics", lambda c: c.apps.metrics("web"))
route("app_sources", lambda c: c.apps.sources("web"))
route("jobs_list", lambda c: c.jobs.list(), "decl")
route("job_get", lambda c: c.jobs.get("report"), "decl")
route("job_get_scheduled", lambda c: c.jobs.get("nightly"), "decl")
route("runs_list", lambda c: c.jobs.runs.list("report"))
route("run_get", lambda c: c.jobs.runs.get(RID))
route("machines_list", lambda c: c.machines.list())
route("machine_get", lambda c: c.machines.get(MID))
route("machine_pods", lambda c: c.machines.pods(MID))
route("machine_metrics", lambda c: c.machines.metrics(MID))
route("machine_drain", lambda c: c.machines.drain_status(MID), "raw")
route("machine_scale", lambda c: c.machine_scale.get())
route("volumes_list", lambda c: c.volumes.list())
route("volume_get", lambda c: c.volumes.get(VID))
route("secrets_list", lambda c: c.secrets.list())
route("secret_get", lambda c: c.secrets.get("db-password"))
route("tokens_list", lambda c: c.tokens.list())
route("webhooks_list", lambda c: c.webhooks.list(), "decl")
route("webhook_get", lambda c: c.webhooks.get("audit"), "decl")
route("webhook_deliveries", lambda c: c.webhooks.deliveries("audit"))
route("prices_get", lambda c: c.prices.get(), "decl")
route("usage_query", lambda c: c.usage.query(DAY0, DAY1))
route("usage_daily", lambda c: c.usage.query(DAY0, DAY1, group_by=("app_id", "kind"), daily=True))
route("usage_costs", lambda c: c.usage.costs(DAY0, DAY1))
route("certificates_list", lambda c: c.certificates.list())
route("certificate_get", lambda c: c.certificates.get(CID))
route("deployment_get", deploy_status, also=[("POST", "/v3/deploy", "w_deploy")])
route("deployment_get_ready", deploy_status, also=[("POST", "/v3/deploy", "w_deploy")])
route("events_page", None)  # built below: the same events through cluster.watch()
route("app_logs", lambda c: list(c.apps.logs("worker")))
route("run_logs", lambda c: list(c.jobs.runs.logs(RID)))


def endpoint_path(name):
    if name in ("deployment_get", "deployment_get_ready"):
        return "/v3/deployments/*"
    if name == "events_page":
        return "/v3/events"
    return path_of(name)


def endpoint_method(name):
    return FILES[name]["method"]


def answer_for(name, doc=None, raw=None):
    """The scripted answer for a recording: its raw bytes, or ``doc`` (a mutated copy) re-encoded."""
    if name in ("app_logs", "run_logs"):
        lines = [json.dumps(item) for item in doc] if doc is not None else raw_bytes(name).decode().splitlines()
        return stream(lines)
    if name == "events_page":
        items = doc["items"] if doc is not None else json.loads(raw_bytes(name))["items"]
        return stream([json.dumps(item) for item in items])
    return ok(raw_bytes(name) if doc is None else json.dumps(doc).encode())


def tmpl(name):
    return FILES[name]["route"]


# -- the endpoint and the calls ---------------------------------------------------------------------------------------
class Rig:
    def __init__(self):
        self.ep = Endpoint(names=["cluster.example.com"]).start()
        self.cluster = nca.Cluster(self.ep.url, api_key=self.ep.api_key, timeout="10s")
        self.requests = self.handshakes = 0
        original = self.ep.clear

        def counting_clear():
            self.requests += len(self.ep.log)
            self.handshakes += sum(1 for q in self.ep.log if q.path == "/v3/info")
            original()
        self.ep.clear = counting_clear

    def close(self):
        self.cluster.close()
        self.ep.stop()

    def script(self, name, answer, call_name=None):
        ep = self.ep
        ep.clear()
        if name in ("deployment_get", "deployment_get_ready"):
            ep.on("POST", "/v3/deploy", ok(raw_bytes("w_deploy")))
        if name == "events_page":
            ep.on("GET", "/v3/events", answer, error(410, "cursor_expired", "no more"))
        else:
            ep.on(endpoint_method(name), endpoint_path(name), answer)

    def call(self, name, answer, expect_n=None):
        """Run the route's call against ``answer``. Returns (result, exception, requests made apart from /v3/info)."""
        self.script(name, answer)
        r = ROUTES[name]
        try:
            if name == "events_page":
                result = take(self.cluster.watch(cursor=0), expect_n)
            else:
                result = r["call"](self.cluster)
            exc = None
        except BaseException as e:  # noqa: BLE001 - every exception is classified by the caller
            result, exc = None, e
        n = len([q for q in self.ep.log if q.path != "/v3/info"])
        return result, exc, n


# -- snapshots and comparisons ------------------------------------------------------------------------------------
def snap(x, seen=None):
    """Every public attribute of a result, recursively, as plain data with the type of each leaf kept."""
    if x is None or isinstance(x, (bool, int, float, str)):
        return (type(x).__name__, x)
    if isinstance(x, datetime.datetime):
        return ("datetime", x.isoformat())
    if isinstance(x, datetime.date):
        return ("date", x.isoformat())
    if isinstance(x, decimal.Decimal):
        return ("decimal", str(x))
    if isinstance(x, (list, tuple)):
        return ("seq", [snap(i) for i in x])
    if isinstance(x, dict) or hasattr(x, "keys") and hasattr(x, "items"):
        return ("map", {str(k): snap(v) for k, v in sorted(x.items(), key=lambda kv: str(kv[0]))})
    out = {}
    for name in sorted(dir(x)):
        if name.startswith("_"):
            continue
        try:
            attr = getattr(x, name)
        except Exception as e:  # noqa: BLE001
            out[name] = ("error", type(e).__name__)
            continue
        if callable(attr):
            continue
        out[name] = snap(attr)
    return ("obj:" + type(x).__name__, out)


def diff(a, b, path=""):
    """List of (path, a_leaf, b_leaf) where two snapshots differ."""
    if a[0] != b[0]:
        return [(path, a, b)]
    if isinstance(a[1], dict):
        out = []
        for key in sorted(set(a[1]) | set(b[1])):
            if key not in a[1] or key not in b[1]:
                out.append((f"{path}.{key}", a[1].get(key), b[1].get(key)))
            else:
                out += diff(a[1][key], b[1][key], f"{path}.{key}")
        return out
    if isinstance(a[1], list):
        if len(a[1]) != len(b[1]):
            return [(path + ".len", len(a[1]), len(b[1]))]
        out = []
        for i, (x, y) in enumerate(zip(a[1], b[1])):
            out += diff(x, y, f"{path}[{i}]")
        return out
    return [] if a[1] == b[1] else [(path, a, b)]


def leaves(s, key=None, found=None):
    """Snapshot leaves keyed by their attribute name: [(path, value)] for ``key``."""
    found = [] if found is None else found

    def walk(node, path):
        if isinstance(node[1], dict):
            for k, v in node[1].items():
                if k == key and not isinstance(v[1], (dict, list)):
                    found.append((f"{path}.{k}", v[1]))
                walk(v, f"{path}.{k}")
        elif isinstance(node[1], list):
            for i, v in enumerate(node[1]):
                walk(v, f"{path}[{i}]")
    walk(s, "")
    return found


def _category(v):
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, (int, float)):
        return "number"
    return type(v).__name__


ALIASES = {"app_id": "id", "volume_id": "id", "deployment_id": "id", "name": "id"}


def witness(raw, node, stats, path=""):
    """The unmutated answer against the result, field by field: scalars of the recorded JSON that appear under the same
    (or the documented alias) attribute name must be equal. Independent of the unmutated vs mutated comparison."""
    if isinstance(raw, dict) and isinstance(node[1], dict) and node[0].startswith("obj"):
        for k, v in raw.items():
            key = k if k in node[1] else ALIASES.get(k)
            if key is None or key not in node[1]:
                stats["no attribute"] += 1
                continue
            witness(v, node[1][key], stats, f"{path}.{k}")
    elif isinstance(raw, dict) and node[0] == "map":
        for k, v in raw.items():
            if k in node[1]:
                witness(v, node[1][k], stats, f"{path}.{k}")
    elif isinstance(raw, dict) and "items" in raw and node[0] == "seq":
        witness(raw["items"], node, stats, path)
    elif isinstance(raw, list) and node[0] == "seq" and len(raw) == len(node[1]):
        for i, (r, n) in enumerate(zip(raw, node[1])):
            witness(r, n, stats, f"{path}[{i}]")
    elif isinstance(raw, (str, bool, int, float)) or raw is None:
        value = node[1]
        if raw is None:
            stats["same" if node[0] == "NoneType" else "mismatch"] += 1
            if node[0] != "NoneType":
                stats["mismatches"].append((path, raw, node))
            return
        if node[0] == "datetime" and isinstance(raw, int) and not isinstance(raw, bool):
            expect = datetime.datetime.fromtimestamp(raw / 1000, datetime.timezone.utc).isoformat()
            ok_ = value == expect
        elif node[0] == "decimal":
            ok_ = decimal.Decimal(str(raw)) == decimal.Decimal(value)
        elif node[0] == "date":
            ok_ = str(raw) == value
        elif node[0] in ("str", "int", "float", "bool") and _category(raw) == _category(value):
            ok_ = raw == value
        else:
            stats["converted"] += 1  # attribute holds another form (a duration string from a number of ms ...)
            return
        stats["same" if ok_ else "mismatch"] += 1
        if not ok_:
            stats["mismatches"].append((path, raw, node))
    else:
        stats["converted"] += 1


# -- mutations ---------------------------------------------------------------------------------------------------
# keys whose own keys are data, or whose content is passed through as JSON: never given a new field
OPAQUE = {"spec", "diff", "data", "resolved_images", "custom", "group", "labels", "requires", "match"}
# declaration maps by user key whose values are objects: the map is data, each value is an object with fields
MAP_OF_OBJECTS = {"env", "files", "volumes"}
ENUM_KEYS = {"role", "raft_role", "scope", "protocol", "backing", "action", "trigger", "key_type", "kind", "type"}


def mutate(doc, mode):
    """A mutated deep copy and what was changed: M1 ``top``, M2 ``nested``, M3 ``state``, M3e ``enum``."""
    stats = Counter()

    def walk(x):
        if isinstance(x, dict):
            out = {}
            for k, v in x.items():
                if mode == "enum" and k == "group" and isinstance(v, dict) and isinstance(v.get("kind"), str):
                    out[k] = {**v, "kind": "new-value"}  # the usage kind inside a group: a value, not a key
                    stats["enumerated strings"] += 1
                elif k in OPAQUE:
                    out[k] = copy.deepcopy(v)
                elif k in MAP_OF_OBJECTS and isinstance(v, dict):
                    out[k] = {kk: walk(vv) if isinstance(vv, dict) else vv for kk, vv in v.items()}
                elif mode == "state" and k == "state" and isinstance(v, str):
                    out[k] = "Hibernating"
                    stats["state strings"] += 1
                elif mode == "enum" and k in ENUM_KEYS and isinstance(v, str):
                    out[k] = "new-value"
                    stats["enumerated strings"] += 1
                else:
                    out[k] = walk(v)
            if mode == "nested":
                out["x_new_nested"] = [1, {"deeper": True}]
                stats["objects given a field"] += 1
            return out
        if isinstance(x, list):
            return [walk(i) for i in x]
        return x

    if isinstance(doc, list):  # the lines of a stream: each is a root object
        result = [walk(line) for line in doc]
        if mode == "top":
            for line in result:
                line["x_new_top"] = {"new": True}
                stats["objects given a field"] += 1
        return result, stats
    result = walk(doc)
    if mode == "top":
        result["x_new_top"] = {"new": True, "list": [1, 2]}
        stats["objects given a field"] += 1
    return result, stats


def has_key(doc, key):
    """Whether a string value under ``key`` occurs outside the opaque parts."""
    return mutate(doc, "state" if key == "state" else "enum")[1]


# -- section ROUTES ----------------------------------------------------------------------------------------------
def routes(rig):
    say("== ROUTES: every recorded read route, replayed unmutated and with three mutations ==")
    templates = {}
    good = True
    totals = Counter()
    unmut_snaps = {}
    for name, r in ROUTES.items():
        doc = load(name)
        kind = r["kind"]
        n_items = len(doc["items"]) if name == "events_page" else None
        # the unmutated answer: recorded bytes
        result, exc, n = rig.call(name, answer_for(name), n_items)
        template = tmpl(name)
        if exc is not None:
            say(f"  {name:22s} UNMUTATED answer raised {type(exc).__name__}: {exc}")
            good = False
            table("routes.tsv", f"{name}\t{template}\t{kind}\tunmutated\traised {type(exc).__name__}\t{n}")
            continue
        base = snap(result)
        unmut_snaps[name] = base
        stats = Counter(mismatches=[])
        witness(doc, base, stats)
        stats_line = f"{stats['same']} equal, {stats['mismatch']} differ, {stats['converted']} converted, {stats['no attribute']} with no attribute of that name"
        if stats["mismatch"]:
            good = False
            say(f"  {name:22s} witness MISMATCH {stats['mismatches'][:3]}")
        count = f"items: {len(doc['items'])}; " if isinstance(doc, dict) and "items" in doc else (f"lines: {len(doc)}; " if isinstance(doc, list) else "")
        table("routes.tsv", f"{name}\t{template}\t{kind}\tunmutated\treturned\t{n}\t{count}witness: {stats_line}")
        templates.setdefault(template.split(" (")[0], []).append(name)
        # the three mutations
        n_state = has_key(doc, "state")
        third = "state" if n_state["state strings"] else ("enum" if has_key(doc, "enum")["enumerated strings"] else None)
        if kind == "decl":
            third = None  # a declaration holds no state
        for label, mode in (("M1 top", "top"), ("M2 nested", "nested"), ("M3 state", third)):
            if mode is None:
                table("routes.tsv", f"{name}\t{template}\t{kind}\t{label}\tnot applicable: the answer has no state string and no enumerated string\t0")
                totals["no M3 possible"] += 1
                continue
            mdoc, applied = mutate(doc, mode)
            label2 = label if mode != "enum" else "M3e enumerated"
            result2, exc2, n2 = rig.call(name, answer_for(name, doc=mdoc), n_items)
            if kind == "raw" and exc2 is None:
                verbatim = result2 == mdoc
                table("routes.tsv", f"{name}\t{template}\t{kind}\t{label2}\treturned the answer as a dict, verbatim: {verbatim}\t{n2}\tapplied: {dict(applied)}")
                totals[f"raw {label2} verbatim"] += 1 if verbatim else 0
                good &= verbatim
                continue
            if exc2 is not None:
                kinds = f"{type(exc2).__name__}: {str(exc2)[:90]}"
                table("routes.tsv", f"{name}\t{template}\t{kind}\t{label2}\traised {kinds}\t{n2}\tapplied: {dict(applied)}")
                totals[f"{kind} raised"] += 1
                totals[f"{label2} raised"] += 1
                if kind == "decl":
                    say(f"  {name:22s} {label2:16s} RAISED {type(exc2).__name__}: {str(exc2)[:100]}")
                else:
                    say(f"  {name:22s} {label2:16s} RAISED {type(exc2).__name__}: {str(exc2)[:100]}")
                    good = False
                continue
            new = snap(result2)
            changes = diff(base, new)
            if mode in ("top", "nested"):
                # JobRun.attempts entries are returned as the JSON the server sent: a field added to one stays in it
                bad = [c for c in changes if not (".attempts[" in c[0] and c[0].endswith(".x_new_nested") and c[1] is None)]
                shown = 0
            else:
                key = "state" if mode == "state" else None
                wanted = "Hibernating" if mode == "state" else "new-value"
                bad = [c for c in changes if not (c[0].split(".")[-1].split("[")[0] in (ENUM_KEYS | {"state"})
                                                  and isinstance(c[2], tuple) and c[2][1] == wanted)]
                shown = sum(1 for c in changes if isinstance(c[2], tuple) and c[2][1] == wanted)
                expected = applied["state strings"] + applied["enumerated strings"]
                # each mutated string must come back as given at the attribute of the same name
                if shown != expected:
                    bad.append(("returned as given", shown, expected))
            verdict = "returned, all attributes equal" if not bad else f"returned, {len(bad)} attributes DIFFER: {bad[:2]}"
            if mode in ("state", "enum"):
                verdict += f"; {shown} of {applied['state strings'] + applied['enumerated strings']} mutated strings came back as given"
            table("routes.tsv", f"{name}\t{template}\t{kind}\t{label2}\t{verdict}\t{n2}\tapplied: {dict(applied)}")
            if kind != "decl":
                totals[f"{label2} calls"] += 1
                totals[f"{label2} ok"] += 0 if bad else 1
                if bad:
                    good = False
                    say(f"  {name:22s} {label2:16s} {verdict}")
            else:
                totals[f"decl {label2} returned"] += 1
    result_templates = sorted({tmpl(n).split(" (")[0] for n, r in ROUTES.items() if r["kind"] != "decl"})
    decl_templates = sorted({tmpl(n).split(" (")[0] for n, r in ROUTES.items() if r["kind"] == "decl"})
    say(f"  recorded routes: {len(ROUTES)} recordings on {len(set(tmpl(n).split(' (')[0] for n in ROUTES))} route templates; "
        f"{len(result_templates)} templates return result classes or raw JSON, {len(decl_templates)} return declarations")
    say(f"  tally: {dict(totals)}")
    OUT_LINES["routes.summary"] = [json.dumps({"templates_result": result_templates, "templates_decl": decl_templates, "totals": dict(totals)}, indent=1)]
    # a note, not a state: the stream name of a log line (the SDK documents that an unknown name reads "unknown")
    lines = load("app_logs")
    lines[0]["stream"] = "kernel"
    result, exc, _ = rig.call("app_logs", answer_for("app_logs", doc=lines))
    say(f"  note: a log line with stream \"kernel\" (not a state string) reads stream={result[0].stream!r}" if exc is None else f"  note: log line with stream kernel raised {type(exc).__name__}")
    table("routes.tsv", f"app_logs\t/v3/apps/{{id}}/logs\tresult\tnote\tstream \"kernel\" reads {result[0].stream!r}\t1")
    rows = [line.split("\t") for line in OUT_LINES["routes.tsv"]]
    made = [r for r in rows if r[2] != "decl" and r[3].startswith("M") and not r[4].startswith("not applicable")]
    passed = [r for r in made if r[4].startswith("returned, all attributes equal") or "verbatim: True" in r[4]]
    templates_of = lambda label: {r[1].split(" (")[0] for r in made if r[3].startswith(label)}
    full = templates_of("M1") & templates_of("M2") & templates_of("M3")
    only12 = {r[1].split(" (")[0] for r in rows if r[2] != "decl"} - full
    say(f"  mutated calls on the {len(result_templates)} non-declaration templates: {len(made)} made, {len(passed)} returned with every attribute equal "
        f"(failing: {len(made) - len(passed)})")
    say(f"  templates that took all three mutations: {len(full)}; counted apart (M1 and M2 only: no state string and no enumerated string): "
        f"{len(only12)}: {sorted(only12)}")
    OUT_LINES["routes.summary"].append(f"made {len(made)}, passed {len(passed)}, full {len(full)} {sorted(full)}, apart {len(only12)} {sorted(only12)}")
    return good


# -- section SHAPE -----------------------------------------------------------------------------------------------------
# wire kinds: s string, i integer, n number, b bool, t time (integer ms), d date "YYYY-MM-DD", m decimal string (or integer),
# [s] list of strings, {s} map of strings, {s?} map of strings or null, {n} map of numbers, {{s}} map of maps of strings,
# o object, [o] list of objects, Name nested class, [Name] list of that class; '?' = may be null (and may be missing).
SCHEMAS = {
    "Quantity": dict(cpu="n", memory="i", disk="i"),
    "ClusterResources": dict(capacity="Quantity", allocatable="Quantity", allocated="Quantity", available="Quantity",
                             responder_reserved="Quantity?", responder_allocated="Quantity?"),
    "ClusterStatus": dict(id="s", name="s", revision="i", leader_id="s?", voter_ids="[s]", quorum_available="b",
                          machine_count="i", app_count="i", pod_count="i"),
    "Metrics": dict(timestamp="t", cpu_usage="n?", memory_usage="i?", custom="{n}"),
    "Log": dict(timestamp="t?", app_id="s?", pod_id="s?", stream="s?", message="s", job_id="s?", run_id="s?", attempt="i?"),
    "CheckResult": dict(ok="b", message="s?"),
    "AppStatus": dict(app_id="s", max_runtime="i?", started_at="t?", expires_at="t?", reason="s?", revision="i", generation="i",
                      desired_pods="i", ready_pods="i", running_pods="i", pending_pods="i", stopped="b", state="s", message="s?"),
    "Source": dict(kind="s", id="s", protocol="s"),
    "Pod": dict(id="s", app_id="s?", slot="i?", job_id="s?", run_id="s?", reserved_cpu="n", max_cpu="n", reserved_memory="i",
                max_memory="i", machine_id="s?", generation="i", image="s", state="s", ready="b", addresses="[s]",
                created_at="t", message="s?", cpu_usage="n?", memory_usage="i?"),
    "Machine": dict(id="s", address="s", role="s", raft_role="s?", ingress="b", zone="s?", cloud="s?", instance_id="s?",
                    instance_type="s?", labels="{s}", architecture="s", daemon_version="s", state="s", idle_since="t?",
                    last_seen="t?", resources="ClusterResources"),
    "VolumeStatus": dict(volume_id="s", type="s?", app_incarnation="i|s?", request_id="s?", app_id="s", name="s", slot="i?",
                         backing="s", external_id="s?", zone="s?", machine_id="s?", size_bytes="i?", state="s", message="s?"),
    "UsageRow": dict(day="d?", group="{s?}", pod_ms="i", cpu_reserved_core_ms="i", cpu_used_core_ms="i", cpu_burst_core_ms="i",
                     memory_reserved_mib_ms="i", memory_used_mib_ms="i", memory_burst_mib_ms="i", disk_mib_ms="i", complete="b"),
    "CostRow": dict(day="d?", group="{s?}", currency="s", cpu="m", memory="m", disk="m", total="m", complete="b"),
    "JobRun": dict(id="s", job_id="s", trigger="s", job_incarnation="i?", image="s?", event_id="i?", scheduled_at="t?",
                   attempts="[Attempt]?", reason="s?", revision="i", attempt="i", state="s", created_at="t", started_at="t?",
                   finished_at="t?", exit_code="i?", message="s?", usage="UsageRow?"),
    # one entry of JobRun.attempts: the entries are returned as the JSON the server sent, so fields added to them stay in them
    "Attempt": dict(attempt="i", state="s", machine_id="s?", pod_id="s?", created_at="t", started_at="t?", pending_ms="i?",
                    finished_at="t?", message="s?", exit_code="i?"),
    "Delivery": dict(id="s", event_id="i", attempts="i", state="s", last_attempt_at="t?", message="s?"),
    "SecretInfo": dict(name="s", version="i", updated_at="t"),
    "MachineScaleStatus": dict(min="i", max="i", workers="i", joining="i", version="i?"),
    "Certificate": dict(id="s", domains="[s]", issuer="s", key_type="s", not_before="t", expires_at="t", created_at="t",
                        routes="[s]?"),
    "Token": dict(id="s", scope="s", value="s?", bootstrap="s?", expires_at="t?", uses_left="i?", workloads="[s]?"),
    "Revision": dict(id="i", kind="s", resource_id="s", created_at="t", spec="o", resolved_images="{s}"),
    "Change": dict(action="s", kind="s", resource_id="s", diff="o", requires_rollout="b"),
    "DeploymentStatus": dict(deployment_id="s", revision="i", state="s", apps="[AppStatus]", message="s?"),
    "Deployment": dict(id="s", kind="s", resource_id="s", app_id="s?", revision="i", action="s", changes="[Change]"),
    "Preview": dict(changes="[Change]", resolved_images="{{s}}", review_token="s"),
    "Event": dict(id="i", cursor="i?", type="s", timestamp="t", cluster_id="s", app_id="s?", machine_id="s?", data="o?",
                  job_id="s?", run_id="s?"),
}

POOL = {
    "s": [12345, True, 1.5, ["a"], {"a": 1}],
    "i": ["7", True, 1.5, [1], {"a": 1}],
    "n": ["1.5", True, [1], {"a": 1}],
    "b": ["true", 1, 0, "yes", [True], {"a": 1}],
    "t": ["1797356314508", True, [1], {"a": 1}, "2026-12-15T10:00:00Z"],
    "d": [20261215, True, ["2026-12-15"], {"a": 1}, "15/12/2026"],
    "m": [True, [1], {"a": 1}, "abc"],
    "[s]": ["x", 5, {"a": "b"}, [1], [None], [["a"]]],
    "{s}": [["a"], "x", 5, {"a": 1}, {"a": ["x"]}, {"a": None}],
    "{s?}": [["a"], "x", 5, {"a": 1}, {"a": ["x"]}],
    "{n}": [["a"], "x", {"a": "x"}, {"a": True}],
    "{{s}}": ["x", {"a": "x"}, {"a": {"b": 1}}, 5, [1]],
    "o": ["x", 5, [1], True],
    "[o]": ["x", 5, {"a": 1}, [1], ["x"]],
    "i|s": [True, 1.5, [1], {"a": 1}],
    "Class": ["x", 5, [1], True],
    "[Class]": ["x", {"a": 1}, 5, [1], ["x"], [5]],
}

# class -> (recording, path of the object inside the recording, call, extra recordings scripted, prefill)
CASES = OrderedDict()


def case(cls, rec, path, call, also=(), prefill=None):
    CASES[cls] = dict(rec=rec, path=path, call=call, also=also, prefill=prefill or {})


APP_STATUS_SAMPLE = None
case("ClusterResources", "cluster_resources", (), lambda c: c.resources())
case("ClusterStatus", "cluster_status", (), lambda c: c.status())
case("Metrics", "cluster_metrics", (), lambda c: c.metrics())
case("Log", "app_logs", (0,), lambda c: list(c.apps.logs("worker")))
case("CheckResult", "w_webhook_test", (), lambda c: c.webhooks.test("audit"))
case("AppStatus", "app_status", (), lambda c: c.apps.status("web"))
case("Source", "app_sources", ("items", 0), lambda c: c.apps.sources("web"))
case("Pod", "app_pods", ("items", 0), lambda c: c.apps.pods("web"))
case("Machine", "machine_get", (), lambda c: c.machines.get(MID))
case("VolumeStatus", "volume_get", (), lambda c: c.volumes.get(VID))
case("UsageRow", "usage_daily", ("items", 0), lambda c: c.usage.query(DAY0, DAY1, group_by=("app_id", "kind"), daily=True))
case("CostRow", "usage_costs", ("items", 0), lambda c: c.usage.costs(DAY0, DAY1))
case("JobRun", "run_get", (), lambda c: c.jobs.runs.get(RID))
case("Delivery", "webhook_deliveries", ("items", 0), lambda c: c.webhooks.deliveries("audit"))
case("SecretInfo", "secret_get", (), lambda c: c.secrets.get("db-password"))
case("MachineScaleStatus", "machine_scale", (), lambda c: c.machine_scale.get())
case("Certificate", "certificate_get", (), lambda c: c.certificates.get(CID))
case("Token", "tokens_list", ("items", 0), lambda c: c.tokens.list())
case("Revision", "app_history", ("items", 0), lambda c: c.apps.history("web"))
case("Change", "w_deploy", ("changes", 0), lambda c: c.deploy(APP))
case("DeploymentStatus", "deployment_get_ready", (), deploy_status, also=("w_deploy",))
case("Deployment", "w_deploy", (), lambda c: c.deploy(APP))
case("Preview", "w_deploy_preview", (), lambda c: c.deploy(APP, dry_run=True))
case("Event", "events_page", ("items", 0), None)


def get_at(doc, path):
    for p in path:
        doc = doc[p]
    return doc


def set_at(doc, path, value):
    for p in path[:-1]:
        doc = doc[p]
    doc[path[-1]] = value


def fault_cases(cls, doc_obj, prefix=()):
    """(location, field, kind, action, value) for every field of ``cls`` in the object ``doc_obj`` and, recursively, of
    the nested classes. ``location`` is the path to the object inside it."""
    schema = SCHEMAS[cls]
    out = []
    for key in doc_obj:
        if key not in schema:
            out.append((prefix, key, "?unlisted", "unlisted", None))
    for field, kind in schema.items():
        nullable = kind.endswith("?")
        base = kind.rstrip("?")
        is_class = base in SCHEMAS or (base.startswith("[") and base[1:-1] in SCHEMAS)
        if field in doc_obj:
            out.append((prefix, field, base, "missing", None))
            if not nullable:
                out.append((prefix, field, base, "null", None))
        pool = POOL.get(base, POOL["Class"] if base in SCHEMAS else POOL["[Class]"] if is_class else [])
        for value in pool:
            if field in doc_obj or True:
                out.append((prefix, field, base, "wrong", value))
        if is_class and doc_obj.get(field) is not None:
            if base in SCHEMAS:
                out += fault_cases(base, doc_obj[field], prefix + (field,))
            elif doc_obj[field]:
                out += fault_cases(base[1:-1], doc_obj[field][0], prefix + (field, 0))
    return out


def nullable_of(cls, field):
    return SCHEMAS[cls][field].endswith("?")


def coverage():
    """Every result class of the SDK is in the schema table, and the table lists every public field of it."""
    import dataclasses
    from nabedra_container_apps import _deployment, events, status
    lines, ok_ = [], True
    present = {n for n in status.__all__ if hasattr(getattr(status, n), "_from_wire")}
    for name in sorted(present - set(SCHEMAS)):
        lines.append(f"class {name} has _from_wire and is NOT in the schema table")
        ok_ = False
    for name, schema in SCHEMAS.items():
        if name == "Attempt":
            continue  # an entry of JobRun.attempts, not a class
        cls = getattr(status, name, None) or getattr(_deployment, name, None) or getattr(events, name, None)
        public = [f.name for f in dataclasses.fields(cls) if not f.name.startswith("_")]
        if len(public) != len(schema):
            lines.append(f"{name}: {len(public)} public fields, {len(schema)} in the table")
            ok_ = False
    say(f"  coverage: {len(present)} classes with _from_wire in status.py, {len(SCHEMAS) - 1} classes in the table "
        f"(status.py's, plus Deployment, Preview, Event; and the entry of JobRun.attempts); field counts agree for all: {ok_}")
    for line in lines:
        say("    " + line)
    return ok_


def shape(rig):
    say("== SHAPE: a missing required field and a known field of the wrong type, for every result class ==")
    good = coverage()
    tally = Counter()
    pathc = Counter()
    by_class = {}
    class_fields = {}
    revision_lines = []
    for cls, c in CASES.items():
        doc = load(c["rec"])
        if c["rec"] == "events_page":
            pass
        for field, sample in c["prefill"].items():
            doc[field] = sample
        # JobRun.usage: the recorded sample may be null; take a recorded UsageRow
        if cls == "JobRun" and doc.get("usage") is None:
            doc["usage"] = copy.deepcopy(load("usage_daily")["items"][0])
        if cls == "Event":
            doc["items"] = doc["items"][:3]
        obj0 = get_at(doc, c["path"])
        cases = fault_cases(cls, obj0)
        unl = [x for x in cases if x[3] == "unlisted"]
        cases = [x for x in cases if x[3] != "unlisted"]
        if unl:
            say(f"  {cls}: keys the daemon sends that the SDK does not read (unknown to it today): {sorted({x[1] for x in unl})}")
            table("shape.unlisted.tsv", f"{cls}\t{sorted({x[1] for x in unl})}")
        # the nested class of each location
        counts = Counter()
        for loc, field, kind, action, value in cases:
            holder_cls = cls
            holder = obj0
            for step in loc:
                if isinstance(step, str):
                    holder_cls = SCHEMAS[holder_cls][step].rstrip("?").strip("[]")
                holder = holder[step]
            mdoc = copy.deepcopy(doc)
            target = get_at(mdoc, c["path"])
            for step in loc:
                target = target[step]
            if action == "missing":
                del target[field]
            elif action == "null":
                target[field] = None
            else:
                target[field] = value
            nullable = SCHEMAS[holder_cls][field].endswith("?")
            result, exc, n = shape_call(rig, cls, c, mdoc)
            name = type(exc).__name__ if exc is not None else "returned"
            exact = exc is not None and type(exc) is errors.TransportError
            if action == "missing" and nullable:
                passed = exact or exc is None
            else:
                passed = exact
            where = ".".join(str(s) for s in loc + (field,))
            path_ok = ""
            if exact:
                pathc["names" if (getattr(exc, "path", None) or "").split(".")[-1].split("[")[0] == field else "other"] += 1
            if exact:
                path_ok = "path names the field" if (getattr(exc, "path", None) or "").split(".")[-1].split("[")[0] == field else f"path={getattr(exc, 'path', None)!r}"
            table("shape.tsv", f"{cls}\t{where}\t{kind}\t{action}\t{json.dumps(value)}\t{name}\t{'ok' if passed else 'FAIL'}\t{path_ok}")
            counts[(action, name)] += 1
            tally[(action, name, passed)] += 1
            if not passed:
                good = False
                say(f"  FAIL {cls}.{where} {action} {value!r}: {name}: {str(exc)[:100] if exc else 'returned'}")
            if field in ("revision", "id") and action == "wrong" and value == "7" and kind == "i":
                revision_lines.append(f"{cls}.{where} = \"7\" -> {name}")
        class_fields[cls] = (len({(x[0], x[1]) for x in cases}), len(cases))
        by_class[cls] = counts
    total = sum(v for (a, n, p), v in tally.items())
    wrong = sum(v for (a, n, p), v in tally.items() if a in ("wrong", "null"))
    miss = sum(v for (a, n, p), v in tally.items() if a == "missing")
    names = Counter()
    for (a, n, p), v in tally.items():
        names[n] += v
    failed = sum(v for (a, n, p), v in tally.items() if not p)
    named = pathc["names"]
    say(f"  TransportError.path names the field in {named} of {named + pathc['other']} such errors")
    say(f"  {len(CASES)} result classes, {sum(f for f, _ in class_fields.values())} fields (nested included), {total} calls "
        f"({miss} with a field missing, {wrong} with a wrong type or null): outcomes {dict(names)}; failing {failed}")
    for cls, (nf, nc) in class_fields.items():
        say(f"    {cls:20s} {nf:3d} fields {nc:4d} calls  {dict(Counter({n: sum(v for (a, n2), v in by_class[cls].items() if n2 == n) for (a, n) in by_class[cls]}))}")
    say("  a revision given as a string (\"7\"):")
    for line in revision_lines:
        say(f"    {line}")
    OUT_LINES["shape.summary"] = [f"{total} calls; {names}; failing {failed}"] + revision_lines
    # the writes the SDK does not repeat: a malformed result is UnknownOutcomeError by design
    say("  writes that are never repeated (a malformed result may not be retried, so the SDK says the outcome is unknown):")
    for label, rec, call in (("jobs.run -> JobRun", "w_job_run", lambda c: c.jobs.run("report")),
                             ("apps.restart -> Deployment", "w_restart", lambda c: c.apps.restart("worker")),
                             ("apps.rollback -> Deployment", "w_rollback", lambda c: c.apps.rollback("api", 1))):
        doc = load(rec)
        doc["revision"] = "7"
        route_path = urlsplit(FILES[rec]["target"]).path
        rig.ep.clear()
        rig.ep.on("POST", route_path, ok(json.dumps(doc).encode()))
        try:
            call(rig.cluster)
            outcome = "returned"
        except BaseException as e:  # noqa: BLE001
            outcome = type(e).__name__
        say(f"    revision \"7\": {label}: {outcome}")
        table("shape.tsv", f"{label}\trevision\ti\twrong\t\"7\"\t{outcome}\tobservation (write, not repeatable)\t")
    return good


def shape_call(rig, cls, c, mdoc):
    ep = rig.ep
    ep.clear()
    rec = c["rec"]
    if cls == "Event":
        ep.on("GET", "/v3/events", stream([json.dumps(i) for i in mdoc["items"]]), error(410, "cursor_expired", "end"))
        want = len(mdoc["items"])
        try:
            got = take(rig.cluster.watch(cursor=0), want)
            return got, None, 1
        except BaseException as e:  # noqa: BLE001
            return None, e, 1
    if rec in ("app_logs", "run_logs"):
        ep.on("GET", path_of(rec), stream([json.dumps(i) for i in mdoc]))
    elif rec in ("w_deploy", "w_deploy_preview", "w_webhook_test"):
        method, path = FILES[rec]["method"], path_of(rec)
        ep.on(method, path, ok(json.dumps(mdoc).encode()))
    elif cls == "DeploymentStatus":
        ep.on("POST", "/v3/deploy", ok(raw_bytes("w_deploy")))
        ep.on("GET", "/v3/deployments/*", ok(json.dumps(mdoc).encode()))
    else:
        ep.on(FILES[rec]["method"], path_of(rec), ok(json.dumps(mdoc).encode()))
    try:
        result = c["call"](rig.cluster)
        exc = None
    except BaseException as e:  # noqa: BLE001
        result, exc = None, e
    return result, exc, len([q for q in ep.log if q.path != "/v3/info"])


# -- section DECL ------------------------------------------------------------------------------------------------------
def object_locations(doc, path=()):
    """Paths of every field-bearing object in a declaration: the root, nested objects (routes[i], volumes values, image
    objects, secret references, scale ...). The user maps themselves (labels, env, files, volumes, requires, match) are
    not locations."""
    locs = [path]
    if isinstance(doc, dict):
        for k, v in doc.items():
            if k in ("labels", "requires", "match"):
                continue
            if k in MAP_OF_OBJECTS and isinstance(v, dict):
                for kk, vv in v.items():
                    if isinstance(vv, dict):
                        locs += object_locations(vv, path + (k, kk))
                continue
            if isinstance(v, dict):
                locs += object_locations(v, path + (k,))
            elif isinstance(v, list):
                for i, item in enumerate(v):
                    if isinstance(item, dict):
                        locs += object_locations(item, path + (k, i))
    return locs


def decl(rig):
    say("== DECL: declarations that reads return (App, Job, Webhook, PriceSheet) ==")
    # a declaration returned by a list is the item; by a get it is the whole document
    singles = [("app_get", ()), ("apps_list", ("items", 0)), ("job_get", ()), ("job_get_scheduled", ()), ("jobs_list", ("items", 0)),
               ("webhook_get", ()), ("webhooks_list", ("items", 0)), ("prices_get", ())]
    tally = Counter()
    refused_locations = []
    for name, path in singles:
        doc = load(name)
        obj = get_at(doc, path)
        cls = {"app": "App", "apps": "App", "job": "Job", "jobs": "Job", "webhook": "Webhook", "webhooks": "Webhook", "prices": "PriceSheet"}[name.split("_")[0]]
        # unmutated
        result, exc, _ = rig.call(name, answer_for(name))
        if exc is not None:
            say(f"  {name}: unmutated answer raised {type(exc).__name__}: {str(exc)[:100]}")
            tally["unmutated raised"] += 1
            continue
        base = snap(result)
        for loc in object_locations(obj):
            mdoc = copy.deepcopy(doc)
            target = get_at(mdoc, path + loc)
            target["x_new_field"] = {"new": True}
            result2, exc2, _ = rig.call(name, answer_for(name, doc=mdoc))
            where = ".".join(str(s) for s in loc) or "(top level)"
            outcome = "returned" if exc2 is None else f"{type(exc2).__name__}: {str(exc2)[:80]}"
            if exc2 is None:
                changed = diff(base, snap(result2))
                if changed:
                    outcome = f"returned, {len(changed)} attributes DIFFER: {changed[:2]}"
                    refused_locations.append((name, where, "attributes differ"))
            table("decl.tsv", f"{name}\t{cls}\tunknown field at {where}\t{outcome}")
            tally["returned" if exc2 is None else type(exc2).__name__] += 1
            if exc2 is not None:
                refused_locations.append((name, where, type(exc2).__name__))
        # missing / wrong type of each known top-level field
        for field, value in obj.items():
            if field in ("version", "paused", "incarnation"):
                pass
            for action in ("missing", "wrong"):
                mdoc = copy.deepcopy(doc)
                target = get_at(mdoc, path)
                if action == "missing":
                    del target[field]
                else:
                    target[field] = {"wrong": "type"} if not isinstance(value, dict) else "wrong"
                result2, exc2, _ = rig.call(name, answer_for(name, doc=mdoc))
                outcome = "returned" if exc2 is None else type(exc2).__name__
                table("decl.tsv", f"{name}\t{cls}\t{action} {field}\t{outcome}")
                tally[f"{action}: {outcome}"] += 1
    unknown = [r for r in refused_locations]
    by_name = Counter(r[0] for r in unknown)
    say(f"  unknown field in a declaration the server returned: refused {len(unknown)} times ({dict(by_name)}), "
        f"tally {dict(tally)}")
    for name, where, kind in unknown[:12]:
        say(f"    {name}: unknown field at {where}: {kind}")
    OUT_LINES["decl.summary"] = [json.dumps({"tally": dict(tally), "refused": len(unknown)})]
    tolerated = sum(1 for line in OUT_LINES["decl.tsv"] if "unknown field at" in line and line.endswith("\treturned"))
    strict_ok = strict_from_dict()
    odd = [k for k in tally if k.startswith("wrong:") and k != "wrong: TransportError"] + \
          [k for k in tally if k.startswith("missing:") and k not in ("missing: returned", "missing: TransportError")]
    say(f"  unknown field in a declaration the server returned: ignored (returned, every attribute equal) in {tolerated} places; "
        f"wrong-type or missing outcomes other than TransportError/returned: {odd or 'none'}")
    OUT_LINES["decl.summary"] = [json.dumps({"tally": dict(tally), "refused_or_changed": len(unknown), "tolerated": tolerated, "strict": strict_ok})]
    # passes only when no unknown field was refused or changed anything, from_dict stays strict, and no other error class shows
    return len(unknown) == 0 and not any(k.startswith("unmutated") for k in tally) and strict_ok and not odd


def strict_from_dict():
    """``from_dict`` and ``Cluster.resources_from_dict`` (what a user writes) stay strict: an unknown field at any level raises
    ValidationError. The same recorded declarations, without the read metadata, are the input."""
    meta = ("version", "paused", "incarnation")
    sources = [("app_get", nca.App, "app"), ("job_get", nca.Job, "job"), ("job_get_scheduled", nca.Job, "job"),
               ("webhook_get", nca.Webhook, "webhook"), ("prices_get", nca.PriceSheet, "prices")]
    good = True
    tried = refused = 0
    for name, cls, kind in sources:
        doc = {k: v for k, v in load(name).items() if k not in meta}
        try:
            cls.from_dict(doc)
            nca.Cluster.resources_from_dict({"resources": [{"kind": kind, "spec": doc}]})
        except Exception as e:  # noqa: BLE001
            say(f"    strict baseline: {name} without its metadata is refused by from_dict: {type(e).__name__}: {str(e)[:100]}")
            good = False
            continue
        for loc in object_locations(doc):
            for via in ("from_dict", "resources_from_dict"):
                mdoc = copy.deepcopy(doc)
                get_at(mdoc, loc)["x_new_field"] = {"new": True}
                tried += 1
                try:
                    cls.from_dict(mdoc) if via == "from_dict" else nca.Cluster.resources_from_dict({"resources": [{"kind": kind, "spec": mdoc}]})
                    outcome = "returned"
                except errors.ValidationError:
                    outcome = "ValidationError"
                    refused += 1
                except Exception as e:  # noqa: BLE001
                    outcome = type(e).__name__
                table("decl.tsv", f"{name}\t{cls.__name__}\t{via}: unknown field at {'.'.join(str(x) for x in loc) or '(top level)'}\t{outcome}")
                if outcome != "ValidationError":
                    good = False
                    say(f"    {via} accepted or mis-raised {name} at {loc}: {outcome}")
    try:
        nca.MachineScale.from_dict({"min": 1, "max": 5, "x_new_field": 1})
        good = False
        tried += 1
    except errors.ValidationError:
        tried += 1
        refused += 1
    say(f"  user-written declarations stay strict: {refused} of {tried} unknown fields refused with ValidationError "
        f"(from_dict and resources_from_dict, App, Job, Webhook, PriceSheet, MachineScale)")
    return good


# -- section MAPS --------------------------------------------------------------------------------------------------------
def maps(rig):
    say("== MAPS: user-data maps. An added key is data and must come back ==")
    good = True
    checks = [
        ("Machine.labels", "machine_get", (), ("labels",), "new-label", "new-value", lambda c: c.machines.get(MID), lambda r: r.labels),
        ("Metrics.custom (cluster)", "cluster_metrics", (), ("custom",), "queue_depth", 3.5, lambda c: c.metrics(), lambda r: r.custom),
        ("UsageRow.group", "usage_query", ("items", 0), ("group",), "label:team", "edge", lambda c: c.usage.query(DAY0, DAY1), lambda r: r[0].group),
        ("CostRow.group", "usage_costs", ("items", 0), ("group",), "label:team", "edge", lambda c: c.usage.costs(DAY0, DAY1), lambda r: r[0].group),
        ("Revision.resolved_images", "app_history", ("items", 0), ("resolved_images",), "other:tag", "other@sha256:00", lambda c: c.apps.history("web"), lambda r: r[0].resolved_images),
        ("Revision.spec", "app_history", ("items", 0), ("spec", "labels"), "added-in-spec", "x", lambda c: c.apps.history("web"), lambda r: r[0].spec["labels"]),
        ("JobRun.attempts[0]", "run_get", (), ("attempts", 0), "added_in_attempt", "x", lambda c: c.jobs.runs.get(RID), lambda r: r.attempts[0]),
        ("Event.data", "events_page", ("items", 0), ("data",), "new_data_key", "x", None, None),
        ("App.labels", "app_get", (), ("labels",), "new-label", "v", lambda c: c.apps.get("web"), lambda r: r.labels),
        ("App.env", "app_get", (), ("env",), "NEW_ENV", "v", lambda c: c.apps.get("web"), lambda r: r.env),
        ("App.files", "app_get", (), ("files",), "/etc/new", "v", lambda c: c.apps.get("web"), lambda r: r.files),
        ("App.requires", "app_get", (), ("requires",), "new-req", "v", lambda c: c.apps.get("web"), lambda r: r.requires),
        ("App.volumes (by path)", "app_get", (), ("volumes",), "/new", {"name": "newvol", "type": "ephemeral"}, lambda c: c.apps.get("web"), lambda r: r.volumes),
        ("Job.labels", "job_get", (), ("labels",), "new-label", "v", lambda c: c.jobs.get("report"), lambda r: r.labels),
        ("Job.env", "job_get", (), ("env",), "NEW_ENV", "v", lambda c: c.jobs.get("report"), lambda r: r.env),
        ("PriceSheet.rules[0].match", "prices_get", (), ("rules", 0, "match"), "new-label", "v", lambda c: c.prices.get(), lambda r: r.rules[0].match),
        ("Preview.resolved_images", "w_deploy_preview", (), ("resolved_images",), "app/new", {"img": "dig"}, lambda c: c.deploy(APP, dry_run=True), lambda r: r.resolved_images),
        ("Change.diff", "w_deploy", ("changes", 0), ("diff",), "new.path", {"before": 1, "after": 2}, lambda c: c.deploy(APP), lambda r: r.changes[0].diff),
    ]
    for label, rec, item_path, map_path, key, value, call, read in checks:
        doc = load(rec)
        mdoc = copy.deepcopy(doc)
        holder = get_at(mdoc, item_path)
        for step in map_path[:-1]:
            holder = holder[step]
        holder[map_path[-1]][key] = value
        if rec == "events_page":
            result, exc, _ = rig.call("events_page", answer_for("events_page", doc=mdoc), len(mdoc["items"]))
            got = None if exc else result[0].data
        else:
            rig.ep.clear()
            if rec in ("w_deploy_preview", "w_deploy"):
                rig.ep.on("POST", "/v3/deploy", ok(json.dumps(mdoc).encode()))
            else:
                rig.ep.on(FILES[rec]["method"], path_of(rec), ok(json.dumps(mdoc).encode()))
            try:
                result = call(rig.cluster)
                exc = None
                got = read(result)
            except BaseException as e:  # noqa: BLE001
                result, exc, got = None, e, None
        if exc is None and key in got and isinstance(value, dict):
            came_back = got[key] == value if isinstance(got[key], dict) else getattr(got[key], "name", None) == value.get("name")
        else:
            came_back = exc is None and key in got and got[key] == value
        table("maps.tsv", f"{label}\t{key}\t{'came back' if came_back else 'LOST or refused'}\t{type(exc).__name__ if exc else ''}")
        say(f"  {label:30s} added key {key!r}: {'came back' if came_back else 'NOT RETURNED: ' + (type(exc).__name__ + ': ' + str(exc)[:80] if exc else repr(got))}")
        good &= came_back
    return good


# -- main --------------------------------------------------------------------------------------------------------------
def main():
    rig = Rig()
    say(f"sdk: {nca.__file__}  python {sys.version.split()[0]}  recordings: {REC}  ({len(FILES)} files)")
    sections = [("ROUTES", routes), ("SHAPE", shape), ("DECL", decl), ("MAPS", maps)]
    try:
        for name, fn in sections:
            if ARGS.only and ARGS.only != name:
                continue
            t0 = time.monotonic()
            SECTIONS[name] = bool(fn(rig))
            say(f"-- {name}: {'PASS' if SECTIONS[name] else 'FAIL'} ({time.monotonic() - t0:.1f} s)")
            say()
    finally:
        rig.close()
    if ARGS.out:
        out = Path(ARGS.out)
        out.mkdir(parents=True, exist_ok=True)
        for fname, lines in OUT_LINES.items():
            (out / fname).write_text("\n".join(lines) + "\n")
    say(f"the scripted endpoint logged {rig.requests + len(rig.ep.log)} requests ({rig.handshakes} of them the /v3/info handshake)")
    failing = [k for k, v in SECTIONS.items() if not v]
    say("sections: " + ", ".join(f"{k} {'PASS' if v else 'FAIL'}" for k, v in SECTIONS.items()))
    return len(failing)


if __name__ == "__main__":
    sys.exit(main())
