#!/usr/bin/env python3
"""Compare the fixed PYV-004 corpus with an isolated, authenticated v3 cluster."""

from __future__ import annotations

import argparse
import base64
import copy
import datetime
import hashlib
import http.client
import json
import ssl
import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

import nabedra_container_apps as nca

from pyv004_corpus import MIB, PREFIX, SECRET, cases, materialize, shuffled_batch


def emit(event, **details):
    print(json.dumps({"event": event, **details}, sort_keys=True), flush=True)


def encoded(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()


class Fixture:
    def __init__(self, args):
        self.args = args
        self.key = args.key_file.read_text().strip()
        token_data = self.key.split(".")[1]
        metadata = json.loads(base64.urlsafe_b64decode(token_data + "=" * (-len(token_data) % 4)))
        ca = metadata["ca_certificate"]
        ca = ca if ca.startswith("-----BEGIN") else base64.b64decode(ca)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_verify_locations(cadata=ca)
        endpoint = urlsplit(args.endpoint)
        self.connection = http.client.HTTPSConnection(endpoint.hostname, endpoint.port, context=context, timeout=30)
        self.cluster = nca.Cluster(args.endpoint, api_key=self.key)

    def raw(self, method, path, body=None):
        self.connection.request(method, "/v3" + path, body=body, headers={
            "Authorization": "Bearer " + self.key, "Content-Type": "application/json",
        })
        response = self.connection.getresponse()
        data = response.read()
        return response.status, json.loads(data) if data else None

    def get(self, path, *, missing=False):
        status, data = self.raw("GET", path)
        if status == 404 and missing:
            return None
        if status != 200:
            raise RuntimeError(f"GET {path}: {status}; {data}")
        return data

    def cli(self, *args, data=None):
        command = ["docker", "exec", "-i", self.args.cli_container, self.args.cli_bin, "--json", *args]
        process = subprocess.run(command, input=data, capture_output=True, timeout=90, check=False)
        if process.returncode:
            raise RuntimeError(f"{' '.join(args)}: {process.stderr.decode().strip()}")
        return json.loads(process.stdout) if process.stdout else None

    def snapshot(self):
        specs = {}
        generations = {}
        for collection in ("apps", "jobs", "webhooks"):
            listing = self.get("/" + collection)
            for entry in listing["items"]:
                name = entry["id"]
                if name.startswith(PREFIX + "-"):
                    path = f"/{collection}/{name}"
                    specs[path] = self.get(path)
                    if collection == "apps":
                        generations[name] = self.get(path + "/status")["generation"]
        specs["/prices"] = self.get("/prices", missing=True)
        return {"revision": self.get("/cluster/status")["revision"], "specs": specs, "generations": generations}


def local_result(decode, document, audits):
    start = len(audits)
    try:
        decode(document)
    except nca.ValidationError as error:
        path = error.path
        rejected = True
    else:
        path = None
        rejected = False
    return {"rejected": rejected, "path": path, "network_events": len(audits) - start}


def reject_non_json(token):
    raise ValueError(f"{token} is not a JSON token")


def invalid_case(fixture, label, document, expected, before, audits, cleanup):
    local = local_result(nca.Cluster.resources_from_dict, document, audits)
    body = encoded(document)
    try:
        json.loads(body, parse_constant=reject_non_json)
    except ValueError:
        json_valid = False
    else:
        json_valid = True
    status, data = fixture.raw("POST", "/deploy", body)
    error = data.get("error", {}) if isinstance(data, dict) else {}
    after = fixture.snapshot()
    if 200 <= status < 300:
        for entry in document["resources"]:
            cleanup.add((entry["kind"], entry["spec"].get("id")))
    checks = {
        "local_rejection": local["rejected"],
        "local_path": local["path"] == expected,
        "zero_network": local["network_events"] == 0,
        "daemon_rejection": status == 400 and error.get("code") == "invalid",
        "daemon_path": error.get("path") == expected if json_valid else None,
        "unchanged": after == before,
    }
    emit("invalid", case=label, expected=expected, local=local,
         daemon={"status": status, "code": error.get("code"), "path": error.get("path")},
         checks=checks, revision_before=before["revision"], revision_after=after["revision"])
    return all(value is not False for value in checks.values()), after


def verify_invalid(fixture, corpus, audits, cleanup):
    initial = before = fixture.snapshot()
    emit("snapshot", name="invalid-start", **before)
    checks = []
    for label, item in corpus["invalid"].items():
        ok, before = invalid_case(fixture, label, item["document"], item["path"], before, audits, cleanup)
        checks.append(ok)
    batch = corpus["batch"]
    for index, document in enumerate(shuffled_batch(batch["document"], corpus["permutation_seed"]), start=1):
        ok, before = invalid_case(fixture, f"batch-permutation-{index}", document, batch["first"], before, audits, cleanup)
        checks.append(ok)
    repaired = copy.deepcopy(batch["document"])
    repaired["resources"][0]["spec"]["reserved_cpu"] = 0.001
    ok, before = invalid_case(fixture, "batch-first-fixed", repaired, batch["next"], before, audits, cleanup)
    checks.append(ok)
    start = len(audits)
    try:
        nca.App(PREFIX + "-keyword", image=fixture.args.image, cpu=0.25)
    except (TypeError, nca.ValidationError):
        keyword_ok = len(audits) == start
    else:
        keyword_ok = False
    emit("unknown-keyword", ok=keyword_ok, network_events=len(audits) - start)
    emit("snapshot", name="invalid-end", **before)
    emit("invalid-summary", passed=sum(checks), total=len(checks), unchanged=before == initial)
    return all(checks) and keyword_ok and before == initial


DECLARATIONS = {"app": nca.App, "job": nca.Job, "webhook": nca.Webhook, "prices": nca.PriceSheet}
COLLECTIONS = {"app": "apps", "job": "jobs", "webhook": "webhooks", "prices": "prices"}


def canonical(kind, value):
    """Normalize documented semantic equivalents, retaining all declaration fields."""
    data = copy.deepcopy(value)
    for metadata in ("version", "paused", "incarnation"):
        data.pop(metadata, None)
    for cap, reserved in (("max_cpu", "reserved_cpu"), ("max_memory", "reserved_memory")):
        if reserved in data and data.get(cap) is None:
            data[cap] = data[reserved]
    for key in ("connects_to", "events", "on"):
        if key in data:
            data[key] = sorted(data[key])
    if "routes" in data:
        data["routes"].sort(key=lambda route: (route["domain"], route["path"]))
    if kind == "prices":
        for rule in data["rules"]:
            for key in ("cpu_core_hour", "memory_gib_hour", "disk_gib_month"):
                rule[key] = format(Decimal(rule[key]).normalize(), "f")
    return data


def replace_collections(data):
    """Poison both top-level and nested mutable values after construction."""
    for value in list(data.values()):
        if isinstance(value, list):
            for item in value:
                if isinstance(item, dict):
                    replace_collections(item)
            value.append("detached-fixture-mutation")
        elif isinstance(value, dict):
            replace_collections(value)
            value["detached-fixture-mutation"] = True
    data["detached-fixture-mutation"] = True


def verify_valid_case(fixture, name, document, cleanup):
    entry, = document["resources"]
    kind, original = entry["kind"], entry["spec"]
    source = copy.deepcopy(original)
    constructor = DECLARATIONS[kind]
    declaration, = nca.Cluster.resources_from_dict(document)
    decoded = constructor.from_dict(source)
    written = decoded.to_dict()
    replace_collections(source)
    replace_collections(decoded.to_dict())
    checks = {
        "detached": decoded.to_dict() == written and original != source,
        "decoder_agreement": declaration.to_dict() == written,
        "roundtrip": constructor.from_dict(json.loads(encoded(written))).to_dict() == written,
    }
    if kind in ("app", "job"):
        checks["flat_units"] = (
            all(key in written for key in ("reserved_cpu", "reserved_memory", "max_cpu", "max_memory"))
            and all(key not in written for key in ("cpu", "memory", "pod_spec"))
            and type(written["reserved_memory"]) is int and type(written["stop_timeout"]) is int
        )
    identity = original.get("id")
    path = "/" + COLLECTIONS[kind] + (f"/{identity}" if identity else "")
    cli_preview = fixture.cli("deploy", "--dry-run", "-f", "/dev/stdin", data=encoded(document))
    checks["cli_preview"] = bool(cli_preview.get("review_token"))
    cleanup.add((kind, identity))
    deployment = fixture.cluster.deploy(declaration)
    checks["sdk_commit"] = deployment.action in ("created", "updated")
    cli_repeat = fixture.cli("deploy", "-f", "/dev/stdin", data=encoded(document))
    checks["cli_no_op"] = cli_repeat["revision"] == deployment.revision and not cli_repeat["changes"]
    raw = fixture.get(path)
    collection = getattr(fixture.cluster, COLLECTIONS[kind])
    sdk_fetch = (collection.get(identity) if identity else collection.get()).to_dict()
    expected = canonical(kind, written)
    normalized_raw = canonical(kind, raw)
    checks["daemon_readback"] = normalized_raw == expected
    checks["sdk_readback"] = canonical(kind, sdk_fetch) == expected
    cli_readback = fixture.cli(kind, "get", *([identity] if identity else []))
    checks["cli_readback"] = canonical(kind, cli_readback) == expected
    emit("valid", case=name, checks=checks, normalized=expected, daemon=normalized_raw,
         sdk_raw=written, sdk_readback=sdk_fetch, cli_raw=cli_readback, revision=deployment.revision)
    return all(checks.values())


def no_op_equivalents(fixture, cleanup):
    identity = PREFIX + "-equiv"
    expected = None
    first_status = None
    ok = True
    cleanup.add(("app", identity))
    variants = [
        {"reserved_memory": "6Mi", "stop_timeout": "1251ms"},
        {"reserved_memory": 6 * MIB, "stop_timeout": 1.251, "max_cpu": None, "max_memory": None},
        {"reserved_memory": "6144Ki", "stop_timeout": datetime.timedelta(milliseconds=1251),
         "max_cpu": 0.001, "max_memory": 6 * MIB},
    ]
    for index, variant in enumerate(variants):
        app = nca.App(identity, image=fixture.args.image, port=None, scale=0, reserved_cpu=0.001, **variant)
        document = app.to_dict()
        deployment = fixture.cluster.deploy(app)
        revision = fixture.get("/cluster/status")["revision"]
        generation = fixture.get(f"/apps/{identity}/status")["generation"]
        actual = canonical("app", document)
        if index == 0:
            first_status = revision, generation
            expected = actual
        same = first_status == (revision, generation) and actual == expected
        same = same and document["stop_timeout"] == 1251 and document["reserved_memory"] == 6 * MIB
        if index:
            same = same and deployment.action == "unchanged" and not deployment.changes
        emit("equivalence", variant=index, unchanged=same, action=deployment.action,
             revision=revision, generation=generation, normalized=actual)
        ok = ok and same
    omitted = nca.App(identity, image=fixture.args.image, port=None, scale=0, reserved_cpu=0.001,
                      reserved_memory="6Mi", stop_timeout="1251ms").to_dict()
    omitted.pop("max_cpu")
    omitted.pop("max_memory")
    status, readback = fixture.raw("POST", "/deploy", encoded({"resources": [{"kind": "app", "spec": omitted}]}))
    revision = fixture.get("/cluster/status")["revision"]
    generation = fixture.get(f"/apps/{identity}/status")["generation"]
    same = status == 200 and not readback["changes"] and first_status == (revision, generation)
    emit("equivalence", variant="omitted-on-wire", unchanged=same, status=status,
         revision=revision, generation=generation, normalized=canonical("app", omitted))
    ok = ok and same
    return ok


def verify_controls(corpus, audits):
    old_decode = nca.App._read
    legacy = corpus["invalid"]["legacy-cpu"]
    batch = corpus["batch"]

    def accept_legacy(cls, fields, path):
        if "cpu" in fields:
            fields = fields.copy()
            fields["reserved_cpu"] = fields.pop("cpu")
        return old_decode(fields, path)

    def report_unknown_first(cls, fields, path):
        if "z_unknown" in fields:
            raise nca.ValidationError("unknown field", path=f"{path}.z_unknown")
        return old_decode(fields, path)

    controls = []
    for name, substitute, document, expected in (
        ("legacy-cpu-accepted", accept_legacy, legacy["document"], legacy["path"]),
        ("changed-error-order", report_unknown_first, batch["document"], batch["first"]),
    ):
        with patch.object(nca.App, "_read", classmethod(substitute)):
            actual = local_result(nca.Cluster.resources_from_dict, document, audits)
        detected = not actual["rejected"] or actual["path"] != expected
        emit("negative-control", name=name, detected=detected, expected=expected, actual=actual)
        controls.append(detected and actual["network_events"] == 0)
    return all(controls)


def verify_valid(fixture, corpus, cleanup):
    results = []
    for name, document in corpus["valid"].items():
        try:
            ok = verify_valid_case(fixture, name, document, cleanup)
        except (nca.ContainerAppsError, RuntimeError) as error:
            details = {"type": type(error).__name__, "message": str(error)}
            emit("valid-case-error", case=name, error=details)
            ok = False
        results.append(ok)
    emit("valid-summary", passed=sum(results), total=len(results))
    return all(results)


def verify_typed_detachment(image):
    env = {"PLAIN": "alpha", "REFERENCE": nca.Secret(SECRET)}
    files = {"/fixture/alpha": "alpha"}
    argv = ["sh", "-c", "sleep 300"]
    routes = [nca.Route("typed.pyv004.test", https="internal")]
    volumes = {"/fixture/cache": nca.Volume("cache")}
    args = {"image": image, "env": env, "files": files, "command": argv}
    app = nca.App(PREFIX + "-typed", routes=routes, volumes=volumes, **args)
    job = nca.Job(PREFIX + "-typed", **args)
    before = [resource.to_dict() for resource in (app, job)]
    for collection in (env, files, argv, routes, volumes):
        collection.clear()
    for resource in (app, job):
        replace_collections(resource.to_dict())
    ok = [resource.to_dict() for resource in (app, job)] == before
    emit("typed-detachment", detached=ok, normalized=before)
    return ok


def verify_admission(fixture, cleanup):
    identity = PREFIX + "-missing-target-probe"
    document = {"resources": [{"kind": "app", "spec": {
        "id": identity, "image": fixture.args.image, "scale": 0, "port": None,
        "connects_to": [PREFIX + "-missing-target"],
    }}]}
    nca.Cluster.resources_from_dict(document)
    before = fixture.snapshot()
    status, data = fixture.raw("POST", "/deploy", encoded(document))
    after = fixture.snapshot()
    if status == 200:
        cleanup.add(("app", identity))
    error = data.get("error", {})
    ok = status == 400 and error.get("code") == "invalid" and before == after
    emit("state-dependent-admission", rejected=ok, status=status, code=error.get("code"),
         path=error.get("path"), revision_before=before["revision"], revision_after=after["revision"])
    return ok


def remove_cases(fixture, cleanup):
    removed = []
    for kind, name in sorted(cleanup, key=lambda item: (item[0], item[1] or ""), reverse=True):
        path = "/" + COLLECTIONS[kind] + (f"/{name}" if name else "")
        statuses = []
        for _ in range(3):
            status, response = fixture.raw("DELETE", path + ("?disconnect=true" if kind == "app" else ""))
            statuses.append(status)
            if status not in (503, 504) or fixture.get(path, missing=True) is None:
                break
        removed.append({"path": path, "statuses": statuses,
                        "removed": status in (200, 204, 404) or fixture.get(path, missing=True) is None})
        if not removed[-1]["removed"]:
            emit("cleanup-error", path=path, status=status, response=response)
    after = fixture.snapshot()
    clean = after["specs"] == {"/prices": None} and not after["generations"]
    emit("cleanup", resources=removed, clean=clean, **after)
    return all(item["removed"] for item in removed) and clean


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--phase", choices=("freeze", "invalid", "valid", "all"), default="all")
    parser.add_argument("--image", required=True, help="Local fixture registry image reference")
    parser.add_argument("--endpoint", default="https://172.31.238.11:7400")
    parser.add_argument("--key-file", type=Path, default=Path("/tmp/nca-v3check/api_key"))
    parser.add_argument("--cli-container", default="nca-v3check-m1")
    parser.add_argument("--cli-bin", default="nca")
    args = parser.parse_args()
    corpus = materialize(cases(), args.image)
    assert len(corpus["valid"]) == 20
    assert len(corpus["invalid"]) == 40
    emit("corpus", sha256=hashlib.sha256(encoded(corpus)).hexdigest(), valid=20,
         invalid=40, permutation_seed=corpus["permutation_seed"], image=args.image)
    if args.phase == "freeze":
        return 0
    audits = []

    def audit(event, _):
        if event in ("socket.connect", "socket.getaddrinfo", "socket.gethostbyname",
                     "socket.gethostbyname_ex", "socket.gethostbyaddr", "socket.getnameinfo"):
            audits.append(event)

    sys.addaudithook(audit)
    fixture = Fixture(args)
    cleanup = set()
    checks = []
    initial = fixture.snapshot()
    if initial["generations"] or any(path != "/prices" for path in initial["specs"]) or initial["specs"]["/prices"]:
        raise RuntimeError("The fixed fixture names and cluster price sheet must be unoccupied")
    secret_added = False
    try:
        if args.phase in ("valid", "all"):
            fixture.cli("secret", "set", SECRET, "--value-stdin", data=b"pyv004-fixture-only\n")
            secret_added = True
            checks.append(verify_valid(fixture, corpus, cleanup))
            checks.append(no_op_equivalents(fixture, cleanup))
            checks.append(verify_typed_detachment(args.image))
            checks.append(verify_admission(fixture, cleanup))
        if args.phase in ("invalid", "all"):
            checks.append(verify_invalid(fixture, corpus, audits, cleanup))
            checks.append(verify_controls(corpus, audits))
    finally:
        checks.append(remove_cases(fixture, cleanup))
        if secret_added:
            fixture.cli("secret", "remove", SECRET)
        fixture.connection.close()
        fixture.cluster.close()
    return int(not all(checks))


if __name__ == "__main__":
    raise SystemExit(main())
