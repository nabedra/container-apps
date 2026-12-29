"""VBOX-006. Run only through run.sh on a private KVM host."""
import base64
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import secrets
import subprocess as sp
import sys
import time
import traceback

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent / "VBOX-023"), str(HERE.parents[5] / "sdk/python/src")]
from fixture import controller
from nabedra_container_apps import App, Cluster, Job, Secret, ValidationError

SIZE = dict(cpu=1, memory="1Gi", disk="2Gi")
ROOT = "/usr/local/share/ca-certificates/nca-sandbox.crt"
BUNDLE = "/etc/ssl/certs/ca-certificates.crt"
MARKER = b"vbox6-" + secrets.token_hex(24).encode()
BASIC = base64.b64encode(b"id:" + MARKER)
PATTERNS = json.dumps([[data[:n].decode(), len(data), sha256(data).hexdigest()]
                       for data, n in [(MARKER, 6), (BASIC, 12)]])
RESTRICTED = Secret("fixture", only_for=["exact.test"])
returned = []


@contextmanager
def endpoints():
    args = ["nsenter", "--net=/run/netns/" + os.environ["ORIGIN"], "python3", "-I", "-B", "-u",
            HERE / "listener.py"]
    with Path("counts").open("w") as out:
        proc = sp.Popen(args, stdin=sp.PIPE, stdout=out, stderr=sp.DEVNULL)
        try:
            proc.stdin.write(MARKER + b"\n")
            proc.stdin.close()
            until(lambda: Path("counts").read_text().startswith("ready"), proc)
            yield
        finally:
            proc.terminate()
            proc.wait(timeout=10)


def until(ready, proc=None):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if ready():
            return
        if proc:
            assert proc.poll() is None
        time.sleep(.2)
    raise TimeoutError()


def receiver():
    rows = Path("counts").read_text().splitlines()[1:]
    expected = [("/echo", 1), ("/basic", 1), ("/plain", 0), ("/second", 0), ("/redirect", 1), ("/follow", 0)]
    print("requests", len(rows))
    assert len(rows) == len(expected)
    for row, (path, allowed) in zip(rows, expected):
        name, counts = json.loads(row)
        assert path == name and all(type(v) is int for v in counts)
        print(path, "real header, real body, header equals body", *counts)
        assert counts == [allowed, 0, 1 - allowed]


def rejected():
    for resource in (App, Job):
        try:
            resource("reject", image="python:3.12-slim", env={"ACCESS": RESTRICTED})
        except ValidationError as error:
            assert "only_for" in str(error)
            print(resource.__name__, "only_for rejected before deployment", 1)
        else:
            raise AssertionError()


def found(data):
    return data.count(MARKER) + data.count(BASIC)


def run(box, command):
    response = box.run(command, timeout="90s")
    returned.extend([response.stdout.encode(), response.stderr.encode()])
    if response.exit_code:
        diagnostics(response.stderr)
        raise AssertionError()
    return json.loads(response.stdout)


def diagnostics(data):
    print("guest error lines", re.findall(r'File "/fixture/\w+\.py", line (\d+)', data))
    for name in ["PermissionError", "SSLCertVerificationError", "TimeoutError", "OSError", "TypeError",
                 "RemoteDisconnected", "AssertionError", "FileNotFoundError", "ConnectionResetError"]:
        if name in data:
            print(name)


def trust(first, second):
    a, b = first.read(ROOT), second.read(ROOT)
    assert a and b and a != b and first.id != second.id
    print("distinct guest roots", 2)
    for guest, peer, local, foreign in [(first, second, a, b), (second, first, b, a)]:
        bundle = guest.read(BUNDLE)
        assert local in bundle and foreign not in bundle
        guest.write("/fixture/peer.crt", peer.read(BUNDLE))
        guest.write("/fixture/client.py", (HERE / "client.py").read_text())
        result = run(guest, "python3 /fixture/client.py trust")
        print(guest.name, "TLS own, peer, stand-in", *result)
        assert result == [1, 0, 1]


def inspect(box, phase):
    env, files, memory = run(box, "python3 /fixture/scan.py " + phase)
    print(phase, "environment entries, matches", *env)
    print(phase, "regular files, bytes, matches", *files)
    print(phase, "client memory regions, bytes, matches", *memory)
    assert env[0] and files[1] and memory[1]
    logs = [cmd.logs().encode() for cmd in box.commands.list()]
    assert any(b"received 6" in log for log in logs)
    log_hits = sum(map(found, logs))
    print(phase, "command logs, bytes, matches", len(logs), sum(map(len, logs)), log_hits)
    responses = box.read("/fixture/responses", binary=True)
    returned.append(responses)
    masked = b"Bearer " + b"*" * len(MARKER)
    hits = sum(map(found, returned))
    print(phase, "returned bytes, matches, masked echoes", sum(map(len, returned)), hits, responses.count(masked))
    assert responses.count(masked) == 2
    assert env[-1] == files[-1] == memory[-1] == hits == log_hits == 0
    returned.clear()


def exercise(first):
    first.write("/fixture/origin-ca.crt", Path("ca.crt").read_text())
    first.write("/fixture/scan.py", (HERE / "scan.py").read_text())
    first.write("/fixture/patterns", PATTERNS)
    client = first.start("exec python3 -u /fixture/client.py requests")
    try:
        until(lambda: client.logs().startswith("received 6"))
        receiver()
        inspect(first, "used")
        first.sleep()
        assert first.state == "asleep"
        print("asleep", 1)
        inspect(first, "woken")
        with first.fork("copy") as copy:
            assert copy.id != first.id
            inspect(copy, "forked")
    except Exception:
        diagnostics(client.logs())
        raise


def main():
    assert sys.argv[1:] in ([], ["--remaining"])
    remaining = bool(sys.argv[1:])
    while os.getloadavg()[0] >= 8:
        time.sleep(2)
    print("load", os.getloadavg()[0])
    if remaining:
        print("remaining scenarios only")
    else:
        rejected()
    with endpoints(), controller() as key, Cluster("10.90.23.1:7400", api_key=key, timeout="150s") as admin:
        admin.secrets.set("fixture", MARKER.decode())
        create = admin.sandboxes.create
        try:
            with create("first", env={"ACCESS": RESTRICTED}, **SIZE) as first:
                if remaining:
                    first.write("/fixture/client.py", (HERE / "client.py").read_text())
                else:
                    with create("second", env={"ACCESS": RESTRICTED}, **SIZE) as second:
                        trust(first, second)
                exercise(first)
        finally:
            with create("control", env={"ACCESS": Secret("fixture")}, **SIZE) as control:
                control.write("/fixture/scan.py", (HERE / "scan.py").read_text())
                control.write("/fixture/patterns", PATTERNS)
                fields, matches = run(control, "python3 /fixture/scan.py control")
                print("unrestricted environment entries, matches", fields, matches)
                assert matches == 1
    print("VBOX-006 remaining scenarios passed" if remaining else "VBOX-006 PASS")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        frames = traceback.extract_tb(exc.__traceback__)
        print(type(exc).__name__, getattr(exc, "status", None),
              [(Path(f.filename).name, f.lineno) for f in frames[-8:]])
        for reason in ("sandbox network unavailable", "sandbox did not start", "no machine has room",
                       "sandbox assignment ended", "invalid image", "not ready", "sandbox failed"):
            if reason in str(exc):
                print(reason)
        sys.exit(1)
