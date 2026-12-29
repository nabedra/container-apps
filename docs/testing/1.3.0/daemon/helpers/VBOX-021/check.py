"""VBOX-021. Start through run.sh on one idle KVM host."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess as sp
import sys
import time
import traceback

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(Path.cwd()), str(HERE.parents[5] / "sdk/python/src")]
from fixture import HOME, controller
from nabedra_container_apps import Cluster

DATA = HOME / "data"
SIZE = dict(cpu=1, memory="1Gi", disk="2Gi")
FAILURES = []
INCOMPLETE = []


def check(label, ok, **details):
    print(label, "ok" if ok else "failed", json.dumps(details, sort_keys=True))
    if not ok:
        FAILURES.append(label)


def report(label, exc):
    lines = traceback.extract_tb(exc.__traceback__)
    print(label, type(exc).__name__, getattr(exc, "status", None),
          [(Path(f.filename).name, f.lineno) for f in lines[-6:]])
    INCOMPLETE.append(label)


def output(*args):
    return sp.check_output(args, text=True, stderr=sp.DEVNULL).strip()


def proc(box):
    unit = "nca-sandbox@" + box.id + ".service"
    pid = int(output("systemctl", "show", unit, "-p", "MainPID", "--value"))
    assert pid > 1
    root = Path("/proc", str(pid))
    assert (root / "exe").samefile(DATA / "sandbox-runtime/1.3.0/cloud-hypervisor")
    return root


def group(root):
    path = (root / "cgroup").read_text().strip().split("::")[1]
    assert path.endswith(".service")
    return Path("cgroup" + path)


def status(task):
    return {k: v.split() for k, v in
            (line.split(":", 1) for line in (task / "status").read_text().splitlines())}


def disk(box):
    return DATA / "sandboxes/boxes" / box.id / "root.ext4"


def marker(box):
    return "disk-marker-" + box.name


def place_marker(box):
    # The guest locates its own synchronized file with FS_IOC_FIEMAP.
    # No guest filesystem is mounted or parsed on the host.
    result = box.run("""python3 - <<'PY'
import fcntl, os, struct
with open('/marker', 'wb', buffering=0) as f:
    f.write(b'%s')
    os.fsync(f.fileno())
    data = bytearray(88)
    struct.pack_into('=QQIIII', data, 0, 0, 4096, 1, 0, 1, 0)
    fcntl.ioctl(f, 0xc020660b, data)
    assert struct.unpack_from('=I', data, 20)[0] == 1
    print(struct.unpack_from('=Q', data, 40)[0])
PY""" % marker(box))
    assert result.exit_code == 0
    offset = int(result.stdout)
    assert 0 < offset < box.disk
    return offset


def inspect(box, other, roots, offsets):
    root, peer = roots[box.name], roots[other.name]
    status_now = status(root)
    uid = int(status_now["Uid"][0])
    gid = int(status_now["Gid"][0])
    groups = list(map(int, status_now["Groups"]))
    tasks = [status(entry) for entry in (root / "task").iterdir()]
    private = all(set(t["Uid"]) == {str(uid)} and t["NoNewPrivs"] == ["1"]
                  and all(int(t[field][0], 16) == 0 for field in ("CapEff", "CapPrm", "CapBnd"))
                  for t in tasks)
    filtered = sum(t["Seccomp"] == ["2"] and int(t["Seccomp_filters"][0]) > 0 for t in tasks)
    check(box.name + "-credentials", private and uid > 0 and uid != int(status(peer)["Uid"][0])
          and filtered == len(tasks), uid=uid, gid=gid, groups=groups,
          no_privileges=private, threads=len(tasks), filtered=filtered)
    namespaces = {}
    for kind in ("net", "mnt"):
        paths = (root, peer, Path("/proc/self"))
        namespaces[kind] = [(p / "ns" / kind).stat().st_ino for p in paths]
    assigned = (root / "ns/net").samefile("/run/netns/nca-" + box.id + "-1")
    check(box.name + "-namespaces", assigned and all(len(set(ns)) == 3 for ns in namespaces.values()),
          assigned=assigned, self_peer_controller=namespaces)

    own, foreign = disk(box), disk(other)
    state = DATA / "state.db"
    jail = root / "root"
    own_bind = (jail / "root.ext4").samefile(own)
    kvm = (jail / "dev/kvm").samefile("/dev/kvm")
    fds = set()
    for fd in (root / "fd").iterdir():
        try:
            st = fd.stat()
            fds.add((st.st_dev, st.st_ino))
        except FileNotFoundError:
            continue
    def held(path):
        st = Path(path).stat()
        return (st.st_dev, st.st_ino) in fds

    mode = oct(own.stat().st_mode & 0o777)
    check(box.name + "-files", own_bind and kvm and held(own) and not held(foreign)
          and not held(state) and own.stat().st_uid == uid and mode == "0o600",
          disk_mode=mode, disk_owner=own.stat().st_uid, own_bind=own_bind,
          kvm_bound=kvm, kvm_open=held("/dev/kvm"), own_open=held(own), other_open=held(foreign),
          controller_open=held(state), controller_mode=oct(state.stat().st_mode & 0o777))
    if uid > 0 and offsets.get(box.name):
        request = dict(root=str(jail), groups=groups, uid=uid, gid=gid, paths={
            "own": ["/root.ext4", offsets[box.name], marker(box)],
            "other": [str(foreign), offsets.get(other.name, 0), marker(other)],
            "state": [str(state), 0, None],
        })
        result = json.loads(sp.check_output([sys.executable, "-I", "-B", HERE / "files.py"],
                                            input=json.dumps(request), text=True, stderr=sp.DEVNULL))
        check(box.name + "-probe", result["own"] == "match" and
              all(result[name] in ("ENOENT", "EACCES", "EPERM") for name in ("other", "state")),
              **result)

    config = json.loads(output("curl", "--noproxy", "*", "-fs", "--max-time", "10",
                               "--unix-socket", "/run/nca-" + box.id + "-1/api.sock",
                               "http://localhost/api/v1/vm.info"))["config"]
    cpu = config["cpus"]["boot_vcpus"]
    ram = config["memory"]["size"]
    cgroup = group(root)
    quota, interval = (cgroup / "cpu.max").read_text().split()
    limit = int((cgroup / "memory.max").read_text())
    swap = int((cgroup / "memory.swap.max").read_text())
    # One vCPU and 1 GiB RAM require 32 + 1 + 8 MiB host reserve.
    check(box.name + "-limits", cpu == box.cpu == 1 and ram == box.memory == 1 << 30
          and own.stat().st_size == box.disk == 2 << 30 and quota == interval
          and limit == ram + (41 << 20) and swap == 0,
          vcpus=cpu, guest_bytes=ram, disk_bytes=own.stat().st_size,
          quota=quota, period=interval, service_bytes=limit, swap=swap)


PRESSURE = """exec python3 -u - <<'PY'
import time
pages = bytearray(704 << 20)
start = time.monotonic()
print('ready')
while time.monotonic() - start < 60:
    for i in range(0, len(pages), 4096):
        pages[i] ^= 1
