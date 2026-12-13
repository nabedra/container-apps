#!/usr/bin/env python3
"""PYV-003 reproducer for escaped-more-than-once echoes (no cluster, no real credential).

A local TLS peer answers every request itself. For each write value (secret value, registry
password, ordinary file text, environment value) and for the bootstrap script of a join issuance
(the only issued text that has characters JSON escapes), the peer returns a 400 error whose
`message` echoes the text in a nested form, or the request body the SDK just sent as a string in a
nested form. The script records whether the unique base text of the value is still readable in
`str`, `repr`, the fields or the message of the raised exception. The unique base text is the leak
criterion on purpose: a value whose decoration (quotes, backslashes, newline, non-ASCII) was
re-encoded still leaks when its base is readable.

  python -I pyv003_echo_nested.py OUTPUT.jsonl
"""

import base64
import importlib.util
import json
import ssl
import sys
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote

import nabedra_container_apps as sdk
from nabedra_container_apps import App, Cluster, errors

HERE = Path(__file__).resolve().parent


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


loopback = load(HERE / "PYV-002-PYV-003.py", "pyv_loopback")
fx = load(HERE / "pyv003_fixture.py", "pyv003_fixture")
ROWS = []


def ja(text):
    return json.dumps(text)[1:-1]


def ju(text):
    return json.dumps(text, ensure_ascii=False)[1:-1]


def nested(text):
    """name -> text: the value escaped more than once, in the mixes of escaping a quoting peer produces."""
    forms = {
        "escaped twice (ascii, ascii)": ja(ja(text)),
        "escaped twice (ascii, unicode)": ju(ja(text)),
        "escaped twice (unicode, ascii)": ja(ju(text)),
        "escaped twice (unicode, unicode)": ju(ju(text)),
        "escaped three times (ascii)": ja(ja(ja(text))),
        "escaped three times (unicode)": ju(ju(ju(text))),
        "percent-encoded after escaping twice": quote(ja(ja(text)), safe=""),
        "python repr text": repr(text)[1:-1],
        "json of python repr text": ja(repr(text)[1:-1]),
    }
    merged = {}
    for name, value in forms.items():
        for known, known_value in merged.items():
            if known_value == value:
                merged.pop(known)
                merged[f"{known}={name}"] = value
                break
        else:
            merged[name] = value
    return merged


def body_forms(raw):
    """name -> function of the request body text: the body quoted as a string by the peer."""
    return {
        "request body, raw": lambda body: body,
        "request body, escaped once": ja,
        "request body, escaped twice": lambda body: ja(ja(body)),
        "request body, percent-encoded": lambda body: quote(body, safe=""),
        "request body, escaped once then percent-encoded": lambda body: quote(ja(body), safe=""),
    }


