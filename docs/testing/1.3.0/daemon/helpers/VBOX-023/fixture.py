"""Private signed runtime and one controller for VBOX-023."""

from contextlib import closing, contextmanager
import functools
import http.client
import http.server
import json
from pathlib import Path
import socket
import ssl
import subprocess as sp
import threading
import time

HOME = Path.cwd() / "ready"


class Local(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(self.timeout)
        self.sock.connect(str(HOME / "nca.sock"))


def api(path, body=None, *, polling=False):
    headers = {"Content-Type": "application/json", "X-NCA-API-Version": "3"}
    with closing(Local("localhost", timeout=65)) as conn:
        payload = None if body is None else json.dumps(body)
        conn.request("GET" if body is None else "POST", "/v3/" + path, payload, headers)
        response = conn.getresponse()
        data = json.loads(response.read())
        if polling and response.status in (401, 403, 404, 409, 502, 503):
            return {}
        if not 200 <= response.status < 300:
            raise RuntimeError("local API", response.status, data.get("code"))
        return data


def wait_for_machine(proc, expected):
    assert proc.stdout.readline() == b"started\n"
    deadline = time.monotonic() + 180
    last = None
    while time.monotonic() < deadline:
        assert proc.poll() is None
        try:
            machine = api("machines/0000000000000001", polling=True)
        except (OSError, http.client.HTTPException):
            machine = {}
        fact = machine.get("sandboxes")
        if fact and fact != last:
            print("machine", fact)
            last = fact
        if machine.get("state") == "active" and fact == expected:
            return
        time.sleep(.15)
    raise RuntimeError("machine readiness deadline")


@contextmanager
def controller():
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory="good")
    with http.server.ThreadingHTTPServer(("10.90.24.1", 8443), handler) as server:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain("server.crt", "server.key")
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        proc = sp.Popen(["./host", HOME], stdin=sp.PIPE, stdout=sp.PIPE, stderr=sp.DEVNULL)
        try:
            wait_for_machine(proc, "install xfsprogs for mkfs.xfs")
            api("deploy", {"resources": [{"kind": "updates", "spec": {
                "automatic": False, "source": "https://10.90.24.1:8443"}}]})
            Path("bin/mkfs.xfs").symlink_to(Path.cwd() / "formatter")
            proc.stdin.write(b"\n")
            proc.stdin.flush()
            wait_for_machine(proc, "ready")
            key = api("tokens", {"scope": "admin"})
            api("tokens/" + key["id"] + ":confirm", {})
            yield key["value"]
        finally:
            proc.communicate(input=b"\n", timeout=40)
            server.shutdown()
            assert proc.returncode == 0
