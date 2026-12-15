#!/usr/bin/env python3
"""PYEDGE-010, step 1: build resources on the live cluster and record the raw answers of the v3 read routes.

    LIVE_PREFIX=nca-bl-pyedge010 LIVE_SUBNET_PREFIX=172.31.248 python3 record.py setup
    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python3 record.py record [--out DIR]

Runs on the WSL host (the cluster's Docker network is reachable from it). ``setup`` uses the SDK of this clone
to create what the lists need: 3 apps (one with a local volume, a secret, files, labels and a connection),
2 jobs with runs, 2 secrets, tokens, a webhook whose deliveries accumulate, a price sheet, a machine scale,
a certificate, several deployments (so history has revisions). ``record`` then does plain HTTPS GETs (no SDK
parsing) of every read route and writes the exact body bytes of each answer, one file per route, to DIR
(default evidence/assets/PYEDGE-010/recordings), with ``manifest.json`` (route, status, file, sha256 of the file).
Nothing secret is stored: ``redact`` replaces any API key, join token or token secret, and the manifest lists
what was taken out.
"""

import argparse
import base64
import datetime
import hashlib
import http.client
import json
import os
import re
import ssl
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[4]
PREFIX = os.environ["LIVE_PREFIX"]
SUBNET = os.environ["LIVE_SUBNET_PREFIX"]
WORK = Path(os.environ.get("LIVE_WORK", os.path.expanduser(f"~/nca123/live-{PREFIX}")))
IMAGE = f"{SUBNET}.29:5000/live/busybox:stable"
HOST, PORT = f"{SUBNET}.12", 7400


def say(text=""):
    print(text, flush=True)


def api_key() -> str:
    return (WORK / "api_key").read_text().strip()


def sdk():
    sys.path.insert(0, str(ROOT / "sdk" / "python" / "src"))
    import nabedra_container_apps
    return nabedra_container_apps


def ca_pem(key: str) -> str:
    meta = key.split(".")[1]
    meta = json.loads(base64.urlsafe_b64decode(meta + "=" * (-len(meta) % 4)))
    ca = meta["ca_certificate"].strip()
    if ca.startswith("-----BEGIN"):
        return ca + "\n"
    return "-----BEGIN CERTIFICATE-----\n" + base64.encodebytes(base64.b64decode(ca)).decode() + "-----END CERTIFICATE-----\n"


def certificate_files(tmp: Path) -> list[bytes]:
    def run(*args):
        subprocess.run(args, cwd=tmp, check=True, capture_output=True)
    run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "ca.key", "-out", "ca.pem", "-days", "30",
        "-subj", "/O=Edge Test CA/CN=edge-test-ca", "-addext", "basicConstraints=critical,CA:TRUE",
        "-addext", "keyUsage=critical,keyCertSign,cRLSign")
    run("openssl", "req", "-newkey", "rsa:2048", "-nodes", "-keyout", "leaf.key", "-out", "leaf.csr", "-subj", "/CN=edge.example.test")
    (tmp / "leaf.ext").write_text("basicConstraints=CA:FALSE\nkeyUsage=digitalSignature\nextendedKeyUsage=serverAuth\n"
                                  "subjectAltName=DNS:edge.example.test,DNS:*.edge.example.test\n")
    run("openssl", "x509", "-req", "-in", "leaf.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial",
        "-out", "leaf.pem", "-days", "20", "-extfile", "leaf.ext")
    # PKCS#8 key
    run("openssl", "pkcs8", "-topk8", "-nocrypt", "-in", "leaf.key", "-out", "leaf8.key")
    return [(tmp / name).read_bytes() for name in ("leaf.pem", "leaf8.key", "ca.pem")]


