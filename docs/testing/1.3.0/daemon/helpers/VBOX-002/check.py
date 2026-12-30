"""VBOX-002. Run once from run.sh in a private four-machine cluster. `rehearse` tries the fixture only."""
import hashlib
import multiprocessing as mp
import os
from pathlib import Path
import subprocess as sp
import sys
import time
import traceback

sys.path.insert(0, str(Path(__file__).resolve().parents[6] / "sdk/python/src"))
from nabedra_container_apps import Cluster

SHARED = Path(sys.argv[1])
PREFIX, SUBNET = os.environ["FIX_PREFIX"], os.environ["FIX_SUBNET"]
API = (Path(os.environ["FIX_WORK"]) / "api_key").read_text().strip()
NAME = "continuity"
MIB = 1 << 20
problems = []
NUMBERED = r"""exec python3 -u - <<'PY'
import os, sys, time
from pathlib import Path
with open('/starts', 'a') as f:
    print('run', file=f)
first = time.monotonic()
for n in range(1, 18001):
    print(f'{n:08d}', file=sys.stdout if n % 2 else sys.stderr, flush=True)
    time.sleep(max(0, first + n / 20 - time.monotonic()))
    if n % 20 == 0 and os.path.exists('/finish'):
        Path('/count').write_text(f'{n} {time.monotonic() - first}')
        sys.exit(17)
sys.exit(18)
PY"""
BULK = """exec python3 - <<'PY'
import sys
for i in range(17 * 256):
    sys.stdout.buffer.write(i.to_bytes(4, 'little') * 1024)
PY"""


def check(label, ok):
    print(label, bool(ok))
    if not ok:
        problems.append(label)


def client(n, timeout="90s"):
    return Cluster(f"https://{SUBNET}.{10+n}:7400", api_key=API, timeout=timeout)


def invoke(*args):
    return sp.run(args, stdin=sp.DEVNULL, capture_output=True, text=True,
                  check=True, timeout=120).stdout.strip()


def machine(n, script):
    return invoke("docker", "exec", f"{PREFIX}-m{n}", "sh", "-ec", script)


def wait_for(label, sample, seconds=100):
    start = time.monotonic()
    while time.monotonic() - start < seconds:
        if result := sample():
            print(label, "after", round(time.monotonic() - start, 1), "s")
            return result
        time.sleep(.5)
    raise TimeoutError(f"{label}: not within {seconds} s")


def initial():
    with client(1, "300s") as c:
        last = None

        def ready():
            nonlocal last
            machines = c.machines.list()
            worker = next(m for m in machines if m.role == "worker")
            if worker.sandboxes != last:
                last = worker.sandboxes
                print("worker runtime", last)
            return machines if worker.sandboxes == "ready" else None

        machines = wait_for("worker ready", ready, 600)
        roles = sorted((m.role, m.daemon_version) for m in machines)
        print("initial", roles)
        assert roles == [("controller", "1.3.0")] * 3 + [("worker", "1.3.0")]
        nodes = {m.id: int(m.address.split(":")[0].split(".")[-1])-10 for m in machines}
        box = c.sandboxes.create(NAME, cpu=1, memory="1Gi", disk="2Gi",
                                  sleep_after=None, internet=False)
        leader = nodes[c.status().leader_id]
        print("initial leader", leader, "worker engine PID and start ticks", engine(box.id))
        return nodes, leader, box.id


def engine(box_id):
    return machine(4, f"""
p=$(systemctl show -P MainPID "nca-sandbox@{box_id}.service")
test "$p" -gt 1
test "/proc/$p/exe" -ef /var/lib/nca/sandbox-runtime/1.3.0/cloud-hypervisor
echo "$p $(cut -d' ' -f22 "/proc/$p/stat")"
""")


def election(nodes, old, through):
    machine(old, "systemctl stop nca")
    with client(through, "3s") as c:
        def replacement():
            try:
                leader = nodes.get(c.status().leader_id)
                return leader if leader and leader != old else None
            except Exception:
                return None

        new = wait_for("new leader", replacement)
        print("old leader stopped", old, "new leader", new)
        return new


