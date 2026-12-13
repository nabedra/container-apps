#!/usr/bin/env python3
"""PYV-002 on a live private-CA v3 cluster: the SDK and the CLI report the same cluster ID.

    LIVE_PREFIX=nca-p302 LIVE_SUBNET_PREFIX=172.31.206 \
        venv/bin/python -s -P PYV-002-live.py JOB_IMAGE

Run with the interpreter of the venv that holds the installed candidate wheel. JOB_IMAGE is the
registry reference of an image that has the same wheel installed and /job.py of PYV-002-job.py
(PYV-002-run.sh builds and pushes it). Every SDK reading runs in a clean child process whose
environment holds nothing but what the case names. Keys never reach a command line or a log.
"""

import base64
import hashlib
import json
import os
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import time
from uuid import uuid4

HELPERS = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HELPERS))

from pyv_live import PREFIX, SUBNET, endpoint, installed, key as init_key, sdk  # noqa: E402
from nabedra_container_apps import App, Job, Volume  # noqa: E402
from nabedra_container_apps.errors import NotFoundError  # noqa: E402

CLEAN_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
EXPLICIT = """
import json, os, sys
import nabedra_container_apps as sdk
from nabedra_container_apps import Cluster
given = json.load(sys.stdin)
with Cluster(given["endpoint"], api_key=given["key"]) as client:
    status = client.status()
    info = client._transport.server_info
print(json.dumps({"cluster_id": status.id, "api_version": info["api_version"], "daemon_version": info["daemon_version"],
                  "environ": sorted(os.environ), "python": sys.version.split()[0], "sdk": sdk.__version__}))
"""
FROM_ENV = """
import json, os, sys
import nabedra_container_apps as sdk
from nabedra_container_apps import Cluster
names = sorted(os.environ)
with Cluster.from_env() as client:
    status = client.status()
    info = client._transport.server_info
print(json.dumps({"cluster_id": status.id, "api_version": info["api_version"], "daemon_version": info["daemon_version"],
                  "environ": names, "python": sys.version.split()[0], "sdk": sdk.__version__}))
"""


def emit(check, **fields):
    print(json.dumps({"check": check, **fields}, sort_keys=True, default=str), flush=True)


def certificate_identity(endpoint, key):
    """Subject, issuer, serial, validity, SANs and SHA-256 of the key's CA and of the leaf the endpoint serves.
    The handshake is verified against the key's own CA; nothing secret is read from the key."""
    metadata = key.split(".")[1]
    meta = json.loads(base64.urlsafe_b64decode(metadata + "=" * (-len(metadata) % 4)))
    ca = meta["ca_certificate"]
    ca_der = ssl.PEM_cert_to_DER_cert(ca) if "-----BEGIN" in ca else base64.b64decode(ca)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.load_verify_locations(cadata=ca_der)
    host, port = endpoint.removeprefix("https://").rsplit(":", 1)
    with socket.create_connection((host, int(port)), timeout=10) as raw, ctx.wrap_socket(raw, server_hostname=host) as tls:
        leaf_der, tls_version = tls.getpeercert(binary_form=True), tls.version()

    def describe(der):
        text = subprocess.run(["openssl", "x509", "-inform", "DER", "-noout", "-subject", "-issuer", "-serial", "-dates",
                               "-ext", "subjectAltName"], input=der, check=True, capture_output=True).stdout.decode()
        fields = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
        san = [line.strip() for line in text.splitlines() if "Address" in line or "DNS" in line]
        return {"subject": fields["subject"].strip(), "issuer": fields["issuer"].strip(), "serial": fields["serial"],
                "not_before": fields["notBefore"], "not_after": fields["notAfter"], "san": san,
                "sha256": hashlib.sha256(der).hexdigest()}

    return {"endpoint": endpoint, "tls": tls_version, "ca": describe(ca_der), "leaf": describe(leaf_der),
            "ca_matches_cluster_key": meta["cluster_id"]}


def machine(node, *args, stdin=None):
    return subprocess.run(["docker", "exec", "-i", f"{PREFIX}-{node}", *args], input=stdin, check=True,
                          capture_output=True, text=True, timeout=60).stdout


def cli(node, *args):
    """The CLI of one machine in a clean process: nothing but PATH in its environment."""
    return json.loads(machine(node, "env", "-i", f"PATH={CLEAN_PATH}", "nca", "--json", *args))


def clean_sdk(code, *, env=None, stdin=None):
    result = subprocess.run([sys.executable, "-s", "-P", "-c", code], env=env or {}, input=stdin, check=True,
                            capture_output=True, text=True, timeout=60)
    return json.loads(result.stdout)


def compare(label, expected, reading, *, allowed_env, passed=()):
    extra = sorted(set(reading["environ"]) - set(allowed_env))
    ok = reading["cluster_id"] == expected and not extra and reading["api_version"] == 3
    emit(label, ok=ok, cli_cluster_id=expected, sdk_cluster_id=reading["cluster_id"], api_version=reading["api_version"],
         daemon_version=reading["daemon_version"], python=reading["python"], sdk=reading["sdk"],
         environment_passed_by_parent=sorted(passed), process_environment=reading["environ"],
         unexpected_environment=extra)
    assert ok, label


