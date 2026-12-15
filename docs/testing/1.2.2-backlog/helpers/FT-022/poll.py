#!/usr/bin/env python3
"""FT-022 poller: one sample every 2 s of what the record names, on the WSL host against the machines of a ``live`` cluster.

A sample runs one script in each of m1, m2 and m3 at the same time (``docker exec``, so it works whatever happens to a
machine's daemon or network):

  m3 (the machine that is cut off)   ``docker ps --no-trunc`` with its exit status
  m1 and m2 (the voters that stay)   the same ``docker ps``; ``nca --json app pods svc`` (the pods as the daemon of that
                                     machine lists them, exit status kept); ``nca --json cluster status`` (leader);
                                     the committed allocations: ``sqlite3 -readonly /var/lib/nca/state.db`` on the
                                     voter, table ``allocation``, every row of the app.

A line of a sample file (gzip, one JSON object per line) is {"t", "t_end", "m": {machine: {...}}} with the sections
``ps`` {"rc", "rows": [[id, name, status, op, alloc]]}, ``pods`` {"rc", "items": [...]}, ``sql`` {"rc", "rows":
[[instance, machine, generation, allocated_at, state, status]]} and ``cluster`` {"rc", "leader", "quorum"}; ``rc`` is the
exit status of that command inside the machine, ``exec_rc`` the one of ``docker exec`` (None: timed out).
"""
import gzip
import json
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import live  # helpers/shared/live.py (the caller put it on sys.path)

APP = "svc"
SCRIPT = r"""#!/bin/sh
echo "@@ts $(date +%s.%N)"
echo "@@ps"
docker ps --no-trunc --format '{{.ID}}|{{.Names}}|{{.Status}}|{{.Label "nca.op"}}|{{.Label "nca.alloc"}}'
r=$?; echo; echo "@@rc $r"
if [ "$1" = full ]; then
echo "@@pods"
timeout 8 nca --json app pods __APP__
r=$?; echo; echo "@@rc $r"
echo "@@sql"
sqlite3 -readonly -separator '|' /var/lib/nca/state.db "select instance,machine,generation,allocated_at,state,status from allocation where instance like '__APP__/%' order by instance,generation,allocated_at"
r=$?; echo; echo "@@rc $r"
echo "@@cluster"
timeout 8 nca --json cluster status
r=$?; echo; echo "@@rc $r"
fi
echo "@@end"
""".replace("__APP__", APP)


def install(machines):
    for m in machines:
        live.mx(m, "sh", "-c", "cat > /tmp/ft022-sample.sh", input=SCRIPT)


def sections(text):
    out, cur = {}, None
    for line in text.splitlines():
        if line.startswith("@@ts "):
            out["ts"] = line[5:].strip()
        elif line.startswith("@@rc "):
            if cur is not None:
                out[cur]["rc"] = int(line[5:])
            cur = None
        elif line == "@@end":
            out["end"] = True
        elif line.startswith("@@"):
            cur = line[2:]
            out[cur] = {"rc": None, "lines": []}
        elif cur is not None:
            out[cur]["lines"].append(line)
    return out


def parse(machine, text):
    sec = sections(text)
    res = {}
    if "ps" in sec:
        rows = [l.split("|") for l in sec["ps"]["lines"] if l.strip()]
        res["ps"] = {"rc": sec["ps"]["rc"], "rows": rows}
    if "pods" in sec:
        p = {"rc": sec["pods"]["rc"], "items": None}
        if p["rc"] == 0:
            try:
                items = json.loads("\n".join(sec["pods"]["lines"]))["items"]
                p["items"] = [{k: x.get(k) for k in ("id", "slot", "machine_id", "generation", "state", "ready", "app_id")} for x in items]
            except (ValueError, KeyError, TypeError):
                p["rc"] = -1
        res["pods"] = p
    if "sql" in sec:
        rows = [l.split("|") for l in sec["sql"]["lines"] if l.strip()]
        res["sql"] = {"rc": sec["sql"]["rc"], "rows": rows}
    if "cluster" in sec:
        c = {"rc": sec["cluster"]["rc"], "leader": None, "quorum": None}
        if c["rc"] == 0:
            try:
                j = json.loads("\n".join(sec["cluster"]["lines"]))
                c["leader"], c["quorum"] = j.get("leader_id"), j.get("quorum_available")
            except ValueError:
                c["rc"] = -1
        res["cluster"] = c
    res["complete"] = bool(sec.get("end"))
    return res


def one(machine, full):
    t = time.time()
    argv = ["docker", "exec", live.container(machine), "sh", "/tmp/ft022-sample.sh"] + (["full"] if full else [])
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=25)
        res = parse(machine, r.stdout)
        res["exec_rc"] = r.returncode
        if r.returncode:
            res["stderr"] = r.stderr.strip()[:200]
    except subprocess.TimeoutExpired:
        res = {"exec_rc": None, "stderr": "timed out after 25 s"}
    res["secs"] = round(time.time() - t, 2)
    return res


class Poller:
    """Samples every ``period`` seconds into ``path`` (gzip JSON lines) until ``stop()``; ``latest`` is the last sample."""

    def __init__(self, path, machines=("m1", "m2", "m3"), voters=("m1", "m2"), period=2.0):
        self.path, self.machines, self.voters, self.period = path, machines, voters, period
        self.latest = None
        self.count = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def start(self):
        self._f = gzip.open(self.path, "wt")
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=60)
        self._f.close()

    def _loop(self):
        nxt = time.time()
        with ThreadPoolExecutor(max_workers=len(self.machines)) as pool:
            while not self._stop.is_set():
                t = time.time()
                futs = {m: pool.submit(one, m, m in self.voters) for m in self.machines}
                sample = {"t": t, "m": {m: f.result() for m, f in futs.items()}}
                sample["t_end"] = time.time()
                self._f.write(json.dumps(sample, separators=(",", ":")) + "\n")
                self._f.flush()
                self.latest = sample
                self.count += 1
                nxt += self.period
                if nxt < time.time():
                    nxt = time.time()
                self._stop.wait(max(0.0, nxt - time.time()))
