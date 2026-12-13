#!/usr/bin/env python3
"""Run the shipping README examples with an installed wheel on a disposable v3 cluster."""

import argparse
import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import metadata
import io
import json
import os
from pathlib import Path
from queue import Queue
import re
import secrets
import ssl
import subprocess
from threading import Thread
import time

import nabedra_container_apps as sdk
from nabedra_container_apps import App, Cluster, Route, Secret, Webhook


ROOT = Path(__file__).resolve().parents[6]
DOMAIN = "web.example.com"
PAGE = "pyv001-ready"
WEB = ["sh", "-ec", f'echo {PAGE} >/tmp/index.html; exec httpd -f -p "$PORT" -h /tmp']


def emit(example, **details):
    print(json.dumps({"example": example, **details}, sort_keys=True), flush=True)


def blocks(path):
    path = ROOT / path
    return re.findall(r"^\x60{3}python\n(.*?)^\x60{3}", path.read_text(encoding="utf-8"), flags=re.M | re.S)


def run_block(source, scope, substitutions=()):
    for before, after in substitutions:
        assert before in source, before
        source = source.replace(before, after)
    with contextlib.redirect_stdout(io.StringIO()) as output:
        exec(compile(source, "<shipping README>", "exec"), scope)
    return output.getvalue().splitlines()


def fixture_image(source):
    return re.sub(r'image="[^"]+"', "image=fixture_image", source)


def web_source(source):
    return fixture_image(source).replace(
        'port=80, routes=["web.example.com"]', 'command=fixture_web, port=80, routes=[Route("web.example.com", https="internal")]',
    )


def route_probe(args):
    # Confirm the fixture DNS answer before using it as curl's pinned address.
    address = args.endpoint.split("://", 1)[1].split(":", 1)[0]
    answer = subprocess.check_output(
        ["docker", "run", "--rm", "--pull=never", "--network", args.fixture_network, "busybox:stable",
         "nslookup", DOMAIN, args.dns_server], text=True,
    )
    assert re.search(rf"^Address(?: \d+)?:\s*{re.escape(address)}$", answer, flags=re.M), answer
    ca = args.key_file.parent / "ingress-fixture.crt"
    deadline = time.monotonic() + 30
    while True:
        result = subprocess.run(
            ["docker", "exec", args.controller, "cat",
             "/var/lib/nca/caddy/data/caddy/pki/authorities/local/root.crt"],
            text=True, capture_output=True,
        )
        if result.returncode == 0:
            ca.write_text(result.stdout)
            route = subprocess.run(
                ["curl", "--noproxy", "*", "--max-time", "2", "-fsS", "--cacert", str(ca),
                 "--resolve", f"{DOMAIN}:443:{address}", f"https://{DOMAIN}/"],
                text=True, capture_output=True,
            )
            if route.returncode == 0 and route.stdout.strip() == PAGE:
                emit("isolated DNS and ingress", domain=DOMAIN, answer=address, tls=True, body=PAGE)
                return
        if time.monotonic() >= deadline:
            raise RuntimeError("local ingress did not serve its expected TLS response")
        time.sleep(1)


def webhook_probe(cluster, args, image):
    secret_name = "pyv001-webhook-key"
    secret = secrets.token_hex(32)
    events = Queue()

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            event = sdk.webhook.verify(body, self.headers, secret=secret)
            events.put((event.type, event.id, self.path))
            self.send_response(204)
            self.end_headers()

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer((args.webhook_address, 8443), Receiver) as server:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(args.webhook_cert, args.webhook_key)
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            cluster.secrets.set(secret_name, secret)
            hook = Webhook("pyv001-hook", url=f"https://{args.webhook_address}:8443/events",
                           events=["run.succeeded"], secret=Secret(secret_name))
            job = sdk.Job("pyv001-hook-job", image=image, command=["true"])
            cluster.deploy(hook, job).wait_ready(timeout="20s")
            result = cluster.webhooks.test(hook.id)
            assert result.ok, result.message
            assert events.get(timeout=10) == ("webhook.test", 0, "/events")
            attempt = cluster.jobs.run(job.id)
            assert cluster.jobs.runs.wait(attempt.id, timeout="30s").state == "succeeded"
            kind, event_id, path = events.get(timeout=20)
            assert kind == "run.succeeded" and event_id > 0 and path == "/events"
            emit("isolated signed webhook", test_status=204, event=kind, event_id=event_id, verified=True)
        finally:
            server.shutdown()
            thread.join()
            cluster.webhooks.remove("pyv001-hook")
            cluster.jobs.remove("pyv001-hook-job")
            cluster.secrets.remove(secret_name)


