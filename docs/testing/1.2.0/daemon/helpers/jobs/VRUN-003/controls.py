#!/usr/bin/env python3
"""Reproduce the two state transitions on disposable copies of voter state."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import time

from nabedra_container_apps import Job

from attempts import poll, selector
from live import app, committed_job_runs, delete_apps, deploy, details, job, prefix
from replay import clear
from v3_fixture import Http, IMAGE, VOTERS, emit, local, sdk, start_fixture


def snapshots(directory, label):
    def copy(machine):
        source = f"/tmp/{directory.name}-{label}.db"
        target = directory / f"{machine}-{label}.db"
        try:
            local(machine, "sqlite3", "-readonly", "/var/lib/nca/state.db", f".backup {source}")
            target.write_bytes(local(machine, "cat", source).stdout)
            return machine, target
        finally:
            local(machine, "rm", "-f", source)

    with ThreadPoolExecutor(max_workers=3) as pool:
        return dict(pool.map(copy, VOTERS))


def select(database, sql, *parameters):
    with sqlite3.connect(database) as db:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute(sql, parameters)]


def apply(exe, scenario, database, run_id, job_id, at, machine):
    subprocess.run([exe, scenario, database, run_id, job_id, str(at), str(machine)], check=True)


def dispatch(exe, directory, source, a, pending):
    at = round(time.time() * 1000)
    for machine, path in snapshots(directory, "dispatch").items():
        apply(exe, "dispatch", path, pending["id"], a, at, 3)
        logical = select(path, "SELECT id,event_seq,dispatched FROM run_trigger WHERE job=?", a)
        attempts = select(path, "SELECT attempt,state FROM job_run WHERE id=?", pending["id"])
        assert logical == [{"id": pending["id"], "event_seq": pending["event_seq"], "dispatched": 1}]
        assert attempts == [{"attempt": 1, "state": "pending"}]
        emit("duplicate dispatch across terms", voter=machine, producer=source, run=logical[0],
             attempts=attempts, committed_term=999, replay_term=1000, duplicate_commands=2)


def terminal_event(database, run):
    event, = select(database, "SELECT seq,data FROM event WHERE type='run.succeeded' AND "
                    "json_extract(data,'$.run_id')=?", run)
    return event


def insert_prior_dispatch(database, completed, original, alternate=None):
    """Seed the previously admitted run while the producer transition is still replayable."""
    with sqlite3.connect(database) as db:
        db.execute("ATTACH DATABASE ? AS completed", (str(completed),))
        for table in ("run", "cron_run", "run_trigger"):
            columns = [field[1] for field in db.execute(f"PRAGMA table_info({table})")]
            if alternate is None:
                db.execute(f"INSERT INTO {table} SELECT * FROM completed.{table} WHERE id=?", (original,))
            else:
                remaining = ",".join(column for column in columns if column != "id")
                db.execute(f"INSERT INTO {table}(id,{remaining}) SELECT ?,{remaining} FROM completed.{table} WHERE id=?",
                           (alternate, original))


def completion_controls(exe, directory, a, b, d, run, owner):
    at = round(time.time() * 1000)
    for machine, before in snapshots(directory, "complete").items():
        ordinary, without_lineage, duplicate, wrong_identity = [
            Path(shutil.copyfile(before, directory / f"{machine}-{mode}.db"))
            for mode in ("original", "without-lineage", "duplicate-event", "attempt-identity")
        ]
        with sqlite3.connect(without_lineage) as db:
            db.execute("UPDATE run_trigger SET ancestry='[]' WHERE id=?", (run,))
        apply(exe, "complete", ordinary, run, b, at, owner)
        apply(exe, "complete", without_lineage, run, b, at, owner)
        event = terminal_event(ordinary, run)
        assert terminal_event(without_lineage, run) == event
        revisits = select(without_lineage, "SELECT id,ancestry FROM run_trigger WHERE job=? AND event_seq=?",
                          a, event["seq"])
        assert len(revisits) == 1
        assert not select(ordinary, "SELECT id FROM run_trigger WHERE job=? AND event_seq=?", a, event["seq"])
        emit("lineage disabled control", voter=machine, event=event, original_revisits=0, control_revisits=revisits)

        edge, = select(ordinary, "SELECT id FROM run_trigger WHERE job=? AND event_seq=?", d, event["seq"])
        insert_prior_dispatch(duplicate, ordinary, edge["id"])
        insert_prior_dispatch(wrong_identity, ordinary, edge["id"], f"{edge['id']}-attempt-2")
        apply(exe, "complete", duplicate, run, b, at, owner)
        apply(exe, "complete-attempt-identity", wrong_identity, run, b, at, owner)
        assert terminal_event(duplicate, run) == terminal_event(wrong_identity, run) == event
        valid = select(duplicate, "SELECT id FROM run_trigger WHERE job=? AND event_seq=?", d, event["seq"])
        invalid = select(wrong_identity, "SELECT id FROM run_trigger WHERE job=? AND event_seq=? ORDER BY id",
                         d, event["seq"])
        assert valid == [edge]
        assert invalid == [edge, {"id": f"{edge['id']}-attempt-2"}]
        emit("attempt identity control", voter=machine, event=event, ordinary=valid, control=invalid)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("replay", type=Path)
    args = parser.parse_args()
    start_fixture()
    namespace = prefix()
    source, a, b, d = [f"{namespace}-{part}" for part in ("source", "a", "b", "observer")]
    http = Http("m2")
    with tempfile.TemporaryDirectory(prefix="vrun003-snapshots-") as temporary, sdk() as cluster:
        directory = Path(temporary)
        try:
            deploy(http, "job", [
                job(a, ["app.created", "run.succeeded"], requires={namespace: "yes"}),
                Job(b, on=["run.started"], image=IMAGE, command=["sleep", "25"],
                    reserved_cpu=0.1, reserved_memory="64Mi", stop_timeout="1s"),
                job(d, ["run.succeeded"], requires={f"{namespace}-never": "yes"}),
            ])
            deploy(http, "app", [app(source, scale=0)])
            pending, = poll(lambda: committed_job_runs("m2", a))
            for machine in VOTERS:
                poll(lambda: committed_job_runs(machine, a))
            dispatch(args.replay, directory, source, a, pending)
            selector(namespace, "yes")

            def running():
                for child in committed_job_runs("m2", b):
                    run, = details(http, [child["id"]])
                    if run["state"] == "running":
                        return run

            live = poll(running, seconds=45)
            assert json.loads(committed_job_runs("m2", b)[0]["ancestry"]) == sorted([a, b])
            owner = int(live["attempts"][0]["machine_id"])
            completion_controls(args.replay, directory, a, b, d, live["id"], owner)
        finally:
            for item in (a, b, d):
                clear(cluster, item)
            delete_apps(http, [source])
            selector(namespace, None)


if __name__ == "__main__":
    main()
