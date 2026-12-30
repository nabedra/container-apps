"""One VBOX-016 run. Only explicit sleep, never an automatic sleep probe."""
from contextlib import contextmanager
import functools
import http.server
import mmap
import os
from pathlib import Path
import ssl
import struct
import subprocess as sp
import sys
import threading
import time
import traceback

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent / helper) for helper in ("VBOX-023", "VBOX-025")]
sys.path.insert(0, str(HERE.parents[5] / "sdk/python/src"))
from fixture import HOME, api
from store import BUCKET, Store
from nabedra_container_apps import Cluster
from nabedra_container_apps._units import ms_from_datetime as ms

HOUR = 3600000
DAY = HOUR * 24
SIZE = dict(cpu=1, memory="1Gi", internet=False)
LARGE = dict(**SIZE, disk="4Gi", sleep_after=None)
SMALL = dict(**SIZE, disk="2Gi")
MACHINE = "machines/0000000000000001"


def until(check, seconds=600):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return
        time.sleep(.15)
    raise TimeoutError()


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *_):
        pass


def ready(proc, target):
    assert proc.stdout.readline() == b"started\n"

    def active():
        assert proc.poll() is None
        try:
            row = api(MACHINE, polling=True)
        except (OSError, http.client.HTTPException):
            return False
        return row.get("state") == "active" and row.get("sandboxes") == target

    until(active)
    print("controller", target)


@contextmanager
def cluster(store):
    handler = functools.partial(Quiet, directory="good")
    with http.server.ThreadingHTTPServer(("10.90.24.1", 8443), handler) as server:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain("server.crt", "server.key")
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        env = dict(os.environ, NCA_TEST_METADATA_URL=store.endpoint + "/controller",
                   NCA_TEST_S3_ENDPOINT=store.endpoint, LD_PRELOAD=str(Path.cwd() / "offset.so"))
        proc = sp.Popen(["./host", HOME], stdin=sp.PIPE, stdout=sp.PIPE, stderr=sp.DEVNULL, env=env)
        try:
            ready(proc, "install xfsprogs for mkfs.xfs")
            api("deploy", {"resources": [{"kind": "updates", "spec": {
                "automatic": False, "source": "https://10.90.24.1:8443"}}]})
            Path("bin/mkfs.xfs").symlink_to(Path.cwd() / "formatter")
            proc.stdin.write(b"\n")
            proc.stdin.flush()
            ready(proc, "ready")
            key = api("tokens", {"scope": "admin"})
            api("tokens/" + key["id"] + ":confirm", {})
            with Cluster("10.90.23.1:7400", api_key=key["value"], timeout="65s") as admin:
                yield admin.sandboxes
        finally:
            proc.communicate(input=b"\n", timeout=40)
            server.shutdown()
            assert proc.returncode == 0


def disk(box):
    return HOME / "data/sandboxes/boxes" / box.id / "root.ext4"


def allocated():
    return api(MACHINE)["resources"]["allocated"]["disk"]


def present(boxes, box):
    return any(s.id == box.id for s in boxes.list())


def removal(boxes):
    free = api(MACHINE)["resources"]["available"]["disk"]
    print("available bytes", free)
    running = boxes.create("running", **LARGE)
    asleep = boxes.create("sleeping", **LARGE)
    asleep.sleep()
    assert running.refresh().state == "running" and asleep.state == "asleep"
    assert 2 * asleep.disk <= free < 3 * asleep.disk
    waiting = boxes.create("overflow", **LARGE)
    print("without store", waiting.state, "charged bytes", allocated(), "request", waiting.disk)
    assert waiting.state == "pending" and waiting.machine is None
    assert allocated() == asleep.disk + running.disk
    waiting.remove()
    for box in (running, asleep):
        charged = allocated()
        state = box.refresh().state
        assert disk(box).stat().st_size == box.disk
        box.remove()
        left = allocated()
        print("removed", state, "charged before/after", charged, left, "disk present", disk(box).exists())
        assert not present(boxes, box) and not disk(box).exists() and charged - left == box.disk
    assert allocated() == 0


def eviction(boxes, store):
    def deploy(spec):
        api("deploy", {"resources": [{"kind": "sandboxes", "spec": spec}]})

    deploy({"store": {"bucket": BUCKET}})
    # Reverse creation order to distinguish first asleep from first created.
    recent = boxes.create("recent", **LARGE)
    oldest = boxes.create("oldest", **LARGE)
    assert oldest.run("printf disk-return > /marker").exit_code == 0
    for box in (oldest, recent):
        box.sleep()
        until(lambda: box.refresh().state == "asleep" and box.copied_at is not None)
        assert disk(box).is_file()
    assert oldest.copied_at < recent.copied_at
    print("saved sleeping disks", 2, "charged bytes", allocated())
    pressure = boxes.create("pressure", **LARGE)
    until(lambda: pressure.refresh().state in ("running", "failed"))
    oldest.refresh()
    recent.refresh()
    print("replacement", pressure.state, "oldest/recent local", disk(oldest).exists(), disk(recent).exists(),
          "charged bytes", allocated())
    assert pressure.state == "running" and oldest.machine is None and recent.machine is not None
    assert not disk(oldest).exists() and disk(recent).exists()
    assert allocated() == pressure.disk + recent.disk
    pressure.remove()
    before = store.count["GET_block"]
    result = oldest.run("cat /marker")
    downloaded = store.count["GET_block"] - before
    match = result.exit_code == 0 and result.stdout == "disk-return"
    print("restored marker", match, "downloaded blocks", downloaded, "local disk", disk(oldest).exists())
    assert match and downloaded > 0 and disk(oldest).exists()
    oldest.remove()
    recent.remove()
    deploy({})


