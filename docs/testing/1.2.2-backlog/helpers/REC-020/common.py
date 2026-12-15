#!/usr/bin/env python3
"""Shared parts of check.py (REC-020): the app, the expected data and the per-slot snapshot taken inside a machine."""

import hashlib
import os
import random
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "COR-068"))  # lib.py of COR-068: SDK client, log, epoch_of
import lib  # noqa: E402
from lib import live  # noqa: E402

APP = "vol"
MACHINES = ["m1", "m2", "m3"]
READER = "m3"  # never faulted: every SDK read goes to it
IMG = f"{live.SUBNET}.29:5000/live/python:3.11-slim-bookworm"
SIZE = 64 * 1024 * 1024


def mid(m):
    return "%016d" % int(m[1:])


def app():
    from nabedra_container_apps import App, Volume
    script = open(os.path.join(HERE, "pod.py")).read()
    return App(APP, image=IMG, port=8080, health="/", scale=2, command=["python3", "-u", "-c", script],
               volumes={"/data": Volume("data", type="local", size="512Mi")},
               reserved_cpu=0.1, reserved_memory="256Mi", stop_timeout="3s")


def expected_sha(slot):
    """sha256 of the 64 MiB the pod of this slot writes (same generator, same seed, same chunking as pod.py)."""
    rng = random.Random(f"rec020-slot-{slot}")
    h = hashlib.sha256()
    for _ in range(SIZE // (1024 * 1024)):
        h.update(rng.randbytes(1024 * 1024))
    return h.hexdigest()


def sh_in(machine, script, timeout=120):
    """Run a bash script (on stdin, no quoting) inside the machine's container; (rc, stdout)."""
    r = subprocess.run(["docker", "exec", "-i", live.container(machine), "bash"], input=script, capture_output=True, text=True, timeout=timeout)
    return r.returncode, r.stdout


SNAP = r'''
S=__SLOT__
cid=$(docker ps -aq --no-trunc --filter label=nca.alloc=vol/main/$S | head -1)
echo "cid_count $(docker ps -aq --no-trunc --filter label=nca.alloc=vol/main/$S | wc -l)"
echo "cid $cid"
echo "cstate $(docker inspect -f '{{.State.Status}} {{.State.StartedAt}}' $cid 2>&1)"
src=$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Source}}{{end}}{{end}}' $cid 2>/dev/null)
echo "src $src"
echo "host_stat $(stat -c '%i %d' "$src" 2>&1)"
echo "host_fs $(findmnt -n -o SOURCE,FSTYPE --target "$src" 2>&1 | tr -s ' ' ',')"
echo "host_ls $(ls -A "$src" 2>&1 | sort | tr '\n' ' ')"
echo "host_sha $(sha256sum < "$src/slot-$S.bin" 2>&1 | cut -d' ' -f1)"
echo "host_shafile $(tr '\n' '|' < "$src/slot-$S.sha256" 2>&1)"
echo "host_writes_lines $(wc -l < "$src/writes" 2>&1)"
echo "host_boots_lines $(wc -l < "$src/boots" 2>&1)"
echo "pod_stat $(docker exec $cid stat -c '%i %d' /data 2>&1)"
echo "pod_ls $(docker exec $cid ls -A /data 2>&1 | sort | tr '\n' ' ')"
echo "pod_sha $(docker exec $cid sha256sum /data/slot-$S.bin 2>&1 | cut -d' ' -f1)"
echo "pod_shafile $(docker exec $cid cat /data/slot-$S.sha256 2>&1 | tr '\n' '|')"
echo "pod_health $(docker exec $cid python3 -c 'import urllib.request;print(urllib.request.urlopen("http://127.0.0.1:8080/health",timeout=2).status)' 2>&1 | tail -1)"
echo "log_write $(docker logs $cid 2>&1 | grep -c '^WRITE')"
echo "log_boot $(docker logs $cid 2>&1 | grep -c '^BOOT')"
echo "log_write_lines $(docker logs $cid 2>&1 | grep '^WRITE' | tr '\n' '|')"
'''


def snapshot(machine, slot):
    """What machine ``machine`` shows about slot ``slot``: the container, the volume directory on the machine's disk
    (host side), and the same files seen from inside the pod. A dict of strings."""
    rc, out = sh_in(machine, SNAP.replace("__SLOT__", str(slot)), timeout=180)
    d = {"rc": rc}
    for line in out.splitlines():
        k, _, v = line.partition(" ")
        d[k] = v
    return d


def machine_facts(machine):
    """Daemon and engine main pids, start time of the machine's PID 1 and whether the marker file in its tmpfs /run is there
    (the kernel's boot id is the host's, shared by every container, so it cannot show a reboot of a machine container)."""
    rc, out = sh_in(machine, 'echo "boot_id $(cat /proc/sys/kernel/random/boot_id)"; echo "nca_pid $(systemctl show nca -p MainPID --value)"; '
                    'echo "docker_pid $(systemctl show docker -p MainPID --value)"; echo "pid1_start $(cut -d" " -f22 /proc/1/stat)"; '
                    'echo "marker $([ -e /run/rec020-marker ] && echo yes || echo no)"', timeout=30)
    d = {}
    for line in out.splitlines():
        k, _, v = line.partition(" ")
        d[k] = v
    return d
