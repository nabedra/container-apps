"""VBOX-021. Start through run.sh on one idle KVM host. `rehearse` stops before the first statement of the record."""
from collections import namedtuple
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess as sp
import sys
import threading
import time
import traceback

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(Path.cwd()), str(HERE), str(HERE.parents[5] / "sdk/python/src")]
from fixture import HOME, controller
from nabedra_container_apps import Cluster

DATA = HOME / "data"
STATE = DATA / "state.db"
SIZE = dict(cpu=1, memory="1Gi", disk="2Gi")
KVM, TUN, FAULT = "/dev/kvm", "/dev/net/tun", "/dev/userfaultfd"
FAILURES = []
INCOMPLETE = []
# One running engine: its service, /proc entry, disk on the host and the marker in that disk.
Engine = namedtuple("Engine", "name unit root disk marker offset")
# Both engines of the failed run of 2026-12-29 at 7d2e0f942.
OLD = dict(uid=[61208] * 4, gid=[61208] * 4, groups=[991, 61208], disk=61208)
# What MemoryMax adds to MemoryHigh for file pages, whatever the guest's size. Copied by hand from FILE_ROOM of the
# launcher at b21858253, never read from it, so a change there fails here.
HEADROOM = 256 << 20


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


def engine(box, offset):
    return Engine(box.name, "nca-sandbox@" + box.id + ".service", proc(box),
                  DATA / "sandboxes/boxes" / box.id / "root.ext4", marker(box), offset)


def runtime(root):
    """Where this start of the engine keeps its sockets. Its network namespace has the same name."""
    args = (root / "cmdline").read_text().split("\0")
    return Path(args[args.index("--api-socket") + 1]).parent


def group(root):
    path = (root / "cgroup").read_text().strip().split("::")[1]
    assert path.endswith(".service")
    return Path("cgroup" + path)


def memory(cgroup):
    """The limits of one service as the kernel holds them, its highest use, what it holds and what was refused."""
    def number(name):
        text = (cgroup / name).read_text().strip()
        return None if text == "max" else int(text)

    def table(name):
        return {key: int(value) for key, value in map(str.split, (cgroup / name).read_text().splitlines())}

    held = table("memory.stat")
    return dict(high=number("memory.high"), max=number("memory.max"), swap=number("memory.swap.max"),
                peak=number("memory.peak"), events=table("memory.events"),
                **{kind: held[kind] for kind in ("anon", "shmem", "file")})


