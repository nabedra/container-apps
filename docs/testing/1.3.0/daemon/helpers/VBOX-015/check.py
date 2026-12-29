"""VBOX-015. Use run.sh to supply the isolated controller and guest."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
import traceback

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[5] / "sdk/python/src"))
sys.path.insert(0, str(HERE.parent / "VBOX-023"))
from fixture import controller
from nabedra_container_apps import Cluster
from nabedra_container_apps.errors import ContainerAppsError

Gi = 1 << 30
now = time.monotonic


def allocation(box):
    box.refresh()
    sizes = box.cpu, box.memory, box.disk
    print("API", box.state, sizes)
    return sizes


def request(sock, stream, seq):
    sock.sendall(f"{seq}\n".encode())
    row = json.loads(stream.readline())
    assert row["seq"] == str(seq)
    return row


def identity(row):
    return row["pid"], row["boot"], row["marker"]


def grown(row):
    return (row["online"] == "0-3" and row["memory_kib"] >= 7 * Gi // 1024
            and row["disk"] == 40 * Gi and (row["reserved"] or 0) > 20 * Gi
            and row.get("offset", 0) > 20 * Gi and row.get("readback"))


def heartbeats(sock, stream, before, start):
    observed = None
    continuous = True
    print("seq sent_s received_s online memory_KiB disk_B fs_B reserved_B readback same_service")
    for seq in range(1, 61):
        target = start + seq - 1 + .05
        time.sleep(max(0, target - now()))
        sent = now()
        row = request(sock, stream, seq)
        received = now()
        same = identity(row) == identity(before)
        print(seq, round(sent - start, 5), round(received - start, 5), row["online"],
              row["memory_kib"], row["disk"], row["fs"], row["reserved"], row.get("readback"), same)
        continuous &= same and received - target < 1
        if observed is None and grown(row):
            observed = received - start
    return continuous, observed


def run(box, sock, stream):
    before = request(sock, stream, "before")
    print("before", before)
    assert allocation(box) == (2, 4 * Gi, 20 * Gi)
    assert before["size"] == 16 << 20 and before["online"] == "0-1"
    assert before["disk"] == 20 * Gi and before["boot"] and before["marker"]
    while os.getloadavg()[0] >= 8:
        time.sleep(2)
    print("one-minute load", os.getloadavg()[0])
    with ThreadPoolExecutor(max_workers=1) as pool:
        start = now()
        tracker = pool.submit(heartbeats, sock, stream, before, start)
        try:
            box.resize(cpu=4, memory="8Gi", disk="40Gi")
        except ContainerAppsError as exc:
            print("grow error", exc.status, exc.code, "elapsed_s", now() - start)
        sizes = allocation(box)
        api_time = now() - start
        print("API elapsed_s", api_time)
        continuous, guest_time = tracker.result()
    after = request(sock, stream, "after")
    print("after", after)
    print("continuous", continuous, "guest confirmation_s", guest_time)
    refused = False
    try:
        box.resize(disk="10Gi")
        print("10 GiB accepted")
    except ContainerAppsError as exc:
        print("10 GiB refused", exc.status, exc.code, "only grow", "only grow" in exc.message)
        refused = exc.status in (400, 422) and exc.code == "invalid" and "only grow" in exc.message
    final = allocation(box)
    end = request(sock, stream, "refused")
    print("after shrink request", end)
    assert sizes == final == (4, 8 * Gi, 40 * Gi)
    assert api_time <= 60 and guest_time is not None and guest_time <= 60
    assert continuous and refused and grown(after) and grown(end)
    for row in (after, end):
        assert identity(row) == identity(before)
        assert (row["sha256"], row["size"]) == (before["sha256"], before["size"])


def main():
    with controller() as key, Cluster("10.90.23.1:7400", api_key=key, timeout="65s") as cluster:
        with cluster.sandboxes.create(
            "growth", cpu=2, memory="4Gi", disk="20Gi",
            files={"/fixture/service.py": (HERE / "service.py").read_text()},
        ) as box:
            print("machine", box.machine, "state", box.state)
            unit = "nca-sandbox@" + box.id + ".service"
            pid = int(subprocess.check_output(["systemctl", "show", unit, "-p", "MainPID", "--value"]))
            assert pid > 1 and Path("/proc", str(pid), "exe").samefile(
                "ready/data/sandbox-runtime/1.3.0/cloud-hypervisor")
            service = box.start("exec python3 -u /fixture/service.py")
            deadline = now() + 30
            while "ready\n" not in service.logs():
                assert now() < deadline
                time.sleep(.1)
            with box.forward(8090) as port, socket.create_connection(
                (port.host, port.port), timeout=5
            ) as sock, sock.makefile("rb") as stream:
                run(box, sock, stream)
    print("VBOX-015 PASS")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(type(exc).__name__, getattr(exc, "code", None), getattr(exc, "status", None),
              [(Path(f.filename).name, f.lineno) for f in traceback.extract_tb(exc.__traceback__)[-8:]])
        sys.exit(1)
