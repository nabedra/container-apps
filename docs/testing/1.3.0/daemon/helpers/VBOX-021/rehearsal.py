"""Prove the probes of check.py on stand-in services, without judging a sandbox engine.

Two services shaped like separate engines must pass. Two that share one user and the host's node, as the engines
of the failed run did, must fail. So must a service with a wider device rule.
"""
import grp
import os
from pathlib import Path
import shutil
import stat
import subprocess as sp
import sys
import time

check = sys.modules["__main__"]
HOLD = """import os, time
held = [os.open('/root.ext4', os.O_RDWR)]
while len(held) < 2:
    try:
        held.append(os.open('/dev/kvm', os.O_RDWR))
    except PermissionError:
        time.sleep(.05)
time.sleep(600)"""


def start(case, n, shared, extra, more=()):
    name = f"vbox021-{case}-{n}"
    home = Path.cwd() / name
    nodes = {path: Path("/dev", name + "-" + Path(path).name) for path in (check.KVM, check.TUN)}
    jail = home / "jail"
    jail.mkdir(parents=True)
    for path in (home, jail):
        path.chmod(0o755)
    for link in ("bin", "lib", "lib64"):
        (jail / link).symlink_to("usr/" + link)
    disk = home / "root.ext4"
    disk.write_text(name)
    disk.chmod(0o666)  # the stand-in opens it before it gets its owner
    user = f"vbox021-{case}-{0 if shared else n}"
    props = ["DynamicUser=yes", "User=" + user, "Group=" + user, "PrivateDevices=yes", "DevicePolicy=closed",
             "MountAPIVFS=yes", "ProtectSystem=strict", "ProtectProc=invisible", "NoNewPrivileges=yes",
             "CapabilityBoundingSet=", "BindReadOnlyPaths=/usr", f"RootDirectory={jail}",
             *(f"DeviceAllow={path} rw" for path in (check.KVM, check.TUN, *extra)), *more]
    if shared:
        props += [f"SupplementaryGroups={os.stat(check.KVM).st_gid}",
                  f"BindPaths={check.KVM} {check.TUN} {disk}:/root.ext4"]
    else:
        for path, node in nodes.items():
            os.mknod(node, stat.S_IFCHR | 0o600, os.stat(path).st_rdev)
        props.append(" ".join([f"BindPaths={disk}:/root.ext4", *(f"{node}:{path}" for path, node in nodes.items())]))
    sp.run(["systemd-run", "--collect", "--quiet", "--service-type=exec", "--unit", name,
            *(word for prop in props for word in ("-p", prop)), "/usr/bin/python3", "-c", HOLD], check=True)
    root = Path("/proc", check.output("systemctl", "show", name, "-p", "MainPID", "--value"))
    e = check.Engine(name, name + ".service", root, disk, name, 0)
    uid = check.identity(e)["uid"][0]
    if not shared:
        for node in nodes.values():
            os.chown(node, uid, uid)
            node.unlink()
    deadline = time.monotonic() + 10
    while not any(os.readlink(fd).startswith("/dev/kvm") for fd in (root / "fd").iterdir()):
        assert time.monotonic() < deadline
        time.sleep(.05)
    os.chown(disk, uid, -1)
    disk.chmod(0o600)
    return e


def rehearse(case, expected, shared=False, extra=()):
    print("stand-ins", case)
    pair = []
    try:
        for n in (1, 2):
            pair.append(start(case, n, shared, extra))
        me, peer = pair
        wrong = check.mixed(check.identity(me), check.identity(peer))
        print("comparison", check.identity(me), check.identity(peer), wrong)
        check.files(me, peer, case)
        check.devices(me, case, (check.KVM, check.TUN))
        failed = [label.removeprefix(case + "-") for label in check.FAILURES] + wrong
        check.FAILURES.clear()
        assert failed == expected, failed
    finally:
        for n in (1, 2):
            name = f"vbox021-{case}-{n}"
            sp.run(["systemctl", "stop", name], stderr=sp.DEVNULL)
            for node in Path("/dev").glob(name + "-*"):
                node.unlink()
            shutil.rmtree(name, ignore_errors=True)


