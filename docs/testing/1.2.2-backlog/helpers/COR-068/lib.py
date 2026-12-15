#!/usr/bin/env python3
"""Helpers for the machine-reconciliation records (COR-068, and COR-069 after it) on a live
cluster of ``~/nca123/bin/live``. Standard library plus the SDK of this clone; runs on the WSL host.
They sit beside ``../shared/live.py`` (which they import) because other lanes use that file.

    import lib
    lib.log("CHECK", {...})                       # one line of the log, with a wall-clock time
    c = lib.cluster()                              # SDK client for machine m2 (host can reach 172.31.x.x)
    lib.set_machine_interval("m2", 1.0)            # /etc/nca/config.json + restart; returns what was read back
    lib.docker_debug("m2")                         # dockerd debug log, so the daemon's own API calls show
    lib.list_calls("m2", since_epoch, until_epoch) # timestamps of GET /containers/json (one per reconcile pass)
    lib.containers("m2", "svc/main/5")             # containers of that allocation, as dicts (docker inspect)
    lib.events_after(c, cursor)                    # committed events with id > cursor
"""

import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
CLONE = os.path.abspath(os.path.join(HERE, "..", "..", "..", "..", ".."))
sys.path.insert(0, os.path.join(CLONE, "sdk", "python", "src"))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402  (helpers/shared/live.py)

LOG_FILE = None


def log(tag, data=None):
    line = f"{time.strftime('%H:%M:%S')} {tag}" + ("" if data is None else " " + json.dumps(data, sort_keys=True, default=str))
    print(line, flush=True)
    return line


def loadavg():
    with open("/proc/loadavg") as f:
        return f.read().split()[:3]


def cluster(machine="m2"):
    from nabedra_container_apps import Cluster
    return Cluster(f"https://{live.ip_of(machine)}:{live.ADMIN_PORT}", api_key=live.api_key(), timeout="20s")


def sh(machine, script, timeout=60, check=True):
    """A shell script inside the machine's container; stdout text."""
    return live.mx(machine, "sh", "-c", script, timeout=timeout, check=check)


# ---- the daemon's configuration ---------------------------------------------------------------

CONFIG = "/etc/nca/config.json"


def read_config(machine):
    return json.loads(live.mx(machine, "cat", CONFIG))


def set_machine_interval(machine, seconds, key="machine_reconcile_interval"):
    """Write ``key`` as a duration (secs, nanos) into the machine's daemon configuration and restart
    the daemon. Returns a dict of what was before, what a read-back shows and the unit's start time."""
    before = read_config(machine)
    after = dict(before)
    whole = int(seconds)
    after[key] = {"secs": whole, "nanos": int(round((seconds - whole) * 1e9))}
    live.mx(machine, "tee", CONFIG, input=json.dumps(after, indent=2) + "\n")
    edited = time.time()
    pid_before = sh(machine, "systemctl show nca -p MainPID --value").strip()
    live.mx(machine, "systemctl", "restart", "nca")
    live.wait_until(f"nca answers on {machine}", lambda: bool(live.mx(machine, "nca", "--json", "cluster", "status")), 90, every=2)
    read_back = read_config(machine)
    return {
        "key": key, "before": before[key], "read_back": read_back[key],
        "other_keys_unchanged": {k: v for k, v in read_back.items() if k != key} == {k: v for k, v in before.items() if k != key},
        "main_pid_before": pid_before, "main_pid_after": sh(machine, "systemctl show nca -p MainPID --value").strip(),
        "active_enter": sh(machine, "systemctl show nca -p ActiveEnterTimestamp --value").strip(),
        "edited_epoch": edited,
    }


# ---- what the daemon asks Docker ---------------------------------------------------------------

def docker_debug(machine):
    """Turn on dockerd's debug log (a reload, no restart), so the journal shows every API call."""
    sh(machine, "grep -q '\"debug\"' /etc/docker/daemon.json || sed -i 's/\"insecure-registries\"/\"debug\": true, \"insecure-registries\"/' /etc/docker/daemon.json; systemctl reload docker")


_TS = re.compile(r'time="([0-9T:.\-]+)Z" level=debug msg="Calling ([A-Z]+) ([^"]*?)(?: |")')