def setup():
    nca = sdk()
    cluster = nca.Cluster(f"https://{HOST}:{PORT}", api_key=api_key(), timeout="60s")
    say(f"cluster status: {cluster.status()}")
    cluster.secrets.set("db-password", "not-a-real-password-1")
    cluster.secrets.set("webhook-key", "whsec-edge-test-0123456789")
    web = dict(image=IMAGE, command=["httpd", "-f", "-p", "8080", "-h", "/tmp"], port=8080)
    apps = [
        nca.App("web", **web, scale=2, labels={"team": "edge", "tier": "front"}, env={"MODE": "test", "DB": nca.Secret("db-password")},
                files={"/etc/motd": "hello from the edge test\n"}, requires={}, routes=["web.edge.example.test"],
                volumes={"/data": nca.Volume("data", type="local", size="1Gi")}, reserved_cpu=0.1, reserved_memory="64Mi"),
        nca.App("api", **web, scale=1, labels={"team": "edge", "tier": "back"}, connects_to=["web"], reserved_cpu=0.1, reserved_memory="64Mi"),
        nca.App("worker", image=IMAGE, command=["sh", "-c", "while true; do echo tick; sleep 2; done"], port=None, scale=1,
                reserved_cpu=0.1, reserved_memory="64Mi", max_runtime="6h"),
    ]
    jobs = [
        nca.Job("report", image=IMAGE, command=["sh", "-c", "echo report; sleep 1"], reserved_cpu=0.1, reserved_memory="64Mi"),
        nca.Job("nightly", image=IMAGE, command=["sh", "-c", "date"], schedule="0 3 * * *", timezone="Europe/Madrid",
                reserved_cpu=0.1, reserved_memory="64Mi", labels={"kind": "batch"}),
    ]
    hook = nca.Webhook("audit", url=f"https://{SUBNET}.30:9443/hook", events=["app.*", "pod.*", "run.*"],
                       secret=nca.Secret("webhook-key"))
    prices = nca.PriceSheet(currency="USD", rules=[nca.Price(match={"zone": "z1"}, cpu_core_hour="0.05", memory_gib_hour="0.01", disk_gib_month="0.2"),
                                                   nca.Price(cpu_core_hour="0.04", memory_gib_hour="0.005", disk_gib_month="0.1")])
    scale = nca.MachineScale(min=1, max=5)
    first = cluster.deploy(*apps, *jobs, hook, prices, scale)
    say(f"deployment 1: {first.id} {first.action}")
    # a second and third revision of web so that history has more than one entry
    second = cluster.deploy(nca.App("web", **web, scale=2, labels={"team": "edge", "tier": "front", "rev": "2"},
                                    env={"MODE": "test2", "DB": nca.Secret("db-password")}, files={"/etc/motd": "hello 2\n"},
                                    routes=["web.edge.example.test"], volumes={"/data": nca.Volume("data", type="local", size="1Gi")},
                                    reserved_cpu=0.1, reserved_memory="64Mi"))
    say(f"deployment 2: {second.id} {second.action}")
    say(f"first deployment, superseded by the second: {first.status().state}")
    say(f"waiting for the second deployment: {second.wait_ready(timeout='5m').state}")
    for _ in range(3):
        run = cluster.jobs.run("report")
        say(f"run {run.id}")
    time.sleep(2)
    cluster.tokens.create(scope="read", expires_in="2h")
    cluster.tokens.create(scope="deploy", workloads=["app/web", "job/report"])
    cluster.machines.invite(role="worker", labels={"pool": "edge"}, expires_in="1h")
    with tempfile.TemporaryDirectory() as tmp:
        files = certificate_files(Path(tmp))
        cert = cluster.certificates.add(*files)
        say(f"certificate {cert.id} {cert.domains}")
    cluster.webhooks.test("audit")  # a delivery that fails: nothing listens on :9443
    run_states = [r.state for r in cluster.jobs.runs.list("report")]
    say(f"runs: {run_states}")
    say(f"setup done at {datetime.datetime.now(datetime.timezone.utc).isoformat()}")


# -- recording --------------------------------------------------------------------------------------------------
SECRET_PATTERNS = [re.compile(p) for p in (r"nca_v1\.[A-Za-z0-9_=.-]+", r"ncaj_[A-Za-z0-9_=.-]+", r"nca_tok_[A-Za-z0-9_=.-]+")]


