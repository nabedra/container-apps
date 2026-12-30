"""VBOX-008. Isolate only the worker API. Independent SSH observers follow both disks."""
import functools
import http.server
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import ssl
import subprocess as sp
import sys
import threading
import time
import traceback

HERE = Path(__file__).resolve().parent
os.chdir("/opt/nca/work")
sys.path[:0] = [str(HERE.parent / "VBOX-023"), str(HERE.parent / "VBOX-025"),
                str(HERE.parents[5] / "sdk/python/src")]
from fixture import HOME, api, wait_for_machine
from store import Store, BUCKET
from nabedra_container_apps import Cluster

CLOCK = time.monotonic
MAIN, A, B = [str(ipaddress.IPv4Address(x)) for x in [os.environ["MAIN"], *sys.argv[1:]]]
assert len({MAIN, A, B}) == 3 and all(ipaddress.ip_address(x).is_private for x in (MAIN, A, B))
ROLE = {A: "first", B: "second"}
SIZE = dict(cpu=1, memory="1Gi", disk="2Gi", sleep_after=None, internet=False)
IDLE = 15
STAGE = "setup"
RUN = os.environ["AT"].split("/")[-2]
IDS = {}
SSH = ["ssh", "-oBatchMode=yes", "-oConnectTimeout=5", "-oStrictHostKeyChecking=accept-new",
       "-oExitOnForwardFailure=yes", "-i", "/home/ubuntu/.ssh/id_ed25519"]


def stage(name):
    global STAGE
    STAGE = name
    print(name, flush=True)
    sp.run(["aws", "s3", "cp", "--quiet", "../run.txt", os.environ["AT"] + "/" + name + ".txt"], check=True)


def until(test, seconds=120, delay=.5):
    end = CLOCK() + seconds
    while CLOCK() < end:
        if result := test():
            return result
        time.sleep(delay)
    raise TimeoutError()


def ssh(host, command, *args):
    return [*SSH, *args, "ubuntu@" + host, "sudo -n bash -euc " +
            shlex.quote("cd /opt/nca/work; " + command)]


def remote(host, command, **options):
    return sp.check_output(ssh(host, command), stderr=sp.DEVNULL, timeout=30, **options).decode().strip()


def instance(host):
    scope = ["--instance-ids", IDS[host]] if host in IDS else [
        "--filters", "Name=tag:nca-test,Values=1", "Name=tag:role,Values=peer",
        "Name=tag:run,Values=" + RUN, "Name=tag:record,Values=VBOX-008"]
    data = json.loads(sp.check_output(["aws", "ec2", "describe-instances", *scope, "--output", "json"]))
    if host not in IDS:
        ids = [row["InstanceId"] for r in data["Reservations"] for row in r["Instances"]
               if row.get("PrivateIpAddress") == host and row["State"]["Name"] == "running"]
        IDS[host], = ids
    states = [row["State"]["Name"] for r in data["Reservations"] for row in r["Instances"]
              if row["InstanceId"] == IDS[host]]
    return states[0] if states else "absent"


def terminate(host):
    # The runner starts each peer with instance-initiated shutdown set to terminate.
    assert instance(host) == "running"
    remote(host, "systemd-run --quiet --on-active=3s /usr/sbin/shutdown -h now")
    until(lambda: instance(host) == "terminated", 210, 3)
    print(ROLE[host], "EC2 confirmed terminated")


def prepare(host):
    until(lambda: sp.run(ssh(host, "test -e available"), stderr=sp.DEVNULL).returncode == 0, 360, 3)
    assert instance(host) == "running"
    assert remote(host, "cat image") == Path("image").read_text().strip()
    print(ROLE[host], remote(host, "grep -E '^(model name|vCPUs)' ../run.txt"))
    data = sp.check_output(["tar", "-cf", "-", "host", "ca.crt"])
    remote(host, "tar xf -", input=data)
    print(ROLE[host], remote(host, "sha256sum host"))


