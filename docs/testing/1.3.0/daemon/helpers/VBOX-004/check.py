"""VBOX-004: five live copies of one sandbox, 20 forks and the pause of the source.

python3 check.py fork|control OUT [--copies 5] [--forks 20]. run.sh starts it inside the fixture.
Random bytes appear only as digests. Every compared value is printed, `NO` marks a false sentence."""
import argparse
from contextlib import ExitStack, contextmanager
from itertools import combinations
import json
import os
from pathlib import Path
import re
import subprocess as sp
import sys
import threading
import time
import traceback

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(Path.cwd()), str(HERE.parents[5] / "sdk/python/src")]
from fixture import controller
from nabedra_container_apps import Cluster

MIB = 1024  # resident in the source's server, besides its browser and system
FIRST = """
import os
fd = os.open("/dev/urandom", os.O_RDONLY)
draws = [os.read(fd, 32) for _ in range(2048)]
import hashlib, json
print(json.dumps([hashlib.sha256(d).hexdigest()[:32] for d in draws]))
"""
IDENTITY = """
import base64, hashlib, json, re, socket, subprocess
from pathlib import Path
kind, public, *_ = Path("/run/nca/ssh_host_ed25519_key.pub").read_text().split()
assert kind == "ssh-ed25519"
machine = Path("/etc/machine-id").read_text().strip()
assert re.fullmatch("[0-9a-f]{32}", machine)
links = json.loads(subprocess.check_output(["ip", "-j", "-4", "addr", "show", "dev", "eth0"]))
address, = [a["local"] for a in links[0]["addr_info"] if a["scope"] == "global"]
print(json.dumps({"ssh host key": hashlib.sha256(base64.b64decode(public, validate=True)).hexdigest()[:16],
                  "machine id": machine, "hostname": socket.gethostname(), "address": address}))
"""
ASK = """
import json
from pathlib import Path
from urllib.request import urlopen
def get(path):
    with urlopen("http://127.0.0.1:17004/" + path, timeout=60) as reply:
        return json.load(reply)
"""
STATE = ASK + """
import hashlib
print(json.dumps([Path("/marker").read_text(), hashlib.sha256(Path("/data/notes").read_bytes()).hexdigest(), *get("state")]))
"""
KERNEL = "dmesg | grep -iE 'crng|vmgenid' ; ls /sys/bus/platform/drivers/vmgenid 2>/dev/null | grep -vE '^(bind|unbind|uevent|module)$'"
seen = []


def see(what, ok, *values):
    seen.append((what, bool(ok)))
    print("ok" if ok else "NO", what + ":", *values)


def shell(*args):
    done = sp.run(args, capture_output=True, text=True)
    return (done.stdout + done.stderr).strip()


def ms(ns):
    return round(ns / 1e6, 1)


# The host's side.

def unit(box):
    return "nca-sandbox@" + box.id + ".service"


def group(box):
    return Path("/sys/fs/cgroup" + shell("systemctl", "show", "-p", "ControlGroup", "--value", unit(box)))


def waits(box):
    """Milliseconds the engine used the CPU, was held back by its CPU quota, and waited for memory and the disk."""
    at, row = group(box), {}
    try:
        stat = dict(line.split() for line in (at / "cpu.stat").read_text().splitlines())
        row = {"CPU used": int(stat["usage_usec"]), "held back by the CPU quota": int(stat.get("throttled_usec", 0))}
        for name in ("memory", "io"):
            row["waiting for " + name] = int((at / f"{name}.pressure").read_text().split("total=")[1].split()[0])
    except (OSError, IndexError):
        pass
    return row


def engine(box):
    return Path("/proc") / shell("systemctl", "show", "-p", "MainPID", "--value", unit(box))


def resident(box):
    """Bytes of guest RAM the host holds for the engine, and bytes it swapped out. The original's RAM is its only
    mapping of 1 GiB or more, private and without a file, so a page of it that is present was written by the guest."""
    held = swapped = 0
    for mapping in re.split(r"(?m)^(?=[0-9a-f]+-[0-9a-f]+ )", (engine(box) / "smaps").read_text())[1:]:
        sizes = {key: int(value) << 10 for key, value in re.findall(r"(?m)^(\w+): +(\d+) kB$", mapping)}
        if sizes["Size"] >= 1 << 30:
            held += sizes["Anonymous"]
            swapped += sizes["Swap"]
    return held, swapped


