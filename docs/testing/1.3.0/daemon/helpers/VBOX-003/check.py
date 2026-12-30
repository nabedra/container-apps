"""VBOX-003. The only invocation entry point is run.sh."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, wait as finished
from contextlib import closing, contextmanager, nullcontext
import ctypes
import http.client
import json
import math
import os
from pathlib import Path
import re
import select
import socket
import sqlite3
import ssl
import subprocess as sp
import sys
import threading
import time
import traceback
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "VBOX-023"), str(HERE.parents[5] / "sdk/python/src")]
from engines import Engines
from fixture import controller, api
from nabedra_container_apps import Cluster

CLOCK = time.monotonic
READ = "/usr/local/bin/python3 /probe.py read"
FILE = {"/probe.py": (HERE / "server.py").read_text()}
DATA = Path("ready/data")
FAILURES = []
PART = threading.local()  # the failures of the part that this thread runs, and whether it is judged
PARTS, REPORTED = {}, {}
WAKES, FROM_DISK = [], []  # every group's use, and those that got a start from the disk in place of a wake


def emit(case, **fields):
    print(json.dumps({"case": case, **fields}, separators=(",", ":")), flush=True)


def check(case, condition, **fields):
    emit(case, ok=bool(condition), **fields)
    if not condition:
        if getattr(PART, "judged", True):
            FAILURES.append(case)
        getattr(PART, "failed", []).append(case)


def said(error):
    return re.sub(r" \(request \w+\)|nca=[^&\s]+", "", str(error))[:300]


def issue(case, error):
    frames = traceback.extract_tb(error.__traceback__)
    check(case, False, error=type(error).__name__, status=getattr(error, "status", None), text=said(error),
          lines=[(Path(f.filename).name, f.lineno) for f in frames[-6:]])


def load():
    while os.getloadavg()[0] >= 8:
        time.sleep(2)
    return os.getloadavg()[0]


def wait(test, seconds=20):
    end = CLOCK() + seconds
    while CLOCK() < end:
        if result := test():
            return result
        time.sleep(.1)
    raise TimeoutError()


@contextmanager
def ingress():
    # Simulate systemd socket activation in a private loopback namespace.
    child = sp.Popen([sys.executable, "-I", "-B", HERE / "ingress.py"],
                     stdout=sp.DEVNULL, stderr=sp.DEVNULL)
    try:
        wait(lambda: Path("/run/nca-ingress/1.sock").is_socket() or child.poll() is not None)
        assert child.poll() is None
        yield
    finally:
        child.terminate()
        child.wait(timeout=12)


def snapshot(box):
    with closing(sqlite3.connect("file:ready/data/state.db?mode=ro", uri=True)) as db:
        data, cpu, memory = db.execute(
            "SELECT record,cpu_milli,memory_bytes FROM sandbox JOIN sandbox_holding USING(id) "
            "WHERE id=?", (box.id,)).fetchone()
        meta = json.loads(data)
        events = db.execute(
            "SELECT type,ts FROM event WHERE type LIKE 'sandbox.%' AND json_extract(data,'$.id')=? "
            "ORDER BY seq", (box.id,)).fetchall()
    return dict(state=meta["state"], inc=meta["incarnation"], cpu=cpu, memory=memory,
                used_at=meta["used_at"], restarted_at=meta.get("restarted_at"),
                updated_at=meta.get("updated_at"), last_change=events[-1][1],
                wakes=sum(name == "sandbox.waking" for name, _ in events),
                starts=sum(name == "sandbox.starting" for name, _ in events),
                running=sum(name == "sandbox.running" for name, _ in events),
                sleeps=sum(name == "sandbox.asleep" for name, _ in events))


def checkpoint(box, name):
    path = DATA / "sandboxes/boxes" / box.id / name
    if not path.is_dir():
        return dict(present=False)
    cfg = json.loads((path / "config.json").read_text())
    cpu = Path("/proc/cpuinfo").read_text().split("\n\n")[0]
    items = dict(line.split(":", 1) for line in cpu.splitlines() if ":" in line)
    table = {k.strip(): v.strip() for k, v in items.items()}
    text = "\n".join(table[k] for k in ("vendor_id", "cpu family", "model", "model name", "stepping"))
    return dict(present=True, same_cpu=(path / "cpu").read_text() == text,
                ram=(path / "memory-ranges").stat().st_size,
                state=(path / "state.json").stat().st_size,
                disks=[{k: disk.get(k) for k in ("path", "direct", "disable_io_uring", "disable_aio")}
                       for disk in cfg["disks"]],
                hotplug=cfg["memory"].get("hotplug_size"), tap=cfg["net"][0].get("tap") == "tap0",
                cid=cfg["vsock"].get("cid"), host_mac_cleared=cfg["net"][0].get("host_mac") is None)


def cached(path):
    """MiB of this file in the host's page cache (cachestat, Linux 6.5)."""
    span, found = (ctypes.c_uint64 * 2)(0, 0), (ctypes.c_uint64 * 5)()
    with open(path, "rb") as file:
        if ctypes.CDLL(None, use_errno=True).syscall(451, file.fileno(), span, found, 0):
            raise OSError(ctypes.get_errno(), "cachestat")
    return round(found[0] * os.sysconf("SC_PAGE_SIZE") / 2**20, 1)