def worker(admin, store, host, home="worker", stale=False):
    cmd = f"export SSL_CERT_FILE=$PWD/ca.crt; exec ./host $PWD/{home} {MAIN}:7400 {host}:7400"
    forward = f"{store.server_port}:127.0.0.1:{store.server_port}"
    p = sp.Popen(ssh(host, cmd, "-R", forward), stdin=sp.PIPE, stdout=sp.PIPE, stderr=sp.DEVNULL)
    if stale:
        reply = p.stdout.readline()
        print("stale worker restart", reply == b"restarted\n", "exited", p.poll() is not None)
        assert reply == b"restarted\n" or p.wait(timeout=10) != 0
        return p
    invite = api("machines:invite", {"role": "worker"})
    api("tokens/" + invite["id"] + ":confirm", {})
    p.stdin.write(invite["value"].encode() + b"\n")
    p.stdin.flush()
    assert p.stdout.readline() == b"started\n"

    def ready():
        assert p.poll() is None
        for machine in admin.machines.list():
            if machine.instance_id == IDS[host]:
                if machine.state == "active" and machine.sandboxes == "ready":
                    return machine.id
                if machine.sandboxes == "check the signed release, image and machine log":
                    print(ROLE[host], "runtime setup failed")
                    raise RuntimeError("runtime")
    mid = until(ready, 240)
    print(ROLE[host], home, "ready", mid)
    return mid, p


class Observer:
    def __init__(self, host, box):
        assert re.fullmatch(r"sb_[0-9a-f]{12}", box.id)
        self.p = sp.Popen(ssh(host, f"exec python3 -I -u {HERE}/observer.py {box.id}"),
                          stdout=sp.PIPE, stderr=sp.DEVNULL)
        self.samples, self.trace = [], []
        self.t = threading.Thread(target=self.watch, daemon=True)
        self.t.start()

    def watch(self):
        for line in self.p.stdout:
            at, active, delta = json.loads(line)
            self.samples.append((CLOCK(), at, active))
            self.trace.extend(delta.splitlines())

    def ok(self):
        assert self.t.is_alive() and self.samples and CLOCK() - self.samples[-1][0] < 3

    def stop(self):
        self.ok()
        self.p.terminate()
        self.p.wait(timeout=10)


def run(box, command):
    reply = box.run(command, timeout="60s")
    assert reply.exit_code == 0
    return reply.stdout.strip()


def writer(box, label):
    program = "LABEL = " + repr(label) + "\n" + (HERE / "writer.py").read_text()
    return box.start("exec /usr/local/bin/python3 -c " + shlex.quote(program))


