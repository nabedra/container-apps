#!/usr/bin/env python3
"""PYCOR-012: the public surface is exactly the plan's (Python SDK, 1.2.2).

    python3 check.py [--out DIR]        SDK under test: $NCA_SDK_SRC, default sdk/python/src

The expected surface is read from expected.txt, a table written from the documents (plans/1.1.0, plans/1.2.0,
plans/1.2.1, plans/1.2.2, docs/api/v3.md, docs/release-1.2*.md, sdk/python/README.md). Every row names the document
lines it comes from; this script finds each line again by its anchor text and fails when one has moved. Nothing in the
table is read from the SDK.

  A  extraction: every source anchor of every row is found in its document (table written to expected.resolved.tsv)
  B  compare, with inspect.signature (parameter names, order, kinds, defaults; annotations are not compared):
       missing methods, extra public methods, mismatched parameters, for Cluster and every collection class (and the
       other documented classes: Watch, Deployment, Event, and the four declarations with a signature block)
  C  the names that must be absent: the 25 (kind `absent`, level `named25`), then the further ones (`extra`)
  D  declarative resources have no create, update or delete; no parameter is called expected_revision
  E  audit hook (socket.* and ssl.* events): result objects obtained from a scripted HTTPS endpoint (helpers/shared),
     then the endpoint is stopped (no network) and every public method of every result class is called under the hook

Every difference is printed with the document line and the code line. The script ends 0 only when there is no
difference and no audit event outside Deployment and Watch; it decides nothing about which side is stale.
"""

from __future__ import annotations

import argparse
import ast
import collections
import hashlib
import inspect
import os
import re
import socket
import sys
import time
import types
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
from endpoint import ROOT, Endpoint, ok, stream, use_sdk  # noqa: E402

EVENTS: list[tuple[str, str]] = []
ACTIVE = [False]


def _hook(name, args):
    if ACTIVE[0] and (name.startswith("socket.") or name.startswith("ssl.")):
        EVENTS.append((name, repr(args)[:90]))


sys.addaudithook(_hook)
nca = use_sdk()

REQ, Q = object(), object()           # a required parameter; a parameter named by prose only (`name?`)
KIND = {inspect.Parameter.POSITIONAL_ONLY: "O", inspect.Parameter.POSITIONAL_OR_KEYWORD: "P",
        inspect.Parameter.VAR_POSITIONAL: "V", inspect.Parameter.KEYWORD_ONLY: "K",
        inspect.Parameter.VAR_KEYWORD: "W"}
COLLECTION_CLASSES = {"AppCollection": "apps", "MachineCollection": "machines", "SecretCollection": "secrets",
                      "VolumeCollection": "volumes", "JobCollection": "jobs", "JobRunCollection": "jobs.runs",
                      "TokenCollection": "tokens", "UsageCollection": "usage", "PriceCollection": "prices",
                      "WebhookCollection": "webhooks", "CertificateCollection": "certificates",
                      "MachineScaleCollection": "machine_scale"}
DUNDER_PUBLIC = {"__enter__", "__exit__", "__iter__", "__next__", "__aiter__", "__anext__"}


# -- A: the table ---------------------------------------------------------------------------------------
ROW = re.compile(r"^(?P<owner>\S+) \| (?P<name>\S+) \| (?P<kind>[\w-]+) \| (?P<level>\w+) \| (?P<sig>.*?) ?\| (?P<rest>.*)$")