def disk_read():
    """MiB read so far from the disk under the fixture's volume."""
    dev = os.stat("ready/volume").st_dev
    stat = Path(f"/sys/dev/block/{os.major(dev)}:{os.minor(dev)}/stat").read_text().split()
    return int(stat[2]) * 512 / 2**20


def forget(box):
    """Empty the host's page cache, and show that the saved memory was in it and no longer is."""
    # The volume is a file on the host's disk, so its pages can be cached a second time there.
    files = DATA / "sandboxes/boxes" / box.id / "checkpoint/memory-ranges", Path("ready/volume")
    before = [cached(f) for f in files]
    os.sync()
    Path("/proc/sys/vm/drop_caches").write_text("3")
    after = [cached(f) for f in files]
    kept = files[0].stat()  # memory the guest never used is a hole in the file
    return dict(memory_mib=kept.st_size >> 20, saved_mib=kept.st_blocks * 512 >> 20, memory_file_mib=[before[0], after[0]],
                volume_mib=[before[1], after[1]])


def serve(box, gib):
    job = box.start("exec python3 -u /probe.py " + str(gib))
    boot, marker, rss = json.loads(wait(lambda: job.logs().strip()))
    assert re.fullmatch("[0-9a-f-]{36}", boot) and re.fullmatch("[0-9a-f]{32}", marker)
    assert rss >= gib << 20
    emit("resident", gib=gib, rss_kib=rss, boot=boot, **snapshot(box))
    return boot, marker


def command(box, ssh):
    if ssh:
        run = sp.run(["./nca", "box", "ssh", box.name, READ], input=b"", capture_output=True,
                     timeout=65)
        code, output, error = run.returncode, run.stdout.decode(), run.stderr.decode()
    else:
        run = box.run(READ)
        code, output, error = run.exit_code, run.stdout, run.stderr
    lines = output.splitlines()
    boot = lines[0] if lines and re.fullmatch("[0-9a-f-]{36}", lines[0]) else None
    if code or len(lines) != 2:
        return boot, None, 0, f"exit {code}: {said(error[-300:])}"
    response = json.loads(lines[1])
    assert boot == response[0]
    return *response, "ok"


def group(box, expected, route, count, fetch, gib=1):
    before = snapshot(box)
    assert before["state"] == "asleep"
    barrier = threading.Barrier(count, timeout=30)

    def visit(_):
        barrier.wait()
        start = CLOCK()
        try:
            boot, marker, rss, status = fetch()
        except Exception as exc:
            boot, marker, rss, status = None, None, 0, f"{type(exc).__name__}: {said(exc)}"
        return start, CLOCK() - start, boot, marker, rss, status

    initial_load, disk = load(), disk_read()
    with ThreadPoolExecutor(count) as pool:
        rows = list(pool.map(visit, range(count)))
    disk = disk_read() - disk
    after = snapshot(box)
    wakes = after["wakes"] - before["wakes"]
    starts = after["starts"] - before["starts"]
    running = after["running"] - before["running"]
    good = sum((b, m) == expected and rss >= gib << 20 and status == "ok"
               for _, _, b, m, rss, status in rows)
    slowest = max(r[1] for r in rows)
    # Without its saved memory a sandbox starts from its disk in the same call. That is no wake.
    from_disk = after["restarted_at"] is not None
    WAKES.append(route)
    if from_disk:
        FROM_DISK.append(route)
    check(route, good == count and wakes == starts == running == 1 and slowest <= 60
          and after["inc"] == before["inc"] + 1 and after["state"] == "running"
          and not from_disk,
          from_disk=from_disk, count=count, matches=good, wakes=wakes, starts=starts, running=running, load=initial_load,
          statuses=Counter(r[-1] for r in rows), boots=Counter(r[2] or "missing" for r in rows),
          spread_ms=round((max(r[0] for r in rows) - min(r[0] for r in rows))*1000, 3),
          max_ms=round(slowest*1000, 3), disk_read_mib=round(disk, 1), post=after)
    return slowest, good == count, from_disk


