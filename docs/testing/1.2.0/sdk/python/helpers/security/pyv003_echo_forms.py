#!/usr/bin/env python3
"""PYV-003 reproducer: which encodings of a credential or write value the SDK masks in an error.

A local TLS peer on 127.0.0.1 answers every request itself. For each target value and each
encoding of it, the peer returns a 400 error that echoes exactly that text in the `message`
field, and the script records whether the text still appears in `str`, `repr` or the fields of
the raised exception. No cluster is involved and no real credential is used.

  python -I pyv003_echo_forms.py OUTPUT.jsonl
"""

import base64
import json
import sys
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote
import importlib.util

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


def forms_of(text, raw_bytes=None):
    """name -> text. Equal texts are merged into one name joined by '='."""
    candidates = [
        ("raw", text),
        ("json-escaped", json.dumps(text)[1:-1]),
        ("json-escaped-unicode", json.dumps(text, ensure_ascii=False)[1:-1]),
        ("percent-encoded", quote(text, safe="")),
        ("middle-16-chars", text[max(0, len(text) // 2 - 8):len(text) // 2 + 8]),
        ("utf-8-hex", text.encode().hex()),
        ("utf-8-base64", base64.b64encode(text.encode()).decode()),
    ]
    if raw_bytes is not None:
        candidates += [("secret-bytes-hex", raw_bytes.hex()), ("secret-bytes-base64", base64.b64encode(raw_bytes).decode())]
    merged = {}
    for name, value in candidates:
        for known, known_value in merged.items():
            if known_value == value:
                merged.pop(known)
                merged[f"{known}={name}"] = value
                break
        else:
            merged[name] = value
    return merged


def main():
    out = Path(sys.argv[1])
    import ssl
    from importlib.metadata import distribution
    assert sys.flags.isolated and "site-packages" in sdk.__file__
    with TemporaryDirectory(prefix="pyv003-forms-") as directory:
        base = Path(directory)
        (base / "a").mkdir()
        ca, context = loopback.make_certificates(base / "a")
        markers = fx.Markers()
        fixture = fx.Fixture(context, None, ("127.0.0.1", 1), loopback.CLUSTER_ID, markers)
        endpoint = fixture.start()
        fixture.arm("info", "/v3/info", lambda c, f: fx.Reply(200, {}, json.dumps(
            {"api_version": 3, "cluster_id": loopback.CLUSTER_ID, "daemon_version": "1.2.0-fixture"}).encode()),
            count=None)
        key = loopback.key_for(loopback.meta(ca, "forms"))
        issued = loopback.key_for(loopback.meta(ca, "forms-issued"))
        _, own_meta, own_secret = key.split(".")
        client = Cluster(endpoint, api_key=key, timeout=5)

        def probe(family, target, form_name, text, path, method, call, where="message"):
            rule = fixture.arm(f"{family}", path, fx.echo_isolated(400, "invalid", text, where), method=method, count=1)
            try:
                call()
            except errors.ContainerAppsError as error:
                seen = "\n".join((str(error), repr(error), error.message, error.code or "", error.path or "",
                                  error.request_id or "", repr(error.args)))
                leaked = text in seen
                ROWS.append({"family": family, "target": target, "form": form_name, "field": where,
                             "leaked": leaked, "error": type(error).__name__})
            else:
                ROWS.append({"family": family, "target": target, "form": form_name, "field": where,
                             "leaked": None, "error": None})
            finally:
                fixture.disarm(rule)

        unique = uuid.uuid4().hex
        values = {
            "secret value": f'SYNTH-secret-{unique} "quoted" café\nsecond line',
            "registry password": f'SYNTH-password-{unique} \\ ñ "q"',
            "file literal": f'SYNTH-literal-{unique}\nline "two" é\n',
            "env value": f'SYNTH-env-{unique} "q" ü',
        }
        # write bodies: the value the caller just sent
        for target, value in values.items():
            for name, text in forms_of(value).items():
                if target == "secret value":
                    probe("write body", target, name, text, "/v3/secrets/forms", "PUT", lambda: client.secrets.set("forms", value))
                elif target == "registry password":
                    probe("write body", target, name, text, "/v3/registries/forms.invalid", "PUT",
                          lambda: client.registries.set("forms.invalid", username="u", password=value))
                else:
                    app = App("forms", image="fixture.invalid/x:1", files={"/pyv/config": values["file literal"]},
                              env={"PYV_ENV": values["env value"]})
                    probe("write body", target, name, text, "/v3/deploy", "POST", lambda: client.deploy(app))
        # the client's own key
        raw_secret = base64.urlsafe_b64decode(own_secret + "=" * (-len(own_secret) % 4))
        for target, value in (("own key", key), ("own key metadata part", own_meta), ("own key secret part", own_secret)):
            for name, text in forms_of(value, raw_secret if target == "own key secret part" else None).items():
                probe("own key", target, name, text, "/v3/apps/forms", "GET", lambda: client.apps.get("forms"))
        # issued values at confirmation
        _, issued_meta, issued_secret = issued.split(".")
        issued_bytes = base64.urlsafe_b64decode(issued_secret + "=" * (-len(issued_secret) % 4))
        join_payload = base64.urlsafe_b64encode(json.dumps({"bearer": uuid.uuid4().hex * 2, "ca_fingerprint": "f" * 64,
                                                            "peers": ["127.0.0.1:7400"]}).encode()).decode().rstrip("=")
        join = "ncaj_" + join_payload
        join_bearer = json.loads(base64.urlsafe_b64decode(join_payload + "=" * (-len(join_payload) % 4)))["bearer"]
        # The real script is static text around one occurrence of the join token, so only the token is secret.
        script = "#!/bin/sh\n# synthetic bootstrap\n" + f"NCA_JOIN_TOKEN='{join}'\nexit 0\n"
        issuances = {
            "api": ("/v3/tokens", {"id": "0123456789ab", "scope": "read", "value": issued},
                    lambda: client.tokens.create(scope="read"),
                    {"issued key": (issued, issued_bytes), "issued key metadata part": (issued_meta, None),
                     "issued key secret part": (issued_secret, issued_bytes)}),
            "join": ("/v3/machines:invite", {"id": "ba9876543210", "scope": "join-as-worker", "value": join,
                                              "bootstrap": script},
                     client.machines.invite,
                     {"join token": (join, None), "join token payload": (join_payload, None),
                      "join token bearer": (join_bearer, None), "bootstrap script": (script, None)}),
        }
        for family, (path, answer, call, targets) in issuances.items():
            fixture.arm(f"issue {family}", path, lambda c, f, answer=answer: fx.Reply(200, {}, json.dumps(answer).encode()),
                        method="POST", count=None)
            for target, (value, raw_bytes) in targets.items():
                for name, text in forms_of(value, raw_bytes).items():
                    probe("issuance confirmation", target, name, text, r"/v3/tokens/[^/]+:confirm", "POST", call)
        fixture.stop()
    rows = ROWS
    with out.open("w") as handle:
        handle.write(json.dumps({"event": "installed SDK", "version": distribution("nabedra-container-apps").version,
                                 "python": sys.version.split()[0], "ssl": ssl.OPENSSL_VERSION, "package": sdk.__file__}) + "\n")
        for row in rows:
            handle.write(json.dumps({"event": "probe", **row}) + "\n")
        summary = {}
        for row in rows:
            entry = summary.setdefault(f'{row["family"]} / {row["target"]}', {"masked": [], "leaked": [], "no error": []})
            entry["no error" if row["leaked"] is None else "leaked" if row["leaked"] else "masked"].append(row["form"])
        handle.write(json.dumps({"event": "summary", "probes": len(rows), "by_target": summary}, indent=None) + "\n")
    for key, entry in summary.items():
        print(f"{key}: masked={len(entry['masked'])} leaked={entry['leaked']} no_error={entry['no error']}")


if __name__ == "__main__":
    main()
