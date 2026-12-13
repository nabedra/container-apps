"""Offline upgrade of a complete set of stopped 1.1 machine directories.

Run against fenced, unmounted data directories on Linux. Without --output this
only reads the input. All conversion, including preflight, uses private copies.
No process is started and no operation contacts a provider.
"""
import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import time


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


@contextlib.contextmanager
def database(path, *, writable=False):
    require(path.is_file() and not path.is_symlink(), f"missing regular database {path}")
    if not writable:
        for ext in ("-wal", "-journal"):
            journal = Path(str(path) + ext)
            require(not journal.exists() or not journal.stat().st_size,
                    f"checkpoint {path.name} with 1.1 before copying")
    uri = path.as_uri() + ("?mode=rw" if writable else "?mode=ro&immutable=1")
    with contextlib.closing(sqlite3.connect(uri, uri=True)) as db:
        require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], f"damaged {path.name}")
        with db:
            yield db
        if writable:
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def manifest(root):
    entries = {}
    for path in sorted(root.rglob("*")):
        name = str(path.relative_to(root))
        info = path.lstat()
        if path.is_symlink():
            require(name.startswith("volumes/"), f"unexpected symlink {name}")
            value = os.readlink(path)
        elif stat.S_ISREG(info.st_mode):
            value = digest(path)
        else:
            require(path.is_dir() and not path.is_mount(), f"unmount or remove special entry {name}")
            value = None
        entries[name] = (info.st_uid, info.st_gid, info.st_mode, value)
    return entries


def inventory(root):
    with database(root / "local.db") as db:
        keys = dict(db.execute("SELECT key,value FROM identity WHERE key IN "
                               "('cluster_id','data_format','machine_id')"))
        require(keys.get("data_format") == b"2", "source must be an enrolled 1.1 machine")
        for table in ("pending_report", "pending_pod_restart", "pending_route_ready", "pending_volume_receipt"):
            require(not db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone(), f"unflushed {table}")
    node = {"cluster": keys["cluster_id"].decode(), "machine": keys["machine_id"].decode()}
    with database(root / "raft.db") as db:
        meta = {k: json.loads(v) for k, v in db.execute(
            "SELECT key,value FROM meta WHERE key IN ('sm_applied','sm_membership','committed')")}
        head = meta.get("sm_applied")
        if not head:
            require(not db.execute("SELECT 1 FROM log LIMIT 1").fetchone()
                    and not db.execute("SELECT 1 FROM meta WHERE key IN ('snapshot','purged','vote')").fetchone()
                    and not any(meta.values()), "unverified Raft recovery history")
            with database(root / "state.db") as state:
                require(state.execute("SELECT value FROM state_meta WHERE key='state_format'").fetchone() == (2,)
                        and not state.execute("SELECT 1 FROM machine LIMIT 1").fetchone()
                        and not state.execute("SELECT 1 FROM applied WHERE log_idx<>0").fetchone(),
                        "nonempty replica without committed membership")
            return node
        require(head and head == meta.get("committed") and meta.get("sm_membership"),
                "missing committed membership or unapplied Raft entries")
        last = db.execute("SELECT MAX(idx) FROM log").fetchone()[0]
        require(last is None or last <= head["index"], "uncommitted log tail")
        node["boundary"] = meta
    with database(root / "state.db") as db:
        require(db.execute("SELECT value FROM state_meta WHERE key='state_format'").fetchone() == (2,),
                "incompatible state format")
        node["members"] = sorted(row[0] for row in db.execute("SELECT id FROM machine"))
        node["controllers"] = sorted(row[0] for row in db.execute(
            "SELECT machine FROM machine_identity WHERE control_plane=1"))
        applied = db.execute("SELECT log_idx FROM applied WHERE id=1").fetchone()[0]
        require(applied <= head["index"], "state ahead of Raft")
        node["applied"] = applied
    return node


def install_snapshot(root, boundary):
    state = root / "state.db"
    with database(state) as db:
        require(db.execute("SELECT value FROM state_meta WHERE key='state_format'").fetchone() == (3,),
                "missing converted state")
        require(not db.execute("PRAGMA foreign_key_check").fetchone(), "dangling state reference")
    # Compact only the staged copy. No v2 command can replay behind this boundary.
    snapshot = root / "snapshot.db"
    for suffix in ("-journal", "-wal", "-shm"):
        Path(str(snapshot) + suffix).unlink(missing_ok=True)
    shutil.copyfile(state, snapshot)
    require(digest(state) == digest(snapshot), "snapshot mismatch")
    with database(root / "raft.db", writable=True) as db:
        db.execute("DELETE FROM log")
        for key, value in {
            "purged": boundary["sm_applied"],
            "snapshot": {"last_log_id": boundary["sm_applied"],
                         "last_membership": boundary["sm_membership"]},
        }.items():
            db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)",
                       (key, json.dumps(value, separators=(",", ":")).encode()))


