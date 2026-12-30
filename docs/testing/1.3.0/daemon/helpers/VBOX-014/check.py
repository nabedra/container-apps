"""VBOX-014. Use run.sh to set up the private bridge, registry and KVM host."""

from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import subprocess as sp
import sys
import time
import traceback

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent / "VBOX-023"), str(HERE.parents[5] / "sdk/python/src")]
from fixture import HOME, api, controller
from nabedra_container_apps import Cluster, NotFoundError

SIZE = dict(cpu=1, memory="1Gi", disk="2Gi")
LABELS = {"team": "fixture", "work": "snapshots"}
NAME = "saved-disk"
ORIGINAL = hashlib.sha256(bytes(range(256)) * 65536).hexdigest()

# Generate the marker inside the server and keep it solely in process memory.
SERVICE = """exec /usr/local/bin/python3 -u - <<'PY'
import os, socket
marker = os.urandom(32)
with socket.socket() as server:
    server.bind(('127.0.0.1', 17014))
    server.listen()
    print('ready')
    while True:
        with server.accept()[0] as client:
            client.sendall(marker)
PY"""
PROBE = """import hashlib, socket
try:
    with socket.create_connection(('127.0.0.1', 17014), timeout=3) as client:
        value = client.makefile('rb').read()
        assert len(value) == 32
        print(hashlib.sha256(value).hexdigest())
except ConnectionRefusedError:
    print('refused')
"""
READ = """from pathlib import Path
import hashlib
data = Path('/payload').read_bytes()
print(len(data), hashlib.sha256(data).hexdigest())
"""


def run(box, code):
    result = box.run("/usr/local/bin/python3 - <<'PY'\n" + code + "\nPY")
    if result.exit_code:
        print(box.name, "command exit", result.exit_code)
    assert result.exit_code == 0
    return result.stdout.strip()


def held(stage):
    usage = api("quotas/team/fixture")["held"]
    values = tuple(usage[k] for k in ("reserved_cpu", "max_cpu", "reserved_memory", "max_memory"))
    print(stage, "reserved/max CPU and memory bytes", *values)
    return values


def source(boxes):
    with boxes.create("source", **SIZE) as box:
        service = box.start(SERVICE)
        deadline = time.monotonic() + 15
        while service.logs() != "ready\n":
            assert time.monotonic() < deadline
            time.sleep(.1)
        marker = run(box, PROBE)
        assert len(marker) == 64
        result = run(box, """import os
with open('/payload', 'wb') as out:
    out.write(bytes(range(256)) * 65536)
    out.flush()
    os.fsync(out.fileno())
os.sync()
""" + READ)
        print("source live, synced bytes and SHA-256", result)
        assert result == f"{16 << 20} {ORIGINAL}"
        saved = box.save(NAME)
        rows = boxes.snapshots.list()
        print("saved list", [(row.name, row.labels, row.size) for row in rows])
        assert len(rows) == 1 and rows[0].id == saved.id
        assert rows[0].name == NAME and rows[0].labels == LABELS
        assert rows[0].size == box.disk == 2 << 30
        result = run(box, "open('/payload','wb').write(b'changed')\n" + READ)
        same = run(box, PROBE) == marker
        print("changed source", result, "same in-memory marker", same)
        assert result == "7 " + hashlib.sha256(b"changed").hexdigest() and same
        assert all(v > 0 for v in held("source and save"))
    assert not boxes.list()
    assert held("save only") == (0, 0, 0, 0)


def cli_copy(boxes):
    args = ["./nca", "--context", "local", "--json", "box", "new", "third", "--from", NAME,
            "--cpu", "1", "--memory", "1Gi", "--disk", "2Gi"]
    for key, value in LABELS.items():
        args.extend(["--label", f"{key}={value}"])
    result = sp.run(args, env=dict(os.environ, NCA_SOCKET=str(HOME / "nca.sock")),
                    capture_output=True, timeout=70)
    print("CLI box new third --from", NAME, "exit", result.returncode)
    assert result.returncode == 0
    box = boxes.get("third")
    assert box.id == json.loads(result.stdout)["id"]
    return box


def copies(boxes):
    with ExitStack() as stack:
        live = [stack.enter_context(boxes.create(name, snapshot=NAME, **SIZE))
                for name in ("first", "second")]
        live.append(stack.enter_context(cli_copy(boxes)))
        assert len({box.id for box in live}) == 3
        for box in live:
            result = run(box, READ + PROBE)
            print(box.name, "initial bytes, SHA-256 and service probe", *result.splitlines())
            assert result == f"{16 << 20} {ORIGINAL}\nrefused"
        for box in live:
            run(box, f"open('/payload','w').write('{box.name}')")
        for stage in ("before", "after"):
            if stage == "after":
                boxes.snapshots.remove(NAME)
            values = [run(box, "print(open('/payload').read())") for box in live]
            print(stage, "snapshot removal, separate readbacks", values)
            assert values == ["first", "second", "third"]
        names = [s.name for s in boxes.snapshots.list()]
        print("deleted name absent", NAME not in names)
        assert NAME not in names
        try:
            boxes.create("fourth", snapshot=NAME, **SIZE)
        except NotFoundError as exc:
            print("fourth create from deleted snapshot HTTP", exc.status)
            assert exc.status == 404
        else:
            raise AssertionError("deleted snapshot accepted")


def connect(key):
    return Cluster("10.90.23.1:7400", api_key=key, timeout="65s")


def main():
    while os.getloadavg()[0] >= 8:
        time.sleep(2)
    print("load", os.getloadavg()[0])
    with controller() as key, connect(key) as admin:
        scoped = admin.tokens.create(scope="sandbox", labels=LABELS)
        with connect(scoped.value) as client:
            source(client.sandboxes)
            copies(client.sandboxes)
    print("VBOX-014 PASS")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        frames = traceback.extract_tb(exc.__traceback__)
        reason = next((s for s in ("sandbox network unavailable", "sandbox did not start",
                                   "could not freeze and save", "not enough room", "sandbox snapshot")
                       if s in getattr(exc, "message", "")), "other")
        print(type(exc).__name__, getattr(exc, "status", None), reason,
              [(Path(f.filename).name, f.lineno) for f in frames[-6:]])
        sys.exit(1)