def upgrade(nodes, old, through):
    machine(old, "systemctl start nca")
    with client(through) as c:
        def rejoined():
            machines = c.machines.list()
            return len(machines) == 4 and all(m.state == "active" for m in machines)

        wait_for("four active machines", rejoined)
        invoke("bash", SHARED / "source.sh", "publish", Path.cwd() / "1.3.1")
        print("signed update requested", c.updates.start().state)

    last = None
    with client(through, "3s") as c:
        def finished():
            nonlocal last
            try:
                status = c.updates.status()
            except Exception:
                return None
            updated = sorted(nodes[m.machine_id] for m in status.machines if m.version == "1.3.1")
            if last != (status.state, updated):
                print("update", status.state, "on 1.3.1", updated)
                last = status.state, updated
            if status.state == "stopped":
                raise RuntimeError("update stopped")
            return last == ("idle", [1, 2, 3, 4])

        wait_for("signed update", finished, 600)
    hashes = [machine(n, 'sha256sum /proc/$(systemctl show -P MainPID nca)/exe').split()[0]
              for n in range(1, 5)]
    print("running daemon hashes", hashes)
    check("four running targets", hashes == [invoke("sha256sum", "1.3.1/nca-linux-amd64").split()[0]] * 4)


def caller(n, pipe):
    try:
        with client(n) as c, c.sandboxes.get(NAME).run(NUMBERED, stream=True) as output:
            prefix = []
            for part in output:
                prefix.append((part.offset, part.stream, part.data))
                if part.next >= 180:
                    pipe.send((output.id, prefix))
                    pipe.recv()  # killed with stream still open
                    return
    except Exception as exc:
        pipe.send((None, f"{type(exc).__name__}: {exc}"))


def disconnect(n):
    ctx = mp.get_context("spawn")
    reader, writer = ctx.Pipe()
    child = ctx.Process(target=caller, args=(n, writer))
    child.start()
    writer.close()
    try:
        assert reader.poll(120)
        cmd, parts = reader.recv()
        if not cmd:
            raise RuntimeError("the caller failed: " + parts)
    finally:
        child.kill()
        child.join()
        reader.close()
    print("caller controller", n, "client exit", child.exitcode, "acknowledged bytes", end_of(parts))
    assert child.exitcode == -9
    return cmd, parts


def end_of(parts):
    offset, _, data = parts[-1]
    return offset + len(data)


def resume(n, cmd, parts, label, finish=False):
    offset = end_of(parts)
    with client(n) as c:
        box = c.sandboxes.get(NAME)
        handle = box.commands.get(cmd)
        # Consume the backlog and at least one more second of live output.
        current = listed(box, cmd, label + " running", None)
        stop_at = current + 180
        signalled = False
        with handle.stream(from_offset=offset) as stream:
            for part in stream:
                parts.append((part.offset, part.stream, part.data))
                if part.next >= stop_at and not signalled:
                    if not finish:
                        break
                    box.write("/finish", b"done")
                    signalled = True
            print(label, "controller", n, "resume", offset, "through", end_of(parts),
                  "exit", stream.exit_code, "truncated", stream.truncated)
            check(label, not stream.truncated and end_of(parts) >= stop_at and not stream.timed_out
                  and stream.exit_code == (17 if finish else None))
        if not finish:
            return
        count, elapsed = box.read("/count").split()
        print("guest lines", count, "seconds", round(float(elapsed), 3))
        return int(count)


def listed(box, cmd, label, exit_code, size=None):
    rows = box.commands.list()
    selected = [m for m in rows if m.id == cmd and m.command == NUMBERED]
    print(label, "total", len(rows), "matching", len(selected),
          "first, next, exit", [(m.first, m.next, m.exit_code) for m in selected])
    check(label, len(rows) == len(selected) == 1 and selected[0].exit_code == exit_code
          and selected[0].first == 0 and selected[0].next > 0
          and (size is None or selected[0].next == size))
    return selected[0].next if selected else 0


