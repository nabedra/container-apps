"""VBOX-025, one pending placement and a disk crossing two workers."""
from contextlib import contextmanager
import functools
import http.server
import json
import os
from pathlib import Path
import ssl
import subprocess as sp
import sys
import threading
import time
import traceback

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "VBOX-023"), str(HERE.parents[5] / "sdk/python/src")]
from fixture import HOME, api, wait_for_machine
from store import BLOCK, BUCKET, CHANGE, MARKER, Store, sha
from nabedra_container_apps import Cluster, ConflictError

LOAD = 32 << 20
SETUP = f"""exec /usr/local/bin/python3 - <<'PY'
with open('/dataset', 'wb') as f:
    for n in range({LOAD // 4096}):
        f.write(({MARKER!r} + n.to_bytes(4, 'little')).ljust(4096, b'x'))
PY
"""
SIZE = dict(cpu=1, memory="1Gi", disk="2Gi", sleep_after=None, internet=False)
CLOCK = time.monotonic
STAGE = "start"


def stage(name):
    global STAGE
    STAGE = name
    print(name, flush=True)


def until(test, seconds=100):
    end = CLOCK() + seconds
    while CLOCK() < end:
        result = test()
        if result:
            return result
        time.sleep(.25)
    raise TimeoutError()


@contextmanager
def node(store, home):
    worker = home != HOME
    who = "worker" if worker else "controller"
    env = dict(os.environ, NCA_TEST_METADATA_URL=store.endpoint + "/" + who)
    if worker:
        home.mkdir(parents=True)
        invite = api("machines:invite", {"role": "worker"})
        api("tokens/" + invite["id"] + ":confirm", {})
    else:
        env.update(PATH="/usr/sbin:/usr/bin:/sbin:/bin", NCA_TEST_S3_ENDPOINT=store.endpoint)
    p = sp.Popen(["./host", home], stdin=sp.PIPE, stdout=sp.PIPE, stderr=sp.DEVNULL, env=env)
    try:
        if worker:
            p.stdin.write(invite["value"].encode() + b"\n")
            p.stdin.flush()
            assert p.stdout.readline() == b"started\n"
        else:
            wait_for_machine(p, "install xfsprogs for mkfs.xfs")
        yield p
    finally:
        try:
            p.communicate(input=b"\n", timeout=40)
        except sp.TimeoutExpired:
            p.kill()
            p.wait()
            raise
        assert p.returncode == 0


@contextmanager
def cluster(store):
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory="good")
    with http.server.ThreadingHTTPServer(("10.90.24.1", 8443), handler) as server:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain("server.crt", "server.key")
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        with node(store, HOME):
            api("deploy", {"resources": [{"kind": "updates", "spec": {
                "automatic": False, "source": "https://10.90.24.1:8443"}}]})
            api("deploy", {"resources": [{"kind": "sandboxes", "spec": {"store": {"bucket": BUCKET}}}]})
            key = api("tokens", {"scope": "admin"})
            api("tokens/" + key["id"] + ":confirm", {})
            with Cluster("10.90.23.1:7400", api_key=key["value"], timeout="65s") as admin:
                yield admin
        server.shutdown()


