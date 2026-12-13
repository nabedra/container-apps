#!/usr/bin/env python3
"""Verify positive signed delivery and separate callback authentication locally."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Queue
import ssl
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
from uuid import uuid4

from nabedra_container_apps import App, Secret, Volume, Webhook
from nabedra_container_apps.webhook import verify

from callbacks import Device, containers, open_operation, poll
from v3_fixture import FIXTURE, Http, IMAGE, SUBNET, VOTERS, WORK, emit, local, sdk, spec


@contextmanager
def receiver(namespace):
    ip = f"{SUBNET}.1"
    deliveries = Queue()
    trust_path = f"/usr/local/share/ca-certificates/{namespace}.crt"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, _format, *_args):
            pass

        def do_POST(self):
            if self.path != f"/{namespace}":
                self.send_error(404)
                return
            body = self.rfile.read(int(self.headers["Content-Length"]))
            deliveries.put((body, self.headers))
            self.send_response(204)
            self.end_headers()

    def restart():
        http = Http("m2")
        status = http.ok("GET", "cluster/status")
        old = f"m{int(status['leader_id'])}"
        for node in (*[n for n in VOTERS if n != old], old):
            local(node, "systemctl", "restart", "nca")
            poll(lambda: Http(node).ok("GET", "cluster/status")["quorum_available"], 35)

    with TemporaryDirectory(prefix="vrun-hook-") as directory:
        path = Path(directory)
        key, cert, root_key, root = [path / f"{name}.pem" for name in ("key", "cert", "root-key", "root")]
        request = path / "request.pem"
        extensions = path / "server.ext"
        extensions.write_text(
            "basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\n"
            f"extendedKeyUsage=serverAuth\nsubjectAltName=IP:{ip}\n"
        )
        for operation in [
            ["req", "-new", "-x509", "-nodes", "-newkey", "rsa:2048", "-subj", f"/CN={namespace}-ca",
             "-days", "1", "-addext", "basicConstraints=critical,CA:TRUE",
             "-addext", "keyUsage=critical,keyCertSign,cRLSign", "-keyout", root_key, "-out", root],
            ["req", "-new", "-nodes", "-newkey", "rsa:2048", "-subj", f"/CN={namespace}",
             "-keyout", key, "-out", request],
            ["x509", "-req", "-in", request, "-CA", root, "-CAkey", root_key, "-CAcreateserial",
             "-days", "1", "-sha256", "-extfile", extensions, "-out", cert],
        ]:
            subprocess.run(["openssl", *operation], capture_output=True, timeout=30, check=True)
        server = ThreadingHTTPServer((ip, 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        started = Thread(target=server.serve_forever, daemon=True)
        started.start()
        installed = []
        try:
            for node in VOTERS:
                local(node, "test", "!", "-e", trust_path)
                local(node, "sh", "-ec", 'cat > "$1"; update-ca-certificates',
                      "trust", trust_path, data=root.read_bytes())
                installed.append(node)
            restart()
            yield f"https://{ip}:{server.server_port}/{namespace}", deliveries
        finally:
            server.shutdown()
            server.server_close()
            for node in installed:
                local(node, "sh", "-ec", 'rm -f -- "$1"; update-ca-certificates', "untrust", trust_path)
            if installed:
                restart()


def signed(deliveries, signing_secret, event, row):
    body, headers = deliveries.get(timeout=35)
    verified = verify(body, headers, secret=signing_secret)
    assert str(verified.id) == str(event["id"])
    assert verified.type == event["type"] and verified.data["request_id"] == row["request_id"]
    assert headers.get("Authorization") is None
    identity = headers.get("X-NCA-Delivery-Id")
    assert identity
    return identity


def main():
    assert FIXTURE == "nca-v3check" and SUBNET == "172.31.238"
    name = f"vrun4-{uuid4().hex[:8]}-sign"
    workload = App(name, image=IMAGE, port=None, command=["sleep", "1800"],
                   reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="1s",
                   volumes={"/data": Volume("disk", type="persistent", size="128Mi")})
    signing = uuid4().hex + uuid4().hex
    http = Http("m2")
    provider = Device(name)
    machine = None
    volume = None
    emit("fixture", sha256=(WORK / "candidate.sha256").read_text().split()[0],
         voters=http.ok("GET", "cluster/status")["voter_ids"])
    with receiver(name) as (url, deliveries), sdk() as cluster:
        cluster.secrets.set(name, signing)
        credential = cluster.tokens.create(scope="infrastructure", expires_in="10m")
        assert credential.scope == "infrastructure" and credential.value and credential.value != http.key
        callback = Http("m4", credential.value, tls_key=http.key)
        try:
            webhook = Webhook(name, url=url, events=["volume.*"], secret=Secret(name), infrastructure=True)
            http.ok("POST", "deploy", {"resources": [spec("app", workload), spec("webhook", webhook)]})
            event, row = open_operation(http, name, "create")
            volume = row["volume_id"]
            machine = f"m{int(row['machine_id'])}"
            delivery = signed(deliveries, signing, event, row)
            device, _ = provider.allocate(machine)
            created = callback.ok("POST", f"volumes/{row['request_id']}:done",
                                  {"external_id": f"fixture-{name}", "device": device})
            assert created == {"applied": True}
            poll(lambda: containers(name))
            assert http.ok("GET", f"volumes/{volume}")["state"] == "available"
            emit("designated webhook delivered and completion applied", delivery_id=delivery,
                 event=event["id"], operation="create", request=row["request_id"], volume=volume,
                 delivery_signed=True, separate_api_principal=credential.id)

            http.ok("DELETE", f"apps/{name}")
            event, row = open_operation(http, name, "detach")
            delivery = signed(deliveries, signing, event, row)
            provider.release(machine, volume)
            assert callback.ok("POST", f"volumes/{row['request_id']}:done", {}) == {"applied": True}
            assert http.ok("GET", f"volumes/{volume}")["state"] == "retained"
            emit("designated webhook delivered and completion applied", delivery_id=delivery,
                 event=event["id"], operation="detach", request=row["request_id"], volume=volume)

            http.ok("DELETE", f"volumes/{volume}")
            event, row = open_operation(http, name, "delete")
            delivery = signed(deliveries, signing, event, row)
            assert callback.ok("POST", f"volumes/{row['request_id']}:done", {}) == {"applied": True}
            assert http.call("GET", f"volumes/{volume}")[0] == 404
            emit("designated webhook delivered and completion applied", delivery_id=delivery,
                 event=event["id"], operation="delete", request=row["request_id"], volume=volume)
        finally:
            http.call("DELETE", f"apps/{name}")
            if volume:
                status, row, _ = http.call("GET", f"volumes/{volume}")
                if status == 200 and row["state"] == "creating":
                    http.call("POST", f"volumes/{row['request_id']}:failed", {"message": "fixture cleanup"})
                if machine in provider.nodes:
                    _, row = open_operation(http, name, "detach")
                    provider.release(machine, volume)
                    http.ok("POST", f"volumes/{row['request_id']}:done", {})
                status, row, _ = http.call("GET", f"volumes/{volume}")
                if status == 200 and row["state"] == "retained":
                    http.ok("DELETE", f"volumes/{volume}")
                    _, delete = open_operation(http, name, "delete")
                    http.ok("POST", f"volumes/{delete['request_id']}:done", {})
            if machine and machine not in provider.nodes:
                provider.remove_file(machine)
            assert http.call("DELETE", f"webhooks/{name}")[0] in (200, 204, 404)
            cluster.tokens.revoke(credential.id)
            cluster.secrets.remove(name)
            emit("cleanup", namespace=name)


if __name__ == "__main__":
    main()
