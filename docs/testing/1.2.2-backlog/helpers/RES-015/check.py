#!/usr/bin/env python3
"""RES-015 on a live cluster (run on the WSL host, standard library only).

    check.py OUT_DIR IMAGE APP_ID LABEL STOP_AT_MIB

Deploys the writer app (image/w.py), finds its pod, machine and container, records
HostConfig.LogConfig, then starts the writer and samples the size of all log files of that container
on its machine every 5 s (apparent size and allocated size, rotated files included). The writer keeps
its own count in /tmp/written inside the container. With STOP_AT_MIB > 0 (the control without a cap)
the writer is stopped as soon as a sample passes that size and the app is removed at once; with 0 the
writer runs to its end (1 GiB plus 76 bytes), then the last lines are read with `nca app logs` and the SDK,
then the app is removed and the time until the log files and the container are gone is measured.
Needs LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE like `~/nca123/bin/live`.
"""
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
PREFIX = os.environ["LIVE_PREFIX"]
LIVE = os.path.expanduser("~/nca123/bin/live")
MIB = 1 << 20
out_dir, image, app, label, stop_at_mib = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4], int(sys.argv[5])
os.makedirs(out_dir, exist_ok=True)
log = open(os.path.join(out_dir, f"{label}-check.log"), "w")


def say(*a):
    line = " ".join(str(x) for x in a)
    print(line, flush=True)
    log.write(line + "\n")
    log.flush()


def sh(*cmd, input=None, timeout=300, check=True):
    r = subprocess.run(cmd, input=input, capture_output=True, text=True, timeout=timeout)
    if check and r.returncode:
        raise RuntimeError(f"{' '.join(cmd)[:200]} exit {r.returncode}: {r.stderr.strip()[:300]}")
    return r.stdout


def free_gb():
    s = os.statvfs("/mnt/c")
    return s.f_bavail * s.f_frsize / 1e9


def uptime():
    return sh("uptime").strip()


if free_gb() < 45:
    sys.exit(f"stop: only {free_gb():.1f} GB free on /mnt/c")
say(f"== {label}: app {app}, image {image}, stop_at_mib {stop_at_mib}; /mnt/c free {free_gb():.1f} GB; {uptime()}")

# Deploy and locate the container.
deploy = open(os.path.join(HERE, "deploy.py")).read()
raw = sh(LIVE, "client", "m2", "python3", "-", app, image, input=deploy, timeout=400)
pod = json.loads(raw.strip().splitlines()[-1])[0]
machine = "m" + str(int(pod["machine_id"]))
mc = f"{PREFIX}-{machine}"
say("pod", pod)


def dx(*cmd, **kw):
    return sh("docker", "exec", mc, *cmd, **kw)


cid = dx("docker", "ps", "-a", "--filter", f"label=nca.alloc={app}/main/0", "-q").split()[0]
cid = dx("docker", "inspect", cid, "--format", "{{.Id}}").strip()
cdir = f"/var/lib/docker/containers/{cid}"
say("machine", machine, "container", cid[:12])
say("HostConfig.LogConfig:", dx("docker", "inspect", cid, "--format", "{{json .HostConfig.LogConfig}}").strip())
say("machine docker daemon.json:", dx("cat", "/etc/docker/daemon.json").strip())
say("machine docker info LoggingDriver:", dx("docker", "info", "--format", "{{.LoggingDriver}}").strip())
say("log path:", dx("docker", "inspect", cid, "--format", "{{.LogPath}}").strip())

SIZE = (f'cd {cdir} 2>/dev/null || {{ echo gone; exit 0; }}; set -- *-json.log*; '
        'a=$(du -cb "$@" 2>/dev/null | tail -n1 | cut -f1); k=$(du -c -B1 "$@" 2>/dev/null | tail -n1 | cut -f1); '
        'echo $# $a $k; stat -c "%n:%s" "$@" 2>/dev/null | sed "s/^[0-9a-f]*-json//" | tr "\\n" " "')


def size():
    for _ in range(3):
        o = dx("sh", "-c", SIZE, check=False).strip().splitlines()
        if o and o[0] != "gone" and len(o[0].split()) == 3 and o[0].split()[1].isdigit():
            n, a, k = o[0].split()
            return int(n), int(a), int(k), (o[1] if len(o) > 1 else "")
        if o and o[0] == "gone":
            return 0, 0, 0, "gone"
    return None


def count():
    o = dx("docker", "exec", cid, "cat", "/tmp/written", check=False).split()
    return (int(o[0]), int(o[1]), o[2]) if len(o) == 3 else None


