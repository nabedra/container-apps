#!/usr/bin/env python3
"""Build fixture review inputs, fingerprint sources, and independently compare conversion."""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import stat


def emit(value):
    print(json.dumps(value, indent=2, sort_keys=True))


def fingerprint(root):
    contents = []
    for path in sorted(root.rglob("*")):
        info = path.lstat()
        value = None
        if stat.S_ISREG(info.st_mode):
            with path.open("rb") as source:
                value = hashlib.file_digest(source, "sha256").hexdigest()
        elif stat.S_ISLNK(info.st_mode):
            value = str(path.readlink())
        contents.append([str(path.relative_to(root)), info.st_mode, info.st_uid, info.st_gid, value])
    return hashlib.sha256(json.dumps(contents).encode()).hexdigest()


def resolutions(report):
    handlers = {}
    by_legacy = {}
    jobs = {"volume.create": "provision", "volume.*": "volume-ops"}
    for mapping in report["mappings"]:
        origin = mapping["from"]
        if isinstance(origin, str) and origin.startswith("handler/provider/"):
            event = origin.split("/")[-1]
            config = {
                "id": jobs[event], "incarnation": mapping["incarnation"],
                "revision": mapping["revision"], "infrastructure": True,
                "paused": mapping["stopped"], "connects_to": [],
            }
            if event == "volume.*":
                config["on"] = [f"volume.{name}" for name in ("attach", "detach", "resize", "delete")]
            handlers[origin.removeprefix("handler/")] = config
            by_legacy[mapping["legacy_job"]] = config
    return {
        "crons": {"nightly": {"timeout_ms": 30000, "connects_to": ["local"]}},
        "handlers": handlers,
        "local_disks": {
            f'{disk["app"]}/{disk["name"]}/{disk["slot"]}': {
                "machine": disk["machine"], "incarnation": disk["declared_incarnation"],
            }
            for disk in report["local_disks"]
        },
        "history": {
            row["run"]: {
                "id": by_legacy[row["legacy_job"]]["id"],
                "incarnation": by_legacy[row["legacy_job"]]["revision"],
                "revision": by_legacy[row["legacy_job"]]["revision"],
            }
            for row in report["legacy_runs"]
        },
    }


def db(path):
    return closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True))


def rows(conn, query, values=()):
    return conn.execute(query, values).fetchall()


def table_digest(conn, table):
    pk = rows(conn, "SELECT cid+1 FROM pragma_table_info(?) WHERE pk>0 ORDER BY pk", (table,))
    assert pk, table
    order = ",".join(str(col) for (col,) in pk)
    data = rows(conn, f'SELECT * FROM "{table}" ORDER BY {order}')
    # SQLite affinity and blob/text distinctions are included in this representation.
    return {"rows": len(data), "sha256": hashlib.sha256(repr(data).encode()).hexdigest()}


