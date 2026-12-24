#!/usr/bin/env python3
"""Read a controller's databases from the host, read only. Run as root (``sudo python3 raftdb.py ...``).

    raftdb.py tail PID    # the committed raft log of the machine container PID, one JSON line per entry, until stdin closes
    raftdb.py rows PID    # the stored app rows of every app whose id starts with "c6", one JSON document

PID is the init process of the machine container; the script changes its root there. No key, hash of a key or secret is printed:
of an idempotency key only the key text (a random id of this run) and the request hash are.
"""

import hashlib
import json
import os
import select
import sqlite3
import sys
import time


def db(name):
    return sqlite3.connect(f"file:/var/lib/nca/{name}?mode=ro", uri=True, timeout=10, isolation_level=None)


def content(declared):
    """What the check compares of a declaration: a digest of the whole of it, and the two parts that the run varies."""
    pod = declared.get("pod_spec") or {}
    return [hashlib.sha256(json.dumps(declared, sort_keys=True).encode()).hexdigest()[:16],
            (pod.get("env") or {}).get("V"), declared.get("scale")]


def compact(idx, raw):
    entry = json.loads(raw)
    out = {"i": idx, "t": entry["log_id"]["leader_id"]["term"]}
    payload = entry.get("payload")
    normal = payload.get("Normal") if isinstance(payload, dict) else None
    if not normal:
        return out
    command = normal["command"]
    kind = command.get("type")
    if kind not in ("deploy_resources", "rollback_app", "remove_decl"):
        return out
    key = normal.get("idempotency") or {}
    out.update(c=kind, at=normal.get("at"), k=key.get("key"), h=(key.get("request_hash") or "")[:16])
    if kind == "deploy_resources":
        batch = command["batch"]
        out["res"] = [[k, d["id"]] + content(d["declared"]) for k, d in batch["resources"]]
        out["exp"] = batch.get("expected")
    elif kind == "rollback_app":
        out.update(app=command["app"], rev=command["revision"], exp=command.get("expected_revision"))
    else:
        out.update(kind=command.get("kind"), app=command.get("id"), exp=command.get("expected_revision"))
    return out


def tail():
    conn = db("raft.db")
    last = None
    closing = False
    while True:
        conn.execute("BEGIN")
        row = conn.execute("SELECT value FROM meta WHERE key = 'committed'").fetchone()
        committed = json.loads(row[0])["index"] if row and json.loads(row[0]) else 0
        if last is None:
            last = committed
            print(json.dumps({"start": committed}), flush=True)
        rows = conn.execute("SELECT idx, entry FROM log WHERE idx > ? AND idx <= ? ORDER BY idx", (last, committed)).fetchall()
        conn.execute("COMMIT")
        for idx, raw in rows:
            sys.stdout.write(json.dumps(compact(idx, raw), separators=(",", ":")) + "\n")
            last = idx
        sys.stdout.flush()
        if closing:
            return
        if select.select([sys.stdin], [], [], 0.25)[0] and not os.read(sys.stdin.fileno(), 100):
            closing = True
            time.sleep(1)


def rows():
    conn = db("state.db")
    conn.execute("BEGIN")
    out = {"app_decl": {}, "revision_v2": {}, "resource": {}}
    for app, declared, revision in conn.execute("SELECT app, declared, revision FROM app_decl WHERE app LIKE 'c6%'"):
        out["app_decl"][app] = [revision] + content(json.loads(declared))
    for app, revision, spec in conn.execute(
            "SELECT resource_id, revision, spec FROM revision_v2 WHERE kind = 'app' AND resource_id LIKE 'c6%' ORDER BY revision"):
        out["revision_v2"].setdefault(app, []).append([revision] + content(json.loads(spec)))
    for kind, app, name, spec, generation, version in conn.execute(
            "SELECT kind, app, name, spec, generation, version FROM resource WHERE app LIKE 'c6%' ORDER BY app, kind, name"):
        out["resource"].setdefault(app, []).append([kind, name, hashlib.sha256(spec.encode()).hexdigest()[:16], generation, version])
    conn.execute("COMMIT")
    print(json.dumps(out, sort_keys=True))


if __name__ == "__main__":
    os.chroot(f"/proc/{int(sys.argv[2])}/root")
    os.chdir("/")
    {"tail": tail, "rows": rows}[sys.argv[1]]()
