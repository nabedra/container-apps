"""VBOX-023. Run through run.sh in a private network namespace."""

import hashlib
import os
from pathlib import Path
import subprocess as sp
import sys
import time
import traceback

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[5] / "sdk/python/src"))
sys.path.insert(0, str(HERE))
from fixture import controller
from nabedra_container_apps import Cluster

now = time.monotonic


def status(box, command):
    return next(row for row in box.commands.list() if row.id == command.id)


def foreground(box):
    command = """printf 'one=%s\\n' "$PWD"
sleep 2
printf 'two=%s\\n' "$AT_CREATE" >&2
printf 'three\\n'
printf 'four\\n' >&2
exit 9"""
    start = now()
    with box.run(command, cwd="/fixture", stream=True) as stream:
        first = next(stream)
        first_time = now() - start
        live = status(box, stream).exit_code is None
        chunks = [first, *stream]
    elapsed = now() - start
    frames = [(chunk.stream, chunk.text) for chunk in chunks]
    print("first_s", first_time, "running_at_first", live, "end_s", elapsed, frames)
    retained = box.commands.get(stream.id).wait()
    print("stdout", repr(retained.stdout), "stderr", repr(retained.stderr),
          "combined", repr(retained.output), "exit", stream.exit_code, retained.exit_code)
    assert live and frames == [
        ("stdout", "one=/fixture\n"), ("stderr", "two=created\n"),
        ("stdout", "three\n"), ("stderr", "four\n"),
    ]
    assert retained.stdout == "one=/fixture\nthree\n"
    assert retained.stderr == "two=created\nfour\n"
    assert retained.output == "one=/fixture\ntwo=created\nthree\nfour\n"
    assert stream.exit_code == retained.exit_code == 9


def background(box):
    service = box.start("""for i in {1..75}; do printf 'line-%02d\\n' "$i"; done
while IFS= read -r line; do printf 'ack-%s\\n' "$line"; done""")
    try:
        deadline = now() + 15
        while (row := status(box, service)).next < 75 * 8:
            assert row.exit_code is None and now() < deadline
            time.sleep(.05)
        tail = service.logs(tail=50)
        print("background bytes", row.next, "tail lines", len(tail.splitlines()),
              "first", tail[:7], "last", tail[-8:].strip())
        service.write("refresh\n")
        deadline = now() + 15
        while (ack := service.logs(from_offset=row.next)) == "":
            assert now() < deadline
            time.sleep(.05)
        print("input refresh, reply", repr(ack))
        live = status(box, service).exit_code is None
    finally:
        service.stop()
    ended = service.wait()
    print("live before stop", live, "after stop exit", ended.exit_code)
    assert row.background and row.next == 600
    assert tail == "".join(f"line-{i:02d}\n" for i in range(26, 76))
    assert ack == "ack-refresh\n" and live
    assert ended.exit_code not in (0, None) and not ended.timed_out


def shell(box):
    sh = box.shell()
    setup = sh.run("cd /fixture && local_value=kept && greet() { echo from-function; }")
    result = sh.run('pwd; echo "$local_value"; greet')
    print("shell exits", setup.exit_code, result.exit_code, "second", repr(result.output))
    assert setup.exit_code == result.exit_code == 0
    assert result.output == "/fixture\nkept\nfrom-function\n"


def python(box):
    load = box.python("import pandas as pd; df = pd.read_csv('/fixture/sales.csv')")
    chart = box.python("df.groupby('month').total.sum().plot(); df.total.sum()")
    print("load exit", load.exit_code, "plot exit", chart.exit_code,
          "value", chart.value, "images", len(chart.images))
    error = box.python("1 / 0")
    reuse = box.python("df.total.tolist()")
    print("error exit", error.exit_code, "traceback", bool(error.error and
          "Traceback (most recent call last)" in error.error),
          "ZeroDivisionError", "ZeroDivisionError" in (error.error or ""),
          "reuse exit", reuse.exit_code, "totals", reuse.value)
    if chart.images:
        png = chart.images[0]
        # Decode every pixel in a separate offline container outside the guest.
        decode = """import sys
from PIL import Image
im = Image.open(sys.stdin.buffer)
im.load()
dark, light = im.convert('L').getextrema()
assert im.format == 'PNG' and dark < light
print(im.format, im.size, im.mode)"""
        pixels = sp.check_output(["docker", "run", "--pull=never", "--network=none",
                                  "--rm", "-i", sys.argv[1], "python3", "-c", decode],
                                 input=png, stderr=sp.DEVNULL)
        print(pixels.decode().strip(), len(png), "bytes", hashlib.sha256(png).hexdigest())
    assert load.exit_code == chart.exit_code == 0 and chart.value == 42
    assert len(chart.images) == 1
    assert error.error and "Traceback (most recent call last)" in error.error
    assert "ZeroDivisionError" in error.error and error.exit_code != 0
    assert reuse.exit_code == 0 and reuse.value == [10, 12, 20]


def timeout(box):
    start = now()
    result = box.run("echo started; sleep 30; echo too-late >/fixture/final", timeout="2s")
    elapsed = now() - start
    print("timeout", result.timed_out, "exit", result.exit_code,
          "output", repr(result.output), "return_s", elapsed)
    time.sleep(max(0, start + 31 - now()))
    marker = box.run("test ! -e /fixture/final && echo absent")
    print("checked_s", now() - start, "final write", repr(marker.output))
    assert result.timed_out and result.exit_code != 0 and result.output == "started\n"
    assert 2 <= elapsed < 30 and marker.exit_code == 0 and marker.output == "absent\n"


def report(stage, exc):
    frames = traceback.extract_tb(exc.__traceback__)
    print(stage, type(exc).__name__, getattr(exc, "code", None),
          "at", [(Path(f.filename).name, f.lineno) for f in frames[-8:]])


def main():
    failed = []
    with controller() as key, Cluster("10.90.23.1:7400", api_key=key, timeout="65s") as cluster:
        with cluster.sandboxes.create(
            "commands", cpu=2, memory="2Gi", disk="4Gi",
            env={"AT_CREATE": "created", "MPLBACKEND": "Agg", "OPENBLAS_NUM_THREADS": "1"},
            files={"/fixture/sales.csv": "month,total\n1,10\n1,12\n2,20\n"},
        ) as box:
            print(cluster.endpoint, "v3", box.state, "machine", box.machine)
            unit = "nca-sandbox@" + box.id + ".service"
            pid = int(sp.check_output(["systemctl", "show", unit, "-p", "MainPID", "--value"]))
            assert pid > 1 and Path("/proc", str(pid), "exe").samefile(
                "ready/data/sandbox-runtime/1.3.0/cloud-hypervisor")
            while os.getloadavg()[0] >= 8:
                time.sleep(2)
            print("live Cloud Hypervisor, load", os.getloadavg()[0])
            for check in (foreground, background, shell, python, timeout):
                try:
                    check(box)
                except Exception as exc:
                    failed.append(check.__name__)
                    report(check.__name__, exc)
        print("sandbox removed")
    if failed:
        print("failed", failed)
        sys.exit(1)
    print("VBOX-023 PASS")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        report("fixture or setup", exc)
        sys.exit(1)