def health(label, box):
    """The engine's unit, its memory limits and what the kernel counted against them."""
    fields = dict(line.split("=", 1) for line in shell(
        "systemctl", "show", "-p", "ActiveState,Result,ExecMainStatus,MemoryHigh,MemoryMax", unit(box)).splitlines())
    at = group(box)
    row = {}
    for name in ("current", "peak"):
        try:
            row[name] = f"{int((at / f'memory.{name}').read_text()) >> 20} MiB"
        except (OSError, ValueError) as error:
            row[name] = type(error).__name__
    try:
        row["events"] = (at / "memory.events").read_text().split()
    except OSError as error:
        row["events"] = type(error).__name__
    print(" ", label, box.name, *(f"{k}={v}" for k, v in fields.items()), *(f"{k}={v}" for k, v in row.items()))


def kernel(state={"lines": None}):
    """New lines of the host's kernel log that speak of memory, KVM or the engine."""
    lines = shell("dmesg").splitlines()
    new = lines if state["lines"] is None else lines[state["lines"]:]
    first, state["lines"] = state["lines"] is None, len(lines)
    hits = [line[:240] for line in new if re.search("oom|out of memory|killed process|kvm|cloud-hyp|hung", line, re.I)]
    if not first:
        print("  host kernel:", *(hits[-12:] or ["nothing new"]), sep="\n    " if hits else " ")


def room():
    memory = {line.split(":")[0]: int(line.split()[1]) >> 10 for line in Path("/proc/meminfo").read_text().splitlines()}
    disk = os.statvfs("ready/data")
    print("  machine:", memory["MemAvailable"], "of", memory["MemTotal"], "MiB available, dirty", memory["Dirty"],
          "MiB; volume", (disk.f_blocks - disk.f_bfree) * disk.f_frsize >> 20, "MiB used; load", *os.getloadavg())


def trouble(box, since):
    """Everything that says why a guest did not go on."""
    try:
        box.refresh()
        print("  now", box.name, "state", box.state, "reason", box.reason, "restarted_at", box.restarted_at)
    except Exception as error:
        print("  now", box.name, type(error).__name__, error)
    health("now", box)
    kernel()
    room()
    for line in shell("journalctl", "--since", "@" + str(since), "--no-pager", "-o", "short-iso-precise",
                      "-u", unit(box)).splitlines()[-25:]:
        print("   ", line[:300])


@contextmanager
def saving(box, written_by):
    """When the source's engine writes during a fork, by its own count every 5 ms, and what held it up."""
    counter = engine(box) / "io"
    before, began, rows, done = waits(box), time.time_ns(), [], threading.Event()

    def watch():
        while not done.wait(.005):
            try:
                written = int(counter.read_text().split("wchar:")[1].split()[0])
            except (OSError, IndexError):
                return
            if not rows or rows[-1][1] != written:
                rows.append((time.time_ns() - began, written))
    thread = threading.Thread(target=watch)
    thread.start()
    try:
        yield
    finally:
        done.set()
        thread.join()
        if rows:
            written_by.append(rows[-1][1] - rows[0][1])
            most = [at for at, written in rows if written > rows[0][1] + (1 << 20)]
            print("  the source's engine wrote", rows[-1][1] - rows[0][1] >> 20, "MiB, the first MiB after", *map(ms, most[:1]), "ms, the last after",
                  *map(ms, [next(at for at, written in rows if written > rows[-1][1] - (1 << 20))]), "ms")
        after = waits(box)
        print("  meanwhile, ms:", *(f"{key} {round((after[key] - before[key]) / 1000)}," for key in after if key in before))


class Beats:
    """The source's heartbeat as the host received it."""

    def __init__(self, path):
        self.path = path

    @contextmanager
    def listening(self):
        with self.path.open("w") as out:
            proc = sp.Popen(["nsenter", "--net=/run/netns/" + os.environ["ORIGIN"], "python3", "-I", "-B", "-u",
                             HERE / "listener.py"], stdout=out)
            try:
                until(lambda: self.path.read_text().startswith("ready"), 10)
                yield self
            finally:
                proc.terminate()
                proc.wait(timeout=10)

    def of(self, host):
        """The original's beats, and those a copy sent before it had its own name. A copy goes on later than the
        original, so its numbers are behind."""
        rows, strays, last = [], [], 0
        for line in self.path.read_text().splitlines()[1:]:
            fields = line.split()
            if len(fields) == 5 and fields[1] == host:
                arrival, number, at = int(fields[0]), int(fields[3]), int(fields[4])
                if number > last:
                    rows.append((arrival, number, at, fields[2]))
                    last = number
                else:
                    strays.append((arrival, number, at, fields[2]))
        return rows, strays

    def gaps(self, host):
        """(arrival of the beat before, gap on the host's clock, gap on the guest's clock, beats lost in between)"""
        rows, _ = self.of(host)
        return [(a[0], b[0] - a[0], b[2] - a[2], b[1] - a[1] - 1) for a, b in zip(rows, rows[1:])]