samples = open(os.path.join(out_dir, f"{label}-samples.csv"), "w")
samples.write("t_s,grid,nfiles,apparent_bytes,allocated_bytes,writer_lines,writer_bytes,writer_state,files\n")
rows = []
state = count()
say("writer before start:", state)
assert state and state[2] == "waiting", state
t0 = time.monotonic()
dx("docker", "exec", cid, "touch", "/tmp/go")
say(f"writer started; {uptime()}")
tick = 0
stopped_at = None
done = None
while True:
    tick += 1
    due = t0 + tick  # one reading per second; every fifth one is a 5 s sample and reads the writer's count
    time.sleep(max(0, due - time.monotonic()))
    grid = tick % 5 == 0
    s = size()
    c = count() if (grid or stopped_at) else None
    t = time.monotonic() - t0
    if s is None:
        continue
    row = (round(t, 1), int(grid), s[0], s[1], s[2], c[0] if c else "", c[1] if c else "", c[2] if c else "", s[3])
    samples.write(",".join(str(x) for x in row) + "\n")
    samples.flush()
    rows.append(row)
    if grid:
        say(f"t={t:6.1f}s files={s[0]} apparent={s[1]/MIB:8.2f} MiB allocated={s[2]/MIB:8.2f} MiB writer={(c[1] / MIB if c else 0):10.1f} MiB {c[2] if c else ''}")
        if free_gb() < 20:
            dx("docker", "exec", cid, "kill", "-USR1", "1", check=False)
            say("stop: host disk under 20 GB; writer signalled")
            stopped_at = stopped_at or t
    if stop_at_mib and not stopped_at and s[1] > stop_at_mib * MIB:
        dx("docker", "exec", cid, "kill", "-USR1", "1", check=False)
        stopped_at = t
        say(f"t={t:.1f}s apparent {s[1]/MIB:.1f} MiB over {stop_at_mib} MiB: writer signalled")
    if c and c[2] == "done":
        done = c
        break
    if t > 1500:
        say("stop: 25 minutes; writer signalled")
        dx("docker", "exec", cid, "kill", "-USR1", "1", check=False)
        break
    if stopped_at and t - stopped_at > 120:
        break
    if stopped_at is None and c and c[2] == "done":
        break
final = count()
fs = size()
say("writer final count (lines bytes state):", final, "; final size (nfiles apparent allocated files):", fs)
say(f"writer wrote {final[1]} bytes = {final[1]/MIB:.1f} MiB; 1 GiB = {1<<30}; at least 1 GiB: {final[1] >= 1 << 30}")
grid_rows = [r for r in rows if r[1]]
say(f"samples: {len(rows)} rows, {len(grid_rows)} on the 5 s grid")
say(f"largest apparent size, 5 s grid: {max(r[3] for r in grid_rows)/MIB:.2f} MiB; any row: {max(r[3] for r in rows)/MIB:.2f} MiB")
say(f"largest allocated size, 5 s grid: {max(r[4] for r in grid_rows)/MIB:.2f} MiB; any row: {max(r[4] for r in rows)/MIB:.2f} MiB")
say(f"largest number of files: {max(r[2] for r in rows)}; samples above 55 MiB (apparent), 5 s grid: {sum(1 for r in grid_rows if r[3] > 55 * MIB)}")

if not stop_at_mib:
    # The last line, through the CLI and the SDK.
    last = final[0]
    cli = sh(LIVE, "cli", "m2", "app", "logs", app, "--pod", pod["id"], "--tail", "3", timeout=300)
    say("nca app logs --tail 3 (first 30 chars of each line):")
    for ln in cli.splitlines():
        say("   ", ln[:60])
    nums = [int(x) for x in re.findall(r"\b(\d{12}) x{86}", cli)]
    say(f"CLI: numbers {nums}; last written {last}; last line carries the last number: {bool(nums) and nums[-1] == last}")
    sdk = sh(LIVE, "client", "m2", "python3", "-", app, pod["id"], input=open(os.path.join(HERE, "logs.py")).read(), timeout=300)
    say("SDK apps.logs(pod_id=, tail=3):", sdk.strip().replace("\n", " | ")[:300])
    nums = [int(x) for x in re.findall(r"\b(\d{12})\b", sdk)]
    say(f"SDK: numbers {nums}; last line carries the last number: {bool(nums) and nums[-1] == last}")

# Removal: how long do the log files stay after the pod is deleted?
say(f"removing the app; before: {dx('ls', '-l', cdir, check=False).strip().count(chr(10))} entries in {cdir[-12:]}; {uptime()}")
t_rm0 = time.monotonic()
sh(LIVE, "cli", "m2", "app", "remove", app, timeout=300)
t_rm = time.monotonic()
say(f"nca app remove returned after {t_rm - t_rm0:.2f} s")
log_gone = ctr_gone = None
while time.monotonic() - t_rm < 180:
    if log_gone is None and dx("sh", "-c", f"ls {cdir}/*-json.log* >/dev/null 2>&1 && echo yes || echo no").strip() == "no":
        log_gone = time.monotonic() - t_rm
    if ctr_gone is None and cid[:12] not in dx("docker", "ps", "-a", "--format", "{{.ID}}"):
        ctr_gone = time.monotonic() - t_rm
    if log_gone is not None and ctr_gone is not None:
        break
    time.sleep(0.5)
say(f"after remove returned: container gone after {ctr_gone} s, log files gone after {log_gone} s; directory exists: "
    f"{dx('sh', '-c', f'test -e {cdir} && echo yes || echo no').strip()}; {uptime()}")
say("done")
