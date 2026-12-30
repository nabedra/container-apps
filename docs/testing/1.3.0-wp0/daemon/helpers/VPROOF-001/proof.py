"""Run from a dedicated, mounted XFS directory. See run.sh."""
import copy
import json
import os
import platform
import shutil
import socket
import subprocess as sp
import sys
import tempfile
import time
from pathlib import Path

FIXTURE = Path(sys.argv[1]).resolve()
ROOT = Path.cwd()
API = ROOT / "api.sock"
SERIAL = ROOT / "serial.sock"
DISK = ROOT / "parent.ext4"
BASE = ROOT / "image.ext4"
clock = time.monotonic_ns


def ms(t):
    return round((clock() - t) / 1e6, 4)


def log(event, **details):
    print(json.dumps(dict(event=event, **details)), flush=True)


def clone(source, target):
    sp.run(["cp", "--reflink=always", source, target], check=True,
           stderr=sp.PIPE)


class VM:
    def __init__(self, size=1536, snapshot=None):
        for path in (SERIAL, API):
            path.unlink(missing_ok=True)
        args = [FIXTURE / "cloud-hypervisor", "--api-socket", API]
        if snapshot:
            args += ["--restore", f"source_url={snapshot.as_uri()},"
                     "memory_restore_mode=copyonwrite,resume=true"]
        else:
            args += ["--kernel", FIXTURE / "vmlinux", "--cpus", "boot=1",
                     "--memory", f"size={size}M", "--console", "off",
                     "--serial", f"socket={SERIAL}",
                     "--disk", f"path={DISK},image_type=raw",
                     "--cmdline", "root=/dev/vda rw rootfstype=ext4 console=ttyS0 "
                     "quiet loglevel=0 tsc=reliable i8042.noaux i8042.nomux "
                     "i8042.nopnp i8042.nokbd systemd.show_status=false init=/wp0-init"]
        self.sock = socket.socket(socket.AF_UNIX)
        self.buf = b""
        self.proc = sp.Popen(args, stdin=sp.DEVNULL, stdout=sp.DEVNULL)
        try:
            deadline = time.monotonic() + 90
            while self.proc.poll() is None and time.monotonic() < deadline:
                try:
                    self.sock.connect(str(SERIAL))
                    return
                except (FileNotFoundError, ConnectionRefusedError):
                    time.sleep(.001)
            raise RuntimeError(f"serial unavailable, status {self.proc.poll()}")
        except BaseException:
            self.stop()
            raise

    def send(self, line):
        self.sock.sendall((line + "\n").encode())

    def read(self, prefix):
        deadline = time.monotonic() + 120
        while True:
            while b"\n" not in self.buf:
                self.sock.settimeout(max(.01, deadline - time.monotonic()))
                data = self.sock.recv(8192)
                if not data or len(self.buf) > 65536 or time.monotonic() > deadline:
                    raise RuntimeError("guest disconnected or timed out")
                self.buf += data
            line, self.buf = self.buf.split(b"\n", 1)
            line = line.decode(errors="replace").strip()
            if line.startswith(prefix):
                return line
            if line:
                print("guest:", line[:250], file=sys.stderr, flush=True)

    def remote(self, *args):
        sp.run([FIXTURE / "ch-remote", "--api-socket", API, *args],
               check=True, stdout=sp.DEVNULL, timeout=300)

    def stop(self):
        self.sock.close()
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except sp.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()



class Work:
    def __init__(self, vm, gib):
        vm.send(f"/wp0-helper {gib}")
        line = vm.read("LIVE ")
        _, self.pid, seed, pages = line.split()
        if int(pages) != gib * 262144:
            raise RuntimeError(line)
        self.seq, self.state = 0, int(seed, 16)
        log("touched", gib=gib, reply=line)

    def check(self, vm, operation):
        vm.send(operation)
        self.seq += 1
        self.state = (self.state * 33 + ord(operation)) % (1 << 64)
        reply = vm.read("OK ")
        if reply != f"OK {self.pid} {self.seq} {self.state:x}":
            raise RuntimeError(f"lost state at {operation}: {reply}")
        return reply


def replace_disk(snapshot, disk):
    config = snapshot / "config.json"
    cfg = json.loads(config.read_bytes())
    cfg["disks"][0]["path"] = str(disk)
    config.write_text(json.dumps(cfg))