def until(ready, seconds, what="the fixture"):
    deadline = time.monotonic() + seconds
    while not ready():
        if time.monotonic() > deadline:
            raise TimeoutError(what)
        time.sleep(.1)


# The guests' side.

def run(box, code, how="python3 -"):
    reply = box.run(f"{how} <<'END'\n{code}\nEND", timeout="90s")
    if reply.exit_code:
        print(box.name, "command exit", reply.exit_code, "timed out", reply.timed_out, reply.stderr[-1500:])
        raise RuntimeError("guest command failed")
    return json.loads(reply.stdout)


def page(box, mode="read"):
    return run(box, (HERE / "page.mjs").read_text(), "node --input-type=module - " + mode)


def beats(box, count):
    rows = [line.split() for line in box.run(f"tail -n {count} /run/beats").stdout.splitlines()]
    return [(int(row[0]), int(row[1]), row[2]) for row in rows if len(row) == 3]


def begin(stack, boxes, name, mib, **size):
    box = stack.enter_context(boxes.create(name, sleep_after=None, **size))
    for file in ("server.py", "beat.py"):
        box.write("/opt/fork/" + file, (HERE / file).read_text())
    box.write("/data/notes", os.urandom(1 << 20))
    server = box.start(f"exec python3 -u /opt/fork/server.py {mib}")
    until(lambda: server.logs() == "ready\n", 60, "the server in " + name)
    box.start("exec python3 -u /opt/fork/beat.py")
    return box


class Forks:
    """Forks one source and keeps, for every guest, what it drew from its kernel since the copy."""

    def __init__(self, source):
        self.source = source
        self.windows = []  # host times around every fork call
        self.memory = []  # for every fork: the server's resident bytes, the host's before and after, swapped, saved
        self.commands = {}  # name -> (first sample, all draws) of the first command in a guest
        self.programs = {}  # the same of the program that was running when the copy was made
        self.beside = {}  # what the original's program drew first after the same moment
        self.original = {}  # draws of the original's program
        self.born = int(time.time())

    def fork(self, stack, name):
        source = self.source
        health("before", source)
        server = run(source, ASK + 'print(json.dumps(get("resident")))')
        held, saved = resident(source), []
        began = time.time_ns()
        try:
            with saving(source, saved):
                copy = source.fork(name)
        except Exception as error:
            print("NO fork", name, type(error).__name__, getattr(error, "status", None), error)
            trouble(source, self.born)
            raise
        ended = time.time_ns()
        self.windows.append((name, began, ended))
        later = resident(source)
        self.memory.append((server, held[0], later[0], max(held[1], later[1]), *(saved or [0])))
        print("  resident, MiB: the source's server", server >> 20, "- the source on the host before", held[0] >> 20, "after", later[0] >> 20,
              "swapped", self.memory[-1][3] >> 20, "- saved by its engine", self.memory[-1][4] >> 20)
        stack.enter_context(copy)
        try:
            draws = run(copy, FIRST)  # the first command this copy ever gets
            self.commands[name] = draws[0], set(draws)
            again = run(source, FIRST)
            first, old = self.commands.get(source.name, (again[0], set()))
            self.commands[source.name] = first, old | set(again)
            self.running(copy)
        except Exception as error:
            print("NO", name, type(error).__name__, getattr(error, "status", None), error)
            trouble(copy, self.born)
            trouble(source, self.born)
            raise
        print("fork", name, "state", copy.state, "answered in", ms(ended - began), "ms")
        health("after", source)
        health("after", copy)
        kernel()
        room()
        return copy

    def running(self, copy):
        """What beat.py drew after the copy point, in the copy and in the original. A beat is the same event in
        both only if its number and its time in nanoseconds are equal."""
        mine = beats(copy, 3000)
        theirs = beats(self.source, 9000)
        common = {(number, at) for number, at, _ in theirs}
        point = max((row for row in mine if row[:2] in common), key=lambda row: row[0])
        new = [row for row in mine if row[0] > point[0]]
        after = [row for row in theirs if row[0] > point[0]]
        self.original.update({draw: number for number, _, draw in theirs})
        twice = [row for row in new if row[2] in self.original]
        print("  running program: copied after beat", point[0], "- draws since: copy", len(new), "original", len(after),
              "- the first is the same", new[0][2] == after[0][2], "- repeated from the original", len(twice),
              *(f"last after {ms(row[1] - point[1])} ms" for row in twice[-1:]),
              f"- first draw of the copy {ms(new[0][1] - point[1])} ms after the point on its clock")
        self.programs[copy.name] = new[0][2], {row[2] for row in new}
        self.programs.setdefault(self.source.name, (None, set()))[1].update(row[2] for row in theirs)
        self.beside[copy.name] = after[0][2]

    def random_state(self, names):
        """The check the control has to fail: equal first samples, or any draw two guests have in common."""
        good = []
        for kind, rows in (("first command", self.commands), ("running program", self.programs)):
            rows = {name: rows[name] for name in names}
            firsts = [first for first, _ in rows.values() if first]
            if kind == "running program":  # each copy against the original at that moment
                firsts += [self.beside[name] for name in names if name in self.beside]
            shared = {f"{a}+{b}": len(rows[a][1] & rows[b][1]) for a, b in combinations(rows, 2) if rows[a][1] & rows[b][1]}
            print(f"  {kind}: first 32 bytes distinct", len(set(firsts)), "of", len(firsts), "- draws compared",
                  sum(len(draws) for _, draws in rows.values()), "- in common", shared or 0)
            good.append(len(firsts) > 1 and len(set(firsts)) == len(firsts) and not shared)
        return good