def docker_calls(machine, since, until):
    """(epoch, method, path) of every API call dockerd logged between two epochs."""
    out = sh(machine, f"journalctl -u docker --since @{int(since) - 1} --until @{int(until) + 2} --no-pager -o cat", timeout=120)
    calls = []
    for line in out.splitlines():
        m = _TS.search(line)
        if not m:
            continue
        stamp = m.group(1)
        main, _, frac = stamp.partition(".")
        epoch = datetime.strptime(main, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp() + float("0." + (frac or "0"))
        if since <= epoch <= until:
            calls.append((epoch, m.group(2), m.group(3)))
    return calls


def list_calls(machine, since, until):
    """Epochs of ``GET /containers/json?all=true``: the container list every daemon loop asks for."""
    return [t for t, method, path in docker_calls(machine, since, until) if method == "GET" and path.startswith("/containers/json")]


# ---- containers and pods -------------------------------------------------------------------------

_INSPECT = ("{\"id\":\"{{.Id}}\",\"name\":\"{{.Name}}\",\"status\":\"{{.State.Status}}\",\"running\":{{.State.Running}},"
            "\"started_at\":\"{{.State.StartedAt}}\",\"finished_at\":\"{{.State.FinishedAt}}\",\"exit_code\":{{.State.ExitCode}},"
            "\"restart_count\":{{.RestartCount}},\"labels\":{{json .Config.Labels}},\"restart_policy\":\"{{.HostConfig.RestartPolicy.Name}}\"}")


def epoch_of(stamp):
    """Epoch of a Docker timestamp such as 2026-12-15T17:53:29.724901388Z."""
    if stamp.startswith("0001-"):
        return 0.0
    main, _, frac = stamp.rstrip("Z").partition(".")
    return datetime.strptime(main, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp() + float("0." + (frac or "0")[:9])


def containers(machine, alloc, timeout=30):
    """Every container (any state) of the allocation label ``nca.alloc=<alloc>`` on the machine."""
    script = (f"for c in $(docker ps -aq --no-trunc --filter label=nca.alloc={alloc}); do "
              f"docker inspect \"$c\" --format '{_INSPECT}'; done")
    out = sh(machine, script, timeout=timeout)
    items = [json.loads(line) for line in out.splitlines() if line.strip().startswith("{")]
    for item in items:
        item["started_epoch"] = epoch_of(item["started_at"])
        item["finished_epoch"] = epoch_of(item["finished_at"])
    return items


def pod_row(p):
    return {"id": p.id, "slot": p.slot, "machine_id": p.machine_id, "generation": p.generation, "state": str(p.state),
            "ready": p.ready, "addresses": list(p.addresses), "created_at": p.created_at.isoformat(), "message": p.message}


def events_after(c, cursor):
    """Committed events with id greater than ``cursor`` (all pages)."""
    out = []
    while True:
        page = c._transport.request("GET", "/v3/events", query={"cursor": cursor, "limit": 1000})["items"]
        out.extend(page)
        if len(page) < 1000:
            return out
        cursor = page[-1]["id"]


def start_die_watch(machine, path):
    """Stream ``docker events`` of container deaths (time, id, exit code, name) into ``path``."""
    f = open(path, "w")
    fmt = "{{.TimeNano}} {{.ID}} {{.Actor.Attributes.exitCode}} {{.Actor.Attributes.name}}"
    p = subprocess.Popen(["docker", "exec", live.container(machine), "docker", "events", "--filter", "type=container",
                          "--filter", "event=die", "--format", fmt], stdout=f, stderr=subprocess.STDOUT)
    return p, f


def stop_die_watch(machine, handle):
    p, f = handle
    p.terminate()
    live.mx(machine, "pkill", "-f", "docker events", check=False)
    f.close()


def read_die_log(path):
    rows = []
    with open(path) as f:
        for line in f:
            parts = line.split()
            if len(parts) >= 4 and parts[0].isdigit():
                rows.append({"epoch": int(parts[0]) / 1e9, "id": parts[1], "exit_code": parts[2], "name": parts[3]})
    return rows