def read_table():
    rows = []
    for number, line in enumerate((HERE / "expected.txt").read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip() or line.startswith("#"):
            continue
        line = line.rstrip()
        match = ROW.match(line)
        if not match:
            raise SystemExit(f"expected.txt:{number}: cannot read the row: {line[:80]}")
        row = match.groupdict()
        rest = row.pop("rest")
        if rest.endswith(" |"):
            sources, note = rest[:-2], ""
        else:
            sources, note = rest.rsplit(" | ", 1)
        row["sources"] = [s for s in sources.split(" ;; ") if s]
        row["note"] = note.strip()
        row["line"] = number
        rows.append(row)
    return rows


_DOCS: dict[str, list[str]] = {}


def resolve(source: str):
    """(path, line number, text) of the first line holding the anchor, or None."""
    superseded = source.startswith("superseded:")
    path, anchor = source.removeprefix("superseded:").split("::", 1)
    nth = 1
    m = re.search(r"#(\d)$", anchor)
    if m:
        nth, anchor = int(m.group(1)), anchor[:m.start()]
    if path not in _DOCS:
        _DOCS[path] = (ROOT / path).read_text(encoding="utf-8").splitlines()
    seen = 0
    for number, text in enumerate(_DOCS[path], 1):
        if anchor in text:
            seen += 1
            if seen == nth:
                return path, number, text.strip(), superseded
    return None


# -- signatures -----------------------------------------------------------------------------------------
class Param:
    def __init__(self, name, kind, default):
        self.name, self.kind, self.default = name, kind, default

    def __repr__(self):
        d = "" if self.default is REQ else "=?" if self.default is Q else f"={self.default!r}"
        return f"{self.kind}:{self.name}{d}"


def doc_params(text: str):
    inner = text.strip()[1:-1]
    inner = re.sub(r"(\w+)\?", r"\1=__Q__", inner)
    fn = ast.parse(f"def f({inner}): pass").body[0].args
    out = []

    def default(node):
        if node is None:
            return REQ
        if isinstance(node, ast.Name) and node.id == "__Q__":
            return Q
        return ast.literal_eval(node)

    positional = fn.args
    for i, arg in enumerate(positional):
        offset = i - (len(positional) - len(fn.defaults))
        out.append(Param(arg.arg, "P", default(fn.defaults[offset]) if offset >= 0 else REQ))
    if fn.vararg:
        out.append(Param(fn.vararg.arg, "V", REQ))
    for arg, node in zip(fn.kwonlyargs, fn.kw_defaults):
        out.append(Param(arg.arg, "K", default(node)))
    return out


def code_params(signature: inspect.Signature, drop_first: bool):
    items = list(signature.parameters.values())
    if drop_first:
        items = items[1:]
    return [Param(p.name, KIND[p.kind], REQ if p.default is inspect.Parameter.empty else p.default) for p in items]


def same_default(a, b):
    return type(a) is type(b) and a == b


def location(obj) -> str:
    try:
        obj = inspect.unwrap(obj)
        file = inspect.getsourcefile(obj)
        line = inspect.getsourcelines(obj)[1]
        return f"{Path(file).name}:{line}"
    except Exception:  # noqa: BLE001
        return "?"


def actual(cls, name, instance_types):
    """(kind, params or None, code location) of a member as the package defines it; None when absent."""
    if name == "__init__":
        return "method", code_params(inspect.signature(cls), False), location(cls.__init__)
    raw = inspect.getattr_static(cls, name, None)
    if raw is None:
        return None
    if isinstance(raw, property):
        return "property", None, location(raw.fget)
    if isinstance(raw, classmethod):
        return "classmethod", code_params(inspect.signature(getattr(cls, name)), False), location(raw.__func__)
    if isinstance(raw, staticmethod):
        return "staticmethod", code_params(inspect.signature(raw.__func__), False), location(raw.__func__)
    if callable(raw):
        return "method", code_params(inspect.signature(raw), True), location(raw)
    return "attribute", None, "?"


def compare_block(doc, code):
    diffs = []
    optional = [p.name for p in doc if p.default is Q]
    doc_f = [p for p in doc if p.default is not Q]
    code_f = [p for p in code if p.name not in optional]
    by_name = {p.name: p for p in code}
    for name in optional:
        if name not in by_name or by_name[name].kind not in "PK":
            diffs.append(f"parameter {name} is named by the document, absent from the code")
    dn, cn = {p.name: p for p in doc_f}, {p.name: p for p in code_f}
    # a parameter that is in the document under one name and in the code under another, with the same kind and
    # default, is one difference (a rename), not a missing parameter plus an extra one
    renamed: dict[str, str] = {}
    lost = [n for n in dn if n not in cn]
    new_names = [n for n in cn if n not in dn]
    for n in list(lost):
        for m in list(new_names):
            d, c = dn[n], cn[m]
            if d.kind == c.kind and ((d.default is REQ and c.default is REQ) or (
                    d.default is not REQ and c.default is not REQ and same_default(d.default, c.default))):
                renamed[n] = m
                lost.remove(n)
                new_names.remove(m)
                diffs.append(f"parameter {n} is called {m} in the code (same kind and default)")
                break
    for name in lost:
        diffs.append(f"parameter {name} is in the document, absent from the code")
    for name in new_names:
        diffs.append(f"parameter {name} is in the code, absent from the document")
    for name in dn:
        other = renamed.get(name, name)
        if other in cn:
            d, c = dn[name], cn[other]
            if d.kind != c.kind:
                diffs.append(f"parameter {name}: kind {d.kind} in the document, {c.kind} in the code (P positional, K keyword-only, V *args)")
            if d.default is REQ and c.default is not REQ:
                diffs.append(f"parameter {name}: required in the document, default {c.default!r} in the code")
            elif d.default is not REQ and c.default is REQ:
                diffs.append(f"parameter {name}: default {d.default!r} in the document, required in the code")
            elif d.default is not REQ and not same_default(d.default, c.default):
                diffs.append(f"parameter {name}: default {d.default!r} in the document, {c.default!r} in the code")
    order_d = [renamed.get(n, n) for n in dn if renamed.get(n, n) in cn]
    order_c = [n for n in cn if n in order_d]
    if order_d != order_c:
        diffs.append(f"order: {order_d} in the document, {order_c} in the code")
    return diffs


def compare_example(text: str, code):
    tokens = [t.strip() for t in text.strip()[1:-1].split(",") if t.strip()]
    positional = sum(1 for t in tokens if t == "_")
    keywords = [t for t in tokens if t != "_"]
    diffs = []
    capable = [p for p in code if p.kind in "OP"]
    if positional > len(capable) and not any(p.kind == "V" for p in code):
        diffs.append(f"{positional} positional arguments in the example, the code takes {len(capable)}")
    by_name = {p.name: p for p in code}
    for name in keywords:
        if name not in by_name or by_name[name].kind not in "PK":
            diffs.append(f"keyword {name} is used by the document, not accepted by the code")
    covered = {p.name for p in capable[:positional]} | set(keywords)
    for p in code:
        if p.default is REQ and p.kind in "OPK" and p.name not in covered:
            diffs.append(f"parameter {p.name} is required by the code, not shown by the document")
    return diffs


def tree_hash(src: Path) -> str:
    h = hashlib.sha256()
    for path in sorted(src.rglob("*.py")):
        h.update(str(path.relative_to(src)).encode() + b"\0" + path.read_bytes() + b"\0")
    return h.hexdigest()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "PYCOR-012"))
    out = Path(parser.parse_args().out)
    out.mkdir(parents=True, exist_ok=True)
    pkg = Path(nca.__file__).parent
    print(f"sdk {nca.__version__} from {pkg} tree sha256 {tree_hash(pkg)}; python {sys.version.split()[0]}")
    findings: list[dict] = []

    def finding(kind, subject, doc, code, row=None):
        findings.append({"n": len(findings) + 1, "kind": kind, "subject": subject, "doc": doc, "code": code})

    # ---- A: extraction ------------------------------------------------------------------------------
    rows = read_table()
    lines = ["owner\tname\tkind\tlevel\tsignature\tsources\tfirst_source_text\tnote"]
    unresolved = 0
    for row in rows:
        row["resolved"] = []
        for source in row["sources"]:
            hit = resolve(source)
            if hit is None:
                unresolved += 1
                print(f"FAIL extraction: expected.txt:{row['line']} {row['owner']}.{row['name']}: anchor not found: {source}")
                continue
            row["resolved"].append(hit)
        first = next((t[:110] for _, _, t, sup in row["resolved"] if not sup), "")
        lines.append("\t".join([row["owner"], row["name"], row["kind"], row["level"], row["sig"],
                                " ; ".join(f"{'superseded ' if sup else ''}{p}:{n}" for p, n, _, sup in row["resolved"]), first, row["note"]]))
    (out / "expected.resolved.tsv").write_text("\n".join(lines) + "\n", encoding="utf-8")
    counts = collections.Counter(r["kind"] for r in rows)
    sources_total = sum(len(r["sources"]) for r in rows)
    print(f"A: expected.txt has {len(rows)} rows ({dict(counts)}); {sources_total - unresolved} of {sources_total} "
          f"document lines found by their anchor; levels {dict(collections.Counter(r['level'] for r in rows))}")

    def doc_of(row):
        return "; ".join(f"{'(superseded) ' if sup else ''}{p}:{n} `{t[:90]}`" for p, n, t, sup in row["resolved"]) + (f" [{row['note']}]" if row["note"] else "")

    # ---- the code side -------------------------------------------------------------------------------
    with Endpoint() as ep:
        cluster = nca.Cluster(ep.url, api_key=ep.api_key)
    classes: dict[str, type] = {"Cluster": nca.Cluster, "Watch": nca.Watch, "Deployment": nca.Deployment,
                                "Event": nca.Event, "MachineScale": nca.MachineScale,
                                "PrivateImage": nca.PrivateImage, "Login": nca.Login, "IAM": nca.aws.IAM}
    for cname, attr in COLLECTION_CLASSES.items():
        obj = cluster
        for part in attr.split("."):
            obj = getattr(obj, part)
        classes[cname] = type(obj)
        if type(obj).__name__ != cname:
            finding("class name", cname, f"collection {attr}", f"type is {type(obj).__name__}")
    holders = {"Cluster": cluster, "JobCollection": cluster.jobs}

    # ---- B: compare ----------------------------------------------------------------------------------
    present = missing = compared = block_rows = example_rows = name_rows = 0
    documented: dict[str, set[str]] = collections.defaultdict(set)
    for row in rows:
        if row["kind"].startswith("absent"):
            continue
        owner, name, kind, level = row["owner"], row["name"], row["kind"], row["level"]
        documented[owner].add(name)
        cls = classes.get(owner)
        if cls is None:
            finding("missing class", owner, doc_of(row), "no such class")
            continue
        if kind == "attribute":
            holder = holders[owner]
            if not hasattr(holder, name):
                missing += 1
                finding("missing attribute", f"{owner}.{name}", doc_of(row), "absent")
            else:
                present += 1
            continue
        found = actual(cls, name, classes)
        if found is None:
            missing += 1
            finding("missing method", f"{owner}.{name}", doc_of(row), "absent")
            continue
        present += 1
        got_kind, params, where = found
        if got_kind != kind and not (kind == "classcall" and got_kind in ("staticmethod", "classmethod")):
            finding("kind", f"{owner}.{name}", doc_of(row), f"{where}: is a {got_kind}, the document has a {kind}")
        if level == "name" or params is None:
            name_rows += 1
            continue
        compared += 1
        if level == "block":
            block_rows += 1
            diffs = compare_block(doc_params(row["sig"]), params)
        else:
            example_rows += 1
            diffs = compare_example(row["sig"], params)
        for d in diffs:
            finding("signature", f"{owner}.{name}", doc_of(row), f"{where}: {d}; code is {inspect.signature(getattr(cls, name) if name != '__init__' else cls)}")
    print(f"B: {present} documented members found, {missing} missing; {compared} signatures compared "
          f"({block_rows} from signature blocks, {example_rows} from examples, {name_rows} by name only)")

    # extra public members
    extras = 0
    for owner, cls in classes.items():
        if owner in ("MachineScale", "PrivateImage", "Login", "IAM", "Event"):
            continue
        public = set()
        for name, raw in vars(cls).items():
            if (not name.startswith("_") or name in DUNDER_PUBLIC) and (
                    callable(raw) or isinstance(raw, (property, classmethod, staticmethod))):
                public.add(name)
        if owner in holders:
            public |= {n for n in vars(holders[owner]) if not n.startswith("_")}
        for name in sorted(public - documented[owner]):
            extras += 1
            raw = inspect.getattr_static(cls, name, None)
            where = location(raw.__func__ if isinstance(raw, (classmethod, staticmethod)) else raw.fget if isinstance(raw, property) else raw)
            finding("extra public member", f"{owner}.{name}", "no row in expected.txt (no document names it)", where)
    print(f"B: extra public members of Cluster, the collections, Watch and Deployment: {extras}")

    # ---- C: absent -----------------------------------------------------------------------------------
    checked = collections.Counter()
    absent_rows = [r for r in rows if r["kind"].startswith("absent")]
    for row in absent_rows:
        owner, name = row["owner"], row["name"]
        group = row["level"]
        if row["kind"] == "absent-param":
            func = getattr(nca.aws, name)
            present_now = row["sig"].strip() in inspect.signature(func).parameters
            subject = f"{owner}.{name}({row['sig'].strip()}=)"
        elif owner == "nabedra_container_apps":
            present_now = hasattr(nca, name) or name in nca.__all__
            subject = name
        elif owner == "Cluster":
            present_now = hasattr(cluster, name) or hasattr(nca.Cluster, name)
            subject = f"cluster.{name}"
        else:
            present_now = hasattr(classes[owner], name)
            subject = f"{owner}.{name}"
        checked[group] += 1
        if present_now:
            finding("present but removed or deferred", subject, doc_of(row), "the name exists")
    print(f"C: names checked absent: {checked['named25']} of the list of 25 and {checked['extra']} further; "
          f"present: {sum(1 for f in findings if f['kind'] == 'present but removed or deferred')}")

    # ---- D: no create/update/delete on declarative resources; no expected_revision ----------------------
    declarative = ["apps", "jobs", "webhooks", "prices", "machine_scale", "certificates", "volumes", "secrets", "machines"]
    forbidden = [(c, v) for c in declarative for v in ("create", "update", "delete") if hasattr(getattr(cluster, c), v)]
    for c, v in forbidden:
        finding("create/update/delete", f"cluster.{c}.{v}", "plans/1.1.0/cluster.md: No separate `create()` or `update()` for declarative resources", "present")
    print(f"D: create, update or delete on {len(declarative)} declarative collections: {len(forbidden)}"
          f" (tokens.create issues a key, it declares nothing)")
    names_with_er, scanned = [], 0
    for owner, cls in classes.items():
        for name in list(vars(cls)) + (["__init__"] if owner in ("Cluster",) else []):
            if name.startswith("_") and name not in ("__init__",):
                continue
            raw = inspect.getattr_static(cls, name, None)
            func = raw.__func__ if isinstance(raw, (classmethod, staticmethod)) else raw
            if callable(func):
                scanned += 1
                try:
                    if "expected_revision" in inspect.signature(func).parameters:
                        names_with_er.append(f"{owner}.{name}")
                except (TypeError, ValueError):
                    pass
    for item in names_with_er:
        finding("expected_revision", item, "plans/1.2.0/cluster.md: Drop global `expected_revision`", "parameter present")
    print(f"D: signatures scanned for a parameter named expected_revision: {scanned}, found {len(names_with_er)}")

    # ---- E: audit hook ---------------------------------------------------------------------------------
    audit_rows, problems = run_audit(nca)
    for label, count, allowed, note in audit_rows:
        if count and not allowed:
            finding("socket events", label, "plans/1.1.0/cluster.md: Returned specs are detached values, not remote handles", f"{count} socket or ssl events {note}")
    for problem in problems:
        finding("audit check", "E", "the check itself", problem)

    # ---- result ------------------------------------------------------------------------------------------
    print("")
    for f in findings:
        print(f"FINDING {f['n']} [{f['kind']}] {f['subject']}\n    document: {f['doc']}\n    code:     {f['code']}")
    (out / "findings.tsv").write_text("n\tkind\tsubject\tdocument\tcode\n" + "\n".join(
        f"{f['n']}\t{f['kind']}\t{f['subject']}\t{f['doc']}\t{f['code']}" for f in findings) + "\n", encoding="utf-8")
    by_kind = collections.Counter(f["kind"] for f in findings)
    print(f"\n{'PASS' if not findings and unresolved == 0 else 'FAIL'}: {len(findings)} differences {dict(by_kind)}; "
          f"{unresolved} unresolved source lines")
    return 1 if findings or unresolved else 0


