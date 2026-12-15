#!/usr/bin/env python3
"""COR-024 step 1: fill the live cluster so that every GET route has something to return, then wait for quiet.

    LIVE_PREFIX=nca-bl-cor024 LIVE_SUBNET_PREFIX=172.31.245 python3 fill.py OUT_DIR

Uses the SDK of this clone against machine 2 over TLS (writes only; the comparison never uses the SDK). Builds: 3 apps
(`web` with a local volume, a route, a secret, files, labels and two revisions; `api` that connects to `web`;
`worker`, which writes 20 lines and then stays silent), a manual job (`report`, 3 finished runs) and a scheduled one (`nightly`), 2 secrets,
a read token and a deploy token, a worker invite, a price sheet, a machine scale, a certificate, a webhook whose
only delivery is one `:test` attempt (a webhook for `app.deleted`, which this check never causes, so nothing is retried),
a daemon-local webhook on machine 2 with one test attempt. Then it waits until every pod is ready, every deployment
is ready and no event arrives for 60 s, and writes ``fill.json`` (the ids the check needs) to OUT_DIR.
"""

import datetime
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[4]
sys.path.insert(0, str(HERE))
import xport  # noqa: E402

SUBNET = xport.SUBNET
IMAGE = f"{SUBNET}.29:5000/live/busybox:stable"


def say(text=""):
    print(text, flush=True)


def sdk():
    sys.path.insert(0, str(ROOT / "sdk" / "python" / "src"))
    import nabedra_container_apps
    return nabedra_container_apps


def certificate_files(tmp: Path):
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
    run("openssl", "pkcs8", "-topk8", "-nocrypt", "-in", "leaf.key", "-out", "leaf8.key")
    return [(tmp / name).read_bytes() for name in ("leaf.pem", "leaf8.key", "ca.pem")]


