#!/usr/bin/env python3
"""SEC-012, host side: the process limit of every container in the inner Docker of every machine.

    python3 containers.py            one line per container: machine, name, image, HostConfig.PidsLimit,
                                  the live cgroup pids.max, state

Needs LIVE_PREFIX like the other helpers. Reads only container metadata.
"""
import json
import os
import subprocess

PREFIX = os.environ.get("LIVE_PREFIX", "nca-bl-sec012")


def mx(machine, *cmd):
    try:
        r = subprocess.run(["docker", "exec", f"{PREFIX}-{machine}", *cmd], capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        print(f"ERROR {machine}: no answer in 60 s to {cmd[0]} {cmd[1]}")
        return ""
    if r.returncode and not r.stdout:
        print(f"ERROR {machine}: {r.stderr.strip()[:160]}")
    return r.stdout


def pids_max(machine, cid, pid):
    # cgroup of the container's init process, as the machine sees it
    path = mx(machine, "sh", "-c", f"cut -d: -f3 /proc/{pid}/cgroup | head -1").strip()
    if not path:
        return None
    return mx(machine, "sh", "-c", f"cat /sys/fs/cgroup{path}/pids.max 2>/dev/null").strip() or None


def main():
    rows = []
    for m in ("m1", "m2", "m3", "m4"):
        ids = mx(m, "docker", "ps", "-aq", "--no-trunc").split()
        if not ids:
            continue
        data = json.loads(mx(m, "docker", "inspect", *ids) or "[]")
        for c in data:
            hc = c["HostConfig"]
            pid = c["State"].get("Pid") or 0
            rows.append({
                "machine": m, "name": c["Name"].lstrip("/"), "image": c["Config"]["Image"].split("/")[-1],
                "PidsLimit": hc.get("PidsLimit"), "cgroup_pids_max": pids_max(m, c["Id"], pid) if pid else None,
                "state": c["State"]["Status"],
                "labels": {k: v for k, v in (c["Config"].get("Labels") or {}).items() if k.startswith("nca")},
            })
    for r in rows:
        print(json.dumps(r, sort_keys=True))
    wl = [r for r in rows if r["name"].startswith(("nca-pod", "nca-run", "nca-job")) or any(k.startswith("nca") for k in r["labels"])]
    print(f"TOTAL {len(rows)} containers")


main()
