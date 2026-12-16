#!/usr/bin/env python3
"""PYCOR-017, scripted part: every field of every result class answered with its own sentinel by the scripted HTTPS
endpoint (helpers/shared/endpoint.py), 10 passes (expectations.md), judged attribute by attribute by table.py/walk.py.

    python3 scripted.py [--out DIR]       $NCA_SDK_SRC selects the SDK under test (the negative control sets it)

Exit code 0 when every expectation held, 1 otherwise. Nothing here prints a key: the scripted endpoint's key is a
throwaway of a throwaway CA and is never printed.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import gzip
import inspect
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "shared"))
import endpoint as E  # noqa: E402
import table as T  # noqa: E402
import walk as W  # noqa: E402

nca = E.use_sdk()

FAILS: list[str] = []
ROWS: list[tuple] = []  # (pass, call, path, attribute, wire field, wire value, expected, actual, ok)
STATS = {"calls": 0, "attributes": 0, "mismatches": 0, "refused": 0, "expected_refusals": 0}
RESULT_MODULES = {"nabedra_container_apps.status", "nabedra_container_apps.events", "nabedra_container_apps._deployment"}


def say(text: str) -> None:
    print(text, flush=True)


def fail(text: str) -> None:
    FAILS.append(text)
    say(f"FAIL {text}")


def expect(cond: bool, text: str) -> bool:
    if cond:
        say(f"ok   {text}")
    else:
        fail(text)
    return bool(cond)


# -- introspection -------------------------------------------------------------------------------
def introspect() -> dict[str, list[str]]:
    import importlib
    found: dict[str, type] = {}
    pools = [("nabedra_container_apps", nca.__all__)]
    for module in sorted(RESULT_MODULES):
        mod = importlib.import_module(module)
        pools.append((module, getattr(mod, "__all__", [])))
    for modname, names in pools:
        mod = importlib.import_module(modname)
        for name in names:
            obj = getattr(mod, name, None)
            if inspect.isclass(obj) and dataclasses.is_dataclass(obj) and obj.__module__ in RESULT_MODULES:
                found[name] = obj
    attrs: dict[str, list[str]] = {}
    for name, cls in sorted(found.items()):
        names = [f.name for f in dataclasses.fields(cls) if not f.name.startswith("_")]
        for member, value in inspect.getmembers_static(cls):
            if member.startswith("_") or member in names:
                continue
            if isinstance(value, (property, int, str, float, bool, tuple)) and not callable(value):
                names.append(member)
        attrs[name] = sorted(names)
    return attrs


def check_introspection() -> None:
    attrs = introspect()
    say(f"result classes found by introspection ({len(attrs)}): {', '.join(attrs)}")
    expect(set(attrs) == set(T.CLASSES), f"every result class has a table and every table has a class (classes without a table: {sorted(set(attrs) - set(T.CLASSES))}; tables without a class: {sorted(set(T.CLASSES) - set(attrs))})")
    total = 0
    for name, names in attrs.items():
        if name not in T.CLASSES:
            continue
        rows = sorted(r[0] for r in T.CLASSES[name])
        total += len(names)
        expect(names == rows, f"{name}: public attributes {names} equal the rows of the table (attributes without a row: {sorted(set(names) - set(rows))}; rows without an attribute: {sorted(set(rows) - set(names))})")
    say(f"{total} public attributes in {len(attrs)} classes, every one with a row")


# -- the calls -------------------------------------------------------------------------------------
def items(ws):
    return E.ok({"items": ws, "next_page_token": None})


class Pass:
    def __init__(self, ep, pid: str):
        self.ep, self.pid = ep, pid
        b = T.Builder(pid)
        self.w: dict[str, list[dict]] = {}
        for cls in T.CLASSES:
            self.w[cls] = [b.wire(cls, f"{cls}.0"), b.wire(cls, f"{cls}.1")]
        self.cluster = nca.Cluster(ep.url, api_key=ep.api_key)

    def one(self, cls):
        return self.w[cls][0]

    def calls(self):
        """(name, class, shape, setup(ep), invoke(cluster)) of every call that returns a result object."""
        ep, w = self.ep, self.w
        o = self.one
        mid = o("Machine")["id"]
        vid = o("VolumeStatus")["volume_id"]
        rid = o("JobRun")["id"]
        did = o("Deployment")["id"]
        cid = "0123456789ab"  # the path argument is validated as 12 lowercase hex characters; the answer carries the sentinel
        app = nca.App("a", image="nginx")
        refuse_in_null = self.pid in ("N", "X")

        def deploy_answer(request):
            return E.ok(o("Preview") if request.json().get("dry_run") else o("Deployment"))

        def watch(c):
            watcher = c.watch()
            try:
                return next(watcher)
            finally:
                watcher.close()

        def from_env(_c):
            os.environ["NCA_EVENT"] = json.dumps(o("Event"))
            try:
                return nca.Event.from_env()
            finally:
                del os.environ["NCA_EVENT"]

        S = [
            ("cluster.status()", "ClusterStatus", "one", [("GET", "/v3/cluster/status", E.ok(o("ClusterStatus")))], lambda c: c.status()),
            ("cluster.resources()", "ClusterResources", "one", [("GET", "/v3/cluster/resources", E.ok(o("ClusterResources")))], lambda c: c.resources()),
            ("cluster.metrics()", "Metrics", "one", [("GET", "/v3/cluster/metrics", E.ok(o("Metrics")))], lambda c: c.metrics()),
            ("apps.metrics('a')", "Metrics", "one", [("GET", "/v3/apps/a/metrics", E.ok(o("Metrics")))], lambda c: c.apps.metrics("a")),
            ("machines.metrics(id)", "Metrics", "one", [("GET", f"/v3/machines/{mid}/metrics", E.ok(o("Metrics")))], lambda c: c.machines.metrics(mid)),
            ("apps.logs('a')", "Log", "list", [("GET", "/v3/apps/a/logs", E.stream(w["Log"]))], lambda c: list(c.apps.logs("a"))),
            ("webhooks.test('w')", "CheckResult", "one", [("POST", "/v3/webhooks/w:test", E.ok(o("CheckResult")))], lambda c: c.webhooks.test("w")),
            ("apps.status('a')", "AppStatus", "one", [("GET", "/v3/apps/a/status", E.ok(o("AppStatus")))], lambda c: c.apps.status("a")),
            ("apps.sources('a')", "Source", "list", [("GET", "/v3/apps/a/sources", items(w["Source"]))], lambda c: c.apps.sources("a")),
            ("apps.pods('a')", "Pod", "list", [("GET", "/v3/apps/a/pods", items(w["Pod"]))], lambda c: c.apps.pods("a")),
            ("machines.pods(id)", "Pod", "list", [("GET", f"/v3/machines/{mid}/pods", items(w["Pod"]))], lambda c: c.machines.pods(mid)),
            ("machines.list()", "Machine", "list", [("GET", "/v3/machines", items(w["Machine"]))], lambda c: c.machines.list()),
            ("machines.get(id)", "Machine", "one", [("GET", f"/v3/machines/{mid}", E.ok(o("Machine")))], lambda c: c.machines.get(mid)),
            ("volumes.list()", "VolumeStatus", "list", [("GET", "/v3/volumes", items(w["VolumeStatus"]))], lambda c: c.volumes.list()),
            ("volumes.get(id)", "VolumeStatus", "one", [("GET", f"/v3/volumes/{vid}", E.ok(o("VolumeStatus")))], lambda c: c.volumes.get(vid)),
            ("jobs.runs.list()", "JobRun", "list", [("GET", "/v3/runs", items(w["JobRun"]))], lambda c: c.jobs.runs.list()),
            ("jobs.runs.get(id)", "JobRun", "one", [("GET", f"/v3/runs/{rid}", E.ok(o("JobRun")))], lambda c: c.jobs.runs.get(rid)),
            ("jobs.run('j')", "JobRun", "one", [("POST", "/v3/jobs/j/runs", E.ok(o("JobRun"), status=201))], lambda c: c.jobs.run("j")),
            ("webhooks.deliveries('w')", "Delivery", "list", [("GET", "/v3/webhooks/w/deliveries", items(w["Delivery"]))], lambda c: c.webhooks.deliveries("w")),
            ("secrets.list()", "SecretInfo", "list", [("GET", "/v3/secrets", items(w["SecretInfo"]))], lambda c: c.secrets.list()),
            ("secrets.get('s')", "SecretInfo", "one", [("GET", "/v3/secrets/s", E.ok(o("SecretInfo")))], lambda c: c.secrets.get("s")),
            ("secrets.set('s', value)", "SecretInfo", "one", [("PUT", "/v3/secrets/s", E.ok(o("SecretInfo")))], lambda c: c.secrets.set("s", "value")),
            ("machine_scale.get()", "MachineScaleStatus", "one", [("GET", "/v3/machine-scale", E.ok(o("MachineScaleStatus")))], lambda c: c.machine_scale.get()),
            ("certificates.list()", "Certificate", "list", [("GET", "/v3/certificates", items(w["Certificate"]))], lambda c: c.certificates.list()),
            ("certificates.get(id)", "Certificate", "one", [("GET", f"/v3/certificates/{cid}", E.ok(o("Certificate")))], lambda c: c.certificates.get(cid)),
            ("certificates.add(bytes)", "Certificate", "one", [("POST", "/v3/certificates", E.ok(o("Certificate"), status=201))], lambda c: c.certificates.add(b"x")),
            ("tokens.list()", "Token", "list", [("GET", "/v3/tokens", items(w["Token"]))], lambda c: c.tokens.list()),
            ("tokens.create(scope='read')", "Token", "one", [("POST", "/v3/tokens", E.ok(o("Token"), status=201)), ("POST", "/v3/tokens/*", E.ok({}))],
             lambda c: c.tokens.create(scope="read"), refuse_in_null),
            ("machines.invite()", "Token", "one", [("POST", "/v3/machines:invite", E.ok(o("Token"), status=201)), ("POST", "/v3/tokens/*", E.ok({}))],
             lambda c: c.machines.invite(), refuse_in_null),
            ("usage.query(...)", "UsageRow", "list", [("GET", "/v3/usage", items(w["UsageRow"]))], lambda c: c.usage.query(dt.date(2026, 1, 1), dt.date(2026, 1, 2))),
            ("usage.costs(...)", "CostRow", "list", [("POST", "/v3/usage:costs", items(w["CostRow"]))], lambda c: c.usage.costs(dt.date(2026, 1, 1), dt.date(2026, 1, 2))),
            ("apps.history('a')", "Revision", "list", [("GET", "/v3/apps/a/history", items(w["Revision"]))], lambda c: c.apps.history("a")),
            ("apps.remove('a')", "Change", "list", [("DELETE", "/v3/apps/a", E.ok({"changes": w["Change"]}))], lambda c: c.apps.remove("a")),
            ("cluster.deploy(App)", "Deployment", "one", [("POST", "/v3/deploy", deploy_answer)], lambda c: c.deploy(app)),
            ("cluster.deploy(App, dry_run=True)", "Preview", "one", [("POST", "/v3/deploy", deploy_answer)], lambda c: c.deploy(app, dry_run=True)),
            ("deployment.status()", "DeploymentStatus", "one", [("POST", "/v3/deploy", deploy_answer), ("GET", f"/v3/deployments/{did}", E.ok(o("DeploymentStatus")))],
             lambda c: c.deploy(app).status()),
            ("cluster.watch() first event", "Event", "one", [("GET", "/v3/events", E.stream([o("Event")], end=False, hold=3.0))], watch),
            ("Event.from_env()", "Event", "one", [], from_env),
        ]
        return S


def run_pass(ep, pid: str) -> None:
    ep.clear()
    p = Pass(ep, pid)
    say(f"== pass {pid}: {T.Builder.DOC[pid]} ==")
    for spec in p.calls():
        name, cls, shape, routes, invoke = spec[:5]
        refusal_expected = len(spec) > 5 and spec[5]
        ep.clear()
        for method, path, answer in routes:
            ep.on(method, path, answer)
        STATS["calls"] += 1
        try:
            result = invoke(p.cluster)
        except Exception as exc:  # noqa: BLE001 - what the SDK raised is what is observed
            if refusal_expected:
                good = type(exc) is nca.TransportError and getattr(exc, "code", None) == "invalid_response"
                expect(good, f"[{pid}] {name}: no value in the issuance answer is refused with TransportError invalid_response ({type(exc).__name__}: {str(exc)[:100]})")
                STATS["expected_refusals"] += 1
            else:
                STATS["refused"] += 1
                fail(f"[{pid}] {name}: SDK refused the {cls} sentinels: {type(exc).__name__}: {str(exc)[:200]}")
            continue
        if refusal_expected:
            fail(f"[{pid}] {name}: an issuance answer without a value was accepted and returned {type(result).__name__}")
            continue
        rows: list = []
        extra: list = []
        if shape == "list":
            wires = p.w[cls]
            if not isinstance(result, list) or len(result) != len(wires):
                fail(f"[{pid}] {name}: expected a list of {len(wires)} {cls}, got {W.short(result)}")
                continue
            bad = sum(W.compare(cls, obj, wire, f"{cls}[{i}]", rows, extra) for i, (obj, wire) in enumerate(zip(result, wires)))
        else:
            bad = W.compare(cls, result, p.one(cls), cls, rows, extra)
            if type(result).__name__ != cls:
                bad += 1
                rows.append((cls, "<type>", "", "", cls, type(result).__name__, False))
        STATS["attributes"] += len(rows)
        STATS["mismatches"] += bad
        for r in rows:
            ROWS.append((pid, name, *r[:6], "ok" if r[6] else "DIFF"))
            if not r[6]:
                say(f"     DIFF {r[0]} wire {r[2]!r}={r[3]}: expected {r[4]}, got {r[5]}")
        if extra:
            for path, field in extra:
                ROWS.append((pid, name, path, "<wire field without a row>", field, "", "", "", "EXTRA"))
        expect(bad == 0, f"[{pid}] {name}: {len(rows)} attributes of {cls} carry the wire values ({bad} differ)")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=None)
    args = parser.parse_args()
    say(f"python {sys.version.split()[0]}; SDK {nca.__version__} from {os.path.dirname(nca.__file__)}")
    check_introspection()
    with E.Endpoint(names=["cluster.example.com"]) as ep:
        for pid in T.Builder.PASSES:
            run_pass(ep, pid)
    say(f"calls {STATS['calls']}; attributes compared {STATS['attributes']}; differing {STATS['mismatches']}; refused {STATS['refused']}; expected refusals {STATS['expected_refusals']}")
    if args.out:
        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        with gzip.open(out / "scripted-attributes.tsv.gz", "wt", encoding="utf-8") as handle:
            handle.write("pass\tcall\tpath\tattribute\twire_field\twire_value\texpected\tactual\tresult\n")
            for row in ROWS:
                handle.write("\t".join(str(c).replace("\t", " ").replace("\n", " ") for c in row) + "\n")
    say(f"{'PASS' if not FAILS else 'FAIL'}: {len(FAILS)} failing expectations")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