class Raw:
    def __init__(self):
        self.key = api_key()
        self.ctx = ssl.create_default_context(cadata=ca_pem(self.key))
        self.removed: list[str] = []

    def get(self, method, target, body=None):
        conn = http.client.HTTPSConnection(HOST, PORT, context=self.ctx, timeout=60)
        headers = {"Authorization": f"Bearer {self.key}", "X-NCA-API-Version": "3", "Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        if method != "GET":
            headers["Idempotency-Key"] = os.urandom(12).hex()
        conn.request(method, target, data, headers)
        answer = conn.getresponse()
        payload = answer.read()
        status = answer.status
        conn.close()
        return status, payload

    def redact(self, payload: bytes) -> bytes:
        text = payload.decode("utf-8")
        key_secret = self.key.split(".")[-1]
        for pattern in SECRET_PATTERNS:
            text, n = pattern.subn("redacted", text)
            if n:
                self.removed.append(f"{n} x {pattern.pattern}")
        text, n = re.subn(r'("review_token"\s*:\s*")[^"]+(")', r'\1redacted\2', text)
        if n:
            self.removed.append(f"{n} x review_token (a preview's commit token)")
        if key_secret in text:
            text = text.replace(key_secret, "redacted")
            self.removed.append("the admin key secret")
        return text.encode("utf-8")


def record(out: Path):
    out.mkdir(parents=True, exist_ok=True)
    raw = Raw()
    manifest = []

    def save(name, route, method, target, body=None, expect=(200, 201)):
        status, payload = raw.get(method, target, body)
        if status not in expect:
            raise SystemExit(f"{name}: {method} {target} answered {status}: {payload[:200]!r}")
        clean = raw.redact(payload)
        (out / f"{name}.json").write_bytes(clean)
        manifest.append({"name": name, "route": route, "method": method, "target": target, "status": status,
                         "bytes": len(clean), "sha256": hashlib.sha256(clean).hexdigest(), "redacted": clean != payload})
        say(f"  {name:28s} {method} {target:60s} {status} {len(clean):6d} bytes")
        return json.loads(clean)

    page = lambda doc: doc["items"] if isinstance(doc, dict) and "items" in doc else doc
    today = datetime.datetime.now(datetime.timezone.utc).date()
    start = (today - datetime.timedelta(days=2)).isoformat()
    end = today.isoformat()
    save("cluster_status", "/v3/cluster/status", "GET", "/v3/cluster/status")
    save("cluster_resources", "/v3/cluster/resources", "GET", "/v3/cluster/resources")
    save("cluster_metrics", "/v3/cluster/metrics", "GET", "/v3/cluster/metrics")
    save("apps_list", "/v3/apps", "GET", "/v3/apps")
    save("app_get", "/v3/apps/{id}", "GET", "/v3/apps/web")
    save("app_status", "/v3/apps/{id}/status", "GET", "/v3/apps/web/status")
    pods = page(save("app_pods", "/v3/apps/{id}/pods", "GET", "/v3/apps/web/pods"))
    save("app_history", "/v3/apps/{id}/history", "GET", "/v3/apps/web/history")
    save("app_metrics", "/v3/apps/{id}/metrics", "GET", "/v3/apps/web/metrics")
    save("app_sources", "/v3/apps/{id}/sources", "GET", "/v3/apps/web/sources")
    save("jobs_list", "/v3/jobs", "GET", "/v3/jobs")
    save("job_get", "/v3/jobs/{id}", "GET", "/v3/jobs/report")
    save("job_get_scheduled", "/v3/jobs/{id} (scheduled)", "GET", "/v3/jobs/nightly")
    runs = page(save("runs_list", "/v3/runs", "GET", "/v3/runs?job_id=report"))
    run_id = next((r["id"] for r in runs if r.get("usage")), runs[0]["id"])  # a finished run whose usage is settled
    save("run_get", "/v3/runs/{id}", "GET", f"/v3/runs/{run_id}")
    save("machines_list", "/v3/machines", "GET", "/v3/machines")
    machines = page(json.loads((out / "machines_list.json").read_bytes()))
    mid = machines[0]["id"]
    save("machine_get", "/v3/machines/{id}", "GET", f"/v3/machines/{mid}")
    save("machine_pods", "/v3/machines/{id}/pods", "GET", f"/v3/machines/{mid}/pods")
    save("machine_metrics", "/v3/machines/{id}/metrics", "GET", f"/v3/machines/{mid}/metrics")
    save("machine_drain", "/v3/machines/{id}/drain", "GET", f"/v3/machines/{mid}/drain")
    save("machine_scale", "/v3/machine-scale", "GET", "/v3/machine-scale")
    vols = page(save("volumes_list", "/v3/volumes", "GET", "/v3/volumes"))
    save("volume_get", "/v3/volumes/{id}", "GET", f"/v3/volumes/{vols[0]['volume_id']}")
    save("secrets_list", "/v3/secrets", "GET", "/v3/secrets")
    save("secret_get", "/v3/secrets/{name}", "GET", "/v3/secrets/db-password")
    save("tokens_list", "/v3/tokens", "GET", "/v3/tokens")
    save("webhooks_list", "/v3/webhooks", "GET", "/v3/webhooks")
    save("webhook_get", "/v3/webhooks/{id}", "GET", "/v3/webhooks/audit")
    save("webhook_deliveries", "/v3/webhooks/{id}/deliveries", "GET", "/v3/webhooks/audit/deliveries")
    save("prices_get", "/v3/prices", "GET", "/v3/prices")
    save("usage_query", "/v3/usage", "GET", f"/v3/usage?start={start}&end={end}&group_by=app_id,kind")
    save("usage_daily", "/v3/usage (daily, 2 keys)", "GET", f"/v3/usage?start={start}&end={end}&group_by=app_id,kind&daily=true")
    save("usage_costs", "/v3/usage:costs", "POST", "/v3/usage:costs",
         {"start": start, "end": end, "group_by": ["app_id", "kind"], "labels": {}, "daily": False, "prices": None})
    certs = page(save("certificates_list", "/v3/certificates", "GET", "/v3/certificates"))
    save("certificate_get", "/v3/certificates/{id}", "GET", f"/v3/certificates/{certs[0]['id']}")
    # a deployment id: from the history of web (resource revisions) is not one; take it from a fresh no-op deploy
    nca = sdk()
    cluster = nca.Cluster(f"https://{HOST}:{PORT}", api_key=raw.key, timeout="60s")
    dep = cluster.apps.restart("worker")
    save("deployment_get", "/v3/deployments/{id}", "GET", f"/v3/deployments/{dep.id}")
    save("deployment_get_ready", "/v3/deployments/{id} (ready)", "GET", "/v3/deployments/d-6")
    # the answers of the writes that return a result class (not read routes: used by the missing/wrong-type half)
    web_api = nca.App("api", image=IMAGE, command=["httpd", "-f", "-p", "8080", "-h", "/tmp"], port=8080, scale=1,
                      labels={"team": "edge", "tier": "back", "w": str(int(time.time()))}, connects_to=["web"],
                      reserved_cpu=0.1, reserved_memory="64Mi")
    entry = {"kind": "app", "spec": web_api.to_dict()}
    save("w_deploy_preview", "POST /v3/deploy (dry_run)", "POST", "/v3/deploy",
         {"resources": [entry], "refresh_images": False, "dry_run": True, "adopt": []})
    save("w_deploy", "POST /v3/deploy", "POST", "/v3/deploy",
         {"resources": [entry], "refresh_images": False, "dry_run": False, "adopt": []})
    save("w_restart", "POST /v3/apps/{id}:restart", "POST", "/v3/apps/worker:restart", {})
    api_history = page(json.loads(raw.get("GET", "/v3/apps/api/history")[1]))
    save("w_rollback", "POST /v3/apps/{id}:rollback", "POST", "/v3/apps/api:rollback", {"revision": api_history[-1]["id"]})
    save("w_job_run", "POST /v3/jobs/{id}/runs", "POST", "/v3/jobs/report/runs", {})
    save("w_webhook_test", "POST /v3/webhooks/{id}:test", "POST", "/v3/webhooks/audit:test", {})
    save("w_secret_set", "PUT /v3/secrets/{name}", "PUT", "/v3/secrets/db-password", {"value": "not-a-real-password-1"})
    save("w_token_create", "POST /v3/tokens", "POST", "/v3/tokens", {"scope": "read", "expires_in": 600000})
    # events: one page (not a stream) and the streams of logs
    save("events_page", "/v3/events (page mode)", "GET", "/v3/events?limit=40")
    for name, route, target in (("app_logs", "/v3/apps/{id}/logs", "/v3/apps/worker/logs?tail=8"),
                                ("run_logs", "/v3/runs/{id}/logs", f"/v3/runs/{run_id}/logs")):
        conn = http.client.HTTPSConnection(HOST, PORT, context=raw.ctx, timeout=60)
        conn.request("GET", target, headers={"Authorization": f"Bearer {raw.key}", "X-NCA-API-Version": "3",
                                             "Accept": "application/x-ndjson"})
        answer = conn.getresponse()
        payload = answer.read()
        conn.close()
        clean = raw.redact(payload)
        (out / f"{name}.ndjson").write_bytes(clean)
        manifest.append({"name": name, "route": route, "method": "GET", "target": target, "status": answer.status,
                         "bytes": len(clean), "sha256": hashlib.sha256(clean).hexdigest(), "redacted": clean != payload})
        say(f"  {name:28s} GET {target:60s} {answer.status} {len(clean):6d} bytes")
    (out / "manifest.json").write_text(json.dumps({"taken_out": sorted(set(raw.removed)), "files": manifest}, indent=1))
    say(f"{len(manifest)} recordings; taken out: {sorted(set(raw.removed)) or 'nothing found to take out'}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("what", choices=["setup", "record"])
    parser.add_argument("--out", default=str(ROOT / "docs/testing/1.2.2-backlog/evidence/assets/PYEDGE-010/recordings"))
    args = parser.parse_args()
    setup() if args.what == "setup" else record(Path(args.out))