print(time.monotonic() - start)
PY"""


def pressure(busy, peer, roots):
    while os.getloadavg()[0] >= 8:
        time.sleep(2)
    print("pressure load", os.getloadavg()[0])
    probes = []
    slots = []
    with busy.run(PRESSURE, timeout="120s", stream=True) as stream:
        first = next(stream).text
        assert first.strip() == "ready"
        start = time.monotonic()
        for i in range(60):
            time.sleep(max(0, start + i - time.monotonic()))
            try:
                result = peer.run("cat /marker", timeout="1s")
                ok = result.exit_code == 0 and result.stdout == marker(peer)
            except Exception:
                ok = False
            probes.append(ok)
            slots.append(time.monotonic() - start < i + 1)
        last = time.monotonic() - start
        elapsed = float("".join(chunk.text for chunk in stream))
        check("pressure", stream.exit_code == 0 and elapsed >= 60,
              guest_seconds=elapsed, touched_mib=704, exit=stream.exit_code)
    check("peer", all(probes) and all(slots), completed=sum(probes), within_slot=sum(slots),
          failed=[i + 1 for i, ok in enumerate(probes) if not ok], last_at_s=last)
    for box in (busy, peer):
        cg = group(roots[box.name])
        peak, cap = [int((cg / name).read_text()) for name in ("memory.peak", "memory.max")]
        check(box.name + "-bound", peak <= cap, peak=peak, limit=cap)


def main():
    with ExitStack() as stack:
        key = stack.enter_context(controller())
        boxes = []
        for name in ("busy", "peer"):
            client = stack.enter_context(Cluster("10.90.23.1:7400", api_key=key, timeout="600s"))
            boxes.append(stack.enter_context(client.sandboxes.create(name, **SIZE)))
            print(name, boxes[-1].state)
        busy, peer = boxes
        assert busy.machine == peer.machine == "0000000000000001"
        roots = {box.name: proc(box) for box in boxes}
        offsets = {}
        for box in boxes:
            try:
                offsets[box.name] = place_marker(box)
            except Exception as exc:
                report(box.name + "-marker", exc)
        for box, other in (boxes, boxes[::-1]):
            try:
                inspect(box, other, roots, offsets)
            except Exception as exc:
                report(box.name + "-inspection", exc)
        try:
            pressure(busy, peer, roots)
        except Exception as exc:
            report("pressure", exc)
        fixture = sp.run(["unshare", "--mount", "--propagation", "private", "./frames",
                          os.readlink("/proc/self/ns/mnt"), busy.id], timeout=30, stderr=sp.DEVNULL)
        check("frames", fixture.returncode == 0, exit=fixture.returncode)
        check("continuity", all(proc(box) == roots[box.name] and box.refresh().state == "running"
                                and box.read("/marker") == marker(box) for box in boxes))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        report("fixture", exc)
    print("failed", FAILURES, "incomplete", INCOMPLETE)
    sys.exit(bool(FAILURES or INCOMPLETE))