def recover(admin, store, a, original):
    box = admin.sandboxes.create("stream", **SIZE)
    assert box.machine == a
    b, next_worker = worker(admin, store, B)
    assert a != b
    left, right = Observer(A, box), Observer(B, box)
    until(lambda: left.samples and right.samples, 20)
    job = writer(box, "old1")
    until(lambda: left.trace, 30)
    first = CLOCK()
    boot = run(box, "cat /proc/sys/kernel/random/boot_id")
    checksum = run(box, "sha256sum /original").split()[0]
    print("original boot", boot, "sha256", checksum)
    stage("stream")
    for minute in range(1, 12):
        time.sleep(max(0, first + minute * 60 - CLOCK()))
        left.ok()
        right.ok()
        print("minute", minute, "ticks", len(left.trace), "copied", box.refresh().copied_at)
    stage("partition")
    block = (f"nft add table inet vbox008; "
             "nft 'add chain inet vbox008 in { type filter hook input priority -100; policy accept; }'; "
             "nft 'add chain inet vbox008 out { type filter hook output priority -100; policy accept; }'; "
             f"nft add rule inet vbox008 in ip saddr {MAIN} tcp dport 22 accept; "
             f"nft add rule inet vbox008 out ip daddr {MAIN} tcp sport 22 accept; "
             f"nft add rule inet vbox008 in ip saddr {MAIN} drop; "
             f"nft add rule inet vbox008 out ip daddr {MAIN} drop; "
             f"nft add rule inet vbox008 in ip saddr {B} drop; "
             f"nft add rule inet vbox008 out ip daddr {B} drop")
    remote(A, block)
    isolated, offset = CLOCK(), len(left.trace)
    while CLOCK() - isolated < 60:
        left.ok()
        right.ok()
        assert box.refresh().machine == a and not any(active for _, _, active in right.samples)
        time.sleep(min(1, max(0, isolated + 60 - CLOCK())))
    print("partition seconds", round(CLOCK() - isolated, 3), "writes", len(left.trace)-offset,
          "state", admin.machines.get(a).state)
    # Fence both the worker daemon and systemd's independent hypervisor.
    remote(A, 'pid=$(cat worker/driver.pid); test "$(readlink /proc/$pid/exe)" = "$PWD/host"; '
              'kill -KILL "$pid"; systemctl stop nca-sandbox@' + box.id + '.service; '
              '! systemctl is-active --quiet nca-sandbox@' + box.id + '.service')
    loss, wall = CLOCK(), time.time_ns()
    original.wait(timeout=20)
    until(lambda: left.samples[-1][0] > loss and not left.samples[-1][-1], 10)
    left.ok()
    right.ok()
    assert not right.trace and not any(active for _, _, active in right.samples)
    assert len(left.trace) >= 660 and len(left.trace)-offset >= 59
    ticks = [line.split() for line in left.trace]
    assert all(int(n) == i and label == "old1" for i, (n, stamp, label) in enumerate(ticks, 1))
    gaps = [(int(y[1])-int(x[1]))/1e9 for x, y in zip(ticks, ticks[1:])]
    print("original ticks", len(ticks), "min/max spacing", min(gaps), max(gaps),
          "before fence", len(right.samples), "second machine active", False)
    print("synced observations\n" + "\n".join(left.trace))
    assert min(gaps) > 0 and max(gaps) < 2
    until(lambda: admin.machines.get(a).state == "unreachable", 120)
    admin.machines.remove(a, force=True)
    until(lambda: box.refresh().state in ("running", "failed"), 600 - (CLOCK()-loss))
    print("replacement", box.state, box.machine, "restarted", box.restarted_at)
    assert box.state == "running" and box.machine == b and box.restarted_at
    reboot = run(box, "cat /proc/sys/kernel/random/boot_id")
    restored = run(box, "sha256sum /original").split()[0]
    prefix = run(box, "tr -d '\\000' < /ticks").splitlines()
    age = (wall - int(prefix[-1].split()[1]))/1e9
    elapsed = CLOCK() - loss
    print("new boot", reboot, "sha256", restored, "prefix", len(prefix), "age", age, "elapsed", elapsed)
    assert prefix == left.trace[:len(prefix)] and reboot != boot and checksum == restored
    assert 0 <= age <= 300 and elapsed <= 600
    stage("recovered")
    current = writer(box, "new2")
    until(lambda: len(right.trace) > len(prefix), 30)
    before = len(left.trace)
    remote(A, "nft delete table inet vbox008")
    stale = worker(admin, store, A, stale=True)
    returned = CLOCK()
    while CLOCK()-returned < 30:
        left.ok()
        right.ok()
        assert box.refresh().machine == b and not left.samples[-1][-1]
        time.sleep(1)
    after = right.trace[len(prefix):]
    assert len(after) >= 30 and len(left.trace) == before
    assert not any(active for at, _, active in left.samples if at >= returned)
    assert all(row.endswith(" new2") for row in after)
    print("return window seconds", round(CLOCK()-returned, 3), "stale writes", len(left.trace)-before,
          "replacement writes", len(after), "old/new samples", len(left.samples), len(right.samples))
    print("\n".join(after))
    left.stop()
    right.stop()
    if stale.poll() is None:
        stale.communicate(input=b"\n", timeout=45)
    box.remove()
    return b, next_worker


