"""One VBOX-016 run. A shifted clock covers the days, a real hour covers the automatic sleep."""
from contextlib import contextmanager
import functools
import http.server
import mmap
import os
from pathlib import Path
import re
import ssl
import struct
import subprocess as sp
import sys
import threading
import time
import traceback

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent / helper) for helper in ("VBOX-003", "VBOX-023", "VBOX-025")]
sys.path.insert(0, str(HERE.parents[5] / "sdk/python/src"))
from engines import Engines, rows
from fixture import HOME, api
from store import BUCKET, Store
from nabedra_container_apps import Cluster
from nabedra_container_apps._units import ms_from_datetime as ms

HOUR = 3600000
DAY = HOUR * 24
SIZE = dict(cpu=1, memory="1Gi", internet=False)
LARGE = dict(**SIZE, disk="4Gi", sleep_after=None)
LENGTH = {"s": 1000, "m": 60000, "h": HOUR}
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


def removal(boxes, base):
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
    assert allocated() == base + asleep.disk + running.disk
    waiting.remove()
    for box in (running, asleep):
        charged = allocated()
        state = box.refresh().state
        assert disk(box).stat().st_size == box.disk
        box.remove()
        left = allocated()
        print("removed", state, "charged before/after", charged, left, "disk present", disk(box).exists())
        assert not present(boxes, box) and not disk(box).exists() and charged - left == box.disk
    assert allocated() == base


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


