#!/usr/bin/env python3
"""PYCOR-005, live part: an app written with json.dump(app.to_dict()) and deployed with `nca deploy -f` is
returned by apps.get with the same to_dict() as the same app deployed through the SDK (cluster.deploy).

Run on the WSL host with LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE set and a cluster up
(`live prepare && live enroll`):  python3 live_check.py [--out DIR]

The file format of the CLI is learned from `nca deploy --help` ("Apply a v3 JSON batch with a resources array") and
the README ("release.json"): {"resources": [{"kind": "app", "spec": {...}}]}, and nothing else at the top level.
The bare json.dump(app.to_dict()) is therefore tried too, to show what the CLI says to it.
"""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
sys.path.insert(0, str(HERE))
import live  # noqa: E402
from endpoint import use_sdk  # noqa: E402

nca = use_sdk()
import corpus  # noqa: E402

LIVE = os.path.expanduser("~/nca123/bin/live")
FAILS = []


def fail(what, why):
    FAILS.append((what, why))
    print(f"FAIL {what}: {why}")


def client(*args, script):
    r = subprocess.run([LIVE, "client", "m2", "python3", "-", *args], input=script, capture_output=True, text=True, timeout=600)
    line = next((ln for ln in r.stdout.splitlines() if ln.startswith("RESULT ")), None)
    if r.returncode or line is None:
        raise RuntimeError(f"client {args}: exit {r.returncode}: {r.stderr.strip()[-600:]} {r.stdout[-300:]}")
    return json.loads(line[len("RESULT "):])


def cli(*args):
    """`nca --json ARGS` on machine m1 (what `live cli m1` runs), keeping stderr, where the CLI prints its errors."""
    r = subprocess.run(["docker", "exec", "-i", live.container("m1"), "nca", "--json", *args], capture_output=True, text=True, timeout=300)
    return r.returncode, r.stdout, r.stderr


def put(name, document):
    live.mx("m1", "sh", "-c", f"cat > /tmp/{name}", input=json.dumps(document))
    return f"/tmp/{name}"