def pauses(live, forks, out):
    """The longest gap of the source's heartbeat around each fork. The 19th of 20 is the 95th percentile."""
    host = forks.source.name
    gaps = live.gaps(host)
    start = gaps[0][0]
    beats, strays = live.of(host)
    (out / "beats.txt").write_text("arrival_ns number guest_ns address\n" + "".join(" ".join(map(str, row)) + "\n" for row in beats))
    own = {row[3] for row in beats}
    print("the original's address", *own, "- beats a copy sent under the original's name:", len(strays),
          *(f"[{ms(a - start)} ms, number {n}, address {where}]" for a, n, _, where in strays[:20]))
    see("no beat of a copy left under the original's address", len(own) == 1 and not any(row[3] in own for row in strays))
    rows, longest = [], []
    for i, (name, began, ended) in enumerate(forks.windows):
        limit = min([ended + 10**9] + [w[1] for w in forks.windows[i + 1:i + 2]])
        inside = [gap for gap in gaps if gap[0] + gap[1] > began and gap[0] < limit]
        worst = max(inside, key=lambda gap: gap[1])
        longest.append(worst[1])
        rows.append(f"{name} {ms(began - start)} {ms(ended - began)} {ms(worst[1])} {ms(worst[2])} {worst[3]} "
                    + " ".join(str(size >> 20) for size in forks.memory[i]) + " "
                    + ",".join(str(ms(g[1])) for g in inside if g[1] >= 15 * 10**6))
    (out / "forks.txt").write_text("fork began_ms call_ms longest_gap_ms same_gap_on_guest_clock_ms beats_lost "
                                   "server_mib host_before_mib host_after_mib swapped_mib saved_mib gaps_from_15_ms\n"
                                   + "\n".join(rows) + "\n")
    print((out / "forks.txt").read_text().strip())
    (out / "gaps.txt").write_text("began_ms gap_ms guest_clock_ms beats_lost\n" + "".join(
        f"{ms(a - start)} {ms(g)} {ms(c)} {lost}\n" for a, g, c, lost in gaps if g >= 15 * 10**6))
    before = [g[1] for g in gaps if g[0] + g[1] < forks.windows[0][1]]
    print("beats", len(gaps) + 1, "lost", sum(g[3] for g in gaps), "- before the first fork: longest gap", ms(max(before)), "ms of", len(before))
    edges = [0, 15, 20, 50, 100, 200, 500, 1000, 2000, 5000, 10**9]
    print("all gaps in ms:", *(f"{a}-{b if b < 10**9 else ''}: {sum(a <= g[1] / 1e6 < b for g in gaps)}," for a, b in zip(edges, edges[1:])))
    order = sorted(longest)
    print("longest gap of each fork, sorted, ms:", *map(ms, order))
    return order