def memory(gib):
    clone(BASE, DISK)
    vm = VM(size=gib * 1024 + 512)
    backing = None
    try:
        vm.read("WP0_READY")
        work = Work(vm, gib)
        for i in range(1, 21):
            # For the first small guest, capture in RAM without a disk stall.
            storage = "/dev/shm" if i == gib == 1 else ROOT
            disk = ROOT / "child.ext4"
            with tempfile.TemporaryDirectory(dir=storage) as name:
                fork = Path(name)
                work.check(vm, "f")
                child = copy.copy(work)
                t = clock()
                vm.remote("pause")
                vm.remote("snapshot", fork.as_uri())
                save_ms = ms(t)
                clone(DISK, disk)
                vm.remote("resume")
                parent_reply = work.check(vm, "p")
                pause_ms = ms(t)
                parent_verified = work.check(vm, "v")
                # Stop the original only after two responses. Use the same
                # serial socket name for the child, then wake the original.
                sleep = ROOT / f"sleep-{i}"
                sleep.mkdir()
                work.check(vm, "s")
                t = clock()
                vm.remote("pause")
                vm.remote("snapshot", sleep.as_uri())
                vm.stop()
                sleep_ms = ms(t)
                if backing:
                    shutil.rmtree(backing)
                backing = sleep
                log("pause", gib=gib, i=i, parent=parent_reply,
                    parent_verified=parent_verified, pause_ms=pause_ms,
                    save_ms=save_ms, sleep_ms=sleep_ms,
                    fork_bytes=(fork / "memory-ranges").stat().st_size,
                    sleep_bytes=(sleep / "memory-ranges").stat().st_size)
                replace_disk(fork, disk)
                vm = VM(snapshot=fork)
                child_reply = child.check(vm, "c")
                child_verified = child.check(vm, "v")
                vm.stop()
                disk.unlink()
                log("child", gib=gib, i=i, reply=child_reply,
                    verified=child_verified)
            t = clock()
            vm = VM(snapshot=sleep)
            wake_reply = work.check(vm, "w")
            wake_ms = ms(t)
            wake_verified = work.check(vm, "v")
            log("wake", gib=gib, i=i, wake_ms=wake_ms, reply=wake_reply,
                verified=wake_verified)
    finally:
        vm.stop()
    shutil.rmtree(backing)
    DISK.unlink()


def docker(vm):
    vm.send("exit")
    vm.read("WP0_SYSTEMD")
    vm.send("cat /proc/1/comm; /wp0-docker; echo STATUS=$?")
    pid = vm.read("systemd")
    service = vm.read("active")
    result = vm.read("WP0_DOCKER_OK")
    status = vm.read("STATUS=")
    log("docker", pid1=pid, service=service, result=result, status=status)
    if status != "STATUS=0":
        raise RuntimeError("Docker failed")


def disk_check():
    data = os.urandom(1 << 20)
    src, dst = ROOT / "write", ROOT / "clone"
    t = clock()
    with src.open("wb") as stream:
        for _ in range(256):
            stream.write(data)
        os.fsync(stream.fileno())
    write_ms = ms(t)
    t = clock()
    clone(src, dst)
    clone_ms = ms(t)
    if not all(path.stat().st_size == 256 << 20 for path in (src, dst)):
        raise RuntimeError("short disk")
    sp.run(["cmp", src, dst], check=True)
    log("disk", mib=256, write_ms=write_ms, clone_ms=clone_ms, cmp=True)
    src.unlink()
    dst.unlink()



def provision(image):
    clone(image, DISK)
    return VM()


def start():
    try:
        vm = provision(ROOT / "missing.ext4")
    except sp.CalledProcessError as e:
        if e.returncode == 0 or DISK.exists() or b"No such file" not in e.stderr:
            raise
        log("missing", status=e.returncode, disk_created=False, result="ENOENT")
    else:
        vm.stop()
        raise RuntimeError("missing image provisioned")
    for i in range(1, 21):
        t = clock()
        vm = provision(BASE)
        try:
            vm.read("WP0_READY")
            ready_ms = ms(t)
            vm.send("/bin/uname -sr")
            reply = vm.read("Linux ")
            log("start", i=i, start_ms=ms(t), ready_ms=ready_ms, reply=reply)
            if i == 1:
                vm.send("dmesg | grep -Ei 'clocksource|calibrat|tsc:|Run /wp0-init'; echo CLOCK_DONE")
                vm.read("CLOCK_DONE")
            if i == 20:
                docker(vm)
        finally:
            vm.stop()
        DISK.unlink()


def main():
    sp.run(["cp", "--sparse=always", FIXTURE / "rootfs.ext4", BASE], check=True)
    # Force the local cache to settle before the first timed clone.
    with BASE.open("rb") as f:
        os.fsync(f.fileno())
    while os.getloadavg()[0] >= 8:
        time.sleep(10)
    log("host", kernel=platform.release(), cpu_count=os.cpu_count(),
        load=os.getloadavg()[0], ram_mib=os.sysconf("SC_PHYS_PAGES") // 256,
        engine=sp.check_output([FIXTURE / "cloud-hypervisor", "--version"],
                               text=True).strip(),
        sha256=(FIXTURE / "SHA256SUMS").read_text().splitlines())
    jobs = {"disk": disk_check, "start": start, "1": lambda: memory(1),
            "4": lambda: memory(4)}
    failures = []
    for key in sys.argv[2:] or jobs:
        try:
            jobs[key]()
        except Exception as e:
            import traceback
            traceback.print_exc()
            log("error", job=key, kind=type(e).__name__)
            failures.append(key)
            DISK.unlink(missing_ok=True)
            (ROOT / "child.ext4").unlink(missing_ok=True)
            for path in ROOT.glob("sleep-*"):
                shutil.rmtree(path)
    log("complete", failures=failures)
    return int(bool(failures))


if __name__ == "__main__":
    sys.exit(main())
