#!/usr/bin/env python3
"""COR-112: read the stored state of the three controllers (host side, read-only).

    snapshot(prefix) -> {machine: {table: {"rows": n, "sha256": hex}}}   every table of state.db
    dump(prefix, machine, table) -> sorted list of the table's rows as text
    events_head(prefix, machine) -> highest event seq

The database is opened with `sqlite3 -readonly` inside the machine container. Rows are rendered in
quote mode, sorted as text lines, then hashed, so the order of rows does not matter. Nothing here
prints a key or a secret value; the secret table is hashed, never dumped.
"""
import hashlib
import subprocess

CONTROLLERS = ["m1", "m2", "m4"]
DB = "/var/lib/nca/state.db"


def _sql(prefix, machine, *args, timeout=60):
    r = subprocess.run(["docker", "exec", f"{prefix}-{machine}", "sqlite3", "-readonly", *args],
                       capture_output=True, text=True, timeout=timeout)
    if r.returncode:
        raise RuntimeError(f"{machine}: sqlite3 {' '.join(args)[:80]}: {r.stderr.strip()[:200]}")
    return r.stdout


def tables(prefix, machine="m1"):
    return sorted(_sql(prefix, machine, DB, "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").split())


def dump(prefix, machine, table):
    out = _sql(prefix, machine, "-cmd", ".mode quote", DB, f"SELECT * FROM {table}")
    return sorted(out.splitlines())


def dump_all(prefix, machine, names=None):
    """Every table of the machine's state.db in one sqlite3 call: {table: sorted row lines}."""
    names = names or tables(prefix, machine)
    sql = "".join(f"SELECT '@@TABLE {t}';\nSELECT * FROM {t};\n" for t in names)
    out = _sql(prefix, machine, "-cmd", ".mode quote", DB, sql, timeout=300)
    result, cur = {}, None
    for line in out.splitlines():
        if line.startswith("'@@TABLE "):
            cur = line[len("'@@TABLE "):-1]
            result[cur] = []
        elif cur is not None:
            result[cur].append(line)
    return {t: sorted(rows) for t, rows in result.items()}


def snapshot(prefix, machines=CONTROLLERS):
    snap = {}
    for m in machines:
        snap[m] = {t: {"rows": len(rows), "sha256": hashlib.sha256("\n".join(rows).encode()).hexdigest()}
                   for t, rows in dump_all(prefix, m).items()}
    return snap


def events_head(prefix, machine):
    return int(_sql(prefix, machine, DB, "SELECT COALESCE(MAX(seq),0) FROM event").strip() or 0)


def diff(a, b):
    """Tables whose rows or hash differ between two snapshots of one machine."""
    return sorted(t for t in set(a) | set(b) if a.get(t) != b.get(t))


if __name__ == "__main__":
    import json
    import os
    import sys
    prefix = os.environ["LIVE_PREFIX"]
    print(json.dumps(snapshot(prefix), indent=1) if len(sys.argv) < 2 else json.dumps(dump(prefix, sys.argv[1], sys.argv[2]), indent=1))
