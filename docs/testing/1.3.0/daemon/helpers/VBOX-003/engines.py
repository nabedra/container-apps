"""Follow every sandbox engine: its limits, memory events, unit result and, if it hangs, its threads.

An engine that was killed or hung is gone when a check reports it. This thread reads each engine's
control group ten times a second. $RECORD_OUT gets one line for each engine (engines.jsonl), the
committed sandbox events (events.jsonl), the units' journal (units.txt), what the kernel said about
memory, processes and disks (kernel.txt) and the threads of an engine that takes too long (stuck.txt).
"""
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess as sp
import threading
import time

SLICE = Path("/sys/fs/cgroup/system.slice")
STATE = "file:ready/data/state.db?mode=ro"
OUT = Path(os.environ.get("RECORD_OUT", "."))
KERNEL = re.compile(r"oom|out of memory|killed|memcg|segfault|hung|blocked for|stall|lockup|userfault|"
                    r"kvm|I/O error|XFS.*(error|corrupt|shut)", re.I)


def rows(query):
    with closing(sqlite3.connect(STATE, uri=True)) as db:
        return db.execute(query).fetchall()


def read(path):
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def table(text):
    return {k: int(v) for k, v in (line.split() for line in text.splitlines())}


def journal(*args):
    return sp.run(["journalctl", "--no-pager", "-o", "short-unix", *args], capture_output=True,
                  text=True).stdout.splitlines()


def ticks(box):
    """The CPU time so far of every thread of this engine."""
    found = {}
    for group in SLICE.glob(f"*/nca-sandbox@{box}.service"):
        for pid in read(group / "cgroup.procs").split():
            for task in Path("/proc", pid, "task").glob("*"):
                stat = read(task / "stat").rsplit(")", 1)[-1].split()
                if stat:
                    found[f"{pid}/{task.name}"] = int(stat[11]) + int(stat[12])
    return found


class Engines(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self.over = threading.Event()
        self.live, self.ended, self.busy, self.dumped = {}, [], {}, set()
        self.began, self.errors = time.time(), set()

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *_):
        self.over.set()
        self.join()
        self.report()

    def run(self):
        looked = 0
        while not self.over.wait(.1):
            self.sample()
            if time.monotonic() - looked > 1:
                looked = time.monotonic()
                try:
                    self.slow()
                except sqlite3.Error as error:  # at the start: the controller has no database yet
                    self.errors.add(str(error))

    def sample(self):
        seen = {}
        for group in SLICE.glob("*/nca-sandbox@sb_*.service"):
            try:
                key = group.name.split("@")[1].removesuffix(".service"), group.stat().st_ino
            except FileNotFoundError:
                continue
            row = self.live.get(key) or dict(id=key[0], began=time.time(), high=read(group / "memory.high"),
                                             max=read(group / "memory.max"))
            events = read(group / "memory.events")
            if events:
                row.update(events=table(events), peak=read(group / "memory.peak"), last=time.time(),
                           pressure=read(group / "memory.pressure").splitlines()[-1:])
            seen[key] = row
        self.ended += [row for key, row in self.live.items() if key not in seen]
        self.live = seen

    def slow(self):
        """Threads of an engine whose sandbox is starting for 5 s or going to sleep for 15 s."""
        now, busy = time.monotonic(), {}
        for box, state, task, version in rows(
                "SELECT id,json_extract(record,'$.state'),json_extract(record,'$.task'),"
                "json_extract(record,'$.incarnation') FROM sandbox"):
            if state == "starting" or task:
                key = box, version, state, task
                busy[key] = self.busy.get(key, now)
                if now - busy[key] > (5 if state == "starting" else 15) and key not in self.dumped:
                    self.dumped.add(key)
                    self.dump(key)
        self.busy = busy

    def dump(self, key):
        lines, before = [f"== {time.time():.3f} {key}"], ticks(key[0])
        began = time.monotonic()
        time.sleep(.5)
        share = {who: round((n - before.get(who, n)) / os.sysconf("SC_CLK_TCK") / (time.monotonic() - began) * 100)
                 for who, n in ticks(key[0]).items()}
        busiest = sorted(share, key=share.get)[-3:][::-1]
        print(json.dumps(dict(case="stuck", at=round(time.time() * 1000), sandbox=key, busiest_threads_percent={
            who + " " + read(Path("/proc", who.replace("/", "/task/"), "comm")): share[who] for who in busiest})),
            flush=True)
        for group in SLICE.glob(f"*/nca-sandbox@{key[0]}.service"):
            for name in ("memory.current", "memory.high", "memory.max", "memory.events", "memory.pressure",
                         "cpu.stat", "memory.stat"):
                lines += [f"-- {name}", read(group / name)]
            for pid in read(group / "cgroup.procs").split():
                for task in Path("/proc", pid, "task").glob("*"):
                    state = re.search(r"State:\s+(.*)", read(task / "status"))
                    lines += [f"-- {pid}/{task.name} {read(task / 'comm')} {state and state[1]} "
                              f"{share.get(f'{pid}/{task.name}')}% {read(task / 'wchan')}",
                              read(task / "stack")]
        with (OUT / "stuck.txt").open("a") as file:
            print("\n".join(lines), file=file)

    def report(self):
        engines = self.ended + list(self.live.values())
        units = journal("-u", "nca-sandbox@*", "--since", f"@{self.began:.0f}")
        kernel = [line for line in journal("-k", "--since", f"@{self.began:.0f}") if KERNEL.search(line)]
        failed = [line for line in units if "Failed with result" in line or "code=" in line]
        (OUT / "units.txt").write_text("\n".join(units) + "\n")
        (OUT / "kernel.txt").write_text("\n".join(kernel) + "\n")
        (OUT / "engines.jsonl").write_text("".join(json.dumps(row) + "\n" for row in engines))
        (OUT / "events.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows(
            "SELECT ts,type,json_extract(data,'$.id') FROM event WHERE type LIKE 'sandbox.%' ORDER BY seq")))

        def total(name):
            return sum(row.get("events", {}).get(name, 0) for row in engines)
        print(json.dumps(dict(
            case="engines", started=len(engines), clean=sum("Deactivated successfully" in line for line in units),
            oom_kill=total("oom_kill"), oom=total("oom"), at_max=total("max"), slowed=total("high"),
            unread=sorted(self.errors), stuck=[" ".join(map(str, key)) for key in sorted(self.dumped, key=str)],
            failed=failed[:20], kernel=[line[:300] for line in kernel[:20]])), flush=True)