def compare(label, parts, count):
    expected = b"".join(b"%08d\n" % n for n in range(1, count+1))
    tags = (b"O" * 9 + b"E" * 9) * (count // 2)
    data, actual = bytearray(), bytearray()
    gaps = 0
    for start, pipe, piece in parts:
        gaps += start != len(data)
        data.extend(piece)
        actual.extend({"stdout": b"O", "stderr": b"E"}[pipe] * len(piece))
    print(label, "bytes", len(data), "discontinuities", gaps, "byte digest", hashlib.sha256(data).hexdigest(),
          "tag digest", hashlib.sha256(actual).hexdigest())
    check(label + " transcript", gaps == 0 and data == expected and actual == tags and count > 0)


def continuity(nodes, leader, box_id):
    b, c = sorted({1, 2, 3} - {leader})
    cmd, parts = disconnect(leader)
    resume(b, cmd, parts, "after kill")
    with client(b) as conn:
        box = conn.sandboxes.get(NAME)
        with box.commands.get(cmd).stream(from_offset=0, follow=False) as wrong:
            replay = b"".join(chunk.data for chunk in wrong)
        original = b"".join(x[2] for x in parts)
        print("control repeated prefix bytes", len(original), "lines", original.count(b"\n"))
        check("offset zero repeats acknowledged lines", replay.startswith(original) and b"\n" in original)

    new = election(nodes, leader, c)
    resume(c, cmd, parts, "after election")
    upgrade(nodes, leader, new)
    print("updated worker engine PID and start ticks", engine(box_id))
    # Read past the update before allowing the producer to finish.
    count = resume(leader, cmd, parts, "after update", finish=True)
    compare("resumed", parts, count)
    with client(b) as fresh:
        box = fresh.sandboxes.get(NAME)
        listed(box, cmd, "after exit", 17, count * 9)
        starts = box.read("/starts")
        print("guest execution markers", starts.count("run\n"))
        check("executed once", starts == "run\n" and box.id == box_id)
        with box.commands.get(cmd).stream(from_offset=0, follow=False) as stream:
            recovered = [(part.offset, part.stream, part.data) for part in stream]
            print("fresh controller", b, "exit", stream.exit_code, "next", stream.next)
            check("fresh status", stream.exit_code == 17 and not stream.timed_out and not stream.truncated)
        compare("fresh", recovered, count)


def retention():
    with client(2) as c:
        box = c.sandboxes.get(NAME)
        large = box.start(BULK)

        def completed():
            return next((m for m in box.commands.list() if m.id == large.id and m.exit_code is not None), None)

        row = wait_for("17 MiB complete", completed)
        print("bulk history", row.first, row.next, row.exit_code)
        check("bulk bounds", (row.first, row.next, row.exit_code) == (MIB, 17*MIB, 0))
        data = bytearray()
        gaps = 0
        with large.stream(from_offset=0, follow=False) as output:
            for part in output:
                gaps += part.offset != MIB + len(data) or part.stream != "stdout"
                data.extend(part.data)
            print("requested zero, truncated", output.truncated, "bytes", len(data),
                  "incorrect offsets or pipes", gaps, "digest", hashlib.sha256(data).hexdigest())
            expected = b"".join(i.to_bytes(4, "little") * 1024 for i in range(256, 17 * 256))
            check("exact newest 16 MiB", output.truncated and output.next == 17*MIB
                  and output.exit_code == 0 and gaps == 0 and data == expected)


def failure(phase, exc):
    frames = traceback.extract_tb(exc.__traceback__)
    print(phase, type(exc).__name__, getattr(exc, "status", None), str(exc),
          [(Path(f.filename).name, f.lineno) for f in frames[-5:]])
    if isinstance(exc, sp.CalledProcessError):
        print("command said", exc.stdout.strip(), exc.stderr.strip())
    problems.append(phase)


def rehearse(nodes, leader, box_id):
    """The fixture's steps with no judged command running: a reader, a killed client, both disturbances."""
    c = max({1, 2, 3} - {leader})
    with client(c) as conn:
        box = conn.sandboxes.get(NAME)
        short = box.start("echo one; sleep .2; echo two >&2; exit 17")
        with short.stream() as stream:
            print("short command", [(p.offset, p.stream, p.data) for p in stream], stream.exit_code)
        print("listed", [(m.id == short.id, m.first, m.next, m.exit_code) for m in box.commands.list()])
    cmd, _ = disconnect(leader)
    with client(c) as conn:
        conn.sandboxes.get(NAME).commands.get(cmd).stop()
    new = election(nodes, leader, c)
    upgrade(nodes, leader, new)
    print("updated worker engine PID and start ticks", engine(box_id))
    print("REHEARSAL: nothing of the record was judged")


if __name__ == "__main__":
    try:
        cluster = initial()
    except Exception as exc:
        failure("setup", exc)
    else:
        phases = [("rehearsal", lambda: rehearse(*cluster))] if sys.argv[2] == "rehearse" else [
            ("continuity", lambda: continuity(*cluster)), ("retention", retention)]
        for phase, step in phases:
            try:
                step()
            except Exception as exc:
                failure(phase, exc)
    if problems:
        print("sandbox units", machine(4, "systemctl show 'nca-sandbox@*' -p Id,ActiveState,Result,ExecMainStatus"))
        print("worker journal", machine(4, "journalctl -u nca -u 'nca-sandbox@*' --no-pager -o short-precise | tail -n 60"))
    print("failed or missing checks", problems)
    sys.exit(bool(problems))