def wall():
    return api(MACHINE)["last_seen"]


def jump(offset, target):
    delta = target - time.time_ns() // 1000000
    assert delta >= struct.unpack("q", offset[:])[0]
    offset[:] = struct.pack("q", delta)
    assert 0 <= wall() - target < 5000


def process(box):
    assert box.refresh().state == "running"
    pid = int(sp.check_output(["systemctl", "show", "nca-sandbox@" + box.id + ".service",
                               "-p", "MainPID", "--value"]))
    assert pid > 1
    return pid, Path("/proc", str(pid), "stat").read_text().rsplit(")", 1)[1].split()[19]


def expires(boxes, offset, box, last, age):
    deadline = last + age
    jump(offset, deadline - 5000)
    remaining = deadline - wall()
    print("before expiry", age // DAY, "days, remaining ms", remaining, "state", box.refresh().state)
    assert remaining > 0 and ms(box.used_at) == last and box.state == "asleep"
    until(lambda: not present(boxes, box), 65)
    late = wall() - deadline
    print("expired", age // DAY, "days, delay ms", late, "disk present", disk(box).exists())
    assert 0 <= late <= 60000 and not disk(box).exists()


def lifetime(boxes, offset):
    controls = [boxes.create(name, **SMALL, sleep_after=None, remove_after=None)
                for name in ("disabled", None)]
    assert all(c.sleep_after is c.remove_after is None for c in controls)
    original = list(map(process, controls))

    def control():
        same = list(map(process, controls)) == original
        print("both deadlines off, same running guests", same,
              "minimum age ms", wall() - max(ms(c.created_at) for c in controls))
        assert same

    custom = boxes.create("custom", **SMALL, sleep_after="1h", remove_after="30d")
    assert custom.sleep_after == "1h" and custom.remove_after == "30d"
    custom.sleep()
    last = ms(custom.used_at)
    named = boxes.create("named", **SMALL)
    anonymous = boxes.create(**SMALL)
    assert named.remove_after is None and anonymous.remove_after == "1d"
    print("removal defaults", named.remove_after, anonymous.remove_after,
          "custom sleep/removal", custom.sleep_after, custom.remove_after)
    pair = [named, anonymous]
    start = max(ms(b.created_at) for b in pair)
    jump(offset, start + 23 * HOUR)
    used = []
    for b in pair:
        before = wall()
        assert b.run("printf kept > /marker").exit_code == 0
        until(lambda: ms(b.refresh().used_at) >= before - 60000, 60)
        used.append(ms(b.used_at))
        delay = wall() - before
        print("use after ms", before - ms(b.created_at), "used_at delta ms", used[-1] - before,
              "visible after ms", delay)
        assert -60000 <= used[-1] - before <= delay <= 60000
        b.sleep()
    jump(offset, max(used) + 23 * HOUR)
    elapsed = [wall() - ms(b.refresh().used_at) for b in pair]
    print("metadata after ms", elapsed, "states", [b.state for b in pair])
    assert [ms(b.used_at) for b in pair] == used and min(elapsed) >= 23 * HOUR
    control()
    expires(boxes, offset, anonymous, used[1], DAY)
    assert named.refresh().state == custom.refresh().state == "asleep"
    control()
    expires(boxes, offset, custom, last, 30 * DAY)
    jump(offset, start + 31 * DAY)
    control()
    assert wall() - max(ms(c.created_at) for c in controls) >= 31 * DAY
    assert named.refresh().state == "asleep"
    data = named.run("cat /marker")
    print("day 31 named marker", data.stdout == "kept", "state", named.refresh().state)
    assert data.exit_code == 0 and data.stdout == "kept" and named.state == "running"
    for b in [named, *controls]:
        b.remove()


def report(exc):
    print(type(exc).__name__, getattr(exc, "status", None),
          [(Path(f.filename).name, f.lineno) for f in traceback.extract_tb(exc.__traceback__)[-6:]])


def main():
    while os.getloadavg()[0] >= 8:
        time.sleep(2)
    print("load", os.getloadavg()[0])
    with open("offset", "w+b") as f, Store() as store:
        f.truncate(8)
        threading.Thread(target=store.serve_forever, daemon=True).start()
        try:
            with mmap.mmap(f.fileno(), 8) as offset, cluster(store) as boxes:
                failed = []
                for case, args in [(removal, ()), (eviction, (store,)), (lifetime, (offset,))]:
                    print(case.__name__)
                    try:
                        case(boxes, *args)
                    except Exception as exc:
                        failed.append(case.__name__)
                        report(exc)
                        # Isolate the next scenario. No scenario runs twice.
                        for box in boxes.list():
                            box.remove()
                        if case == eviction:
                            api("deploy", {"resources": [{"kind": "sandboxes", "spec": {}}]})
                if failed:
                    sys.exit(1)
        finally:
            store.shutdown()
            print("receiver", dict(store.count))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        report(exc)
        sys.exit(1)