def fork_check(admin, live, out, copies, total, ram):
    boxes = admin.sandboxes
    with ExitStack() as stack:
        source = begin(stack, boxes, "source", MIB, cpu=1, memory=ram, disk="8Gi")
        try:
            started = source.run("nca-browser", timeout="90s")
            print("browser exit", started.exit_code, started.stderr[-500:])
            shown = page(source, "fill")
        except Exception:
            trouble(source, int(time.time()) - 300)
            raise
        see("the page has an empty default and an unsaved value", shown[1:3] == ["Fork", "http://127.0.0.1:17004/"]
            and shown[4] == "" and len(shown[5]) == 36, *shown[1:3], "default", repr(shown[4]), "typed", len(shown[5]), "characters")
        original = run(source, STATE)
        see("the source's marker and counter", original[0] == "origin" and original[4] == 41, original[0], original[4])
        memory = run(source, ASK + 'print(json.dumps(get("memory")))')
        see("at least 1 GiB resident in the source's server", memory[1] >= 1 << 30, memory[1] >> 20, "MiB")
        used = sp.run(["sha256sum", engine(source) / "exe"], capture_output=True, text=True).stdout.split()[0]
        see("the source runs in the staged engine", used == Path("engine").read_text().strip(), used)
        print(source.run("free -m; nproc; uname -r; uptime").stdout.strip())
        print(source.run(KERNEL).stdout.strip())
        kernel()
        time.sleep(5)  # the heartbeat of an undisturbed source

        forks = Forks(source)
        try:
            copies_check(stack, boxes, forks, original, shown, memory, copies, total)
        except Exception:
            if forks.windows:
                pauses(live, forks, out)
            raise
        order = pauses(live, forks, out)
        see(f"{total} forks measured", len(order) == total, len(order))
        least = [min(row[i] for row in forks.memory) for i in (0, 1, 2, 4)]
        see("at least 1 GiB resident at every fork, in the server, on the host and in what was saved", min(least) >= 1 << 30,
            *(size >> 20 for size in least), "MiB at the least")
        rank = -(-95 * len(order) // 100)
        see("p95 pause of the source at most 1 s", order[rank - 1] <= 10**9, ms(order[rank - 1]), "ms, number", rank, "of", len(order), "- longest", ms(order[-1]))


def copies_check(stack, boxes, forks, original, shown, memory, copies, total):
    """What the copies share with the original at first, and that they share nothing afterwards."""
    source = forks.source
    guests = [source]
    for i in range(1, copies + 1):
        guests.append(forks.fork(stack, f"copy-{i}"))
    names = [box.name for box in guests]
    see(f"{len(guests)} machines", len({box.id for box in guests}) == len(guests), *(box.id for box in guests))
    command, program = forks.random_state(names)
    see("first random samples are distinct", command)
    see("a program that was running shares no random bytes either", program)
    identities = [run(box, IDENTITY) for box in guests]
    for field in identities[0]:
        values = [row[field] for row in identities]
        see(f"distinct {field}", all(values) and len(set(values)) == len(guests), *values)
    print(guests[-1].run(KERNEL).stdout.strip())
    for box in guests:
        now, view = run(box, STATE), page(box)
        see(f"{box.name} has the original page, files, service and counter", now == original and view == shown,
            "marker", now[0] == original[0], "file", now[1] == original[1], "service", now[2:4] == original[2:4], "counter", now[4],
            "tab", view[0] == shown[0], "loaded once", view[3] == shown[3], "typed", view[5] == shown[5])
        same = run(box, ASK + 'print(json.dumps(get("memory")))')
        see(f"{box.name} holds the same 1 GiB", same[0] == memory[0] and same[1] >= 1 << 30, same[1] >> 20, "MiB, rounds", same[2])
        health("read", box)
    room()

    for i, box in enumerate(guests, 1):
        count = run(box, ASK + f'Path("/marker").write_text("disk-{i}")\nprint(get("add/{i}"))')
        see(f"{box.name} changed", count == 41 + i, "marker", f"disk-{i}", "counter", count)
    own = {box.name: [f"disk-{i}", *original[1:4], 41 + i] for i, box in enumerate(guests, 1)}

    def kept(when):
        for box in guests:
            now = run(box, STATE)
            see(f"{when} {box.name} keeps its values", now == own[box.name], now[0], now[4], "service", now[2:4] == original[2:4])

    kept("before a removal")
    gone = guests.pop(copies // 2 + 1)
    gone.remove()
    left = {box.id for box in boxes.list()}
    see(f"{gone.name} is gone, the others are listed", left == {box.id for box in guests}, len(left))
    kept("after the removal")
    for i in range(copies + 1, total + 1):
        forks.fork(stack, f"copy-{i}").remove()
    command, program = forks.random_state(list(forks.commands))
    see(f"distinct random samples in all {total} copies", command and program)
    kept("after all forks")
    view = page(source)
    see("the original page is still there", view == shown, "typed", view[5] == shown[5])
    same = run(source, ASK + 'print(json.dumps(get("memory")))')
    see("the original still holds its 1 GiB", same[0] == memory[0] and same[1] >= 1 << 30, same[1] >> 20, "MiB")
    source.refresh()
    see("the original was never restarted", source.state == "running" and source.restarted_at is None, source.state, source.restarted_at)


def control(admin, live, out):
    """A guest whose random state is copied has to fail the same check, and a known pause has to be seen."""
    with ExitStack() as stack:
        source = begin(stack, admin.sandboxes, "unseeded", 64, cpu=1, memory="1Gi", disk="2Gi")
        print(source.run("uname -r; uptime").stdout.strip())
        kernel()
        # A young kernel renews its random state every few seconds, one that is up for a minute every 30.
        until(lambda: float(source.run("cat /proc/uptime").stdout.split()[0]) > 65, 90, "a minute of uptime")
        forks = Forks(source)
        copies = [forks.fork(stack, f"unseeded-{i}") for i in (1, 2)]
        print("guest kernel and driver:", copies[0].run(KERNEL).stdout.strip() or "no line of a reseed after a fork, no vmgenid device")
        results = {}
        for copy in copies:
            results[copy.name] = forks.random_state([source.name, copy.name])
        see("control: the random-state check rejects a copy without reseeding", any(not all(r) for r in results.values()),
            *(f"{name}: first command {'rejected' if not a else 'accepted'}, running program {'rejected' if not b else 'accepted'};"
              for name, (a, b) in results.items()))
        pauses(live, forks, out)
        # The machine agent resumes a VM that somebody else paused, so stop the whole engine instead.
        began = time.time_ns()
        said = [shell("systemctl", "kill", "--signal=SIGSTOP", unit(source))]
        time.sleep(1.5)
        said.append(shell("systemctl", "kill", "--signal=SIGCONT", unit(source)))
        time.sleep(1)
        worst = max((gap for gap in live.gaps(source.name) if gap[0] + gap[1] > began), key=lambda gap: gap[1])
        see("control: the heartbeat shows a pause of 1.5 s", 1.45e9 <= worst[1] <= 2.5e9, ms(worst[1]), "ms on the host's clock,", ms(worst[2]),
            "ms on the guest's own clock", *filter(None, said))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["fork", "control"])
    parser.add_argument("out", type=Path)
    parser.add_argument("--copies", type=int, default=5)
    parser.add_argument("--forks", type=int, default=20)
    parser.add_argument("--memory", default="2Gi")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    began = time.monotonic()
    with controller() as key, Cluster("10.90.23.1:7400", api_key=key, timeout="180s") as admin:
        print("ready after", round(time.monotonic() - began), "s")
        room()
        with Beats(Path("beats")).listening() as live:
            if args.mode == "control":
                control(admin, live, args.out)
            else:
                fork_check(admin, live, args.out, args.copies, args.forks, args.memory)
    false = [what for what, ok in seen if not ok]
    print(f"{len(seen) - len(false)} of {len(seen)} observations hold", *(["- false:", "; ".join(false)] if false else []))
    print("VBOX-004", args.mode, "FAILED" if false else "PASSED")
    sys.exit(bool(false))


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        frames = traceback.extract_tb(error.__traceback__)
        print(type(error).__name__, getattr(error, "status", None), error, [(Path(f.filename).name, f.lineno) for f in frames[-8:]])
        print("false so far:", "; ".join(what for what, ok in seen if not ok) or "none")
        sys.exit(1)