def compare(original, converted, report):
    with db(original / "state.db") as old, db(converted / "state.db") as new:
        assert rows(old, "PRAGMA integrity_check") == rows(new, "PRAGMA integrity_check") == [("ok",)]
        assert rows(new, "PRAGMA foreign_key_check") == []
        assert (original / "state.db").read_bytes() != (converted / "state.db").read_bytes()
        with (converted / "snapshot.db").open("rb") as snapshot:
            snapshot_hash = hashlib.file_digest(snapshot, "sha256").hexdigest()
        with (converted / "state.db").open("rb") as state:
            assert snapshot_hash == hashlib.file_digest(state, "sha256").hexdigest()
        with db(converted / "raft.db") as raft:
            assert rows(raft, "SELECT COUNT(*) FROM log") == [(0,)]
            for key in ("sm_applied", "committed", "purged"):
                assert json.loads(rows(raft, "SELECT value FROM meta WHERE key=?", (key,))[0][0]) == report["raft_boundary"]
        immutable = {}
        old_tables = {t for (t,) in rows(old, "SELECT name FROM sqlite_master WHERE type='table'")}
        for table, listed in report["preserved"].items():
            if table not in old_tables:
                assert listed["rows"] == 0
                continue
            before = table_digest(old, table)
            assert before == table_digest(new, table), table
            assert before["rows"] == listed["rows"], table
            immutable[table] = before
        mappings = report["mappings"]
        for item in mappings:
            target = item["to"]
            if isinstance(target, str) and target.startswith("app/"):
                app = target.split("/")[1]
                select = "SELECT incarnation,revision,resolved_images,lower(hex(normalized_hash)) FROM app_decl WHERE app=?"
                for conn, field in ((old, "old_hash"), (new, "hash")):
                    [(inc, rev, pins, digest)] = rows(conn, select, (app,))
                    assert (inc, rev, json.loads(pins), digest) == (
                        item["incarnation"], item["revision"], item["images"], item[field],
                    )
                assert rows(new, "SELECT max_runtime,expires_at,stopped FROM app_activation WHERE app=?", (app,)) == [
                    (None, None, int(item["stopped"])),
                ]
                sql = "SELECT declared FROM app_decl WHERE app=?"
                old_spec = json.loads(rows(old, sql, (app,))[0][0])
                new_spec = json.loads(rows(new, sql, (app,))[0][0])
                old_spec["pod_spec"].update(files={}, stop_timeout=30000, requires={})
                for field in ("pod_spec", "routes", "scale", "labels"):
                    assert old_spec[field] == new_spec[field], (app, field)
                assert new_spec.get("connects_to", []) == item["connects_to"]
            if isinstance(item["from"], list) and target.startswith("job/"):
                job = target.split("/")[1]
                [(spec, digest, pins, revision, incarnation)] = rows(new,
                    """SELECT declared,lower(hex(normalized_hash)),resolved_images,revision,incarnation
                    FROM decl JOIN job_identity USING(id) WHERE decl.kind='cron' AND id=?""", (job,))
                assert (digest, revision, incarnation) == (item["hash"], item["revision"], item["incarnation"])
                spec, pins = json.loads(spec), json.loads(pins)
                assert (spec["timeout"], spec["overlap"], sorted(spec["on"])) == (
                    item["timeout_ms"], "allow" if job == "nightly" else "skip", sorted(item["on"]),
                )
                assert rows(new, "SELECT paused FROM cron_state WHERE cron=?", (f"_crons/{job}",)) == [
                    (int(item["paused"]),),
                ]
                for source in item["from"]:
                    if job == "nightly":
                        [(legacy_pins, legacy_revision)] = rows(old,
                            "SELECT resolved_images,revision FROM decl WHERE kind='cron' AND id='nightly'")
                        assert (pins, revision) == (json.loads(legacy_pins), legacy_revision)
                    else:
                        mapping, = (m for m in mappings if m["from"] == f"handler/{source}")
                        assert mapping["pin"] in pins.values() and mapping["revision"] == revision
        assert rows(old, "SELECT paused,cursor FROM cron_state WHERE cron='stopped/nightly'") == rows(
            new, "SELECT paused,cursor FROM cron_state WHERE cron='_crons/nightly'"
        )
        for disk in report["local_disks"]:
            assert rows(new, """SELECT instance,app,name,incarnation,machine,zone,legacy_path
                           FROM local_disk WHERE volume_id=?""", (disk["volume_id"],)) == [
                (disk["instance"], disk["app"], disk["name"], disk["incarnation"],
                 disk["machine"], disk["zone"], 1),
            ]
            path = Path("volumes", disk["app"], disk["name"], "main", str(disk["slot"]))
            node = f"m{int(disk['machine'], 16)}"
            assert fingerprint(original.parent / node / path) == fingerprint(converted.parent / disk["machine"] / path)
        for disk in report["external_volumes"]:
            sql = """SELECT app,name,slot,incarnation,machine,zone,external_id,state,retained,pending_op
                     FROM volume_v2 WHERE volume_id=?"""
            keys = ("app", "name", "slot", "incarnation", "machine", "zone", "external_id",
                    "state", "retained", "pending")
            assert rows(new, sql, (disk["volume_id"],)) == [tuple(disk[k] for k in keys)]
        lookup = {item["run"]: item for item in report["legacy_runs"]}
        for run, job, incarnation, seq in rows(new, "SELECT id,job,incarnation,event_seq FROM run_trigger"):
            if seq is not None:
                item = lookup.pop(run)
                assert (job, incarnation, seq) == (item["job"], item["incarnation"], item["event_seq"])
        assert not lookup
        old_history = rows(old, "SELECT id,cron_id,revision,state,attempt FROM cron_run ORDER BY id")
        for record in old_history:
            assert rows(new, "SELECT id,cron_id,revision,state,attempt FROM cron_run WHERE id=?", (record[0],)) == [record]
        counters = ("pod_ms", "cpu_reserved_core_ms", "cpu_used_core_ms",
                    "cpu_burst_core_ms", "memory_reserved_mib_ms", "memory_used_mib_ms",
                    "memory_burst_mib_ms", "disk_mib_ms")
        totals = ", ".join(f"SUM({column})" for column in counters)
        usage = rows(old, f"SELECT kind,resource_id,{totals} FROM usage_days GROUP BY kind,resource_id")
        assert usage, "fixture lacks committed usage"
        return {
            "snapshot_sha256": snapshot_hash,
            "immutable_tables": immutable,
            "old_apps_without_runtime_limit": [m["to"] for m in mappings if m.get("max_runtime", 0) is None],
            "legacy_cron_runs": len(old_history),
            "legacy_handler_runs": len(report["legacy_runs"]),
            "legacy_run_ids": [r[0] for r in rows(old, "SELECT id FROM run ORDER BY id")],
            "legacy_event_head": rows(old, "SELECT MAX(seq) FROM event")[0][0],
            "secret_versions": rows(old, "SELECT count(*) FROM secret_version")[0][0],
            "usage": [
                {"kind": kind, "resource": resource, "totals": dict(zip(counters, values))}
                for kind, resource, *values in usage
            ],
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    files = commands.add_parser("fingerprint")
    files.add_argument("paths", type=Path, nargs="+")
    review = commands.add_parser("resolutions")
    review.add_argument("report", type=Path)
    inventory = commands.add_parser("compare")
    inventory.add_argument("original", type=Path)
    inventory.add_argument("converted", type=Path)
    inventory.add_argument("report", type=Path)
    args = parser.parse_args()
    if args.action == "fingerprint":
        emit({path.name: fingerprint(path) for path in args.paths})
    elif args.action == "resolutions":
        emit(resolutions(json.loads(args.report.read_text())))
    else:
        emit(compare(args.original, args.converted, json.loads(args.report.read_text())))


if __name__ == "__main__":
    main()