def window(case, mode, more, expected):
    """A node that is open for 50 ms in a folder of this mode, beside a running stand-in."""
    print("stand-ins", case)
    nodes, name = Path("/dev/vbox021-nodes"), f"vbox021-{case}-1"
    folder = nodes / "sb_stand_in"
    try:
        nodes.mkdir()
        nodes.chmod(mode)
        e = start(case, 1, False, (), more)
        with check.starting(case, folder.name, [e], nodes) as found:
            folder.mkdir()
            folder.chmod(mode)
            for path in (check.KVM, check.TUN):
                os.mknod(folder / Path(path).name, stat.S_IFCHR | 0o600, os.stat(path).st_rdev)
            (folder / "kvm").chmod(0o666)
            time.sleep(.05)
            for node in folder.iterdir():
                os.chown(node, 64999, 64999)
                node.chmod(0o600)
            time.sleep(.01)
            shutil.rmtree(folder)
        check.FAILURES.clear()
        got = {line for line in found["wrong"] if line.endswith("/kvm")}
        assert got == {f"{who} got ['opened'] at {folder}/kvm" for who in expected}, found
        assert expected or not found["wrong"], found
        assert "not handed over" not in found["wrong"], found
    finally:
        sp.run(["systemctl", "stop", name], stderr=sp.DEVNULL)
        shutil.rmtree(name, ignore_errors=True)
        shutil.rmtree(nodes, ignore_errors=True)


def killed():
    """The control of the memory counters: a service at its limit loses a child, and both counters say so."""
    name, before = "vbox021-memory", check.kills()
    try:
        sp.run(["systemd-run", "--collect", "--quiet", "--service-type=exec", "--unit", name, "-p", "MemoryMax=64M",
                "-p", "MemorySwapMax=0", "-p", "OOMPolicy=continue", "/bin/sh", "-c",
                "/usr/bin/python3 -c 'bytearray(200 << 20)'; exec sleep 600"], check=True)
        root = Path("/proc", check.output("systemctl", "show", name, "-p", "MainPID", "--value"))
        deadline = time.monotonic() + 20
        while (root / "comm").read_text() != "sleep\n":
            assert time.monotonic() < deadline
            time.sleep(.05)
        got = check.memory(check.group(root))
        print("stand-in killed for memory", got, "on the host", check.kills() - before)
        assert got["events"]["oom_kill"] == 1 == check.kills() - before
        assert "killed" in check.excess(got, 1 << 30, 1)
    finally:
        sp.run(["systemctl", "stop", name], stderr=sp.DEVNULL)


def plumbing(box, e):
    """Can the check find what it will inspect, also after a sleep? Say nothing about users, files or limits."""
    for turn in ("started", "woken"):
        runtime = check.runtime(e.root)
        assert (runtime / "api.sock").is_socket() and Path("/run/netns", runtime.name).exists()
        assert (check.group(e.root) / "cgroup.procs").exists()
        print(turn, "sockets, namespace and cgroup found")
        if turn == "started":
            last = check.watched(e, box.sleep)
            print("looked at its memory", last["looks"], "times while it was saved")
            assert box.state == "asleep" and check.saved_memory(e).is_file() and not e.root.exists()
            assert box.run("cat /marker").stdout == e.marker
            e = check.engine(box, e.offset)


def main():
    host = os.stat(check.KVM)
    print("host kvm", oct(stat.S_IMODE(host.st_mode)), grp.getgrgid(host.st_gid).gr_name)
    rehearse("separate", [])
    rehearse("shared", ["nodes", "handles", "devices", "shared user", "shared group", "host group", "shared disk owner"],
             shared=True)
    rehearse("wide", ["devices"], extra=("/dev/fuse",))
    window("closed", 0o700, (), [])
    window("open", 0o755, (), ["nobody"])
    window("leaked", 0o755, ("BindReadOnlyPaths=/dev/vbox021-nodes",), ["nobody", "vbox021-leaked-1"])
    killed()
    print("stand-ins ok")