def idle(mid):
    return [event["data"] for event in api("events?types=machine.idle")["items"]
            if event["data"]["machine_id"] == mid]


def release(admin, store, b, next_worker):
    one, two = [admin.sandboxes.create(name, **SIZE) for name in ("left", "right")]
    assert one.machine == two.machine == b
    run(one, "echo named > /final")
    saved = one.save("named")
    print("snapshot stored", saved.stored)
    assert saved.stored
    initial = len(idle(b))
    for guest in (one, two):
        run(guest, "echo " + guest.name + " > /final")
        guest.sleep()
    for guest in (one, two):
        until(lambda: guest.refresh().state == "asleep" and guest.copied_at, 180)
        print(guest.name, guest.state, "copy confirmed", guest.copied_at)
    event = until(lambda: idle(b)[initial:], 90)[0]
    observed = admin.machines.get(b)
    assert observed.state == "active" and observed.idle_since
    assert event["instance_id"] == observed.instance_id == IDS[B] and event["pods"] == 0
    print("idle event for second worker", event["idle_since"], "no pods")
    admin.machines.drain(b, timeout="90s")
    assert admin.machines.get(b).state == "draining" and all(x.refresh().state == "asleep" for x in (one, two))
    print("drained while both asleep")
    terminate(B)
    next_worker.wait(timeout=30)
    admin.machines.remove(b)
    stage("returned")
    # New join, fresh XFS filesystem and no local base disks from the first enrollment.
    remote(A, "if ip link show nca0 >/dev/null 2>&1; then ip link del nca0; fi")
    fresh, active = worker(admin, store, A, home="second")
    for guest in (one, two):
        value = run(guest, "cat /final")
        print("woke", guest.name, "final", value, "machine", guest.refresh().machine)
        assert value == guest.name and guest.machine == fresh and fresh != b
    restored = admin.sandboxes.create("from-save", snapshot="named", **SIZE)
    value = run(restored, "cat /final")
    print("snapshot final", value, "machine", restored.machine)
    assert value == "named" and restored.machine == fresh
    for guest in (one, two, restored):
        guest.remove()
    until(lambda: not admin.sandboxes.list())
    admin.sandboxes.snapshots.remove("named")
    return fresh, active


def control(admin, fresh, active):
    api("deploy", {"resources": [{"kind": "sandboxes", "spec": {}}]})
    box = admin.sandboxes.create("local", **SIZE)
    assert box.machine == fresh
    assert run(box, "echo only-local > /final; cat /final") == "only-local"
    box.sleep()
    until(lambda: box.refresh().state == "asleep")
    assert box.copied_at is None
    # Give the scheduler a ready alternative before the two scale-down windows.
    Path("bin/mkfs.xfs").symlink_to("/usr/sbin/mkfs.xfs")
    until(lambda: admin.machines.get("0000000000000001").sandboxes == "ready", 180)
    print("control has an alternate ready machine")
    stage("control")
    start = len(idle(fresh))
    for n in (1, 2):
        before = CLOCK()
        while CLOCK() - before < IDLE + 5:
            machine = admin.machines.get(fresh)
            assert machine.state == "active" and machine.idle_since is None
            assert box.refresh().machine == fresh and box.state == "asleep"
            time.sleep(1)
        events = len(idle(fresh)) - start
        state = instance(A)
        print("cycle", n, "seconds", round(CLOCK() - before, 3), "new idle events", events, "EC2", state)
        assert events == 0 and state == "running"
    terminate(A)
    active.wait(timeout=30)
    until(lambda: admin.machines.get(fresh).state == "unreachable")
    admin.machines.remove(fresh, force=True)
    lost = box.refresh()
    print("after permanent loss", lost.state, "no machine", lost.machine is None,
          "no copy", lost.copied_at is None, "no restart", lost.restarted_at is None,
          "reason matches disk loss", "without a stored sandbox disk" in (lost.reason or ""))
    assert lost.state == "failed" and lost.machine is None and lost.copied_at is None
    assert lost.restarted_at is None and "without a stored sandbox disk" in lost.reason


