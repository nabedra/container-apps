"""One VBOX-018 run in the namespace created by run.sh."""
from collections import Counter
from contextlib import ExitStack, closing, contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import secrets
import sqlite3
import ssl
import subprocess as sp
import sys
import threading
import time
import traceback

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(Path.cwd()), str(HERE.parents[5] / "sdk/python/src")]
from fixture import api, controller
from nabedra_container_apps import App, AuthenticationError, Cluster, Secret, UsageWebhook, webhook

LABELS = {"team": "red", "work": "meter"}
MACHINE = {"ingress": "true", "pool": "west"}  # the first machine is an ingress by itself
MIB = 1 << 20
CLOCKS = ("cpu_reserved_core_ms", "memory_reserved_mib_ms", "pod_ms", "disk_mib_ms")
BYTES = ("egress_bytes", "private_bytes", "ingress_bytes")
FIELDS = ("reserved_cpu", "max_cpu", "reserved_memory", "max_memory", "pods", "disk")
NONE = (0, 0, 0, 0, 0, 0)
SMALL = (1, 4, 4096*MIB, 4096*MIB, 1, 20480*MIB)
LARGE = (2, 8, 8192*MIB, 8192*MIB, 1, 40960*MIB)
ASLEEP = (*NONE[:-1], 40960*MIB)
FAILED = []
BATCHES = {}
RECEIVED = Counter()
TRANSFERS = {}
GROUPS = Path.cwd() / "groups"


def check(label, condition, *data):
    print("ok" if condition else "FAIL", label, *data)
    if not condition:
        FAILED.append(label)


def until(test, seconds=30):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if result := test():
            return result
        time.sleep(.2)
    raise TimeoutError()


def output(*args, **options):
    return sp.check_output(args, text=True, **options).strip()


@contextmanager
def peers():
    # The integration runtime gives the app its actual assigned address.
    # Run the listener at that address on nca0 as in VBOX-005.
    ns = "/run/netns/" + os.environ["ORIGIN"]
    listener = HERE / "listener.py"
    origin = sp.Popen(["nsenter", "--net=" + ns, "python3", "-I", "-u", listener, "11.55.0.1"],
                      stdout=sp.PIPE, stderr=sp.STDOUT, text=True)
    cid = None
    try:
        assert origin.stdout.readline().strip() == "ready 11.55.0.1"
        ip = until(lambda: Path("pod-db").read_text() if Path("pod-db").exists() else None)
        cid = output("docker", "run", "--pull=never", "-d", "--network", "none",
                     os.environ["APP_IMAGE"], "python3", "-u", "-c", listener.read_text(), "0.0.0.0")
        pid = output("docker", "inspect", "-f", "{{.State.Pid}}", cid)
        output("ip", "link", "add", "db", "type", "veth", "peer", "name", "eth0", "netns", pid)
        output("ip", "link", "set", "db", "master", "nca0", "up")
        inside = ["nsenter", "-t", pid, "-n", "ip"]
        output(*inside, "addr", "add", ip + "/24", "dev", "eth0")
        output(*inside, "link", "set", "eth0", "mtu", "1420", "up")
        output(*inside, "route", "add", "default", "via", Path("gateway").read_text())
        until(lambda: output("docker", "logs", cid).startswith("ready "))
        print("app address", ip)
        yield
    finally:
        origin.terminate()
        print("external", origin.communicate(timeout=10)[0].splitlines())
        if cid:
            print("app", output("docker", "logs", cid, stderr=sp.STDOUT).splitlines())
            output("docker", "rm", "-f", cid)


