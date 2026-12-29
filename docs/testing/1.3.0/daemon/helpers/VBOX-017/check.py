"""VBOX-017. Called by run.sh in a private network namespace."""
import contextlib
import functools
import http.client
import http.server
import json
import os
from pathlib import Path
import socket
import ssl
import subprocess as sp
import sys
import threading
import time
import traceback

HERE = Path(__file__).parent
GIB = 1 << 30
REQUEST = dict(cpu=4, memory=4 * GIB, disk=4 * GIB)
RESERVATION = dict(REQUEST, cpu=1)
ZERO = dict.fromkeys(REQUEST, 0)
NOW = time.monotonic
CONTROLLER = "0000000000000001"
WORKER = "0000000000000002"
REASONS = {
    "arch": "use an x86_64 machine for sandboxes",
    "kernel": "upgrade the host Linux kernel to 6.8 or later",
    "kvm": "enable nested virtualization and allow access to /dev/kvm",
    "ext4": "install e2fsprogs for mkfs.ext4",
    "xfs": "install xfsprogs for mkfs.xfs",
    "join": "ready",
}


class Local(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(self.timeout)
        self.sock.connect(os.environ["NCA_SOCKET"])


def api(path, body=None, method=None, allow=()):
    method = method or ("GET" if body is None else "POST")
    headers = {"Content-Type": "application/json", "X-NCA-API-Version": "3"}
    with contextlib.closing(Local("localhost", timeout=65)) as conn:
        conn.request(method, "/v3/" + path, json.dumps(body) if body is not None else None, headers)
        response = conn.getresponse()
        data = json.loads(response.read())
        if response.status in allow:
            return None
        assert 200 <= response.status < 300, (method, path, response.status, data.get("message"))
        return data


@contextlib.contextmanager
def machine(case):
    controller = case in REASONS and case != "join"
    home = Path.cwd() / (case if controller else "ready")
    if controller:
        (home / "data").mkdir(parents=True)
        os.environ["NCA_SOCKET"] = str(home / "nca.sock")
    args = ["bash", HERE / "fixture.sh", case, home]
    if case in ("kernel", "kvm"):
        args = ["unshare", "--mount", "--propagation", "private"] + args
    with open(home / (case + ".private"), "w") as log:
        proc = sp.Popen(args, stdin=sp.PIPE, stdout=log, stderr=sp.STDOUT)
        try:
            yield proc
        finally:
            proc.communicate(input=b"\n", timeout=30)
            if proc.returncode:
                for line in Path(log.name).read_text(errors="replace").splitlines():
                    if "panicked at" in line or "mount:" in line or "arch.gdb:" in line:
                        print(line)
                raise RuntimeError(case, "daemon exit", proc.returncode)


def facts(case, proc, deadline):
    machine_id = CONTROLLER if case in REASONS and case != "join" else WORKER
    expected = REASONS.get(case, "ready")
    arch = "arm64" if case == "arch" else "amd64"
    available = {"memory": 3 * GIB, "cpu": .75, "disk": 3 * GIB}
    last = None
    while NOW() < deadline:
        assert proc.poll() is None, (case, proc.returncode)
        try:
            m = api("machines/" + machine_id, allow=(401, 403, 404, 409, 502, 503))
        except (OSError, http.client.HTTPException):
            m = None
        if m and m["state"] == "active" and "sandboxes" in m:
            last = (m["architecture"], m["sandboxes"])
            resources = m["resources"]
            if last == (arch, expected) and (
                case not in available or resources["available"][case] == available[case]
            ):
                if case in REASONS:
                    lines = sp.check_output(["./nca", "--context", "local", "machines"], text=True).splitlines()
                    row, = [line for line in lines if line.startswith(machine_id)]
                    print(case, "API", *last, "| CLI", row)
                    assert "SANDBOXES" in lines[0] and arch in row.split()
                    assert row.endswith(" yes" if expected == "ready" else " no: " + expected)
                return resources
        time.sleep(.1)
    raise AssertionError((case, "facts deadline", last))


def idle():
    while os.getloadavg()[0] >= 8:
        time.sleep(2)
    print("load", os.getloadavg()[0])


def measure(box_id):
    unit = "nca-sandbox@" + box_id + ".service"
    def attribute(key):
        return sp.check_output(["systemctl", "show", unit, "-p", key, "--value"], text=True).strip()

    pid = int(attribute("MainPID"))
    assert pid > 1
    assert Path("/proc", str(pid), "exe").samefile("ready/data/sandbox-runtime/1.3.0/cloud-hypervisor")
    cpus = set(map(int, os.environ["CPUS"].split(",")))
    assert len(cpus) == 4
    tasks = Path("/proc", str(pid), "task")
    for tid in tasks.iterdir():
        os.sched_setaffinity(int(tid.name), cpus)
    group = Path("/sys/fs/cgroup" + attribute("ControlGroup"))
    assert group.name == unit
    limit, interval = map(int, (group / "cpu.max").read_text().split())
    assert limit / interval == 4
    def sample():
        return int(dict(line.split() for line in (group / "cpu.stat").read_text().splitlines())["usage_usec"])

    idle()
    with sp.Popen(["./host", Path.cwd() / "ready", "burn", box_id], stdout=sp.PIPE, text=True) as burn:
        time.sleep(2)
        assert burn.poll() is None
        start = NOW()
        initial = sample()
        time.sleep(10)
        final = sample()
        elapsed = NOW() - start
        assert burn.poll() is None
        assert all(os.sched_getaffinity(int(t.name)) == cpus for t in tasks.iterdir())
        output, _ = burn.communicate(timeout=30)
        assert burn.returncode == 0 and "vcpus=4" in output
    rate = (final - initial) / 1e6 / elapsed
    print(output.strip(), "affinity", sorted(cpus), "cpu.max", limit, interval,
          "usage_usec", initial, final, "wall_s", elapsed, "cpu_s/s", rate)
    assert rate > 1


def remove(name):
    result = api("sandboxes/" + name, method="DELETE")
    assert result == {"removed": True}
    assert api("sandboxes")["items"] == []
    r = api("machines/" + WORKER)["resources"]
    assert r["allocated"] == ZERO
    print("removed", name, "allocated", r["allocated"])


def positive():
    idle()
    start = NOW()
    with machine("join") as proc:
        facts("join", proc, start + 180)
        ready = NOW()
        print("join to observed ready_s", ready - start)
        while True:
            box = api("sandboxes/parallel")
            assert box["machine"] in (None, WORKER)
            if box["state"] == "running":
                break
            assert box["state"] in ("pending", "starting") and NOW() - ready < 60, box
            time.sleep(.05)
        running = NOW()
        print("running", box["machine"], "after ready_s", running - ready,
              "after join started_s", running - start)
        assert running - ready < 60 and box["machine"] == WORKER
        r = api("machines/" + WORKER)["resources"]
        print("worker", r)
        assert r["capacity"]["cpu"] == 4 and r["allocated"] == RESERVATION
        assert api("machines/" + CONTROLLER)["resources"]["allocated"] == ZERO
        assert all(r["allocatable"][k] - r["available"][k] == v for k, v in RESERVATION.items())
        measure(box["id"])
        remove("parallel")
        assert not (Path("ready/data/sandboxes/boxes") / box["id"] / "root.ext4").exists()
        assert sp.run(["systemctl", "is-active", "--quiet", "nca-sandbox@" + box["id"] + ".service"]).returncode != 0


def control(case):
    with machine(case) as proc:
        resources = facts(case, proc, NOW() + 90)
        free = resources["available"]
        print(case, "ready, available", free)
        assert [k for k in RESERVATION if free[k] < RESERVATION[k]] == [case]
        box = api("sandboxes", dict(name=case, **REQUEST))
        print(case, box["state"], box["machine"], box["reason"])
        assert box["reason"].startswith("no machine has room:")
        for _ in range(10):
            assert box["state"] == "pending" and box["machine"] is None
            time.sleep(.25)
            box = api("sandboxes/" + case)
        assert box["state"] == "pending" and box["machine"] is None
        assert api("machines/" + WORKER)["resources"]["allocated"] == ZERO
        assert not (Path("ready/data/sandboxes/boxes") / box["id"]).exists()
        remove(case)


def main():
    failed = []
    for case in ("arch", "kernel", "kvm", "ext4"):
        try:
            with machine(case) as proc:
                facts(case, proc, NOW() + 40)
        except Exception:
            failed.append(case)
            traceback.print_exc()
    with machine("xfs") as controller:
        facts("xfs", controller, NOW() + 40)
        api("deploy", {"resources": [{"kind": "updates", "spec": {
            "automatic": False, "source": "https://10.90.24.1:8443"}}]})
        box = api("sandboxes", dict(name="parallel", **REQUEST))
        print("no capable machine", box["state"], box["machine"], box["reason"])
        assert box["state"] == "pending" and box["machine"] is None
        assert "nested virtualization" in box["reason"] or "m8i.large" in box["reason"]
        positive()
        for case in ("memory", "cpu", "disk"):
            control(case)
    assert not failed, failed
    print("VBOX-017 PASS")


if __name__ == "__main__":
    if sys.argv[1:] == ["--kvm-only"]:
        with machine("kvm") as proc:
            facts("kvm", proc, NOW() + 40)
        print("KVM explanation PASS")
        sys.exit(0)
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory="good")
    with http.server.ThreadingHTTPServer(("10.90.24.1", 8443), handler) as server:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain("server.crt", "server.key")
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        main()