def main():
    out = Path(sys.argv[1])
    from importlib.metadata import distribution
    assert sys.flags.isolated and "site-packages" in sdk.__file__
    with TemporaryDirectory(prefix="pyv003-nested-") as directory:
        base = Path(directory)
        (base / "a").mkdir()
        ca, context = loopback.make_certificates(base / "a")
        markers = fx.Markers()
        fixture = fx.Fixture(context, None, ("127.0.0.1", 1), loopback.CLUSTER_ID, markers)
        endpoint = fixture.start()
        fixture.arm("info", "/v3/info", lambda c, f: fx.Reply(200, {}, json.dumps(
            {"api_version": 3, "cluster_id": loopback.CLUSTER_ID, "daemon_version": "1.2.0-fixture"}).encode()),
            count=None)
        key = loopback.key_for(loopback.meta(ca, "nested"))
        client = Cluster(endpoint, api_key=key, timeout=5)

        def probe(target, form_name, unique, reply_text, path, method, call, formatter=None):
            def action(ctx, fixture_):
                text = formatter(ctx.raw.decode()) if formatter else reply_text
                return fx.echo_isolated(400, "invalid", text, "message")(ctx, fixture_)
            rule = fixture.arm(target, path, action, method=method, count=1)
            try:
                call()
            except errors.ContainerAppsError as error:
                seen = "\n".join((str(error), repr(error), error.message, error.code or "", error.path or "",
                                  error.request_id or "", repr(error.args), json.dumps(vars(error), default=repr)))
                ROWS.append({"target": target, "form": form_name, "leaked": unique in seen, "error": type(error).__name__})
            else:
                ROWS.append({"target": target, "form": form_name, "leaked": None, "error": None})
            finally:
                fixture.disarm(rule)

        unique = uuid.uuid4().hex
        values = {
            "secret value": (f'SYNTH-secret-{unique} "quoted" café\nsecond line', unique),
            "registry password": (f'SYNTH-password-{unique} \\ ñ "q"', unique),
            "file literal": (f'SYNTH-literal-{unique}\nline "two" é\n', unique),
            "env value": (f'SYNTH-env-{unique} "q" ü', unique),
        }
        calls = {
            "secret value": ("/v3/secrets/nested", "PUT", lambda v: client.secrets.set("nested", v)),
            "registry password": ("/v3/registries/nested.invalid", "PUT",
                                  lambda v: client.registries.set("nested.invalid", username="u", password=v)),
            "file literal": ("/v3/deploy", "POST", lambda v: client.deploy(
                App("nested", image="fixture.invalid/x:1", files={"/pyv/config": v}))),
            "env value": ("/v3/deploy", "POST", lambda v: client.deploy(
                App("nested", image="fixture.invalid/x:1", env={"PYV_ENV": v}))),
        }
        for target, (value, key_text) in values.items():
            path, method, call = calls[target]
            for name, text in nested(value).items():
                probe(target, name, key_text, text, path, method, lambda: call(value))
            for name, formatter in body_forms(None).items():
                probe(target, name, key_text, None, path, method, lambda: call(value), formatter)
        # the bootstrap script of a join issuance (static text with newlines and quotes around one token)
        join_payload = base64.urlsafe_b64encode(json.dumps({"bearer": "nca_tok_" + uuid.uuid4().hex + "_" + uuid.uuid4().hex,
                                                            "ca_fingerprint": "f" * 64,
                                                            "peers": ["127.0.0.1:7400"]}).encode()).decode().rstrip("=")
        join = "ncaj_" + join_payload
        script = f'#!/bin/sh\n# synthetic "bootstrap" \\ café\nNCA_JOIN_TOKEN=\'{join}\'\nexit 0\n'
        fixture.arm("issue join", "/v3/machines:invite", lambda c, f: fx.Reply(200, {}, json.dumps(
            {"id": "ba9876543210", "scope": "join-as-worker", "value": join, "bootstrap": script}).encode()),
            method="POST", count=None)
        for target, text in (("join token", join), ("join token payload", join_payload), ("bootstrap script", script)):
            for name, form in nested(text).items():
                probe(target, name, join_payload[:40], form, r"/v3/tokens/[^/]+:confirm", "POST", client.machines.invite)
        fixture.stop()
    with out.open("w") as handle:
        handle.write(json.dumps({"event": "installed SDK", "version": distribution("nabedra-container-apps").version,
                                 "python": sys.version.split()[0], "ssl": ssl.OPENSSL_VERSION, "package": sdk.__file__}) + "\n")
        summary = {}
        for row in ROWS:
            handle.write(json.dumps({"event": "probe", **row}) + "\n")
            entry = summary.setdefault(row["target"], {"masked": 0, "leaked": 0, "no error": 0})
            entry["no error" if row["leaked"] is None else "leaked" if row["leaked"] else "masked"] += 1
        handle.write(json.dumps({"event": "summary", "probes": len(ROWS), "by_target": summary}) + "\n")
    for target, entry in summary.items():
        print(f"{target}: masked={entry['masked']} leaked={entry['leaked']} no_error={entry['no error']}")
    print(f"probes={len(ROWS)} leaked={sum(1 for r in ROWS if r['leaked'])} no_error={sum(1 for r in ROWS if r['leaked'] is None)}")


if __name__ == "__main__":
    main()