def service(ram, vcpus):
    """RAM plus the engine's reserve: 32 MiB, 1 MiB a CPU and 1/128 of RAM, at most 1/20 of RAM, in whole pages."""
    return ram + min((32 << 20) + (vcpus << 20) + ram // 128, ram // 20) // 4096 * 4096


def excess(got, ram, vcpus):
    """What is wrong with the memory of one service. Empty when it is limited as its allocation says and stayed there."""
    high = service(ram, vcpus)
    wrong = {
        "no MemoryHigh": got["high"] is None,
        "MemoryHigh": got["high"] not in (None, high),
        "no MemoryMax": got["max"] is None,
        "MemoryMax": got["max"] not in (None, high + HEADROOM),
        "swap": got["swap"] != 0,
        "RAM in the file room": got["anon"] + got["shmem"] > high,
        "peak": got["max"] is not None and got["peak"] > got["max"],
        "killed": got["events"]["oom_kill"] != 0,
    }
    return [name for name, found in wrong.items() if found]


def kills():
    """Processes the kernel killed for memory on this host since its start, in every service, also ended ones."""
    return next(int(line.split()[1]) for line in Path("/proc/vmstat").read_text().splitlines()
                if line.startswith("oom_kill "))


def status(task):
    return {k: v.split() for k, v in
            (line.split(":", 1) for line in (task / "status").read_text().splitlines())}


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


def saved_memory(e):
    return e.disk.with_name("checkpoint") / "memory-ranges"


def identity(e):
    """Real, effective, saved and filesystem IDs, every further group, and the owner of the disk."""
    now = status(e.root)
    return dict({key.lower(): [int(n) for n in now[key]] for key in ("Uid", "Gid", "Groups")},
                disk=e.disk.stat().st_uid)


def mixed(mine, peer):
    """What is wrong with the host identity of one engine beside the other's. Empty when they are separate."""
    uid, gid = mine["uid"][0], mine["gid"][0]
    groups = [set(who["gid"] + who["groups"]) for who in (mine, peer)]
    wrong = {
        "root": 0 in mine["uid"] or 0 in groups[0],
        "several IDs": len(set(mine["uid"])) + len(set(mine["gid"])) != 2,
        "shared user": bool(set(mine["uid"]) & set(peer["uid"])),
        "shared group": bool(groups[0] & groups[1]),
        "host group": groups[0] != {gid},
        "disk of another user": mine["disk"] != uid,
        "shared disk owner": mine["disk"] == peer["disk"],
    }
    return [name for name, found in wrong.items() if found]


def comparison():
    """The control of the comparison: it accepts two separate engines and refuses the old run and each single overlap."""
    one = dict(OLD, groups=[61208])
    two = dict(uid=[61209] * 4, gid=[61209] * 4, groups=[61209], disk=61209)
    cases = [
        ("separate", two, one, []),
        ("old run", OLD, OLD, ["shared user", "shared group", "host group", "shared disk owner"]),
        ("same user", dict(two, uid=one["uid"], disk=61208), one, ["shared user", "shared disk owner"]),
        ("same group", dict(two, gid=one["gid"], groups=[61208]), one, ["shared group"]),
        ("same host group", dict(two, groups=[991, 61209]), dict(one, groups=[991, 61208]), ["shared group", "host group"]),
        ("disk left behind", dict(two, disk=61210), one, ["disk of another user"]),
        ("root", dict(two, uid=[0] * 4, disk=0), one, ["root"]),
    ]
    for name, mine, peer, expected in cases:
        found = mixed(mine, peer)
        print("comparison", name, found)
        assert found == expected
    ram = 1 << 30
    right = dict(high=1116733440, max=1385168896, swap=0, peak=935055360, anon=900 << 20, shmem=0, events=dict(oom_kill=0))
    cases = [
        ("limited", right, []),
        ("old launcher", dict(right, high=None, max=1116733440), ["no MemoryHigh", "MemoryMax"]),
        ("unlimited", dict(right, high=None, max=None), ["no MemoryHigh", "no MemoryMax"]),
        ("a page more", dict(right, high=right["high"] + 4096, max=right["max"] + 4096), ["MemoryHigh", "MemoryMax"]),
        ("another size's limits", dict(right, high=2 * right["high"], max=2 * right["max"]), ["MemoryHigh", "MemoryMax"]),
        ("swap", dict(right, swap=None), ["swap"]),
        ("RAM above MemoryHigh", dict(right, anon=right["high"] + 4096), ["RAM in the file room"]),
        ("above the bound", dict(right, peak=right["max"] + 4096), ["peak"]),
        ("killed", dict(right, events=dict(oom_kill=1)), ["killed"]),
    ]
    for name, got, expected in cases:
        found = excess(got, ram, 1)
        print("memory comparison", name, found)
        assert found == expected


def read_as(who, paths, files):
    """Open paths in the engine's root with its real user and groups. `files` holds host files that are handed
    over as unopened handles, so only their owner and mode decide, not whether the engine can find them."""
    held = {name: os.open(path, os.O_PATH) for name, (path, *_) in files.items()}
    try:
        now = identity(who)
        request = dict(root=str(who.root / "root"), groups=now["groups"], uid=now["uid"][0], gid=now["gid"][0],
                       paths=paths | {name: [f"/proc/self/fd/{held[name]}", *rest] for name, (_, *rest) in files.items()})
        return json.loads(sp.check_output([sys.executable, "-I", "-B", HERE / "files.py"], input=json.dumps(request),
                                          text=True, stderr=sp.DEVNULL, pass_fds=held.values()))
    finally:
        for fd in held.values():
            os.close(fd)


def files(me, peer, label):
    """Which files the engine holds and what its real identity can open."""
    held = set()
    for fd in (me.root / "fd").iterdir():
        try:
            st = fd.stat()
            held.add((st.st_dev, st.st_ino))
        except FileNotFoundError:
            continue

    def holds(path):
        return (path.stat().st_dev, path.stat().st_ino) in held

    jail, uid = me.root / "root", identity(me)["uid"][0]
    own_bind, own = (jail / "root.ext4").samefile(me.disk), me.disk.stat()
    mode = oct(stat.S_IMODE(own.st_mode))
    check(label + "-files", own_bind and holds(me.disk) and not holds(peer.disk) and not holds(STATE)
          and own.st_uid == uid and mode == "0o600",
          disk_mode=mode, disk_owner=own.st_uid, own_bind=own_bind, own_open=holds(me.disk),
          other_open=holds(peer.disk), controller_open=holds(STATE),
          controller_mode=oct(stat.S_IMODE(STATE.stat().st_mode)))

    def nodes(e):  # its KVM, TUN and, once woken, userfaultfd
        inside = {path: e.root / "root" / path[1:] for path in (KVM, TUN, FAULT)}
        return {path: node for path, node in inside.items() if node.exists()}

    mine, theirs = nodes(me), nodes(peer)
    wrong, seen = [], {}
    for path, node in mine.items():
        st, host = node.stat(), os.stat(path)
        same_as = [name for name, there in (("host", Path(path)), ("peer", theirs.get(path)))
                   if there and node.samefile(there)]
        if not (stat.S_ISCHR(st.st_mode) and st.st_rdev == host.st_rdev and st.st_uid == uid
                and stat.S_IMODE(st.st_mode) == 0o600 and not same_as):
            wrong.append(path)
        seen[path] = dict(owner=st.st_uid, group=st.st_gid, mode=oct(stat.S_IMODE(st.st_mode)), open=holds(node),
                          same_as=same_as, host_mode=oct(stat.S_IMODE(host.st_mode)), host_group=host.st_gid)
    check(label + "-nodes", {KVM, TUN} <= set(mine) and holds(mine[KVM]) and not wrong, wrong=wrong, nodes=seen)

    result = read_as(me, {
        "own": ["/root.ext4", me.offset, me.marker],
        "other": [str(peer.disk), peer.offset, peer.marker],
        "state": [str(STATE), 0, None],
    }, {
        "own_handle": [me.disk, me.offset, me.marker],
        "other_handle": [peer.disk, peer.offset, peer.marker],
        "state_handle": [STATE, 0, None],
    } | {"own_" + Path(path).name: [node, 0, None] for path, node in mine.items()}
      | {"other_" + Path(path).name: [node, 0, None] for path, node in theirs.items()})
    check(label + "-probe", result["own"] == "match" and
          all(result[name] in ("ENOENT", "EACCES", "EPERM") for name in ("other", "state")),
          **{name: result[name] for name in ("own", "other", "state")})
    # ENOENT would mean a broken reader here: the handle exists, so only a refusal counts.
    handles = {name: value for name, value in result.items() if "_" in name}
    check(label + "-handles", handles["own_handle"] == "match" and {"own_kvm", "other_kvm"} <= set(handles) and
          all(value == "accessible" for name, value in handles.items() if name.startswith("own_") and name != "own_handle")
          and all(value in ("EACCES", "EPERM") for name, value in handles.items() if not name.startswith("own_")),
          **handles)


REFUSED = {"EACCES", "EPERM", "ENOENT", "ESRCH"}


def reached(name, answer, own, targets):
    """What one user got at the nodes of a starting engine. Empty when it tried in time and was always refused."""
    every, inside = answer["all"]["results"], answer["inside"]
    wrong = []
    if set(every.get(own, {})) != {"opened"}:
        wrong.append(name + " could not open its control")
    if not inside["rounds"]:
        wrong.append(name + " never tried in time")
    elif name == "nobody" and any(set(inside["results"][path]) != {"EACCES"} for path in targets):
        wrong.append(name + " was not stopped by the folder")
    for path, results in every.items():
        if path == "/dev lists":
            if len(results) != 1:
                wrong.append(name + " saw its /dev change")
        elif path != own and set(results) - REFUSED:
            wrong.append(f"{name} got {sorted(set(results) - REFUSED)} at {path}")
    return wrong


@contextmanager
def starting(label, box_id, running=(), nodes=Path("/dev/nca-sandbox"), judge=True):
    """Watch one start. The new engine's KVM node is open to all until its user is known, and only the folder keeps
    others out. Until the start is over a user without rights on the host, and every engine that already runs,
    try to open the folders and nodes by their host path. Root watches when the node is open."""
    folder = nodes / box_id
    targets = [str(path) for path in (nodes, folder, folder / "kvm", folder / "tun")]
    control = Path("/dev/vbox021-control")
    base = dict(processes="/sys/fs/cgroup/system.slice/system-nca\\x2dsandbox.slice/"
                          f"nca-sandbox@{box_id}.service/cgroup.procs")
    requests = {
        "witness": dict(witness=targets),
        "nobody": dict(base, root="/", uid=65534, gid=65534, groups=[], paths=[str(control / "kvm"), *targets], list=False),
    }
    running = list(running)
    for e in running:
        now = identity(e)
        requests[e.name] = dict(base, root=str(e.root / "root"), uid=now["uid"][0], gid=now["gid"][0],
                                groups=now["groups"], paths=[KVM, *targets], list=True)
    children, found = {}, {}

    def answer(name, times):
        out, _ = children[name].communicate(json.dumps(times) + "\n", timeout=30)
        assert children[name].returncode == 0
        return json.loads(out)

    try:
        control.mkdir()
        control.chmod(0o755)
        os.mknod(control / "kvm", stat.S_IFCHR | 0o600, os.stat(KVM).st_rdev)
        (control / "kvm").chmod(0o666)
        for name, request in requests.items():
            children[name] = sp.Popen([sys.executable, "-I", "-B", HERE / "watch.py"], stdin=sp.PIPE,
                                      stdout=sp.PIPE, stderr=sp.DEVNULL, text=True)
            children[name].stdin.write(json.dumps(request) + "\n")
            children[name].stdin.flush()
        for child in children.values():
            assert child.stdout.readline() == "ready\n"
        yield found
        states = answer("witness", [])
        opened = [state for state in states if state[2][2] and state[2][2][0] == "0o666"]
        times = [[opened[0][0], opened[-1][1]]] if opened else []
        answers = {name: answer(name, times) for name in requests if name != "witness"}
        if not judge:
            print(label, "open for ms", [round((b - a) * 1000, 1) for a, b in times],
                  "tried in time", {name: got["inside"]["rounds"] for name, got in answers.items()},
                  "through the process", {name: sum(got["inside"]["results"].get("through its process", {}).values())
                                          for name, got in answers.items()})
            return
        wrong = [] if opened else ["the node was never seen open"]
        if any(state[2][:2] != [["0o700", 0]] * 2 for state in opened):
            wrong.append("the folders are not root's alone")
        last = next((state[2][2:] for state in reversed(states) if all(state[2])), None)  # before their removal
        if not last or any(mode != "0o600" or owner == 0 for mode, owner in last):
            wrong.append("not handed over")
        if box_id.startswith("sb_0") and "through its process" not in answers["nobody"]["inside"]["results"]:
            wrong.append("nobody never tried through the process")
        for name, got in answers.items():
            wrong += reached(name, got, requests[name]["paths"][0], targets)
        wrong += [e.name + " has a mount of it" for e in running if box_id in (e.root / "mountinfo").read_text()]
        found["wrong"] = wrong
        begin = times[0][0] if times else 0
        check(label + "-nodes", not wrong, wrong=wrong, open_ms=[round((b - a) * 1000, 1) for a, b in times],
              folders_and_nodes=[[round((a - begin) * 1000, 1), state] for a, _, state in states], tried=answers)
    finally:
        for child in children.values():
            if child.poll() is None:
                child.kill()
            child.wait()
        shutil.rmtree(control, ignore_errors=True)


def block(path):
    found = os.stat(path).st_dev
    return next(str(p) for p in Path("/dev").iterdir() if not p.is_symlink() and p.is_block_device() and p.stat().st_rdev == found)


def devices(e, label, needed, optional=()):
    """The device rule as systemd holds it and as the kernel applies it. Root opens the nodes, so only the rule refuses."""
    lines = output("systemctl", "show", e.unit, "-p", "DevicePolicy", "-p", "DeviceAllow", "-p", "SupplementaryGroups")
    shown = [line.partition("=")[::2] for line in lines.splitlines()]
    rule = sorted(value for key, value in shown if key == "DeviceAllow")
    allowed = {entry.split()[0] for entry in rule}
    closed = ("DevicePolicy", "closed") in shown
    grouped = [value for key, value in shown if key == "SupplementaryGroups" and value]
    nodes = [path for path in (KVM, TUN, FAULT, "/dev/loop-control", "/dev/fuse") if os.path.exists(path)]
    nodes += sorted({block(DATA), block("/")})
    outside, inside = [json.loads(output(sys.executable, "-I", "-B", HERE / "devices.py", procs, *nodes))
                       for procs in ("-", group(e.root) / "cgroup.procs")]
    check(label + "-devices", closed and not grouped and rule == [path + " rw" for path in sorted(allowed)]
          and set(needed) <= allowed <= {*needed, *optional}
          and set(outside.values()) == {"opened"}
          and inside == {path: "opened" if path in allowed else "EPERM" for path in nodes},
          closed=closed, groups=grouped, rule=rule, outside=outside, inside=inside)


def inspect(box, me, peer, again="", optional=()):
    label = me.name + again
    root = me.root
    mine, theirs = identity(me), identity(peer)
    uid, gid = mine["uid"][0], mine["gid"][0]
    tasks = [status(entry) for entry in (root / "task").iterdir()]
    private = all(set(t["Uid"]) == {str(uid)} and set(t["Gid"]) == {str(gid)} and t["NoNewPrivs"] == ["1"]
                  and all(int(t[field][0], 16) == 0 for field in ("CapInh", "CapEff", "CapPrm", "CapBnd", "CapAmb"))
                  for t in tasks)
    filtered = sum(t["Seccomp"] == ["2"] and int(t["Seccomp_filters"][0]) > 0 for t in tasks)
    wrong = mixed(mine, theirs)
    check(label + "-credentials", not wrong and private and filtered == len(tasks), wrong=wrong, uid=uid, gid=gid,
          groups=mine["groups"], no_privileges=private, threads=len(tasks), filtered=filtered)
    namespaces = {}
    for kind in ("net", "mnt"):
        paths = (root, peer.root, Path("/proc/self"))
        namespaces[kind] = [(p / "ns" / kind).stat().st_ino for p in paths]
    assigned = (root / "ns/net").samefile(Path("/run/netns", runtime(root).name))
    check(label + "-namespaces", assigned and all(len(set(ns)) == 3 for ns in namespaces.values()),
          assigned=assigned, self_peer_controller=namespaces)
    files(me, peer, label)
    devices(me, label, (KVM, TUN), optional)

    config = json.loads(output("curl", "--noproxy", "*", "-fs", "--max-time", "10",
                               "--unix-socket", str(runtime(root) / "api.sock"),
                               "http://localhost/api/v1/vm.info"))["config"]
    cpu = config["cpus"]["boot_vcpus"]
    ram = config["memory"]["size"]
    cgroup = group(root)
    quota, interval = (cgroup / "cpu.max").read_text().split()
    got = memory(cgroup)
    wrong = excess(got, box.memory, box.cpu)
    size = me.disk.stat().st_size
    check(label + "-limits", cpu == box.cpu == 1 and ram == box.memory == 1 << 30
          and size == box.disk == 2 << 30 and quota == interval and not wrong,
          wrong=wrong, vcpus=cpu, guest_bytes=ram, disk_bytes=size, quota=quota, period=interval, memory=got)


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


def pressure(busy, peer, engines):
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
    bounds((busy, peer), engines)


def bounds(boxes, engines, again=""):
    """Each service still has the limits of its own allocation, never used more and lost no process."""
    for box in boxes:
        got = memory(group(engines[box.name].root))
        wrong = excess(got, box.memory, box.cpu)
        check(box.name + again + "-bound", not wrong, wrong=wrong, memory=got)


def watched(e, action):
    """Run something that ends an engine and keep the last its service showed of its memory."""
    cgroup, seen, done = group(e.root), [], threading.Event()

    def look():
        while not done.is_set():
            try:
                seen.append(memory(cgroup))
            except (OSError, ValueError):  # the service is gone
                return
            done.wait(.01)

    watcher = threading.Thread(target=look)
    watcher.start()
    try:
        action()
    finally:
        done.set()
        watcher.join()
    return dict(seen[-1], looks=len(seen), limits=sorted({(got["high"] or 0, got["max"] or 0) for got in seen}))


def restart(box, other, engines):
    """Stop one box and start it again. The other engine keeps running and may open nothing of it meanwhile."""
    old, peer = engines[box.name], engines[other.name]
    before = identity(old)
    last = watched(old, box.sleep)
    wrong = excess(last, box.memory, box.cpu)
    check(box.name + "-saving", not wrong and len(last["limits"]) == 1, wrong=wrong, memory=last)
    state = output("systemctl", "show", old.unit, "-p", "ActiveState", "--value")
    memory = saved_memory(old)
    assert memory.is_file()
    result = read_as(peer, {"own": ["/root.ext4", peer.offset, peer.marker],
                            "asleep": [str(old.disk), old.offset, old.marker], "asleep_memory": [str(memory), 0, None]},
                     {"asleep_handle": [old.disk, old.offset, old.marker]})
    st = old.disk.stat()
    check(box.name + "-asleep", box.state == "asleep" and state == "inactive" and not old.root.exists()
          and result["own"] == "match" and result["asleep_handle"] in ("EACCES", "EPERM")
          and all(result[name] in ("ENOENT", "EACCES", "EPERM") for name in ("asleep", "asleep_memory"))
          and stat.S_IMODE(st.st_mode) == 0o600,
          state=box.state, unit=state, disk_owner=st.st_uid, disk_mode=oct(stat.S_IMODE(st.st_mode)), **result)
    with starting(box.name + "-wake", box.id, [peer]):
        woken = box.run("cat /marker")
    now = engines[box.name] = engine(box, old.offset)
    after = identity(now)
    check(box.name + "-restart", woken.exit_code == 0 and woken.stdout == old.marker and now.root != old.root
          and after["disk"] == after["uid"][0] and proc(other) == peer.root and other.read("/marker") == peer.marker,
          uid=[before["uid"][0], after["uid"][0]], disk_owner=[before["disk"], after["disk"]],
          new_process=now.root != old.root, peer_unchanged=proc(other) == peer.root)
    if after["uid"] == before["uid"]:
        INCOMPLETE.append("the new engine drew the old user again, so the disk had no new owner to follow")


def main(rehearse):
    comparison()
    killed = kills()
    with ExitStack() as stack:
        key = stack.enter_context(controller())
        boxes, engines = [], {}
        for n, name in enumerate(("busy", "peer"), 1):
            client = stack.enter_context(Cluster("10.90.23.1:7400", api_key=key, timeout="600s"))
            box_id = f"sb_{n:012x}"
            with starting(name + "-start", box_id, engines.values(), judge=not rehearse):
                box = stack.enter_context(client.sandboxes.create(name, **SIZE))
            assert box.id == box_id  # else it watched another folder
            print(name, box.state)
            boxes.append(box)
            engines[name] = engine(box, place_marker(box))
        busy, peer = boxes
        assert busy.machine == peer.machine == "0000000000000001"
        if rehearse:
            import rehearsal
            rehearsal.main()
            rehearsal.plumbing(busy, engines["busy"])
            return
        for box, other in (boxes, boxes[::-1]):
            try:
                inspect(box, engines[box.name], engines[other.name])
            except Exception as exc:
                report(box.name + "-inspection", exc)
        try:
            pressure(busy, peer, engines)
        except Exception as exc:
            report("pressure", exc)
        fixture = sp.run(["unshare", "--mount", "--propagation", "private", "./frames",
                          os.readlink("/proc/self/ns/mnt"), busy.id], timeout=30, stderr=sp.DEVNULL)
        check("frames", fixture.returncode == 0, exit=fixture.returncode)
        check("continuity", all(proc(box) == engines[box.name].root and box.refresh().state == "running"
                                and box.read("/marker") == marker(box) for box in boxes))
        try:
            restart(busy, peer, engines)
            # A woken engine may also fault in its saved memory.
            inspect(busy, engines["busy"], engines["peer"], "-again", (FAULT,))
            inspect(peer, engines["peer"], engines["busy"], "-again")
            bounds(boxes, engines, "-again")
        except Exception as exc:
            report("restart", exc)
        check("host", kills() == killed, killed_for_memory=kills() - killed)


if __name__ == "__main__":
    rehearse = sys.argv[1:] == ["rehearse"]
    assert rehearse or not sys.argv[1:]
    try:
        main(rehearse)
    except Exception as exc:
        report("fixture", exc)
    print("failed", FAILURES, "incomplete", INCOMPLETE)
    if rehearse:
        print("rehearsal only: no statement of the record was checked")
    sys.exit(bool(FAILURES or INCOMPLETE))