def job_reading(image, label):
    """Run an infrastructure responder whose container runs the SDK with its injected pair.

    A `capacity.needed` responder is started by an app that asks for a label no machine has; after the
    capacity grace (30 s) the daemon emits the event and runs the responder, which reads the status."""
    name = f"p302-{label}-{uuid4().hex[:6]}"  # run history outlives a removed job: never reuse a name
    app_name = f"{name}-app"
    job = Job(name, on=["capacity.needed"], infrastructure=True, timeout="90s", image=image,
              command=["python", "/job.py"], reserved_cpu=0.1, reserved_memory="64Mi", stop_timeout="1s")
    app = App(app_name, image=f"{SUBNET}.29:5000/live/busybox:stable", port=None, command=["sleep", "900"],
              reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="1s", requires={"p302-shortage": "no-machine-has-this"})
    reading = None
    with sdk() as client:
        try:
            client.deploy(job)
            client.deploy(app)
            deadline = time.monotonic() + 180
            run = None
            while run is None and time.monotonic() < deadline:
                runs = client.jobs.runs.list(name)
                run = runs[0] if runs else None
                time.sleep(1)
            assert run is not None, "the capacity.needed event started no run"
            finished = client.jobs.runs.wait(run.id, timeout=120)
            with client.jobs.runs.logs(run.id, tail=100) as stream:
                lines = [log.message for log in stream if log.message.startswith("P302JOB ")]
            if len(lines) != 1:
                emit("infrastructure job produced no reading", run=run.id, state=finished.state, reason=finished.reason,
                     message=finished.message, attempts=[str(a)[:300] for a in finished.attempts],
                     logs=[log.message[:200] for log in client.jobs.runs.logs(run.id, tail=20)])
            assert len(lines) == 1, (finished.state, finished.message, lines)
            reading = json.loads(lines[0].removeprefix("P302JOB "))
            reading["run_state"], reading["exit_code"], reading["attempt"] = finished.state, finished.exit_code, finished.attempt
        finally:
            for remove, ident in ((client.apps.remove, app_name), (client.jobs.remove, name)):
                try:
                    remove(ident)
                except NotFoundError:
                    pass
    return reading


def main():
    image = sys.argv[1]
    installed()
    ids = {node: cli(node, "cluster", "status")["id"] for node in ("m1", "m2", "m4")}
    expected = ids["m1"]
    assert set(ids.values()) == {expected}
    emit("CLI cluster ID from clean processes", cli_cluster_ids=ids, python=sys.version.split()[0])
    for node in ("m1", "m2", "m4"):
        emit(f"fixture certificate identities, controller {node}", **certificate_identity(endpoint(node), init_key()),
             daemon_version=machine(node, "nca", "version").strip())

    admin = init_key()
    issued = json.loads(machine("m1", "env", "-i", f"PATH={CLEAN_PATH}", "nca", "--json", "token", "create", "--scope", "read"))
    read = issued["value"]
    try:
        for node in ("m1", "m2", "m4"):
            compare(f"init key, explicit constructor, controller {node}", expected,
                    clean_sdk(EXPLICIT, stdin=json.dumps({"endpoint": endpoint(node), "key": admin})), allowed_env=("LC_CTYPE",))
        compare("read key, explicit constructor, controller m2", expected,
                clean_sdk(EXPLICIT, stdin=json.dumps({"endpoint": endpoint("m2"), "key": read})), allowed_env=("LC_CTYPE",))
        compare("init key, from_env with exactly NCA_ENDPOINT and NCA_API_KEY", expected,
                clean_sdk(FROM_ENV, env={"NCA_ENDPOINT": endpoint("m2"), "NCA_API_KEY": admin}),
                allowed_env=("NCA_ENDPOINT", "NCA_API_KEY", "LC_CTYPE"), passed=("NCA_ENDPOINT", "NCA_API_KEY"))
        compare("read key, from_env with exactly NCA_ENDPOINT and NCA_API_KEY", expected,
                clean_sdk(FROM_ENV, env={"NCA_ENDPOINT": endpoint("m2"), "NCA_API_KEY": read}),
                allowed_env=("NCA_ENDPOINT", "NCA_API_KEY", "LC_CTYPE"), passed=("NCA_ENDPOINT", "NCA_API_KEY"))
    finally:
        machine("m1", "env", "-i", f"PATH={CLEAN_PATH}", "nca", "token", "revoke", issued["id"])
    reading = job_reading(image, f"job-{sys.version_info.major}{sys.version_info.minor}")
    ok = (reading["cluster_id"] == expected and reading["api_version"] == 3 and reading["run_state"] == "succeeded" and reading["handshake_cluster_id"] == expected
          and {"NCA_API_KEY", "NCA_ENDPOINT"} <= set(reading["nca_env"]))
    emit("infrastructure job, SDK from_env with its injected pair", ok=ok, cli_cluster_id=expected, **reading)
    assert ok


if __name__ == "__main__":
    main()