def now(offset):
    return time.time_ns() // 1000000 + struct.unpack("q", offset[:])[0]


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
    remaining = deadline - now(offset)
    print("before expiry", age // DAY, "days, remaining ms", remaining, "state", box.refresh().state)
    assert remaining > 0 and ms(box.used_at) == last and box.state == "asleep"
    until(lambda: not present(boxes, box), 65)
    late = now(offset) - deadline
    print("expired", age // DAY, "days, delay ms", late, "disk present", disk(box).exists())
    assert 0 <= late <= 60000 and not disk(box).exists()


def begin(boxes, after):
    """The last use of the box that sleeps by itself. Its idle clock is monotonic, so no shift reaches it."""
    box = boxes.create("custom", **SMALL, sleep_after=after, remove_after="30d")
    assert box.sleep_after == after and box.remove_after == "30d"
    before = time.time_ns() // 1000000
    assert box.run("printf kept > /marker").exit_code == 0
    span = before, time.time_ns() // 1000000
    print("custom sleep/removal", box.sleep_after, box.remove_after, "last use from", *span)
    return box, span


def slept(box, span, after):
    """Real time, before the first shift of the clock."""
    age = int(after[:-1]) * LENGTH[after[-1]]
    time.sleep(max(0, (span[1] + age) / 1000 - 5 - time.time()))
    left = span[1] + age - time.time_ns() // 1000000
    box.refresh()
    print("before sleep", after, "remaining ms", left, "state", box.state, "used_at after its use ms",
          ms(box.used_at) - span[1])
    assert left > 0 and box.state == "running" and span[0] - 60000 <= ms(box.used_at) <= span[1] + 60000
    until(lambda: box.refresh().state == "asleep", 70)
    seen = time.time_ns() // 1000000
    events = [(ts, name) for ts, name, who in rows(
        "SELECT ts,type,json_extract(data,'$.id') FROM event WHERE type LIKE 'sandbox.%' ORDER BY seq") if who == box.id]
    late = events[-1][0] - span[1] - age
    print("slept by itself", after, "after its last use, delay ms", late, "seen after ms", seen - span[1] - age,
          "events", [(name, ts - span[1]) for ts, name in events])
    assert [name for _, name in events].count("sandbox.asleep") == 1 and events[-1][1] == "sandbox.asleep"
    assert 0 <= late <= 60000 and seen - span[1] - age <= 60000
    return ms(box.used_at)


def lifetime(boxes, offset, custom, span, after):
    controls = [boxes.create(name, **SMALL, sleep_after=None, remove_after=None)
                for name in ("disabled", None)]
    assert all(c.sleep_after is c.remove_after is None for c in controls)
    original = list(map(process, controls))

    def control():
        same = list(map(process, controls)) == original
        print("both deadlines off, same running guests", same,
              "minimum age ms", now(offset) - max(ms(c.created_at) for c in controls))
        assert same

    last = slept(custom, span, after)
    control()
    named = boxes.create("named", **SMALL)
    anonymous = boxes.create(**SMALL)
    assert named.remove_after is None and anonymous.remove_after == "1d"
    print("removal defaults", named.remove_after, anonymous.remove_after)
    pair = [named, anonymous]
    start = max(ms(b.created_at) for b in pair)
    jump(offset, start + 23 * HOUR)
    used = []
    for b in pair:
        before = now(offset)
        assert b.run("printf kept > /marker").exit_code == 0
        until(lambda: ms(b.refresh().used_at) >= before - 60000, 60)
        used.append(ms(b.used_at))
        delay = now(offset) - before
        print("use after ms", before - ms(b.created_at), "used_at delta ms", used[-1] - before,
              "visible after ms", delay)
        assert -60000 <= used[-1] - before <= delay <= 60000
        b.sleep()
    jump(offset, max(used) + 23 * HOUR)
    elapsed = [now(offset) - ms(b.refresh().used_at) for b in pair]
    print("metadata after ms", elapsed, "states", [b.state for b in pair])
    assert [ms(b.used_at) for b in pair] == used and min(elapsed) >= 23 * HOUR
    control()
    expires(boxes, offset, anonymous, used[1], DAY)
    assert named.refresh().state == custom.refresh().state == "asleep"
    control()
    expires(boxes, offset, custom, last, 30 * DAY)
    jump(offset, start + 31 * DAY)
    control()
    assert now(offset) - max(ms(c.created_at) for c in controls) >= 31 * DAY
    assert named.refresh().state == "asleep"
    data = named.run("cat /marker")
    print("day 31 named marker", data.stdout == "kept", "state", named.refresh().state)
    assert data.exit_code == 0 and data.stdout == "kept" and named.state == "running"
    for b in [named, *controls]:
        b.remove()


def report(exc):
    print(type(exc).__name__, getattr(exc, "status", None), re.sub(r" \(request \w+\)", "", str(exc))[:300],
          [(Path(f.filename).name, f.lineno) for f in traceback.extract_tb(exc.__traceback__)[-6:]])


def main():
    after = sys.argv[1]
    print("sleep_after", after, "" if after == "1h" else "REHEARSAL, no evidence for the hour")
    while os.getloadavg()[0] >= 8:
        time.sleep(2)
    print("load", os.getloadavg()[0])
    with open("offset", "w+b") as f, Store() as store:
        f.truncate(8)
        threading.Thread(target=store.serve_forever, daemon=True).start()
        try:
            with mmap.mmap(f.fileno(), 8) as offset, Engines(), cluster(store) as boxes:
                failed, custom, parts = [], None, {}

                def case(run, *args):
                    print(run.__name__)
                    parts[run.__name__] = 1
                    try:
                        result = run(boxes, *args)
                        parts[run.__name__] = 0
                        return result
                    except Exception as exc:
                        failed.append(run.__name__)
                        report(exc)
                        # Isolate the next scenario. No scenario runs twice.
                        for box in boxes.list():
                            if not custom or box.id != custom[0].id:
                                box.remove()
                        if run == eviction:
                            api("deploy", {"resources": [{"kind": "sandboxes", "spec": {}}]})

                case(eviction, store)
                custom = case(begin, after)
                case(removal, allocated())  # in the first minutes of the custom box's hour
                if custom:
                    case(lifetime, offset, *custom, after)
                print("exit status of each part", parts, "failed", failed)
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
