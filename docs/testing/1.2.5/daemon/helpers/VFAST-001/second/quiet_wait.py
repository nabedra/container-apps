"""The quiet laptop of the second run: the strict wait, the 5 s sampler and what is noted after a counted part.

  quiet_wait.py wait LIMIT_S LABEL OUT.jsonl   wait until quiet for QUIET_NEED seconds (120); exit 3 when
                                               LIMIT_S ran out (the caller then runs anyway)
  quiet_wait.py sample OUT.jsonl               every 5 s: load, compilers, CPU of foreign containers, until killed

Quiet: 1-minute load below 4, no compiler or model checker, no container that is not this run's (`nca-ts-`)
above 0.2 of a core, in every sample, 5 s apart, over QUIET_NEED seconds.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

MINE = "nca-ts-"
PATTERN = "rustc|cargo|sccache|java|tlc"
COMPILERS = {"rustc", "cargo", "cargo-clippy", "cargo-fmt", "cargo-nextest", "clippy-driver", "rustfmt",
             "rustdoc", "sccache", "java", "tlc"}
STEP = 5.0
POWERSHELL = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"


def utc() -> str:
    return time.strftime("%FT%TZ", time.gmtime())


def compilers() -> list[str]:
    """`comm[pid]` of each process `pgrep -af PATTERN` shows that is a compiler or model checker. A shell or
    lock waiter that only names one in its arguments is none, and neither is an sccache server without a job
    (its command line is the program alone); its jobs have arguments and a rustc child."""
    out = subprocess.run(["pgrep", "-af", PATTERN], capture_output=True, text=True).stdout
    found = []
    for line in out.splitlines():
        pid = line.split(" ", 1)[0]
        try:
            comm = Path(f"/proc/{pid}/comm").read_text().strip()
            argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")[:-1]
        except OSError:
            continue
        if comm in COMPILERS and not (comm == "sccache" and len(argv) <= 1):
            found.append(f"{comm}[{pid}]")
    return found


def foreign_stats() -> dict[str, float]:
    """Cores used by each running container that is not this run's, as `docker stats --no-stream` says."""
    out = subprocess.run(["docker", "stats", "--no-stream", "--format", "{{.Name}} {{.CPUPerc}}"],
                         capture_output=True, text=True, timeout=60).stdout
    found = {}
    for line in out.splitlines():
        name, _, percent = line.partition(" ")
        if name and not name.startswith(MINE):
            try:
                found[name] = float(percent.strip().rstrip("%")) / 100
            except ValueError:
                found[name] = -1.0
    return found


def observe() -> dict[str, object]:
    load, found, foreign = os.getloadavg(), compilers(), foreign_stats()
    busy = {n: v for n, v in foreign.items() if v > 0.2}
    return {"utc": utc(), "load": load, "compilers": found, "foreign_cores": foreign,
            "quiet": load[0] < 4 and not found and not busy}


def wait(limit: float, label: str, say, out: str | None) -> bool:
    need = float(os.environ.get("QUIET_NEED", "120"))
    start, since, told = time.monotonic(), None, -1e9
    started = utc()
    while True:
        tick = time.monotonic()
        state = observe()
        if state["quiet"]:
            since = tick if since is None else since
        else:
            since = None
        quiet = since is not None and tick - since >= need
        if quiet or tick - start >= limit:
            break
        if tick - told >= 60:
            told = tick
            say(f"quiet wait {label}: {tick - start:.0f}s, quiet for {0 if since is None else tick - since:.0f}s, "
                f"load {state['load'][0]:.2f} compilers {state['compilers'][:6]} "
                f"foreign over 0.2 {[n for n, v in state['foreign_cores'].items() if v > 0.2]}")
        time.sleep(max(0.0, STEP - (time.monotonic() - tick)))
    windows = ""
    try:
        windows = subprocess.run([POWERSHELL, "-NoProfile", "-Command",
                                  "(Get-CimInstance Win32_Processor).LoadPercentage"],
                                 capture_output=True, text=True, timeout=30).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    names = subprocess.run(["docker", "ps", "--format", "{{.Names}}"], capture_output=True, text=True).stdout.split()
    record = {"label": label, "started": started, "ended": utc(), "waited_s": round(time.monotonic() - start, 1),
              "quiet": quiet, "uptime": subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip(),
              "last": state, "windows_cpu_percent": windows, "docker_ps": names}
    say(f"quiet wait {label}: {'quiet' if quiet else 'TIME RAN OUT, running anyway'} after "
        f"{record['waited_s']}s, load {os.getloadavg()[0]:.2f}, windows cpu {windows}%")
    if out:
        with open(out, "a") as f:
            f.write(json.dumps(record) + "\n")
    return quiet


def wait_counted(label: str, say, run_dir: Path) -> None:
    """The wait before a counted part, from inside a measure script."""
    wait(float(os.environ.get("QUIET_LIMIT_COUNTED", "1800")), f"{run_dir}: {label}", say,
         os.environ.get("QUIET_WAITS"))


def after_counted(machines, say) -> None:
    """Whether the machines' journals are whole: their first nca line, and journald's suppressions."""
    for m in machines:
        first = m.run("sh", "-c", "journalctl -u nca --no-pager -o short-precise | head -1", check=False).stdout
        lost = m.run("sh", "-c", "journalctl -u systemd-journald --no-pager | grep -c Suppressed; true",
                     check=False).stdout.strip()
        say(f"journal {m.name}: suppressed lines reported {lost}; first nca line: {first.strip()[:120]}")


def cpu_usec(container: str) -> int | None:
    try:
        text = Path(f"/sys/fs/cgroup/system.slice/docker-{container}.scope/cpu.stat").read_text()
    except OSError:
        return None
    return int(text.split()[1])


def running() -> list[str]:
    """Commands of the processes that are running or in uninterruptible sleep: what makes up the load."""
    found = []
    for stat in Path("/proc").glob("[0-9]*/stat"):
        try:
            text = stat.read_text()
        except OSError:
            continue
        state = text[text.rindex(")") + 2]
        if state in "RD" and int(stat.parent.name) != os.getpid():
            found.append(text[text.index("(") + 1:text.rindex(")")])
    return found


def sample(path: str) -> None:
    before: dict[str, tuple[float, int]] = {}
    with open(path, "a", buffering=1) as out:
        while True:
            tick = time.monotonic()
            listed = subprocess.run(["docker", "ps", "--no-trunc", "--format", "{{.ID}} {{.Names}}"],
                                    capture_output=True, text=True).stdout.split("\n")
            foreign = {}
            for line in listed:
                container, _, name = line.partition(" ")
                if not name or name.startswith(MINE):
                    continue
                used, at = cpu_usec(container), time.monotonic()
                if used is None:
                    continue
                if container in before:
                    then, was = before[container]
                    foreign[name] = round((used - was) / 1e6 / (at - then), 3)
                before[container] = (at, used)
            out.write(json.dumps({"t": time.time(), "utc": utc(), "load": os.getloadavg(),
                                  "compilers": compilers(), "foreign_cores": foreign, "running": running()}) + "\n")
            time.sleep(max(0.0, STEP - (time.monotonic() - tick)))


if __name__ == "__main__":
    if sys.argv[1] == "sample":
        sample(sys.argv[2])
    else:
        def say(text: str) -> None:
            print(f"{time.strftime('%H:%M:%S')} {text}", flush=True)

        sys.exit(0 if wait(float(sys.argv[2]), sys.argv[3], say, sys.argv[4]) else 3)
