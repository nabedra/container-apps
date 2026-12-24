#!/usr/bin/env python3
"""COR-207 shared pieces: clients of the three controllers, raw calls, the leader's Raft log, output.

The cluster is chosen by LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_WORK (see helpers/shared/restore_lib.py). Nothing here
prints or stores a key: the admin key lives in a variable of the process and ``say`` never receives one.
"""
from __future__ import annotations

import http.client
import json
import os
import ssl
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[4]
sys.path.insert(0, os.environ.get("NCA_SDK_SRC", str(REPO / "sdk" / "python" / "src")))
sys.path.insert(0, str(HERE.parent / "shared"))

import restore_lib as R  # noqa: E402
from nabedra_container_apps import App, Cluster  # noqa: E402,F401

CTRL = ["m1", "m2", "m4"]
MID = {m: f"{int(m[1:]):016d}" for m in CTRL}
IMAGE = f"{R.REGISTRY}/live/busybox:stable"
RAFT_DB = "/var/lib/nca/raft.db"
DEPLOY_TYPES = ("deploy_resources", "deploy_apps")

def admin() -> str:
    return open(os.path.join(R.WORK, "api_key")).read().strip()

LOGF = None


def open_log(path) -> None:
    global LOGF
    LOGF = open(path, "w")


def say(msg: str) -> None:
    line = f"{time.strftime('%H:%M:%S')} {msg}"
    print(line, flush=True)
    if LOGF:
        LOGF.write(line + "\n")
        LOGF.flush()


def uptime() -> str:
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


def load() -> str:
    return " ".join(open("/proc/loadavg").read().split()[:3])


def mk(ctl: str) -> Cluster:
    return Cluster(f"https://{R.ip(ctl)}:7400", api_key=admin())


def clients() -> dict[str, Cluster]:
    return {m: mk(m) for m in CTRL}


def raw(ctl, method, path, body=None, timeout=30):
    ctx = ssl.create_default_context(cadata=R.ca_pem(admin()))
    conn = http.client.HTTPSConnection(R.ip(ctl), 7400, context=ctx, timeout=timeout)
    try:
        h = {"Authorization": f"Bearer {admin()}", "X-NCA-API-Version": "3"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        conn.request(method, path, body=data, headers=h)
        r = conn.getresponse()
        payload = r.read()
        try:
            return r.status, json.loads(payload)
        except ValueError:
            return r.status, payload.decode(errors="replace")[:300]
    finally:
        conn.close()


def canon(x) -> str:
    return json.dumps(x, sort_keys=True, default=lambda o: dict(o) if isinstance(o, Mapping) else str(o))


def change_dict(c) -> dict:
    return {"action": c.action, "kind": c.kind, "resource_id": c.resource_id, "requires_rollout": c.requires_rollout,
            "diff": c.diff}


def leader_of(CL: dict[str, Cluster]) -> tuple[str, str]:
    """(machine name, leader id) as the three controllers say; all three must agree."""
    ids = {m: CL[m].status().leader_id for m in CTRL}
    if len(set(ids.values())) != 1:
        raise RuntimeError(f"controllers disagree on the leader: {ids}")
    lid = next(iter(ids.values()))
    name = next((m for m in CTRL if MID[m] == lid), None)
    if name is None:
        raise RuntimeError(f"leader id {lid} is none of the controllers")
    return name, lid


# ---- the leader's Raft log (the harness counter of the record) -----------------------------------------------------

def sqlite(machine: str, db: str, sql: str):
    r = subprocess.run(["docker", "exec", R.ctr(machine), "sqlite3", "-readonly", "-json", db, sql],
                       capture_output=True, text=True, timeout=60)
    if r.returncode:
        raise RuntimeError(f"sqlite3 on {machine}: {r.stderr.strip()[:200]}")
    return json.loads(r.stdout) if r.stdout.strip() else []


def raft_max_idx(machine: str) -> int:
    return int(sqlite(machine, RAFT_DB, "select max(idx) as m from log")[0]["m"])


def raft_entries_after(machine: str, idx: int) -> list[dict]:
    """The entries of the leader's log after ``idx``: {idx, type, ids}; ``ids`` are the app ids inside a deploy command."""
    sql = (
        "select idx, json_extract(entry,'$.payload.Normal.command.type') as type, "
        "coalesce((select group_concat(json_extract(r.value,'$[1].id'),',') "
        "from json_each(json_extract(entry,'$.payload.Normal.command.batch.resources')) r),"
        "(select group_concat(json_extract(r.value,'$.id'),',') "
        "from json_each(json_extract(entry,'$.payload.Normal.command.apps')) r)) as ids "
        f"from log where idx > {int(idx)} order by idx"
    )
    out = []
    for row in sqlite(machine, RAFT_DB, sql):
        out.append({"idx": row["idx"], "type": row["type"], "ids": sorted(row["ids"].split(",")) if row["ids"] else []})
    return out


def deploy_entries(entries: list[dict]) -> list[dict]:
    return [e for e in entries if e["type"] in DEPLOY_TYPES]


def types_histogram(entries: list[dict]) -> dict:
    h: dict = {}
    for e in entries:
        h[str(e["type"])] = h.get(str(e["type"]), 0) + 1
    return h


# ---- the checks' bookkeeping --------------------------------------------------------------------------------------

CHECKS: list[dict] = []


def chk(eid: str, ok: bool, text: str, key=None) -> bool:
    CHECKS.append({"e": eid, "ok": bool(ok), "key": key, "text": text})
    if not ok:
        say(f"FAIL {eid} [{key}]: {text}")
    return bool(ok)


def per_expectation() -> dict:
    per: dict = {}
    for c in CHECKS:
        per.setdefault(c["e"], [0, 0])[0 if c["ok"] else 1] += 1
    return dict(sorted(per.items()))


def settle(fn, seconds=10.0, every=0.1):
    end = time.time() + seconds
    while True:
        try:
            v = fn()
            if v:
                return v
        except Exception:  # noqa: BLE001
            pass
        if time.time() > end:
            return None
        time.sleep(every)


def app_ids(prefix: str, n: int = 10) -> list[str]:
    return [f"{prefix}-a{i}" for i in range(n)]


def simple_app(app_id: str, **kw) -> App:
    kw.setdefault("command", ["sleep", "3600"])
    kw.setdefault("scale", 0)
    return App(id=app_id, image=IMAGE, **kw)
