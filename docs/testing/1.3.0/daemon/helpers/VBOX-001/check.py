"""VBOX-001. One timed pass, then the delayed cold-layer control. `rehearse` tries the fixture with few guests."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime
import json
import math
import os
from pathlib import Path
import subprocess as sp
import sys
import threading
import time
import traceback

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent / "VBOX-023"), str(HERE.parents[5] / "sdk/python/src")]
from fixture import controller
from nabedra_container_apps import Cluster

SIZE = dict(cpu=1, memory="3Gi", disk="8Gi")
now = time.monotonic
HOST = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
BOOTS = set()
STEPS = {}  # guest -> step -> time on the monotonic clock of this machine
GUEST = r"""
set -eu
. /etc/os-release
echo "$ID $VERSION_ID"
test "$ID $VERSION_ID" = 'ubuntu 24.04'
timeout 60 sh -c 'until systemctl is-active --quiet cron docker; do sleep .2; done'
test "$(cat /proc/1/comm)" = systemd
echo 'pid1 systemd'
test "$(id -u)" = 0
echo '* * * * * root echo scheduled > /run/cron-proof' >/etc/cron.d/vbox001
chmod 644 /etc/cron.d/vbox001
cat >/etc/systemd/system/vbox001.service <<'EOF'
[Unit]
Description=First command proof
[Service]
Type=oneshot
ExecStart=/usr/bin/touch /run/service-proof
RemainAfterExit=true
[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now vbox001
test -f /run/service-proof
systemctl is-enabled vbox001
systemctl is-active vbox001
git init -q /tmp/empty-git
test "$(git -C /tmp/empty-git rev-parse --is-inside-work-tree)" = true
git --version
python3 -c 'assert sum(range(4)) == 6; print("python ok")'
node -e 'if (2+2 != 4) process.exit(1); console.log("node ok")'
timeout 30 chromium --headless --disable-gpu --no-sandbox --user-data-dir=/tmp/browser \
    --dump-dom 'data:text/html,<script>document.write(6*7)</script>' 2>/dev/null | grep -q '42'
echo 'chromium rendered 42'
timeout 45 docker load -i /root/hello.tar >/dev/null
timeout 30 docker run --pull=never --rm hello-world | grep -F 'Hello from Docker!'
for i in $(seq 1 125); do
    if test -s /run/cron-proof; then break; fi
    sleep 1
done
grep -Fx scheduled /run/cron-proof
"""


def error(exc):
    return (type(exc).__name__, getattr(exc, "status", None), str(exc),
            [(Path(f.filename).name, f.lineno) for f in traceback.extract_tb(exc.__traceback__)[-4:]])


def idle():
    while os.getloadavg()[0] >= 8:
        time.sleep(2)
    print("one-minute load", os.getloadavg()[0])


def free_gib():
    row, = (r for r in Path("/proc/meminfo").read_text().splitlines() if r.startswith("MemAvailable"))
    return round(int(row.split()[1]) / (1 << 20), 1)


def sample(client, marker, barrier=None, image=None):
    command = f'test "$(id -u)" = 0 && echo {marker} && cat /proc/sys/kernel/random/boot_id /proc/uptime'
    if image:
        command += " && grep -Fx slow /cold"
    if barrier:
        barrier.wait(timeout=30)
    box = None
    start = now()
    try:
        box = client.sandboxes.create(marker, image=image, **SIZE)
        created = now()
        reply = box.run(command)
        finish = now()
        lines = reply.stdout.splitlines()
        boot = lines[1] if len(lines) >= 2 else ""
        valid = (reply.exit_code == 0 and not reply.timed_out and len(boot) == 36 and boot != HOST
                 and lines[:2] == [marker, boot] and lines[3:] == (["slow"] if image else []))
        if valid:
            STEPS[marker] = dict(request=start, kernel=finish - float(lines[2].split()[0]), answer=created, reply=finish)
        # One write a line: twenty threads end here at the same time.
        sys.stdout.write(f"{marker} start {start:.6f} created_s {created - start:.6f} "
                         f"reply_s {finish - start:.6f} root_marker {valid} boot {boot}\n")
        if not valid:
            sys.stdout.write(f"{marker} exit {reply.exit_code} stdout {reply.stdout!r} stderr {reply.stderr!r}\n")
        return box, start, finish, valid, boot
    except Exception as exc:
        finish = now()
        sys.stdout.write(f"{marker} failed after {finish - start:.6f} s {error(exc)}\n")
        return box, start, finish, False, ""


def look(name, box):
    """When the files of a guest appeared: its folder, its disk, the engine's socket and the guest's socket."""
    paths = dict(folder=f"ready/data/sandboxes/boxes/{box.id}", disk=f"ready/data/sandboxes/boxes/{box.id}/root.ext4",
                 engine=f"/run/nca-{box.id}-1/api.sock", vm=f"/run/nca-{box.id}-1/guest.sock")
    offset = time.time() - now()
    for step, path in paths.items():
        # %w, because the stat of Ubuntu 26.04 gives %.6W in whole seconds.
        born = sp.run(["stat", "-c", "%w", path], capture_output=True, text=True).stdout.split()
        if len(born) == 3:
            STEPS[name][step] = datetime.fromisoformat(f"{born[0]}T{born[1][:15]}{born[2]}").timestamp() - offset
    STEPS[name]["id"] = box.id


def steps(prefix):
    """Print the milliseconds from the request to each step of each guest. It explains a time and judges nothing."""
    offset = time.time() - now()
    log = sp.run(["journalctl", "-b", "_PID=1", "-o", "json", "--no-pager", "-q"], capture_output=True, text=True).stdout
    units = {}
    for row in map(json.loads, log.splitlines()):
        verb = str(row.get("MESSAGE", "")).split(" ")[0]
        if verb in ("Starting", "Started") and str(row.get("UNIT", "")).startswith("nca-sandbox@"):
            stamp = row.get("_SOURCE_REALTIME_TIMESTAMP") or row["__REALTIME_TIMESTAMP"]
            units[row["UNIT"][12:-8], verb] = int(stamp) / 1e6 - offset
    order = ("folder", "disk", "Starting", "Started", "engine", "vm", "kernel", "answer", "reply")
    print("steps, ms after the request:", *order)
    table = []
    for name, seen in STEPS.items():
        if name.startswith(prefix):
            seen |= {verb: units[seen.get("id"), verb] for verb in ("Starting", "Started") if (seen.get("id"), verb) in units}
            table.append([round(1000 * (seen[s] - seen["request"])) if s in seen else None for s in order])
            print("steps", name, *table[-1])
    for i, step in enumerate(order):
        values = sorted(row[i] for row in table if row[i] is not None)
        if values:
            print("steps", prefix, step, "median", values[len(values) // 2], "from", values[0], "to", values[-1])


def tools(box):
    try:
        sp.run(["nft", "list", "chain", "inet", "nca", "vm_source"], check=True, stdout=sp.DEVNULL)
        print(box.name, "vm_source installed", box.cpu, box.memory, box.disk)
        box.write("/root/hello.tar", Path("hello-world.tar").read_bytes())
        reply = box.run(GUEST, timeout="300s")
        print(box.name, "guest exit", reply.exit_code, reply.stdout.strip())
        return reply.exit_code == 0 and not reply.timed_out and "scheduled" in reply.stdout
    except Exception as exc:
        print("guest", error(exc))
        return False


def measure(clients, prefix, count):
    sequential = prefix == "series"
    times = []
    valid = True
    checked = False
    idle()
    for iteration in range(count if sequential else 1):
        if sequential:
            rows = [sample(clients[0], f"series-{iteration + 1}")]
        else:
            barrier = threading.Barrier(count)
            with ThreadPoolExecutor(max_workers=count) as pool:
                tasks = [pool.submit(sample, c, f"batch-{i + 1}", barrier) for i, c in enumerate(clients)]
                rows = [task.result() for task in tasks]
            starts = [row[1] for row in rows]
            print("request spread_s", max(starts) - min(starts))
            valid &= max(starts) < min(row[2] for row in rows)
        for i, row in enumerate(rows):
            if row[3]:
                try:
                    look(f"{prefix}-{(iteration if sequential else i) + 1}", row[0])
                except Exception as exc:
                    print("steps", error(exc))
        for box, start, end, success, boot in rows:
            if success:
                times.append(end - start)
                valid &= boot not in BOOTS
                BOOTS.add(boot)
        if not checked:
            chosen = next((r[0] for r in rows if r[3]), None)
            if chosen:
                valid &= tools(chosen)
                checked = True
        if not sequential:
            mine = [box for box, *_ in rows if box]
            print(len(mine), "guests at once:", sum(b.cpu for b in mine), "CPUs and",
                  sum(b.memory for b in mine) / (1 << 30), "GiB asked for; host memory available", free_gib(), "GiB")
        for box, *_ in rows:
            if box:
                try:
                    box.remove()
                except Exception as exc:
                    print("remove", box.name, error(exc))
                    valid = False
    p95 = sorted(times)[math.ceil(.95 * count) - 1] if len(times) == count else math.inf
    print(prefix, "replies", len(times), "p95_s", p95, "median_s", sorted(times)[len(times) // 2] if times else None,
          "maximum_s", max(times, default=None), "guest_checked", checked, "other_requirements", valid)
    try:
        steps(prefix)
    except Exception as exc:
        print("steps", error(exc))
    return valid and checked and p95 <= 1


def control(client):
    """A result that needs a layer the registry holds back for two seconds."""
    ref = Path("control").read_text()
    absent = sp.run(["docker", "image", "inspect", ref], capture_output=True).returncode != 0
    assert not Path("fetch").exists()
    idle()
    box, start, end, valid, _ = sample(client, "control", image=ref)
    if box:
        box.remove()
    fetch = json.loads(Path("fetch").read_text()) if Path("fetch").exists() else {}
    print("cold absent", absent, "fetch", fetch, "elapsed_s", end - start)
    print("registry requests", Path("requests").read_text().splitlines())
    return (absent and valid and end - start > 1 and bool(fetch) and fetch["layer_get_bytes"] > 0
            and start <= fetch["start"] <= fetch["release"] <= end and fetch["release"] - fetch["start"] >= 2)


def main():
    rehearsal = sys.argv[1] == "rehearse"
    print("host boot", HOST, "CPUs", os.cpu_count(), "memory available", free_gib(), "GiB, per VM", SIZE)
    with controller() as key, ExitStack() as stack:
        image, = Path("ready/data/sandboxes/images").glob("*.ext4")
        assert image.stem == Path("image").read_text().strip().split("sha256:")[1]
        sp.run(["nft", "list", "table", "inet", "nca"], check=True, stdout=sp.DEVNULL)
        print("local default bytes", image.stat().st_size, "nca policy installed")
        clients = [stack.enter_context(Cluster("10.90.23.1:7400", api_key=key, timeout="260s"))
                   for _ in range(20)]
        resources = clients[0].machines.list()[0].resources
        print("machine capacity", resources.capacity, "allocatable", resources.allocatable)
        series = measure(clients, "series", 2 if rehearsal else 100)
        batch = measure(clients[:3] if rehearsal else clients, "batch", 3 if rehearsal else 20)
        cold = control(clients[0])
        print("series", series, "batch", batch, "control", cold)
        if rehearsal:
            print("REHEARSAL: the counts and the times were not judged")
        return series and batch and cold


if __name__ == "__main__":
    try:
        sys.exit(0 if main() else 1)
    except Exception as exc:
        print(error(exc))
        sys.exit(1)
