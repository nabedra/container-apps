"""VBOX-006. Run only through run.sh on a private KVM host.

Matches are printed in pairs: the restricted secret, which must be zero, and a known value put
where the search looks, which must not be."""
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
import threading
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
KNOWN = b"known-" + secrets.token_hex(24).encode()
PATTERNS = json.dumps([[[data[:n].decode(), len(data), sha256(data).hexdigest()] for data, n in group]
                       for group in ([(MARKER, 6), (BASIC, 12)], [(KNOWN, 6)])])
BOXES = Path("ready/data/sandboxes/boxes")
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
    return data.count(MARKER) + data.count(BASIC), data.count(KNOWN)


def total(parts):
    return tuple(map(sum, zip(*map(found, parts))))


def run(box, command):
    response = box.run(command, timeout="180s")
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


def inspect(box, phase, client):
    """The five searches, and who answers for the client."""
    env, files, (identity, own), (number, ram, environs) = run(
        box, "KNOWN=$(cat /fixture/known) python3 /fixture/scan.py " + phase)
    print(phase, "client boot, pid, identity", identity[0], identity[1], sha256(identity[2].encode()).hexdigest()[:12])
    print(phase, "environment of a new command: entries, matches", *env)
    print(phase, "environment of", number, "processes: entries, matches", *environs)
    print(phase, "regular files, bytes, matches", *files)
    print(phase, "client memory regions, bytes, skipped, matches", *own)
    print(phase, "memory of", number, "processes: regions, bytes, skipped, matches", *ram)
    commands = box.commands.list()
    same = [cmd for cmd in commands if cmd.id == client.id]
    print(phase, "client command listed and running", len(same) == 1 and same[0].exit_code is None)
    assert len(same) == 1 and same[0].exit_code is None
    logs = [cmd.logs().encode() for cmd in commands]
    assert any(b"received 6" in log for log in logs)
    log_hits = total(logs)
    print(phase, "command logs, bytes, matches", len(logs), sum(map(len, logs)), *log_hits)
    responses = box.read("/fixture/responses", binary=True)
    returned.extend([responses, box.read("/fixture/known", binary=True)])
    masked = b"Bearer " + b"*" * len(MARKER)
    hits = total(returned)
    print(phase, "returned bytes, matches", sum(map(len, returned)), *hits, "masked echoes", responses.count(masked))
    assert responses.count(masked) == 2
    for clear, known in (env[1:], environs[1:], files[2:], own[3:], ram[3:], log_hits, hits):
        assert clear == 0 and known > 0
    returned.clear()
    return identity


def checkpoint(box, label):
    """All of the guest's memory, as the host keeps it while the guest is asleep."""
    unit = "nca-sandbox@" + box.id + ".service"
    active = sp.run(["systemctl", "is-active", unit], capture_output=True, text=True).stdout.strip()
    path = BOXES / box.id / "checkpoint/memory-ranges"
    size, hits, tail = 0, (0, 0), b""
    with path.open("rb") as file:
        while chunk := file.read(1 << 24):
            size += len(chunk)
            hits = [a + b - c for a, b, c in zip(hits, found(tail + chunk), found(tail))]
            tail = (tail + chunk)[-256:]
    print(label, "asleep: state", box.state, "engine unit", active, "saved memory bytes, matches", size, *hits)
    assert box.state == "asleep" and active != "active"
    return hits


@contextmanager
def engine():
    """What the daemon asks its VM engine, without any other content."""
    pid = next(p.name for p in Path("/proc").iterdir() if p.name.isdigit()
               and os.path.realpath(p / "exe") == str(Path("host").resolve()))
    proc = sp.Popen(["strace", "-qq", "-f", "-s", "2048", "-e",
                     "trace=read,write,readv,writev,recvfrom,recvmsg,sendto,sendmsg", "-p", pid],
                    stderr=sp.PIPE)
    seen = []

    def collect():
        for line in proc.stderr:
            if MARKER in line:
                continue
            if op := re.search(rb"(?:GET|PUT) /api/v1/(vmm?\.[a-z.-]+)", line):
                mode = re.search(rb"OnDemand|CopyOnWrite", line)
                seen.append(" ".join(m.decode() for m in (op[1], mode and mode[0]) if m))
            elif bad := re.search(rb"HTTP/1\.[01] ([45]\d\d)(.{0,600})", line):
                body = re.search(rb"\[.*\]", bad[2])
                seen.append("answer " + bad[1].decode() + (" " + body[0].decode(errors="replace") if body else ""))
    reader = threading.Thread(target=collect)
    reader.start()
    try:
        time.sleep(.2)
        yield
    finally:
        proc.terminate()
        proc.wait(timeout=5)
        reader.join()
        print("engine requests", [op for i, op in enumerate(seen) if i == 0 or op != seen[i - 1]][:40])


def journal(box, since):
    """For a guest that did not go on: its unit and what the kernel said of it."""
    unit = "nca-sandbox@" + box.id + ".service"
    for args in (["-u", unit], ["-k", "--grep", "nca-sandbox|oom|cloud-hyp"]):
        out = sp.run(["journalctl", "--since", "@" + str(int(since)), "--no-pager", "-o", "short-iso-precise",
                      *args], capture_output=True, text=True).stdout
        print(*[line[:300] for line in out.splitlines()[-25:] if MARKER.decode() not in line], sep="\n")


def exercise(first):
    first.write("/fixture/origin-ca.crt", Path("ca.crt").read_text())
    first.write("/fixture/scan.py", (HERE / "scan.py").read_text())
    first.write("/fixture/patterns", PATTERNS)
    first.write("/fixture/known", KNOWN)
    client = first.start("exec python3 -u /fixture/client.py requests")
    began = time.time()
    try:
        until(lambda: client.logs().startswith("received 6"))
        receiver()
        before = inspect(first, "used", client)
        first.sleep()
        clear, known = checkpoint(first, "first")
        assert clear == 0 and known > 0
        with engine():
            boot = first.run("cat /proc/sys/kernel/random/boot_id").stdout.strip()
        first.refresh()
        print("woken: state", first.state, "boot", boot, "same boot", boot == before[0],
              "restarted_at", first.restarted_at)
        assert boot == before[0] and first.restarted_at is None
        after = inspect(first, "woken", client)
        print("woken: same client", after == before)
        assert after == before
        with first.fork("copy") as copy:
            print("fork: another sandbox", copy.id != first.id, "state", copy.state)
            assert copy.id != first.id
            child = inspect(copy, "forked", client)
            copy.refresh()
            print("forked: same client", child == before, "restarted_at", copy.restarted_at)
            assert child == before and copy.restarted_at is None
    except Exception:
        first.refresh()
        print("first: state", first.state, "reason", first.reason, "restarted_at", first.restarted_at)
        journal(first, began)
        try:
            diagnostics(client.logs())
        except Exception as exc:
            print("client logs", type(exc).__name__, getattr(exc, "status", None))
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
                env, (number, ram, _) = run(control, "python3 /fixture/scan.py control")
                print("unrestricted environment entries, matches", *env[:2])
                print("unrestricted memory of", number, "processes: matches", ram[3])
                assert env[1] == 1 and ram[3] > 0
                control.start("exec sleep 600")
                control.sleep()
                assert checkpoint(control, "unrestricted")[0] > 0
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