def first(admin):
    with admin.sandboxes.create("single", cpu=1, memory="2Gi", disk="2Gi", files=FILE) as box:
        expected = serve(box, 1)
        box.sleep()
        before = snapshot(box)
        emit("checkpoint", **checkpoint(box, "checkpoint"))
        reads = [admin.sandboxes.get(box.name).state for _ in range(3)]
        lists = [next(b.state for b in admin.sandboxes.list() if b.id == box.id) for _ in range(3)]
        after = snapshot(box)
        check("metadata", reads + lists == ["asleep"] * 6 and after == before
              and before["cpu"] == before["memory"] == 0, reads=reads, lists=lists, **before)
        group(box, expected, "command", 1, lambda: command(box, False))


def http_read(port, domain=None):
    if domain:
        conn = http.client.HTTPSConnection(domain, timeout=65,
                                            context=ssl.create_default_context(cafile="web-root.crt"))
        conn._create_connection = lambda *a, **k: socket.create_connection(("127.0.0.1", 443), 65)
    else:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=65)
    with closing(conn):
        conn.request("GET", "/")
        reply = conn.getresponse()
        if reply.status != 200:
            return None, None, 0, str(reply.status)
        return *json.loads(reply.read()), "ok"


def web_ready(domain, seen):
    try:
        with socket.create_connection(("127.0.0.1", 443), 3) as sock:
            ctx = ssl.create_default_context(cafile="web-root.crt")
            with ctx.wrap_socket(sock, server_hostname=domain):
                return True
    except OSError as error:
        if str(error) not in seen:
            seen.add(str(error))
            emit("tls-pending", error=type(error).__name__, text=str(error))
        return False


def wakes(admin, route, count):
    if route == "https" and count == 1:
        Path("chain.pem").write_bytes(Path("web.crt").read_bytes() + Path("web-root.crt").read_bytes())
        admin.certificates.add("chain.pem", "web.key")
        api("deploy", {"resources": [{"kind": "sandboxes", "spec": {"domain": "wake.test"}}]})
    with admin.sandboxes.create(f"{route}-{count}", cpu=1, memory="2Gi",
                                disk="2Gi", files=FILE) as box:
        expected = serve(box, 1)
        if route == "https":
            domain = urlsplit(box.url(8111, public=True)).hostname
            seen = set()
            wait(lambda: web_ready(domain, seen), 60)
        with box.forward(8111) if route == "tcp" else nullcontext() as tunnel:
            box.sleep()
            if route == "https":
                fetch = lambda: http_read(None, domain)
            elif route == "tcp":
                fetch = lambda: http_read(tunnel.port)
            else:
                fetch = lambda: command(box, route == "ssh")
            group(box, expected, route, count, fetch)


