#!/usr/bin/env python3
"""VLBL-001: compare app declarations through three independent list interfaces."""

import argparse
import http.client
from importlib import metadata
import json
from pathlib import Path
import subprocess
from urllib.parse import urlencode

from nabedra_container_apps import App, Cluster
from nabedra_container_apps._key import ApiKey


GROUP = {"account": "acme", "project": "store", "app": "web", "environment": "prod"}
LONG = "界" * 255
QUOTED = 'a"b\\c=d e'
DECLARED = {
    "a": {**GROUP, "unicode.value": LONG, "punctuation_value": QUOTED, "empty-value": ""},
    "b": {**GROUP, "unicode.value": LONG[:-1] + "海", "punctuation_value": QUOTED + "!"},
    "c": {**GROUP, "account": "other"},
    "d": {**GROUP, "project": "other"},
    "e": {**GROUP, "app": "other"},
    "f": {**GROUP, "environment": "prod2"},
    "g": {key: value for key, value in GROUP.items() if key != "environment"},
    "h": {},
}
CASES = [
    ("omitted", None),
    ("empty-map", {}),
    ("account", {"account": "acme"}),
    ("all-four", GROUP),
    ("prod2", {"environment": "prod2"}),
    ("missing-environment", {"account": "acme", "project": "store", "environment": "missing"}),
    ("case-mismatch", {"account": "ACME"}),
    ("long-unicode", {"unicode.value": LONG}),
    ("unicode-prefix", {"unicode.value": LONG[:-1]}),
    ("quoted-backslashed", {"punctuation_value": QUOTED}),
    ("altered-value", {"punctuation_value": QUOTED + "?"}),
    ("empty-value", {"empty-value": ""}),
]


def emit(event, **details):
    print(json.dumps({"event": event, **details}, ensure_ascii=False, sort_keys=True), flush=True)


def expected(labels):
    return {app: full_labels for app, full_labels in DECLARED.items()
            if all(full_labels.get(key) == value for key, value in (labels or {}).items())}


def compare(rows, expected_maps):
    ids = [row["id"] for row in rows]
    actual = {row["id"]: row["labels"] for row in rows}
    result = {
        "expected_ids": sorted(expected_maps),
        "observed_ids": sorted(ids),
        "duplicate_count": len(ids) - len(set(ids)),
        "full_label_maps": actual,
        "label_maps_equal": actual == expected_maps,
    }
    result["pass"] = result["duplicate_count"] == 0 and result["label_maps_equal"]
    return result


def sdk_rows(apps):
    return [{"id": app.id, "labels": dict(app.labels)} for app in apps]


def sdk_list(cluster, labels):
    return sdk_rows(cluster.apps.list() if labels is None else cluster.apps.list(labels=labels))


def http_list(host, key, labels):
    query = [("label", f"{name}={value}") for name, value in (labels or {}).items()]
    rows = []
    tokens = set()
    token = None
    while True:
        parameters = query + ([("page_token", token)] if token else [])
        path = "/v3/apps" + ("?" + urlencode(parameters) if parameters else "")
        connection = http.client.HTTPSConnection(host, 7400, timeout=30, context=key.tls_context())
        try:
            connection.request("GET", path, headers={
                "Authorization": "Bearer " + key.bearer(), "X-NCA-API-Version": "3",
            })
            response = connection.getresponse()
            body = json.loads(response.read())
            if response.status != 200:
                raise RuntimeError(f"HTTP {response.status}: {body}")
        finally:
            connection.close()
        rows.extend(body["items"])
        token = body["next_page_token"]
        if token is None:
            return rows
        if token in tokens:
            raise RuntimeError("repeated page token")
        tokens.add(token)


def cli_list(machine, labels):
    args = ["docker", "exec", machine, "nca", "--json", "apps"]
    for key, value in (labels or {}).items():
        args.extend(["--label", f"{key}={value}"])
    result = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", timeout=60)
    if result.returncode:
        raise RuntimeError(f"CLI exit {result.returncode}: {result.stderr}")
    body = json.loads(result.stdout)
    if body["next_page_token"] is not None:
        raise RuntimeError("CLI list did not gather every page")
    return body["items"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True)
    parser.add_argument("--machine", required=True)
    parser.add_argument("--key-file", type=Path, required=True)
    parser.add_argument("--image", required=True)
    args = parser.parse_args()
    raw_key = args.key_file.read_text().strip()
    key = ApiKey.parse(raw_key)

    def safe_error(error):
        return str(error).replace(raw_key, "<admin key>").replace(key.bearer(), "<bearer>")

    emit("fixture", sdk_version=metadata.version("nabedra-container-apps"), host=args.host,
         machine=args.machine, image=args.image, declarations=DECLARED,
         unicode_characters=len(LONG), unicode_bytes=len(LONG.encode("utf-8")))
    failures = 0
    completed = 0
    controls = 0
    with Cluster(f"https://{args.host}:7400", api_key=raw_key) as cluster:
        apps = [App(name, image=args.image, command=["sleep", "3600"], scale=0, labels=labels)
                for name, labels in DECLARED.items()]
        try:
            receipt = cluster.deploy(*apps)
            emit("deploy", id=receipt.id, action=receipt.action, declarations=len(apps), scale=0)
        except Exception as error:
            emit("deploy", failure=safe_error(error))
            return 1

        try:
            retrieved = [cluster.apps.get(name) for name in DECLARED]
            comparison = compare(sdk_rows(retrieved), DECLARED)
            comparison["scale_zero"] = all(app.scale == 0 for app in retrieved)
            comparison["pass"] &= comparison["scale_zero"]
            emit("retrieve", **comparison)
            failures += not comparison["pass"]
        except Exception as error:
            emit("retrieve", failure=safe_error(error))
            failures += 1

        any_pair = {name: full_labels for name, full_labels in DECLARED.items()
                    if any(full_labels.get(k) == v for k, v in GROUP.items())}
        methods = {
            "SDK": lambda labels: sdk_list(cluster, labels),
            "HTTP": lambda labels: http_list(args.host, key, labels),
            "CLI": lambda labels: cli_list(args.machine, labels),
        }
        for interface, request in methods.items():
            for case, labels in CASES:
                try:
                    rows = request(labels)
                    comparison = compare(rows, expected(labels))
                    emit("list", interface=interface, case=case, filter=labels, **comparison)
                    completed += 1
                    failures += not comparison["pass"]
                    if case == "all-four":
                        control = compare(rows, any_pair)
                        rejected = not control["pass"] and comparison["pass"]
                        emit("negative-control", interface=interface, rejected=rejected, **control)
                        controls += rejected
                        failures += not rejected
                except Exception as error:
                    emit("list", interface=interface, case=case, filter=labels, failure=safe_error(error))
                    failures += 1

    passed = failures == 0 and completed == 36 and controls == 3
    emit("summary", completed_list_calls=completed, rejected_controls=controls,
         failures=failures, verdict="PASS" if passed else "FAIL")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
