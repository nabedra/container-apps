"""VBOX-013. Use run.sh to set up the private bridge, registry and KVM host."""

import base64
import http.server
import json
import os
from pathlib import Path
import secrets
import subprocess as sp
import sys
import threading
import time
import traceback

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "VBOX-023"), str(HERE.parents[5] / "sdk/python/src")]
from fixture import controller
from private import publish
from nabedra_container_apps import Cluster, ConflictError, ForbiddenError, Login, PrivateImage, Secret

AUTH = Path(sys.argv[1])
SIZE = dict(cpu=1, memory="1Gi", disk="2Gi")
LABELS = {"team": "fixture"}
CALLS = []


class Counter(http.server.BaseHTTPRequestHandler):
    """Single threaded, one call per script. Fail the retry case once."""

    def log_message(self, *_):
        pass

    def do_GET(self):
        if self.path not in ("/a", "/b", "/retry"):
            self.send_error(404)
            return
        CALLS.append(self.path)
        result = "fail" if self.path == "/retry" and CALLS.count("/retry") == 1 else "ok"
        print("setup call", len(CALLS), self.path, result)
        body = f"{result} {len(CALLS)}".encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def script(case):
    gateway = Path("gateway").read_text()
    return f"""exec /usr/local/bin/python3 - <<'PY'
import http.client, os, sys
c = http.client.HTTPConnection("{gateway}", 53, timeout=10)
c.request("GET", "/{case}")
answer, number = c.getresponse().read().decode().split()
assert os.environ["SETUP_INPUT"]
with open("/marker", "w") as out:
    print("{case}", number, sys.version_info.minor, file=out)
sys.exit(19 if answer == 'fail' else 0)
PY
"""


def connect(key):
    return Cluster("10.90.23.1:7400", api_key=key, timeout="65s")


def verify(box, expected, count):
    result = box.run("cat /marker")
    print(box.name, "command exit", result.exit_code, "marker matches", result.stdout == expected,
          "expected", expected.strip(), "counter", len(CALLS))
    assert result.exit_code == 0 and result.stdout == expected and len(CALLS) == count


def controls(admin, options, populated):
    for missing, granted in [("image", "setup-input"), ("secret", "registry-login")]:
        token = admin.tokens.create(scope="sandbox", labels=LABELS, secrets=[granted])
        name = "deny-" + missing
        try:
            with connect(token.value) as other:
                try:
                    other.sandboxes.create(name, **options)
                except ForbiddenError as error:
                    denied = error.status
                else:
                    denied = 200
                try:
                    other.sandboxes.get(populated.name).read("/marker")
                except ForbiddenError as error:
                    read = error.status
                else:
                    read = 200
                allocated = any(box.name == name for box in admin.sandboxes.list())
                print("deny", missing, "create", denied, "read marker", read,
                      "allocated", allocated, "counter", len(CALLS))
                assert (denied, read, allocated, len(CALLS)) == (403, 403, False, 1)
        finally:
            admin.tokens.revoke(token.id)


def private_cases(admin):
    tag = (AUTH / "tag").read_text()
    first_pin = (AUTH / "pins").read_text().strip()
    registry = tag.split("/")[0]
    auth = json.loads((AUTH / "config.json").read_text())["auths"][registry]["auth"]
    password = base64.b64decode(auth).decode().split(":", 1)[1]
    admin.secrets.set("registry-login", password)
    admin.secrets.set("setup-input", secrets.token_hex(18))
    login = Login(username="fixture", password=Secret("registry-login"))
    options = dict(image=PrivateImage(tag, credentials=login), setup=script("a"),
                   env={"SETUP_INPUT": Secret("setup-input")}, labels=LABELS, **SIZE)
    allowed = admin.tokens.create(scope="sandbox", labels=LABELS, secrets=["registry-login", "setup-input"])
    with connect(allowed.value) as client:
        boxes = client.sandboxes
        with boxes.create("first", **options) as first:
            verify(first, "a 1 13\n", 1)
            with boxes.create("second", **options) as second:
                verify(second, "a 1 13\n", 1)
                write = first.run("echo later >/late && cat /late")
                absent = second.run("test ! -e /late && echo absent")
                print("first write", write.exit_code, "first readback", write.stdout == "later\n",
                      "second absent", absent.exit_code == 0 and absent.stdout == "absent\n")
                assert write.exit_code == absent.exit_code == 0
                assert write.stdout == "later\n" and absent.stdout == "absent\n"
            controls(admin, options, first)

        options["setup"] = script("b")
        with boxes.create("new-script", **options) as changed:
            verify(changed, "b 2 13\n", 2)
        assert publish(AUTH, tag, "python:3.11-alpine") != first_pin
        with boxes.create("new-digest", **options) as moved:
            verify(moved, "b 3 11\n", 3)

        options["setup"] = script("retry")
        try:
            boxes.create("failure", **options)
        except ConflictError as exc:
            reported = "setup failed" in exc.message
            print("failed setup", exc.status, "explicit setup error", reported, "counter", len(CALLS))
            assert reported and exc.status == 409 and len(CALLS) == 4
        else:
            raise AssertionError("unsuccessful setup accepted")
        with boxes.create("retry", **options) as retry:
            verify(retry, "retry 5 11\n", 5)
        assert CALLS == ["/a", "/b", "/b", "/retry", "/retry"]


def minimal(admin):
    # VBOX-024/prepare.sh moves the public tag to BusyBox after signing.
    image = Path("repository").read_text().strip() + ":default"
    with admin.sandboxes.create("minimal", image=image, **SIZE) as box:
        result = box.run("/bin/busybox true && test ! -e /lib/systemd/systemd && "
                         "test ! -e /usr/lib/systemd/systemd && echo minimal")
        pid = int(sp.check_output(["systemctl", "show", "nca-sandbox@" + box.id + ".service",
                                   "-p", "MainPID", "--value"]))
        live = pid > 1 and Path("/proc", str(pid), "exe").samefile(
            "ready/data/sandbox-runtime/1.3.0/cloud-hypervisor")
        policy = sp.run(["nft", "list", "chain", "inet", "nca", "vm_source"],
                        capture_output=True).returncode == 0
        print("BusyBox exit", result.exit_code, "without systemd", result.stdout == "minimal\n",
              "live Cloud Hypervisor", live, "vm_source installed", policy)
        assert result.exit_code == 0 and result.stdout == "minimal\n" and live and policy


def report(stage, exc):
    frames = traceback.extract_tb(exc.__traceback__)
    message = getattr(exc, "message", "")
    reason = next((s for s in ("sandbox network unavailable", "setup failed", "sandbox did not start",
                                "sandbox assignment ended", "check sandbox secret permissions")
                   if s in message), "unclassified")
    print(stage, type(exc).__name__, getattr(exc, "status", None), reason,
          [(Path(f.filename).name, f.lineno) for f in frames[-6:]], "counter", len(CALLS))


def main():
    while os.getloadavg()[0] >= 8:
        time.sleep(2)
    print("load", os.getloadavg()[0])
    failed = []
    with controller() as key, connect(key) as admin:
        with http.server.HTTPServer((Path("gateway").read_text(), 53), Counter) as counter:
            threading.Thread(target=counter.serve_forever, daemon=True).start()
            for check in (minimal, private_cases):
                try:
                    check(admin)
                except Exception as exc:
                    report(check.__name__, exc)
                    failed.append(check.__name__)
            counter.shutdown()
    if failed:
        sys.exit(1)
    print("VBOX-013 PASS")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        report("fixture", exc)
        sys.exit(1)