def main(out: Path):
    out.mkdir(parents=True, exist_ok=True)
    xport.prepare_container()
    nca = sdk()
    cluster = nca.Cluster(f"https://{xport.ADDRESS}:7400", api_key=xport.api_key(), timeout="60s")
    say(f"start {datetime.datetime.now(datetime.timezone.utc).isoformat()}; status {cluster.status()}")
    cluster.secrets.set("db-password", "not-a-real-password-1")
    cluster.secrets.set("webhook-key", "whsec-cor024-test-0123456789")
    web = dict(image=IMAGE, command=["httpd", "-f", "-p", "8080", "-h", "/tmp"], port=8080)
    apps = [
        nca.App("web", **web, scale=2, labels={"team": "edge", "tier": "front"}, env={"MODE": "test", "DB": nca.Secret("db-password")},
                files={"/etc/motd": "hello from the edge test\n"}, routes=["web.edge.example.test"],
                volumes={"/data": nca.Volume("data", type="local", size="1Gi")}, reserved_cpu=0.1, reserved_memory="64Mi"),
        nca.App("api", **web, scale=1, labels={"team": "edge", "tier": "back"}, connects_to=["web"], reserved_cpu=0.1, reserved_memory="64Mi"),
        nca.App("worker", image=IMAGE, command=["sh", "-c", "for i in $(seq 1 20); do echo worker-line-$i; done; sleep 86400"], port=None, scale=1,
                reserved_cpu=0.1, reserved_memory="64Mi", max_runtime="6h"),
    ]
    jobs = [
        nca.Job("report", image=IMAGE, command=["sh", "-c", "echo report; sleep 1"], reserved_cpu=0.1, reserved_memory="64Mi"),
        nca.Job("slow", image=IMAGE, command=["sh", "-c", "for i in 1 2 3 4 5 6 7 8 9 10 11 12; do echo line-$i; sleep 1; done"],
                reserved_cpu=0.1, reserved_memory="64Mi"),
        nca.Job("nightly", image=IMAGE, command=["sh", "-c", "date"], schedule="0 3 * * *", timezone="Europe/Madrid",
                reserved_cpu=0.1, reserved_memory="64Mi", labels={"kind": "batch"}),
    ]
    hook = nca.Webhook("audit", url=f"https://{SUBNET}.30:9443/hook", events=["app.deleted"], secret=nca.Secret("webhook-key"))
    prices = nca.PriceSheet(currency="USD", rules=[nca.Price(match={"zone": "z1"}, cpu_core_hour="0.05", memory_gib_hour="0.01", disk_gib_month="0.2"),
                                                   nca.Price(cpu_core_hour="0.04", memory_gib_hour="0.005", disk_gib_month="0.1")])
    scale = nca.MachineScale(min=1, max=5)
    first = cluster.deploy(*apps, *jobs, hook, prices, scale)
    say(f"deployment 1: {first.id} {first.action}")
    second = cluster.deploy(nca.App("web", **web, scale=2, labels={"team": "edge", "tier": "front", "rev": "2"},
                                    env={"MODE": "test2", "DB": nca.Secret("db-password")}, files={"/etc/motd": "hello 2\n"},
                                    routes=["web.edge.example.test"], volumes={"/data": nca.Volume("data", type="local", size="1Gi")},
                                    reserved_cpu=0.1, reserved_memory="64Mi"))
    say(f"deployment 2: {second.id} {second.action}")
    say(f"waiting for the second deployment: {second.wait_ready(timeout='5m').state}")
    for name in ("api", "worker"):
        say(f"app {name}: {cluster.apps.status(name).state}")
    for _ in range(3):
        say(f"run {cluster.jobs.run('report').id}")
    cluster.tokens.create(scope="read", expires_in="2h")
    cluster.tokens.create(scope="deploy", workloads=["app/web", "job/report"])
    cluster.machines.invite(role="worker", labels={"pool": "edge"}, expires_in="1h")
    with tempfile.TemporaryDirectory() as tmp:
        cert = cluster.certificates.add(*certificate_files(Path(tmp)))
        say(f"certificate {cert.id} {cert.domains}")
    cluster.webhooks.test("audit")  # one attempt, recorded; the webhook is subscribed to no event this check causes
    sock = xport.Transport("sock")
    created = sock.request("POST", "/v3/local/webhooks", {"name": "local-audit", "url": f"http://{SUBNET}.30:9443/hook",
                                                           "events": ["daemon.stopping"], "secret": None, "scope": "daemon"})
    say(f"local webhook create: {created.status}")
    tested = sock.request("POST", "/v3/local/webhooks/local-audit:test", {})
    say(f"local webhook test: {tested.status}")
    # every run finished, every pod ready
    def settled():
        runs = cluster.jobs.runs.list("report")
        states = {a.id: cluster.apps.status(a.id).state for a in apps}
        return len(runs) >= 3 and all(r.state in ("succeeded", "failed", "cancelled") for r in runs) and set(states.values()) == {"ready"}
    deadline = time.monotonic() + 300
    while not settled():
        if time.monotonic() > deadline:
            raise SystemExit("not settled after 300 s")
        time.sleep(3)
    # quiet: no new event for 60 s
    head = cluster.status().revision
    last = None
    quiet_since = time.monotonic()
    while time.monotonic() - quiet_since < 60:
        events = sock.request("GET", "/v3/events?limit=1000").json()["items"]
        newest = events[-1]["id"] if events else 0
        if newest != last:
            last, quiet_since = newest, time.monotonic()
        time.sleep(3)
    runs = [r.id for r in cluster.jobs.runs.list("report")]
    machines = [m.id for m in cluster.machines.list()]
    info = {"runs_report": runs, "machines": machines, "revision": cluster.status().revision, "last_event": last, "head_revision": head,
            "certificate": cert.id, "deployment_ids": [first.id, second.id]}
    (out / "fill.json").write_text(json.dumps(info, indent=1))
    say(f"quiet; revision {info['revision']}, newest event {last}, {len(runs)} report runs; done "
        f"{datetime.datetime.now(datetime.timezone.utc).isoformat()}")


if __name__ == "__main__":
    main(Path(sys.argv[1] if len(sys.argv) > 1 else "."))
