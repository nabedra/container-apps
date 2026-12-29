"""VBOX-003. The only invocation entry point is run.sh."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, nullcontext
import http.client
import json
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
sys.path[:0] = [str(HERE.parent / "VBOX-023"), str(HERE.parents[5] / "sdk/python/src")]
from fixture import controller, api
from nabedra_container_apps import Cluster

CLOCK = time.monotonic
READ = "/usr/local/bin/python3 /probe.py read"
FILE = {"/probe.py": (HERE / "server.py").read_text()}
DATA = Path("ready/data")
FAILURES = []


def emit(case, **fields):
    print(json.dumps({"case": case, **fields}, separators=(",", ":")), flush=True)


def check(case, condition, **fields):
    emit(case, ok=bool(condition), **fields)
    if not condition:
        FAILURES.append(case)


def issue(case, error):
    frames = traceback.extract_tb(error.__traceback__)
    reasons = ("sandbox network unavailable", "sandbox did not start", "no machine has room",
               "sandbox assignment ended", "could not save programs", "timed out", "not ready",
               "Connection refused", "no sandbox controller", "sandbox engine stopped")
    check(case, False, error=type(error).__name__, status=getattr(error, "status", None),
          causes=[r for r in reasons if r in str(error)],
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
                hotplug=cfg["memory"].get("hotplug_size"), tap=cfg["net"][0].get("tap") == "tap0",
                cid=cfg["vsock"].get("cid"), host_mac_cleared=cfg["net"][0].get("host_mac") is None)


@contextmanager
def diagnostic():
    # Only the first functional command wake is traced, never the p95 samples.
    # No raw read/write or free-form strings enter the log.
    proc = sp.Popen(["strace", "-qq", "-f", "-s", "1536", "-e",
                     "trace=read,write,readv,writev,recvfrom,recvmsg,sendto,sendmsg",
                     "-p", Path("host.pid").read_text()], stderr=sp.PIPE)
    patterns = ("OnDemand", "CopyOnWrite", "vm.restore", "vm.create", "vm.resume", "vm.boot",
                "Permission denied", "Invalid argument", "No such file", "Operation not permitted",
                "Not supported", "Out of memory", "Cannot allocate memory", "virtio", "userfaultfd",
                "Restore", "Vcpu", "Device", "Kvm", "memory", "snapshot", "vsock", "tap0",
                "Network", "Seccomp", "failed", "error", "HTTP/1.1 500", "HTTP/1.1 400",
                "PermissionDenied", "NotFound", "No such device", "VmRestore", "VmSnapshot",
                "Operation not supported", "enable_cap", "KVM_SET", "kvm_run", "cpuid", "dirty",
                "ioctl", "disks", "socket", "File exists", "Address already in use", "Too many",
                "faultfd", "uffd", "VirtioMem", "Machine", "no space", "Mmap", "InvalidInput",
                "config", "serialize", "capability", "cpu", "arch", "seccomp", "decompress",
                "serial", "create", "device", "xsave", "MSR", "Clock", "Tap", "Open", "CpuManager")
    report = []

    def collect():
        for line in proc.stderr:
            if b"/api/v1/vm." in line or b"HTTP/1.1 5" in line or b"HTTP/1.1 4" in line or b"restore" in line.lower():
                matches = [p for p in patterns if p.lower().encode() in line.lower()]
                if matches and matches != ["Restore"]:
                    report.append(matches)
    reader = threading.Thread(target=collect)
    reader.start()
    try:
        time.sleep(.08)
        yield
    finally:
        proc.terminate()
        proc.wait(timeout=5)
        reader.join()
        emit("engine", classified=report[:48])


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
        reason = next((s for s in ("ConnectionRefusedError", "Permission denied", "No such file",
                                    "Host key verification failed", "timed out", "Connection closed")
                       if s in error), "no response")
        return boot, None, 0, f"{code} {reason}"
    response = json.loads(lines[1])
    assert boot == response[0]
    return *response, "ok"


def group(box, expected, route, count, fetch, trace=False, gib=1):
    before = snapshot(box)
    assert before["state"] == "asleep"
    barrier = threading.Barrier(count, timeout=30)

    def visit(_):
        barrier.wait()
        start = CLOCK()
        try:
            boot, marker, rss, status = fetch()
        except Exception as exc:
            boot, marker, rss, status = None, None, 0, type(exc).__name__
        return start, CLOCK() - start, boot, marker, rss, status

    initial_load = load()
    with diagnostic() if trace else nullcontext(), ThreadPoolExecutor(count) as pool:
        rows = list(pool.map(visit, range(count)))
    after = snapshot(box)
    wakes = after["wakes"] - before["wakes"]
    starts = after["starts"] - before["starts"]
    running = after["running"] - before["running"]
    good = sum((b, m) == expected and rss >= gib << 20 and status == "ok"
               for _, _, b, m, rss, status in rows)
    slowest = max(r[1] for r in rows)
    check(route, good == count and wakes == starts == running == 1 and slowest <= 60
          and after["inc"] == before["inc"] + 1 and after["state"] == "running"
          and after["restarted_at"] == before["restarted_at"],
          count=count, matches=good, wakes=wakes, starts=starts, running=running, load=initial_load,
          statuses=Counter(r[-1] for r in rows), boots=Counter(r[2] or "missing" for r in rows),
          spread_ms=round((max(r[0] for r in rows) - min(r[0] for r in rows))*1000, 3),
          max_ms=round(slowest*1000, 3), post=after)
    if trace:
        emit("restore", **checkpoint(box, "restore"))
    return slowest, good == count, after["restarted_at"] != before["restarted_at"]


def first(admin, resume=False):
    with admin.sandboxes.create("single", cpu=1, memory="2Gi", disk="2Gi", files=FILE) as box:
        expected = serve(box, 1)
        box.sleep()
        before = snapshot(box)
        emit("checkpoint", **checkpoint(box, "checkpoint"))
        if resume:
            group(box, expected, "command", 1, lambda: command(box, False), trace=True)
            return
        reads = [admin.sandboxes.get(box.name).state for _ in range(3)]
        lists = [next(b.state for b in admin.sandboxes.list() if b.id == box.id) for _ in range(3)]
        after = snapshot(box)
        check("metadata", reads + lists == ["asleep"] * 6 and after == before
              and before["cpu"] == before["memory"] == 0, reads=reads, lists=lists, **before)
        group(box, expected, "command", 1, lambda: command(box, False), trace=True)


def http_read(port, domain=None):
    if domain:
        conn = http.client.HTTPSConnection(domain, timeout=65,
                                            context=ssl.create_default_context(cafile="ca.crt"))
        conn._create_connection = lambda *a, **k: socket.create_connection(("127.0.0.1", 443), 65)
    else:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=65)
    with closing(conn):
        conn.request("GET", "/")
        reply = conn.getresponse()
        if reply.status != 200:
            return None, None, 0, str(reply.status)
        return *json.loads(reply.read()), "ok"


def web_ready(domain):
    try:
        with socket.create_connection(("127.0.0.1", 443), 3) as sock:
            ctx = ssl.create_default_context(cafile="ca.crt")
            with ctx.wrap_socket(sock, server_hostname=domain):
                return True
    except OSError:
        return False


def wakes(admin, route, count):
    if route == "https" and count == 1:
        admin.certificates.add("web.crt", "web.key")
        api("deploy", {"resources": [{"kind": "sandboxes", "spec": {"domain": "wake.test"}}]})
    with admin.sandboxes.create(f"{route}-{count}", cpu=1, memory="2Gi",
                                disk="2Gi", files=FILE) as box:
        expected = serve(box, 1)
        if route == "https":
            domain = urlsplit(box.url(8111, public=True)).hostname
            wait(lambda: web_ready(domain))
        with box.forward(8111) if route == "tcp" else nullcontext() as tunnel:
            box.sleep()
            if route == "https":
                fetch = lambda: http_read(None, domain)
            elif route == "tcp":
                fetch = lambda: http_read(tunnel.port)
            else:
                fetch = lambda: command(box, route == "ssh")
            group(box, expected, route, count, fetch)


def timed(admin, gib):
    times = []
    good = 0
    with admin.sandboxes.create(f"timed-{gib}", cpu=1, memory=f"{gib+1}Gi", disk="2Gi",
                                files=FILE, sleep_after=None) as box:
        expected = serve(box, gib)
        for sample in range(1, 21):
            box.sleep()
            duration, matched, reboot = group(box, expected, f"{gib}Gi-{sample}", 1,
                                               lambda: command(box, False), gib=gib)
            good += int(matched)
            times.append(duration)
            # If a boot lost the program, populate the next sample from scratch.
            # The lost response remains a failure.
            if sample < 20 and reboot:
                expected = serve(box, gib)
    p95 = sorted(times)[18]
    check(f"p95-{gib}Gi", p95 <= 1 and good == 20, n=len(times), matches=good,
          ms=round(p95*1000, 3))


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
                code, reason = 200, False
            except Exception as exc:
                code = getattr(exc, "status", None)
                reason = "waiting for space on a ready machine holding the source disk" in str(exc)
            elapsed = CLOCK()-start
            check("capacity", code == 503 and reason and elapsed <= 60, occupied_bytes=memory,
                  available_bytes=left, status=code, disk_holder_full=reason, elapsed_s=round(elapsed, 3))


def attempt(fn, *args):
    try:
        fn(*args)
    except Exception as exc:
        issue(fn.__name__ + "-" + "-".join(str(a) for a in args[1:]), exc)


def rest(admin):
    with ThreadPoolExecutor(5) as pool:
        holds = [pool.submit(attempt, idle, admin, kind)
                 for kind in ("control", "default", "foreground", "cpu", "connection")]
        for route in ("command", "ssh", "tcp", "https"):
            for count in (1, 50):
                if (route, count) != ("command", 1):
                    attempt(wakes, admin, route, count)
        attempt(force, admin)
        for job in holds[2:]:
            job.result()
        attempt(capacity, admin)
        for gib in (1, 4):
            attempt(timed, admin, gib)
        for job in holds[:2]:
            job.result()


def main():
    mode = sys.argv[1]
    assert mode in ("first", "rest", "all", "resume")
    emit("start", mode=mode, load=load())
    with ingress(), controller() as key, Cluster("10.90.23.1:7400", api_key=key,
                                               timeout="90s") as admin:
        if mode in ("first", "all", "resume"):
            attempt(first, admin, mode == "resume")
        if mode in ("rest", "all", "resume"):
            rest(admin)
    emit("finished", failed=FAILURES)
    if FAILURES:
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        issue("fixture", error)
        sys.exit(1)