def convert(args):
    roots = [p.resolve(strict=True) for p in args.source]
    nodes = [inventory(p) for p in roots]
    members = sorted(node["machine"] for node in nodes)
    require(len(set(members)) == len(nodes), "duplicate machine")
    require(len(set(n["cluster"] for n in nodes)) == 1, "different clusters")
    controllers = [n for n in nodes if "boundary" in n]
    require(controllers and all(n["members"] == members for n in controllers), "incomplete machine inventory")
    require(all(set(n["controllers"]) <= {c["machine"] for c in controllers} for n in controllers),
            "missing controller replica")
    for field in ("boundary", "applied", "controllers"):
        require(all(n[field] == controllers[0][field] for n in controllers), "controllers have not converged")
    output = args.output.resolve() if args.output else None
    if output:
        require(args.fenced, "confirm old writers, workloads and responders are stopped using --fenced")
        require(not output.exists() and not output.is_symlink(), "destination must be new")
        require(not any(output.is_relative_to(r) for r in roots), "destination under source")
    at = int(time.time() * 1000)
    reports = []
    with tempfile.TemporaryDirectory(prefix=".nca-stage-", dir=output.parent if output else None) as tmp:
        stage = Path(tmp)
        require(not any(stage.is_relative_to(r) for r in roots), "staging directory under source")
        for source, node in zip(roots, nodes):
            target = stage / node["machine"]
            require(len(target.name) == 16 and all(c in "0123456789abcdef" for c in node["machine"]),
                    "invalid machine id")
            if output:
                before = manifest(source)
                # cp -a preserves hard links, owners, extended attributes and sparse volume data.
                subprocess.run(["cp", "-a", "--", str(source), str(target)], check=True)
                require(before == manifest(target) == manifest(source), "copy mismatch or source changed")
            else:
                target.mkdir(mode=0o700)
            if "boundary" in node:
                if not output:
                    shutil.copyfile(source / "state.db", target / "state.db")
                cmd = [args.nca, "--json", "convert-state", "--copy", str(target / "state.db"),
                       "--at-ms", str(at)]
                if args.resolutions:
                    cmd.extend(["--resolutions", str(args.resolutions)])
                result = subprocess.run(cmd, check=True, stdout=subprocess.PIPE)
                report = json.loads(result.stdout)
                reports.append(report)
                if output and not report["blockers"]:
                    install_snapshot(target, node["boundary"])
            if output:
                if "boundary" not in node:
                    with database(target / "state.db", writable=True) as db:
                        db.execute("UPDATE state_meta SET value=3 WHERE key='state_format'")
                with database(target / "local.db", writable=True) as db:
                    for table in ("view_endpoint", "view", "worker_secret_cache"):
                        db.execute(f"DELETE FROM {table}")
                    db.execute("UPDATE identity SET value=? WHERE key='data_format'", (b"3",))
        require(all(r == reports[0] for r in reports), "conversion reports disagree")
        originals = {node["machine"]: root for node, root in zip(nodes, roots)}
        for disk in reports[0].get("local_disks", []):
            root = originals[disk["machine"]]
            parts = (disk["app"], disk["name"], "main", str(disk["slot"]))
            directory = root / "volumes"
            for part in parts:
                require(part and "/" not in part and part not in (".", ".."), "invalid disk binding")
                directory /= part
                require(directory.is_dir() and not directory.is_symlink(), "missing original local disk")
            digest_map = manifest(directory)
            if output:
                require(manifest(stage / disk["machine"] / directory.relative_to(root)) == digest_map,
                        "local volume checksum mismatch")
            disk["tree_sha256"] = hashlib.sha256(json.dumps(digest_map, sort_keys=True).encode()).hexdigest()
        result = {"cluster": nodes[0]["cluster"], "machines": members, "at_ms": at,
                  "raft_boundary": controllers[0]["boundary"]["sm_applied"], **reports[0]}
        print(json.dumps(result, indent=2, sort_keys=True))
        if result["blockers"]:
            return 1
        if output:
            (stage / "conversion.json").write_text(json.dumps(result, indent=2) + "\n")
            require(not output.exists(), "destination created during staging")
            stage.rename(output)
    return 0


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", action="append", required=True, type=Path)
    parser.add_argument("--nca", default="nca")
    parser.add_argument("--resolutions", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--fenced", action="store_true")
    try:
        raise SystemExit(convert(parser.parse_args()))
    except (ValueError, KeyError, OSError, sqlite3.Error, subprocess.CalledProcessError) as error:
        raise SystemExit(f"upgrade stopped: {error}") from None