def run_examples(cluster, args):
    quickstart, concepts = blocks("README.md")
    reviewed, budget, override, files, jobs = blocks("sdk/python/README.md")
    aws, = blocks("aws-handler/README.md")
    scope = {
        "App": App, "Route": Route, "fixture_image": args.image, "fixture_web": WEB,
        "fixture_secret": secrets.token_hex(24),
    }

    outputs = run_block(web_source(quickstart), scope)
    pod, = cluster.apps.pods("web")
    assert pod.state == "ready" and pod.reserved_cpu == pod.max_cpu == 0.25
    assert outputs == ["0 ready 0.25 0.25"]
    emit("root quickstart", printed=outputs, image=args.image)
    route_probe(args)

    outputs = run_block(web_source(reviewed), scope)
    assert scope["result"].state == "succeeded" and "finished" in outputs
    assert "report" in {change.resource_id for change in scope["preview"].changes}
    emit("SDK reviewed deploy and manual job", deployment=scope["deployment"].id,
         state=scope["result"].state, log="finished")
    cluster.jobs.remove("report")
    cluster.apps.remove("web")

    run_block(fixture_image(concepts), scope)
    api_spec, worker_spec, report_spec = (scope[name].to_dict() for name in ("api", "worker", "report"))
    assert api_spec["scale"] == 3 and api_spec["reserved_cpu"] == 0.5 and api_spec["max_cpu"] == 2
    assert worker_spec["port"] is None and worker_spec["max_runtime"] == 7_200_000
    assert report_spec["schedule"] == "0 3 * * *"
    emit("root apps, jobs and resources", api=api_spec, worker=worker_spec, report=report_spec)

    scope["fixture_worker"] = ["sh", "-ec", "trap 'exit 0' TERM; while :; do sleep 1; done"]
    run_block(fixture_image(budget), scope, [('image=fixture_image, port=None',
                                            'image=fixture_image, port=None, command=fixture_worker')])
    outputs = run_block(override, scope, [('cluster.deploy(worker)',
                                           'cluster.deploy(worker).wait_ready(timeout="90s")')])
    worker = scope["status"]
    assert worker.ready_pods == worker.desired_pods == 3
    assert worker.started_at and worker.expires_at
    assert (worker.expires_at - worker.started_at).total_seconds() == 10_800
    cleared = cluster.apps.status("worker")
    assert cleared.started_at == worker.started_at and cleared.expires_at is None
    assert len(outputs) == 1
    emit("SDK replica budget and live override", ready_pods=worker.ready_pods,
         started_at=worker.started_at.isoformat(), expires_at=worker.expires_at.isoformat(), cleared=True)
    cluster.apps.remove("worker")

    cluster.secrets.set("tls-key", scope["fixture_secret"])
    db = App("db", image=args.image, port=80, command=WEB)
    statsd = App("statsd", image=args.image, port=8125, command=[
        "sh", "-ec", 'exec httpd -f -p "$PORT" -h /tmp',
    ])
    cluster.deploy(db, statsd).wait_ready(timeout="75s")
    scope["file_probe"] = ["sh", "-ec", """
        test "$(cat /app/config.ini)" = mode=production
        test "$(cat /run/keys/key.pem)" = "$FIXTURE_SECRET"
        echo writable > /cache/sentinel
        test "$(cat /cache/sentinel)" = writable
        host=0.db.internal
        for i in $(seq 1 30); do
            if [ "$(wget -T 2 -qO- "http://$host/" || true)" = pyv001-ready ]; then
                wget -T 2 -qO- "http://db.internal/" | grep -Fxq pyv001-ready
                nslookup statsd.internal >/dev/null
                echo files-grants-storage-ok >/tmp/index.html
                exec httpd -f -p "$PORT" -h /tmp
            fi
            sleep 1
        done
        exit 1
    """]
    run_block(fixture_image(files), scope, [('image=fixture_image,',
              'image=fixture_image, port=80, health="/", command=file_probe, env={"FIXTURE_SECRET": Secret("tls-key")},')])
    cluster.deploy(scope["api"]).wait_ready(timeout="75s")
    assert {(s.kind, s.id, s.protocol) for s in cluster.apps.sources("db")} == {("app", "api", "tcp")}
    assert {(s.kind, s.id, s.protocol) for s in cluster.apps.sources("statsd")} == {("app", "api", "udp")}
    assert not cluster.volumes.list(state="retained")
    emit("SDK files, grants and data", literal_file=True, secret_file=True, ephemeral_mount=True,
         service_dns=["db.internal", "0.db.internal", "statsd.internal"], tcp_http=True, udp_grant=True)
    for app in ("api", "statsd", "db"):
        cluster.apps.remove(app)
    cluster.secrets.remove("tls-key")

    run_block(fixture_image(jobs), scope)
    cluster.deploy(scope["nightly"], scope["observer"]).wait_ready(timeout="20s")
    nightly, observer = (cluster.jobs.get(name) for name in ("nightly", "audit"))
    assert nightly.schedule == "0 3 * * *" and observer.on == ("machine.idle",)
    assert not observer.infrastructure
    run = cluster.jobs.run(nightly.id)
    assert cluster.jobs.runs.wait(run.id, timeout="30s").state == "succeeded"
    assert list(cluster.jobs.runs.logs(run.id))
    emit("SDK runs and permissions", schedule=nightly.schedule, on=list(observer.on),
         infrastructure=observer.infrastructure, manual_run_state="succeeded")
    for job in ("nightly", "audit"):
        cluster.jobs.remove(job)

    webhook_probe(cluster, args, args.image)

    # This one-controller fixture has no worker to become idle and no live app,
    # shortage or volume to trigger an infrastructure attempt.
    assert len(cluster.machines.list()) == 1
    assert not cluster.apps.list() and not cluster.volumes.list() and not cluster.jobs.list()
    os.environ["NCA_AWS_IMAGE"] = args.provider_image
    run_block(aws, scope)
    aws_job = cluster.jobs.get("aws")
    wire = aws_job.to_dict()
    assert wire["image"] == args.provider_image and wire["infrastructure"] is True
    assert wire["on"] == ["capacity.needed", "machine.idle", "volume.*"]
    assert wire["reserved_cpu"] == 0.1 and wire["reserved_memory"] == 128 * 1024**2
    assert wire["timeout"] == 900_000 and wire["id"] == "aws"
    assert not cluster.jobs.runs.list(aws_job.id)
    emit("AWS factory registration", image=wire["image"], job_id=wire["id"], on=wire["on"],
         reserved_cpu=wire["reserved_cpu"], reserved_memory=wire["reserved_memory"],
         timeout_ms=wire["timeout"], attempts=0)
    cluster.jobs.remove(aws_job.id)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("endpoint", "image", "provider-image", "fixture-network", "controller", "dns-server",
                 "webhook-address"):
        parser.add_argument(f"--{flag}", required=True)
    for flag in ("key-file", "webhook-cert", "webhook-key"):
        parser.add_argument(f"--{flag}", type=Path, required=True)
    args = parser.parse_args()
    subnet = os.environ.get("LIVE_SUBNET_PREFIX", "172.31.234")
    prefix = os.environ.get("LIVE_PREFIX", "nca-v3pkg")
    for image in (args.image, args.provider_image):
        assert re.fullmatch(re.escape(subnet) + r"\.\d+:5000/[a-z/]+@sha256:[0-9a-f]{64}", image)
    assert args.endpoint == f"https://{subnet}.11:7400"
    assert args.controller == f"{prefix}-m1" and args.fixture_network == f"{prefix}-net"
    assert args.dns_server == f"{subnet}.27" and args.webhook_address == f"{subnet}.1"
    dist = metadata.distribution("nabedra-container-apps")
    assert sdk.__version__ == dist.version == "1.2.0"
    assert Path(sdk.__file__).resolve() == Path(dist.locate_file("nabedra_container_apps/__init__.py")).resolve()
    os.environ["NCA_ENDPOINT"] = args.endpoint
    os.environ["NCA_API_KEY"] = args.key_file.read_text().strip()
    with Cluster.from_env() as cluster:
        status = cluster.status()
        assert not cluster.apps.list() and not cluster.jobs.list()
        emit("fixture", sdk_version=dist.version, cluster_id=status.id, controller=args.controller)
        try:
            run_examples(cluster, args)
        except Exception:
            cluster.webhooks.remove("pyv001-hook")
            for name in ("api", "worker", "web", "statsd", "db"):
                cluster.apps.remove(name)
            for name in ("report", "nightly", "audit", "pyv001-hook-job", "aws"):
                cluster.jobs.remove(name)
            for name in ("tls-key", "pyv001-webhook-key"):
                cluster.secrets.remove(name)
            raise
        assert not cluster.apps.list() and not cluster.jobs.list()
        assert not cluster.webhooks.list() and not cluster.secrets.list()
        emit("cleanup", apps=0, jobs=0, webhooks=0, secrets=0)


if __name__ == "__main__":
    main()