def diagnose(error):
    """What a failure needs to be understood the first time. No observation depends on it."""
    print("error", str(error)[:600])
    fields = ("id", "name", "state", "machine", "reason", "copied_at", "restarted_at",
              "sandboxes", "idle_since")
    for path in ("sandboxes", "machines"):
        try:
            for row in api(path)["items"]:
                print(path, {k: row[k] for k in fields if row.get(k) is not None})
        except Exception as other:
            print(path, type(other).__name__)
    for host in (A, B):
        try:
            print(ROLE[host], "engines\n" + remote(
                host, "for u in $(systemctl list-units --all --plain --no-legend 'nca-sandbox@*' | cut -d' ' -f1); do "
                      "echo $u $(systemctl show -p ActiveState,Result,ExecMainStatus $u); done; "
                      "journalctl -b --no-hostname --no-pager -o short-precise -u 'nca-sandbox@*' | tail -n 60"))
        except Exception as other:
            print(ROLE[host], type(other).__name__)


def main():
    for host in A, B:
        prepare(host)
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory="good")
    with Store() as store, http.server.ThreadingHTTPServer((MAIN, 8443), handler) as server:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain("server.crt", "server.key")
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        for service in (server, store):
            threading.Thread(target=service.serve_forever, daemon=True).start()
        env = dict(PATH=str(Path.cwd()/"bin") + ":/usr/bin:/bin", HOME="/root",
                   SSL_CERT_FILE=str(Path.cwd()/"ca.crt"), NCA_TEST_METADATA_URL=store.endpoint + "/controller",
                   NCA_TEST_S3_ENDPOINT=store.endpoint)
        proc = sp.Popen(["./host", HOME, MAIN + ":7400"], env=env, stdin=sp.PIPE, stdout=sp.PIPE, stderr=sp.DEVNULL)
        try:
            wait_for_machine(proc, "install xfsprogs for mkfs.xfs")
            api("deploy", {"resources": [{"kind": "updates", "spec": {
                "automatic": False, "source": f"https://{MAIN}:8443"}}]})
            api("deploy", {"resources": [{"kind": "sandboxes", "spec": {"store": {"bucket": BUCKET}}}]})
            key = api("tokens", {"scope": "admin"})
            api("tokens/" + key["id"] + ":confirm", {})
            with Cluster(MAIN + ":7400", api_key=key["value"], timeout="120s") as admin:
                stage("ready")
                a, original = worker(admin, store, A)
                until(lambda: all(load < 8 for load in
                      [os.getloadavg()[0], *(float(remote(h, "cut -d' ' -f1 /proc/loadavg")) for h in (A, B))]), 240, 3)
                print("all loads below 8")
                b, other = recover(admin, store, a, original)
                fresh, active = release(admin, store, b, other)
                control(admin, fresh, active)
        except Exception as error:
            diagnose(error)
            raise
        finally:
            print("store counters", dict(store.count))
            proc.communicate(input=b"\n", timeout=40)
            server.shutdown()
            store.shutdown()


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print("stage", STAGE, type(error).__name__, getattr(error, "status", None),
              [(Path(f.filename).name, f.lineno) for f in traceback.extract_tb(error.__traceback__)[-8:]])
        for label in ("not ready", "sandbox store unavailable", "sandbox did not start", "no machine has room",
                      "assignment ended", "the current store still holds sandbox disks", "sandbox disks",
                      "snapshot", "invalid image", "timeout"):
            if label in str(error):
                print(label)
        sys.exit(1)