def canon(x):
    return json.dumps(x, sort_keys=True, allow_nan=False)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "PYCOR-005"))
    out = Path(parser.parse_args().out)
    out.mkdir(parents=True, exist_ok=True)
    image = f"{live.SUBNET}.29:5000/live/busybox:stable"
    script = (HERE / "corpus.py").read_text() + "\n" + (HERE / "live_sdk.py").read_text()
    log = {}

    # 1. the SDK deploys the "-sdk" apps
    sdk = client("deploy", script=script)
    log["sdk_deploy"] = sdk
    print(f"SDK deployed {sorted(sdk['expected'])} (deployment {sdk['deployment_id']})")

    # 2. the CLI deploys the "-cli" apps from files holding json.dump(app.to_dict())
    apps = corpus.build_live_apps(nca, image, "cli")
    bare = put("bare.json", apps["full"].to_dict())
    code, stdout, stderr = cli("deploy", "-f", bare)
    log["cli_bare"] = {"exit": code, "stdout": stdout[-300:], "stderr": stderr.strip()[-300:]}
    print(f"nca deploy -f <bare json.dump(app.to_dict())>: exit {code}: {stderr.strip()[-200:] or stdout.strip()[-200:]}")
    if code == 0:
        fail("bare file", "the CLI accepted a bare app document without the resources wrapper")
    for name, app in apps.items():
        path = put(f"{name}.json", {"resources": [{"kind": "app", "spec": app.to_dict()}]})
        code, stdout, stderr = cli("deploy", "-f", path)
        log[f"cli_{name}"] = {"exit": code, "stdout": stdout[-400:], "stderr": stderr.strip()[-300:]}
        print(f"nca deploy -f {name}.json: exit {code}: {stdout.strip()[:200] or stderr.strip()[:200]}")
        if code != 0:
            fail(f"cli deploy {name}", f"exit {code}: {stderr.strip()[-300:]}")

    # 3. both are read back with apps.get
    got_sdk = client("get", "sdk", script=script)
    got_cli = client("get", "cli", script=script)
    log["get_sdk"], log["get_cli"] = got_sdk, got_cli

    def sorted_rules(doc):
        doc = json.loads(canon(doc))
        if isinstance(doc["scale"], dict):
            doc["scale"]["rules"] = sorted(doc["scale"]["rules"], key=canon)
        return doc

    for name in ("full", "min"):
        sent_sdk = sdk["expected"][name]
        sent_cli = apps[name].to_dict()
        read_sdk, read_cli = got_sdk[name]["to_dict"], got_cli[name]["to_dict"]
        same = canon(read_sdk).replace("-sdk", "-cli") == canon(read_cli)
        if not same:
            fail(name, "to_dict() of the SDK-deployed app is not the CLI-deployed app's, apart from the id suffix")
        # the stricter comparisons with the document that was sent
        exact = (canon(read_sdk) == canon(sent_sdk), canon(read_cli) == canon(sent_cli))
        up_to_rules = (canon(sorted_rules(read_sdk)) == canon(sorted_rules(sent_sdk)), canon(sorted_rules(read_cli)) == canon(sorted_rules(sent_cli)))
        equal = (nca.App.from_dict(read_sdk) == nca.App.from_dict(sent_sdk), nca.App.from_dict(read_cli) == apps[name])
        if not all(up_to_rules) or not all(equal):
            fail(name, f"apps.get differs from the app deployed beyond the order of the scale rules: {up_to_rules} {equal}")
        print(f"{name}: apps.get(SDK-deployed) == apps.get(CLI-deployed) apart from the id suffix: {same}; "
              f"versions sdk {got_sdk[name]['version']} cli {got_cli[name]['version']}; {len(canon(sent_sdk))} bytes of JSON")
        print(f"{name}: against the document sent: identical JSON sdk/cli {exact}; identical with the scale rules sorted {up_to_rules}; "
              f"App.from_dict(read) == the app deployed {equal}")
        (out / f"live-{name}-sdk.json").write_text(json.dumps(read_sdk, indent=1, sort_keys=True) + "\n")
        (out / f"live-{name}-cli.json").write_text(json.dumps(read_cli, indent=1, sort_keys=True) + "\n")
        (out / f"live-{name}-sent.json").write_text(json.dumps(sent_sdk, indent=1, sort_keys=True) + "\n")

    # 4. the file of the SDK-deployed full app, sent by the CLI: the same declaration
    path = put("full-sdk.json", {"resources": [{"kind": "app", "spec": sdk["expected"]["full"]}]})
    code, stdout, stderr = cli("deploy", "-f", path)
    log["cli_redeploy_sdk_full"] = {"exit": code, "stdout": stdout[-600:], "stderr": stderr.strip()[-300:]}
    print(f"nca deploy -f full-sdk.json (already deployed by the SDK): exit {code}: {stdout.strip()[:400]}")

    # 5. observation: a webhook without a secret (the API doc calls the signing key optional)
    hook = {"resources": [{"kind": "webhook", "spec": {"id": "pycor5-hook", "url": "https://hooks.example.com/x", "events": ["app.*"]}}]}
    code, stdout, stderr = cli("deploy", "-f", put("hook.json", hook))
    log["cli_webhook_without_secret"] = {"exit": code, "stdout": stdout[-300:], "stderr": stderr.strip()[-300:]}
    print(f"nca deploy -f hook.json (a webhook without secret): exit {code}: {stdout.strip()[:200] or stderr.strip()[:300]}")
    if code == 0:
        seen = client("webhook", script=script)
        log["webhook_read"] = seen
        print(f"cluster.webhooks.get('pycor5-hook'): {seen}")

    (out / "live.json").write_text(json.dumps(log, indent=1, sort_keys=True) + "\n")
    print(f"{'PASS' if not FAILS else 'FAIL'}: {len(FAILS)} failures")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