# -- E ----------------------------------------------------------------------------------------------------
def public_methods(cls):
    names = []
    for name, raw in vars(cls).items():
        if (not name.startswith("_") or name in DUNDER_PUBLIC) and (
                callable(raw) or isinstance(raw, (property, classmethod, staticmethod))):
            names.append(name)
    return sorted(names)


def run_audit(nca):
    from nabedra_container_apps import _common, status as status_mod

    print("E: audit hook, socket.* and ssl.* events; the SDK objects come from a scripted HTTPS endpoint, which is then stopped")
    web = nca.App("web", image="nginx")
    log_line = {"timestamp": 1765622400000, "app_id": "web", "pod_id": "pod-1", "stream": "stdout", "message": "hello"}
    deployment = {"id": "dep-1", "kind": "app", "resource_id": "web", "app_id": "web", "revision": 3, "action": "created",
                  "changes": [{"action": "create", "kind": "app", "resource_id": "web", "diff": {}, "requires_rollout": True}]}
    with Endpoint() as ep:
        cluster = nca.Cluster(ep.url, api_key=ep.api_key, timeout="1s")
        ep.on("POST", "/v3/deploy", ok(deployment))
        ep.on("GET", "/v3/apps/web/logs", stream([log_line, dict(log_line, message="second")], end=True))
        ep.on("GET", "/v3/events", stream([], end=False, hold=20.0))
        dep = cluster.deploy(web)
        logs = cluster.apps.logs("web")
        watch = cluster.watch()
        requests_in_phase_1 = len(ep.log)
    # the endpoint is stopped here: nothing listens on its port any more
    try:
        socket.create_connection(("127.0.0.1", int(ep.url.rsplit(":", 1)[1])), timeout=1).close()
        down = "NOT DOWN"
    except OSError as exc:
        down = f"connect refused ({type(exc).__name__})"
    print(f"E: scripted endpoint stopped after {requests_in_phase_1} requests "
          f"({', '.join(f'{r.method} {r.path}' for r in ep.log)}); a connection to its port now: {down}")
    sample = {
        "Deployment": dep, "Watch": watch, "LogStream": logs,
    }
    declarations = {
        "App": web, "Job": nca.Job("j", image="busybox"), "Autoscale": nca.Autoscale(min=1, max=3),
        "Metric": nca.Metric.cpu(target=60), "Route": nca.Route("api.example.com"), "Volume": nca.Volume("data"),
        "Webhook": nca.Webhook("hook", url="https://example.com/h", events=["app.ready"], secret=nca.Secret("whs")), "Secret": nca.Secret("tok"),
        "PrivateImage": nca.PrivateImage("registry.example.com/a:1", credentials=nca.Login(username="u", password=nca.Secret("pw"))),
        "Login": nca.Login(username="u", password=nca.Secret("pw")),
        "PriceSheet": nca.PriceSheet(rules=[nca.Price(cpu_core_hour="0.04")]), "Price": nca.Price(cpu_core_hour="0.04"),
        "MachineScale": nca.MachineScale(min=1, max=3), "IAM": nca.aws.IAM(),
    }
    spec_classes = {n: type(o) for n, o in declarations.items()}
    # result classes: every class the package exports that is built from an answer
    result_classes = {}
    for name in nca.__all__:
        obj = getattr(nca, name)
        if inspect.isclass(obj) and obj.__module__ in (status_mod.__name__, "nabedra_container_apps._deployment",
                                                       "nabedra_container_apps.events") and not issubclass(obj, BaseException):
            result_classes[name] = obj
    result_classes["LogStream"] = _common.LogStream
    per_class = {n: public_methods(c) for n, c in result_classes.items()}
    with_methods = {n: m for n, m in per_class.items() if m}
    print(f"E: {len(result_classes)} result classes (exports built from answers, plus LogStream); "
          f"{len(per_class) - len(with_methods)} have no public method; the others: "
          + "; ".join(f"{n}: {', '.join(m)}" for n, m in with_methods.items()))
    spec_methods = {n: public_methods(c) for n, c in spec_classes.items()}
    print(f"E: {len(spec_classes)} declaration classes (returned by apps.get, jobs.get and the like): "
          + "; ".join(f"{n}: {', '.join(m) or '-'}" for n, m in spec_methods.items()))

    calls = [
        ("Deployment.status", True, lambda: dep.status()),
        ("Deployment.wait_ready", True, lambda: dep.wait_ready(timeout="2s")),
        ("Watch.cursor", True, lambda: watch.cursor),
        ("Watch.__iter__", True, lambda: iter(watch)),
        ("Watch.__aiter__", True, lambda: watch.__aiter__()),
        ("Watch.__enter__", True, lambda: watch.__enter__()),
        ("Watch.__exit__", True, lambda: watch.__exit__(None, None, None)),
        ("Watch.close", True, lambda: watch.close()),
        ("Watch.__next__ (after close)", True, lambda: next(watch, None)),
        ("LogStream.__iter__", False, lambda: iter(logs)),
        ("LogStream.__next__", False, lambda: next(logs, None)),
        ("LogStream.__enter__", False, lambda: logs.__enter__()),
        ("LogStream.__exit__", False, lambda: logs.__exit__(None, None, None)),
        ("LogStream.close", False, lambda: logs.close()),
    ]
    for cname, obj in declarations.items():
        cls = type(obj)
        for m in spec_methods[cname]:
            raw = inspect.getattr_static(cls, m)
            if m == "to_dict":
                calls.append((f"{cname}.to_dict", False, lambda o=obj: o.to_dict()))
            elif m == "from_dict":
                calls.append((f"{cname}.from_dict", False, lambda c=cls, o=obj: c.from_dict(o.to_dict())))
            elif m in ("cpu", "memory"):
                calls.append((f"{cname}.{m}", False, lambda c=cls, m=m: getattr(c, m)(target=50)))
            elif m == "custom":
                calls.append((f"{cname}.custom", False, lambda c=cls: c.custom("queue", target=10)))
            elif m == "id":
                calls.append((f"{cname}.id", False, lambda o=obj: o.id))
            else:
                calls.append((f"{cname}.{m}", False, None))
    event_json = ('{"id": 1, "cursor": 1, "type": "app.ready", "timestamp": 1765622400000, "cluster_id": "c1", '
                  '"app_id": "web", "machine_id": null, "data": {}}')
    calls.append(("Event.from_env", False, lambda: (os.environ.__setitem__("NCA_EVENT", event_json), nca.Event.from_env())[1]))

    rows, uncovered, problems = [], [], []
    # the hook is alive for the SDK itself: Deployment.status under no network must record events
    for label, allowed, fn in calls:
        if fn is None:
            uncovered.append(label)
            continue
        ACTIVE[0] = True
        before = len(EVENTS)
        started = time.monotonic()
        error = ""
        returned = ""
        try:
            value = fn()
            returned = type(value).__name__
        except BaseException as exc:  # noqa: BLE001 - a call without network may raise; only events count here
            error = type(exc).__name__
        seconds = time.monotonic() - started
        ACTIVE[0] = False
        events = EVENTS[before:]
        names = collections.Counter(n for n, _ in events)
        rows.append((label, len(events), allowed, f"{dict(names)}" if names else ""))
        print(f"E:   {label:34} events {len(events):2}  {'(may)' if allowed else '     '}  returned {returned or '-':12} raised {error or '-':22} {seconds:5.2f}s")
    os.environ.pop("NCA_EVENT", None)
    allowed_total = sum(c for _, c, a, _ in rows if a)
    other_total = sum(c for _, c, a, _ in rows if not a)
    print(f"E: {len(rows)} calls under the hook with no network: Deployment and Watch {allowed_total} events; "
          f"every other result or declaration class {other_total} events; endpoint requests before it stopped: {requests_in_phase_1}"
          f"; public methods not called: {uncovered or 'none'}")
    status_events = next(c for lbl, c, _, _ in rows if lbl == "Deployment.status")
    if status_events == 0:
        problems.append("Deployment.status under no network recorded 0 events: the hook does not see the SDK's requests")
    else:
        print(f"E: hook alive: Deployment.status, a method that must send a request, recorded {status_events} events")
    if uncovered:
        problems.append("public methods not called: " + ", ".join(uncovered))
    return rows, problems


if __name__ == "__main__":
    sys.exit(main())