def blocks(file):
    # Independent reference, including ext4 metadata and the journal.
    zero = bytes(BLOCK)
    file.seek(0)
    hashes, candidates = {}, {}
    index = 0
    while data := file.read(BLOCK):
        if data != zero:
            hashes[index] = sha(data)
        if data.startswith(MARKER):
            off = int.from_bytes(data[len(MARKER):len(MARKER)+4], "little")
            if all(data[n*4096:n*4096+len(MARKER)+4] == MARKER + (off+n).to_bytes(4, "little")
                   for n in range(BLOCK // 4096)):
                candidates[index] = off * 4096
        index += 1
    return hashes, candidates


def checksum(box):
    result = box.run("sha256sum /dataset")
    assert result.exit_code == 0
    return result.stdout.split()[0]


def copy_time(box, last, limit):
    def copied():
        box.refresh()
        if box.state == "failed" or box.reason and "store unavailable" in box.reason:
            raise RuntimeError("copy failed")
        if box.copied_at and box.copied_at != last:
            return box.copied_at
    return until(copied, limit)


def transfer(store, box):
    stage("initial copy")
    initial = copy_time(box, None, 120)
    assert len(store.commits) == len(store.captures) == 1
    hashes, candidates = blocks(store.captures[0])
    print("nonzero blocks", len(hashes), "uploads", store.commits[0][1], "aligned candidates", len(candidates))
    assert len(hashes) == store.commits[0][1] and len(candidates) >= 2
    index, offset = sorted(candidates.items())[1]
    result = box.run(f"""exec /usr/local/bin/python3 - <<'PY'
import os
with open('/dataset','r+b') as f:
    f.seek({offset})
    f.write({CHANGE!r}.ljust({BLOCK}, b'z'))
    f.flush()
    os.fsync(f.fileno())
PY
""")
    assert result.exit_code == 0
    expected = checksum(box)
    print("aligned disk offset", index * BLOCK, "bytes", BLOCK, "dataset sha256", expected)
    last = initial
    for n in (1, 2):
        stage("periodic " + str(n))
        current = copy_time(box, last, 315)
        assert len(store.commits) == len(store.captures) == n + 1
        now, count = store.commits[n]
        old, before = store.commits[n-1]
        new, _ = blocks(store.captures[n])
        changes = {i for i in new if hashes.get(i) != new[i]}
        print("capture interval", (current-last).total_seconds(), "manifest interval", round(now-old, 3),
              "changed nonzero", sorted(changes), "block uploads", count-before,
              "unchanged nonzero", len(new)-len(changes))
        assert 0 < now-old <= 300 and 0 < (current-last).total_seconds() <= 300
        assert len(changes) == count-before
        if n == 1:
            assert changes.intersection(candidates) == {index}
            assert new[index] == sha(CHANGE.ljust(BLOCK, b"z"))
        hashes, last = new, current
    store.watch = None
    for f in store.captures:
        f.close()
    for action in ("save", "sleep"):
        stage(action)
        previous = len(store.commits)
        start = CLOCK()
        if action == "save":
            saved = box.save("durable")
            assert saved.stored
        else:
            box.sleep()
            assert box.state == "asleep"
            copy_time(box, last, 90)
        assert len(store.commits) == previous + 1
        print("manifest after seconds", round(store.commits[-1][0]-start, 3),
              "acknowledged after", round(CLOCK()-start, 3))
    store.other_bucket()
    return expected


def control(store, admin, root, box):
    stage("deny bucket role")
    store.denied = True
    machine = box.refresh().machine
    try:
        saved = box.save("denied")
        visible = not saved.stored
    except ConflictError as exc:
        visible = "saved locally only" in exc.message
    saved, = [s for s in admin.sandboxes.snapshots.list() if s.name == "denied"]
    pinned = (root / "saved" / saved.id).stat().st_size == saved.size
    print("save failure visible", visible, "stored", saved.stored, "local snapshot", pinned)
    assert visible and not saved.stored and pinned
    box.sleep()
    until(lambda: box.refresh().reason and "store unavailable" in box.reason, 45)
    try:
        admin.machines.drain(machine, timeout="20s")
    except ConflictError as exc:
        refused = "sandbox" in exc.message
    else:
        refused = False
    retained = (root / "boxes" / box.id / "root.ext4").is_file()
    print("sleep failure visible", bool(box.reason), "copied", bool(box.copied_at), "disk retained", retained,
          "assigned", box.machine == machine, "drain refused", refused)
    assert retained and box.machine == machine and box.copied_at is None and refused and store.count["denied"]


def run(store, admin):
    stage("waiting for capable capacity")
    box = admin.sandboxes.create("source", setup=SETUP, **SIZE)
    assert box.state == "pending"
    events = until(lambda: api("events?types=capacity.needed")["items"], 40)
    event = next(e for e in events if e["data"].get("sandbox") is True)
    Path("demand.json").write_text(json.dumps(event))
    print("capacity.needed sandbox", event["data"]["sandbox"], event["data"]["requested"])
    stage("first worker")
    base = Path.cwd() / "disks/origin/worker"
    with node(store, base) as proc:
        store.watch = (proc.pid, base / "data/sandboxes/boxes" / box.id / "root.ext4")
        seen = set()

        def booted():
            box.refresh()
            facts = tuple(m.sandboxes for m in admin.machines.list() if m.role == "worker")
            if (box.state, facts) not in seen:
                seen.add((box.state, facts))
                print("worker", facts, "state", box.state, "reason", category(box.reason))
            return box.state in ("running", "failed")

        until(booted, 180)
        assert box.state == "running"
        assert admin.machines.get(box.machine).role == "worker"
        expected = transfer(store, box)
        stage("retire original worker")
        machine = box.machine
        admin.machines.drain(machine, timeout="45s")
        admin.machines.remove(machine)
    if Path("/sys/class/net/nca0").exists():
        sp.run(["ip", "link", "del", "nca0"], check=True)
    stage("restore on fresh worker")
    second = Path.cwd() / "disks/recovery/worker"
    with node(store, second):
        until(lambda: any(m.role == "worker" and m.id != machine and m.sandboxes == "ready"
                          for m in admin.machines.list()), 180)
        restored = admin.sandboxes.create("restored", snapshot="durable", **SIZE)
        actual = checksum(restored)
        print("restored dataset sha256", actual, "block downloads", store.count["GET_block"])
        assert expected == actual and store.count["GET_block"] > 0 and restored.refresh().machine != machine
        control(store, admin, second / "data/sandboxes", restored)


def category(reason):
    return next((r for r in ("sandbox network unavailable", "setup failed", "sandbox did not start",
                             "sandbox assignment ended", "sandbox disk recovery failed", "sandbox store unavailable",
                             "no machine", "machine still holds", "local sandbox disks")
                 if r in (reason or "")), "other" if reason else None)


def main():
    while os.getloadavg()[0] >= 8:
        time.sleep(2)
    print("load", os.getloadavg()[0])
    with Store() as store:
        threading.Thread(target=store.serve_forever, daemon=True).start()
        try:
            with cluster(store) as admin:
                run(store, admin)
        finally:
            store.shutdown()
            print("store counters", dict(store.count))
        assert store.count["controller_role_calls"] and store.count["cross_bucket"] == 1
        assert not any(store.count[k] for k in ("invalid", "errors", "worker_role_calls", "plaintext"))
        print("all accepted URLs signed for 120 seconds, no plaintext markers, no worker role requests")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(STAGE, type(error).__name__, getattr(error, "status", None), category(getattr(error, "message", None)),
              [(Path(f.filename).name, f.lineno) for f in traceback.extract_tb(error.__traceback__)[-6:]])
        sys.exit(1)