@contextmanager
def receiver():
    secret = secrets.token_hex(32)

    class Receiver(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            headers = dict(self.headers)
            RECEIVED["attempts"] += 1
            try:
                batch = webhook.verify_usage(body, headers, secret=secret)
            except Exception as exc:
                check("signature or format", False, type(exc).__name__)
            else:
                RECEIVED["verified"] += 1
                if not BATCHES:
                    # Keep JSON valid, alter just one character of the first batch ID.
                    pos = body.index(batch.id.encode())
                    changed = bytearray(body)
                    changed[pos] = ord("a") if changed[pos] != ord("a") else ord("b")
                    try:
                        webhook.verify_usage(bytes(changed), headers, secret=secret)
                    except AuthenticationError:
                        RECEIVED["rejected"] += 1
                raw = json.loads(body)
                prior = BATCHES.setdefault(batch.id, raw)
                if prior != raw:
                    check("stable redelivery", False)
            self.send_response(204)
            self.end_headers()

    with HTTPServer(("10.90.24.1", 9443), Receiver) as server:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain("server.crt", "server.key")
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield secret
        finally:
            server.shutdown()
            thread.join()


def records():
    return [r for batch in list(BATCHES.values()) for r in batch["records"]]


def segments(text):
    """TCP segments sent again, and those the other end reported as received twice."""
    lines = [line.split() for line in text.splitlines()]
    found = {k: int(v) for names, values in zip(lines[::2], lines[1::2]) for k, v in zip(names[1:], values[1:])}
    return found["RetransSegs"], found["TCPDSACKRecvSegs"]


def counters():
    """The origin's repeated segments, and the packets and bytes of each address in nca_meter."""
    origin = segments(output("ip", "netns", "exec", os.environ["ORIGIN"], "cat", "/proc/net/snmp", "/proc/net/netstat"))
    meter = {}
    for item in json.loads(output("nft", "-j", "list", "table", "inet", "nca_meter"))["nftables"]:
        for element in item.get("set", {}).get("elem", []):
            element = element["elem"]
            meter[item["set"]["name"], element["val"]] = element["counter"]["packets"], element["counter"]["bytes"]
    return origin, meter


def difference(before, after):
    origin = tuple(b - a for a, b in zip(before[0], after[0]))
    meter = {" ".join(k): tuple(b - a for a, b in zip(before[1].get(k, (0, 0)), v)) for k, v in after[1].items()}
    return "origin RetransSegs, TCPDSACKRecvSegs", origin, "nca_meter packets, bytes", {k: v for k, v in meter.items() if any(v)}


def traffic(box, host, operation, counter):
    code = f"""cat /proc/net/snmp /proc/net/netstat
python3 - <<'PY'
import http.client
c = http.client.HTTPConnection("{host}", 8080, timeout=12)
send = "{operation}" == "POST"
c.request("{operation}", "/", b"x" * (10 << 20) if send else None)
response = c.getresponse()
data = response.read()
assert response.status == 200 and data == (b"ok" if send else b"y" * (10 << 20))
print("complete", 10 << 20)
PY
code=$?
cat /proc/net/snmp /proc/net/netstat
exit $code"""
    before = counters()
    TRANSFERS[counter] = time.time_ns() // 1_000_000
    try:
        result = box.run(code, timeout="20s")
    finally:
        time.sleep(.3)
        print("counted", operation, host, *difference(before, counters()))
    first, done, last = result.stdout.partition(f"complete {10*MIB}\n")
    check(operation + " " + host, result.exit_code == 0 and bool(done),
          "exit", result.exit_code, "bytes", 10*MIB if done else None)
    if done:
        print("guest RetransSegs, TCPDSACKRecvSegs", tuple(b - a for a, b in zip(segments(first), segments(last))))
    print("guest stderr", repr(result.stderr[-2000:]))


def held(stage, expected, team="red"):
    current = api("quotas/team/" + team)["held"]
    values = tuple(current[k] for k in FIELDS[:-1])
    check(stage + " quota", values == expected[:-1], values)


def wait_phase(start):
    time.sleep(max(0, 30 - (time.monotonic() - start)))
    print("settled seconds", round(time.monotonic() - start, 3))


def pending(admin, db):
    with admin.sandboxes.create("waiting", labels={"team": "blue"}, cpu=1, memory="1Gi",
                                disk="2Gi", sleep_after=None) as box:
        start = time.monotonic()
        for when in ["start", "end"]:
            if when == "end":
                wait_phase(start)
            box.refresh()
            rows = db.execute("SELECT COUNT(*) FROM sandbox_holding WHERE id=?", (box.id,)).fetchone()[0]
            check("pending " + when, box.state == "pending" and box.machine is None and rows == 0,
                  box.id, box.state, "holdings", rows)
            held("pending " + when, NONE, "blue")
        return box.id


def create(boxes):
    # A cold image may outlive the controller's synchronous create wait.
    # Poll the original request by name. Never issue another create.
    try:
        box = boxes.create("metered", labels=LABELS, connects_to=["db"], cpu=4,
                           memory="4Gi", disk="20Gi", sleep_after=None)
    except Exception as exc:
        if getattr(exc, "status", None) not in (503, 504):
            raise
        box = boxes.get("metered")
    if box.state != "running":
        print("image preparation", box.state, box.id)
        until(lambda: box.refresh().state in ("running", "failed"), 600)
    assert box.state == "running"
    return box


@contextmanager
def memory(box, step):
    """What the engine's group reported last during a step that can end the engine for want of memory."""
    unit = f"nca-sandbox@{box.id}.service"
    stop, last, top = threading.Event(), {}, Counter()

    def watch():
        while not stop.wait(.05):
            for group in GROUPS.glob("system.slice/*/" + unit):
                try:
                    last.update(line.split() for line in (group / "memory.events").read_text().splitlines())
                    last["memory.max"] = (group / "memory.max").read_text().strip()
                    top["memory.current"] = max(top["memory.current"], int((group / "memory.current").read_text()))
                except (OSError, ValueError):  # the group goes away with its engine
                    pass

    thread = threading.Thread(target=watch)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join()
        print("engine memory", step, last, "highest", dict(top), "unit",
              output("systemctl", "show", "-p", "Result,ActiveState,ExecMainStatus", unit).split())


@contextmanager
def capture_partial(db):
    """Keep the completed observations even if a later operation stops the run."""
    try:
        yield
    except Exception:
        time.sleep(23)
        for box, in db.execute("SELECT DISTINCT json_extract(data,'$.id') FROM event "
                               "WHERE type LIKE 'sandbox.%'"):
            events(db, box)
        for row in records():
            if row["kind"] == "sandbox":
                print("partial record", row["resource_id"], row["start"], row["end"],
                      row["labels"], row["machine_labels"], row["usage"], row["held"])
        raise


def journey(admin, db):
    admin.machines.label("0000000000000001", {"pool": "west"})
    admin.quotas.set({"team": "blue"}, pods=0)
    admin.quotas.set({"team": "red"}, pods=1)
    admin.deploy(App("db", image=os.environ["APP_IMAGE"],
                     env={"FIXTURE_ROLE": "db"})).wait_ready(timeout="90s")
    with peers(), receiver() as secret:
        admin.secrets.set("usage-signing", secret)
        admin.deploy(UsageWebhook(url="https://10.90.24.1:9443/", secret=Secret("usage-signing"), every="10s"))
        period = api("usage-webhook")["every"]
        check("webhook ms", period == 10000, period)
        with capture_partial(db), create(admin.sandboxes) as box:
            start = time.monotonic()
            print("guest", box.id, box.state, box.machine)
            held("running", SMALL)
            # Allow the meter to open before transferring payloads.
            time.sleep(6)
            traffic(box, "11.55.0.1", "POST", "egress_bytes")
            wait_phase(start)
            box.resize(cpu=8, memory="8Gi", disk="40Gi")
            check("resized", (box.cpu, box.memory, box.disk) == (8, 8192*MIB, 40960*MIB))
            held("resized", LARGE)
            traffic(box, "db.internal", "POST", "private_bytes")
            queued = pending(admin, db)
            with memory(box, "sleep"):
                box.sleep()
            start = time.monotonic()
            check("sleep", box.state == "asleep", box.state)
            held("sleep", ASLEEP)
            wait_phase(start)
            with memory(box, "wake"):
                result = box.run("true")
            start = time.monotonic()
            check("wake", result.exit_code == 0 and box.refresh().state == "running", box.state)
            held("wake", LARGE)
            time.sleep(6)
            traffic(box, "11.55.0.1", "GET", "ingress_bytes")
            wait_phase(start)
        held("removed", NONE)
        # Allow two complete sealing boundaries and delivery before closing.
        time.sleep(23)
        status = api("usage-webhook")
        check("outbox drained", status["undelivered"] == 0, status["undelivered"])
    return box.id, queued


def events(db, box):
    rows = db.execute("SELECT ts,type FROM event WHERE type LIKE 'sandbox.%' AND "
                      "json_extract(data,'$.id')=? ORDER BY seq", (box,)).fetchall()
    print("events", box, rows)
    return rows


def review(db, box, queued):
    check("verified", RECEIVED["attempts"] == RECEIVED["verified"] > 0,
          dict(RECEIVED), "unique", len(BATCHES))
    check("one altered byte rejected", RECEIVED["rejected"] == 1)
    # Reject unexpected fields, including any price in a quantity map.
    allowed = {*CLOCKS, *BYTES, "cpu_used_core_ms", "cpu_burst_core_ms", "memory_used_mib_ms",
               "memory_burst_mib_ms", "cpu_capacity_core_ms", "memory_capacity_mib_ms"}
    check("unpriced", all(set(b) == {"id", "cluster_id", "records", "split"} for b in BATCHES.values())
          and all(set(r) == {"id", "kind", "resource_id", "labels", "machine_labels", "start",
                             "end", "usage", "held"} and set(r["held"]) == set(FIELDS)
                  and set(r["usage"]) <= allowed for r in records()))
    pending_events = events(db, queued)
    pending_rows = [r for r in records() if r["resource_id"] == queued]
    check("pending zero", not pending_rows and pending_events[-1][0] - pending_events[0][0] >= 30000
          and all(e in {"sandbox.created", "sandbox.waiting", "sandbox.removed"} for _, e in pending_events),
          "records", len(pending_rows))
    rows = [r for r in records() if r["kind"] == "sandbox" or r["resource_id"] == box]
    check("identity", rows and all(
        r["kind"] == "sandbox" and r["resource_id"] == box and
        r["labels"] == LABELS and r["machine_labels"] == MACHINE for r in rows), len(rows))
    for r in rows:
        print("identity", r["id"], r["kind"], r["resource_id"], r["labels"], r["machine_labels"])
    states = ["sandbox.starting", "sandbox.resizing", "sandbox.asleep",
              "sandbox.starting", "sandbox.removed"]
    changes = [(ts, e) for ts, e in events(db, box) if e in states]
    assert [e for _, e in changes] == states
    steps = list(zip((ts for ts, _ in changes), (SMALL, LARGE, ASLEEP, LARGE, NONE)))
    if not rows:
        return
    check("contiguous", rows[0]["start"] <= steps[0][0] and rows[-1]["end"] >= steps[-1][0]
          and all(r["start"] < r["end"] for r in rows)
          and all(a["end"] == b["start"] for a, b in zip(rows, rows[1:])))
    totals, expected = Counter(), Counter()
    seen = set()
    print("clocks", CLOCKS, "network", BYTES, "held", FIELDS)
    for r in rows:
        lo, hi = r["start"], r["end"]
        want = Counter()
        tolerance = Counter()
        for (start, state), (end, _) in zip(steps, steps[1:]):
            ms = min(end, hi) - max(start, lo)
            if ms <= 0:
                continue
            rates = (state[0], state[2] // MIB, state[4], state[-1] // MIB)
            for name, rate in zip(CLOCKS, rates):
                want[name] += ms * rate
                tolerance[name] = max(tolerance[name], 25 * rate)
        state_index = max((i for i, (ts, _) in enumerate(steps) if ts <= hi), default=-1)
        actual = tuple(r["held"][k] for k in FIELDS)
        seen.add(state_index)
        measured = Counter(r["usage"])
        check(f"{lo}..{hi}", all(abs(measured[k]-want[k]) <= tolerance[k] for k in CLOCKS)
              and actual == steps[state_index][1], "measured", tuple(measured[k] for k in CLOCKS),
              "expected", tuple(want[k] for k in CLOCKS), "bytes", tuple(measured[k] for k in BYTES),
              "held", actual)
        totals.update(measured)
        expected.update(want)
    check("held each step", seen == set(range(5)), sorted(seen))
    print("sum measured", dict(totals), "expected", dict(expected))
    # Each transfer has a separate observation window. Include its first
    # sealing interval and all following ones before the next transfer.
    bounds = [TRANSFERS[k] for k in BYTES] + [rows[-1]["end"] + 1]
    for k, start, end in zip(BYTES, bounds, bounds[1:]):
        growth = sum(r["usage"].get(k, 0) for r in rows if start <= r["end"] < end)
        check(k, 10*MIB <= growth <= 11*MIB, "growth", growth, "from", start, "to", end)


def main():
    while os.getloadavg()[0] >= 8:
        time.sleep(2)
    print("load", os.getloadavg()[0])
    GROUPS.mkdir()
    sp.run(["mount", "-t", "cgroup2", "none", GROUPS], check=True)  # /sys was mounted again without it
    with ExitStack() as stack:
        add = stack.enter_context
        key = add(controller())
        admin = add(Cluster("10.90.23.1:7400", api_key=key, timeout="600s"))
        db = add(closing(sqlite3.connect("file:ready/data/state.db?mode=ro", uri=True)))
        box, queued = journey(admin, db)
        review(db, box, queued)
    print("VBOX-018", "FAIL" if FAILED else "PASS", FAILED)
    sys.exit(bool(FAILED))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        frames = traceback.extract_tb(exc.__traceback__)
        print(type(exc).__name__, getattr(exc, "status", None), str(exc)[:600],
              [(Path(f.filename).name, f.lineno) for f in frames[-8:]])
        print("verified so far", dict(RECEIVED))
        sys.exit(1)