def timed(admin, gib, samples, quiet, drop=False):
    label = f"{'cold-' if drop else ''}{gib}Gi"
    times, good, lost, disk_starts, box = [], 0, 0, 0, None
    try:
        # A box that is lost costs its sample, not the ones after it.
        for sample in range(1, samples + 1):
            quiet()
            try:
                if box is None:
                    box = admin.sandboxes.create(f"{label.lower()}-{sample}", cpu=1, memory=f"{gib+1}Gi", disk="2Gi",
                                                 files=FILE, sleep_after=None)
                    expected = serve(box, gib)
                box.sleep()
                if drop:
                    emit("dropped", sample=f"{label}-{sample}", **forget(box))
                duration, matched, reboot = group(box, expected, f"{label}-{sample}", 1,
                                                  lambda: command(box, False), gib=gib)
                times.append(duration)
                good += int(matched)
                disk_starts += int(reboot)
                if not matched or reboot:
                    raise RuntimeError("the programs of this box are lost, the next sample gets a new one")
            except Exception as exc:
                if len(times) < sample:
                    times.append(math.inf)
                issue(f"{label}-{sample}-box", exc)
                lost += 1
                if box is not None:
                    box.remove()
                    box = None
                if lost == 3:
                    break
    finally:
        if box is not None:
            box.remove()
    if drop:
        emit(label, judged=False, n=len(times), matches=good, lost=lost, from_disk=disk_starts, ms=[round(s*1000, 3) for s in times],
             median_ms=round(sorted(times)[len(times) // 2]*1000, 3), max_ms=round(max(times)*1000, 3))
        return
    times.sort()
    p95 = times[min(len(times), math.ceil(.95 * samples)) - 1]
    check(f"p95-{gib}Gi", p95 <= 1 and good == len(times) == samples and not disk_starts, n=len(times), matches=good, lost=lost,
          from_disk=disk_starts, ms=round(p95*1000, 3), median_ms=round(times[len(times) // 2]*1000, 3), max_ms=round(times[-1]*1000, 3))


def cold(admin, gib, samples):
    timed(admin, gib, samples, lambda: None, drop=True)


def held(tunnel):
    sock = socket.create_connection((tunnel.host, tunnel.port), timeout=10)
    sock.sendall(b"hold\n")
    assert sock.recv(32) == b"ready\n"
    return sock


def force(admin):
    with admin.sandboxes.create("forced", cpu=1, memory="1Gi", disk="2Gi", files=FILE) as box:
        serve(box, 0)
        with box.forward(8111) as tunnel, held(tunnel) as sock:
            assert not select.select([sock], [], [], .1)[0]
            box.sleep()
            try:
                closed = sock.recv(1) == b""
            except ConnectionResetError:
                closed = True
            check("forced", closed and box.state == "asleep", closed=closed, state=box.state)
        emit("checkpoint", **checkpoint(box, "checkpoint"))


def cpu_counters(box):
    unit = "nca-sandbox@" + box.id + ".service"
    group_path = sp.check_output(["systemctl", "show", "--property=ControlGroup", "--value",
                                  unit], text=True).strip()
    assert group_path.endswith("/" + unit)
    path = Path("/sys/fs/cgroup" + group_path) / "cpu.stat"
    assert path.is_file()
    return path


def idle(admin, kind):
    initial = load()
    opts = {} if kind == "default" else {"sleep_after": None if kind == "control" else "30s"}
    with admin.sandboxes.create(kind, cpu=1, memory="1Gi", disk="2Gi", files=FILE, **opts) as box:
        counters = cpu_counters(box)
        assert box.state == "running"
        baseline = snapshot(box)
        emit("idle-start", kind=kind, setting=box.sleep_after, load=initial)
        if kind in ("default", "control"):
            # Measure from the Running commit, including the create response.
            elapsed = (time.time() * 1000 - baseline["last_change"]) / 1000
            start = CLOCK() - elapsed
            timeout = 660
        else:
            timeout = 90
            if kind == "foreground":
                start = CLOCK()
                result = box.run("sleep 60 && echo done", timeout="90s")
                assert result.exit_code == 0 and result.stdout == "done\n"
            elif kind == "cpu":
                start = CLOCK()
                job = box.start("exec python3 /probe.py loop")
                before = counters.read_text()
                time.sleep(60)
                after = counters.read_text()
                # Only request output once the isolated CPU hold is over.
                result = job.wait()
                wall, cpu = map(float, result.stdout.split())
                usage = lambda text: int(text.split("usage_usec ")[1].split()[0])
                check("cpu-duty", wall >= 60 and .095 <= cpu/wall <= .105,
                      wall_s=round(wall, 3), process_s=round(cpu, 3),
                      cgroup_s=round((usage(after)-usage(before))/1e6, 3))
            else:
                serve(box, 0)
                with box.forward(8111) as tunnel, held(tunnel) as sock:
                    start = CLOCK()
                    assert not select.select([sock], [], [], 60)[0]
            elapsed = CLOCK() - start
            current = snapshot(box)
            check("hold-" + kind, elapsed >= 60 and current["state"] == "running"
                  and current["sleeps"] == baseline["sleeps"], held_s=round(elapsed, 3), **current)
            start = CLOCK()
        last = start
        while CLOCK() - start < timeout:
            current = snapshot(box)
            if current["state"] != "running":
                break
            last = CLOCK()
            time.sleep(min(.5, max(0, timeout - (CLOCK() - start))))
        now = CLOCK()
        current = snapshot(box)
        if kind == "control":
            ok = current["state"] == "running" and current["sleeps"] == 0 and now-start >= 660
        else:
            ok = current["state"] == "asleep" and current["cpu"] == current["memory"] == 0
            if kind == "default":
                committed = (current["last_change"]-baseline["last_change"])/1000
                ok &= 600 <= committed <= 660
                emit("default-events", idle_s=committed)
            else:
                ok &= now-start <= 90
        check("idle-" + kind, ok, last_running_s=round(last-start, 3),
              elapsed_s=round(now-start, 3), **current)


def capacity(admin):
    def available():
        return api("machines/0000000000000001")["resources"]["available"]["memory"]

    load()
    with admin.sandboxes.create("starved", cpu=1, memory="1Gi", disk="2Gi") as box:
        box.sleep()
        memory = (available() >> 20) << 20
        with admin.sandboxes.create("occupant", cpu=1, memory=memory, disk="2Gi",
                                    sleep_after=None) as blocker:
            left = available()
            assert blocker.state == "running" and left < 1 << 30
            start = CLOCK()
            try:
                box.run("true")
                code, reason = 200, ""
            except Exception as exc:
                code, reason = getattr(exc, "status", None), said(exc)
            elapsed = CLOCK()-start
            check("capacity", code == 503 and "waiting for space on a ready machine" in reason and elapsed <= 60,
                  occupied_bytes=memory, available_bytes=left, status=code, reason=reason,
                  elapsed_s=round(elapsed, 3))


def attempt(fn, *args, judged=True):
    name = "-".join([fn.__name__, *(str(a) for a in args[1:] if not callable(a))])
    PART.failed, PART.judged = [], judged
    try:
        fn(*args)
    except Exception as exc:
        issue(name, exc)
    parts = PARTS if judged else REPORTED
    parts[name] = int(bool(PART.failed))
    emit("part", name=name, judged=judged, exit=parts[name], failed=PART.failed)


def rest(admin, rehearsal):
    # A rehearsal leaves out the two waits of 660 s and most of the timed wakes.
    long = () if rehearsal else ("control", "default")
    began = CLOCK()
    with ThreadPoolExecutor(5) as pool:
        waits = [pool.submit(attempt, idle, admin, kind) for kind in long]
        holds = [pool.submit(attempt, idle, admin, kind) for kind in ("foreground", "cpu", "connection")]

        def quiet():
            # The default box writes its memory at 600 s and the control ends at 660 s.
            # Neither a timed wake nor the full machine runs beside that.
            if CLOCK() - began > 500:
                finished(waits)

        for route in ("command", "ssh", "tcp", "https"):
            for count in (1, 50):
                if (route, count) != ("command", 1):
                    attempt(wakes, admin, route, count)
        attempt(force, admin)
        finished(holds)
        quiet()
        attempt(capacity, admin)
        for gib in (1, 4):
            attempt(timed, admin, gib, 3 if rehearsal else 20, quiet)


def short(admin, rehearsal):
    # The sentences that a change to every wake touches, for a repeat on another commit.
    attempt(wakes, admin, "command", 50)
    attempt(force, admin)
    for gib in (1, 4):
        attempt(timed, admin, gib, 3 if rehearsal else 20, lambda: None)
    # No bound of the record covers these: they show what a wake from the disk costs.
    for gib in (1, 4):
        attempt(cold, admin, gib, 5, judged=False)


def main():
    mode = sys.argv[1]
    assert mode in ("all", "rehearse", "wakes", "wakes-rehearse")
    emit("start", mode=mode, load=load())
    with Engines(), ingress(), controller() as key, Cluster("10.90.23.1:7400", api_key=key,
                                                            timeout="90s") as admin:
        if mode.startswith("wakes"):
            short(admin, mode != "wakes")
        else:
            attempt(first, admin)
            rest(admin, mode == "rehearse")
    emit("finished", mode=mode, parts=PARTS, not_judged=REPORTED, wakes=len(WAKES),
         from_disk=FROM_DISK, failed=FAILURES)
    if FAILURES:
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        issue("fixture", error)
        sys.exit(1)
