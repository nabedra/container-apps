#!/usr/bin/env python3
"""Reads /proc/<pid>/environ and /proc/<pid>/cmdline of the running test containers from outside, on the machine that runs them,
and compares the bytes with what the SDK was given. Run on the WSL host after `live_check.py deploy`:

    python3 procread.py            (LIVE_PREFIX and LIVE_SUBNET_PREFIX set)

For each machine it lists the containers of its inner Docker, picks the ones of the two apps by name, takes the container's
init PID (docker inspect) and reads the two files with `docker exec <machine> cat`, as bytes.
"""
import hashlib
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "shared"))
import corpus  # noqa: E402
import live  # noqa: E402

ALL, BOUNDARY = "edge007-all", "edge007-boundary"
SHORT_NAME, LONG_NAME = "E", "NAMEDLONGENTRY"
FAILS = []


def check(name, ok, **data):
    if not ok:
        FAILS.append(name)
    print("CHECK " + json.dumps({"check": name, "ok": bool(ok), **data}, ensure_ascii=True, sort_keys=True), flush=True)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def docker_inner(machine, *args):
    done = subprocess.run(["docker", "exec", live.container(machine), "docker", *args], capture_output=True, timeout=120)
    if done.returncode:
        raise RuntimeError(done.stderr.decode(errors="replace").strip())
    return done.stdout


def proc_file(machine, pid, name):
    done = subprocess.run(["docker", "exec", live.container(machine), "cat", f"/proc/{pid}/{name}"], capture_output=True, timeout=120)
    if done.returncode:
        raise RuntimeError(done.stderr.decode(errors="replace").strip())
    return done.stdout


def find(app_id):
    for machine in ("m1", "m2", "m3", "m4"):
        names = docker_inner(machine, "ps", "--format", "{{.Names}}").decode().split()
        for name in names:
            if app_id in name:
                pid = int(docker_inner(machine, "inspect", "-f", "{{.State.Pid}}", name).decode().strip())
                return machine, name, pid
    return None


def entries(blob):
    """Splits an environ file at NUL into {name: value bytes}."""
    out = {}
    for item in blob.split(b"\0"):
        if item:
            name, _, value = item.partition(b"=")
            out[name] = value
    return out


def main():
    found = find(ALL)
    check("found the process of edge007-all", found is not None, machine=found and found[0], container=found and found[1], pid=found and found[2])
    if found:
        machine, name, pid = found
        env = entries(proc_file(machine, pid, "environ"))
        wrong = [corpus.env_name(i) for i, (_, t, _) in enumerate(corpus.VALUES, 1)
                 if env.get(corpus.env_name(i).encode()) != t.encode()]
        check("/proc/<pid>/environ holds every corpus value byte for byte", not wrong, machine=machine, pid=pid, values=len(corpus.VALUES),
              differ=wrong, environ_bytes=len(proc_file(machine, pid, "environ")))
        argv = proc_file(machine, pid, "cmdline").split(b"\0")[:-1]
        want = [b"python3", b"/p.py"] + [t.encode() for _, t, _ in corpus.VALUES]
        check("/proc/<pid>/cmdline equals command byte for byte", argv == want, items=len(argv), differ=[i for i, (a, b) in enumerate(zip(argv, want)) if a != b])
    found = find(BOUNDARY)
    check("found the process of edge007-boundary", found is not None, machine=found and found[0], container=found and found[1], pid=found and found[2])
    if found:
        machine, name, pid = found
        blob = proc_file(machine, pid, "environ")
        env = entries(blob)
        for var in (SHORT_NAME, LONG_NAME):
            value = corpus.value_for_entry(var, corpus.LIMIT).encode()
            got = env.get(var.encode())
            check(f"/proc/<pid>/environ entry {var} is the sent value", got == value, machine=machine, pid=pid, value_bytes=got and len(got),
                  entry_bytes=got is not None and len(var) + 1 + len(got) + 1, sha256_sent=sha(value), sha256_process=got and sha(got))
        # the one-byte-longer entry could not even have been started: the kernel limit of a string is 131,072 bytes (MAX_ARG_STRLEN)
        longest = max(len(k) + 1 + len(v) + 1 for k, v in env.items())
        check("the longest environment string of the process is 131,072 bytes", longest == corpus.LIMIT, longest=longest)
    print("RESULT " + ("FAIL " + ", ".join(FAILS) if FAILS else "all checks held"), flush=True)
    return 1 if FAILS else 0


sys.exit(main())
