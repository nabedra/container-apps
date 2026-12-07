#!/usr/bin/env python3
"""Probe a disposable, enrolled NCA fleet through ordinary administration APIs."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import http.client
import json
from pathlib import Path
import subprocess
from threading import Event
import time

from concurrency_live import Fixture, emit, percentile99


def pairs(f):
    """Run 300 write/read pairs on each same HTTPS endpoint."""
    app = f.name
    names = {node: f"{app}-{node}" for node in range(1, 4)}

    def worker(node):
        samples = []
        name = names[node]
        path = f"/v1/apps/{name}"
        f.request(node, "POST", "/v1/apps", {"name": name}).require(200)
        for number in range(300):
            marker = f"node-{node}-pair-{number}"
            result = f.request(node, "PUT", path, {"name": name, "env": {"FIXTURE_MARKER": marker}})
            result.require(200)
            route = path if number % 2 == 0 else "/v1/apps?limit=1000"
            read = f.request(node, "GET", route)
            report = read.require(200)
            row = report if number % 2 == 0 else next(
                (r for r in report["items"] if r["spec"]["name"] == name), None
            )
            observed = row["spec"]["env"].get("FIXTURE_MARKER") if row else None
            emit(node=node, pair=number, route=route, expected=marker, observed=observed,
                 write_ms=result.elapsed_ms, read_ms=read.elapsed_ms)
            assert observed == marker, (node, number, route, marker, observed)
            samples.append(result.elapsed_ms + read.elapsed_ms)
        return samples

    try:
        with ThreadPoolExecutor(max_workers=3) as pool:
            trails = list(pool.map(worker, (1, 2, 3)))
        emit(result="observed", pairs=sum(map(len, trails)),
             empirical_p99_pair_ms=[percentile99(trail) for trail in trails])
    finally:
        for name in names.values():
            f.request(1, "DELETE", f"/v1/apps/{name}").require(200, 204, 404)


def replicas(f):
    """Compare replicated state using one read transaction per voter."""
    sql = "BEGIN; SELECT name FROM sqlite_schema WHERE type='table' ORDER BY name; COMMIT;"
    table_listing = f.cli(1, "sqlite3", "-readonly", "/var/lib/nca/state.db", sql).splitlines()
    assert "applied" in table_listing, table_listing

    def fingerprint(node):
        # .dump runs in one read transaction. Only its hash is emitted.
        args = ["docker", "exec", f"{f.prefix}-m{node}", "sqlite3", "-readonly", "/var/lib/nca/state.db", ".dump"]
        rows = subprocess.run(args, timeout=15, check=True, capture_output=True).stdout.splitlines()
        entry = next((row for row in rows if row.startswith(b"INSERT INTO applied VALUES(1,")), None)
        assert entry is not None, "replica did not expose a last-applied entry in the snapshot"
        # The dump stores the same content in a potentially different insertion order.
        digest = hashlib.sha256(b"\n".join(sorted(rows))).hexdigest()
        return {"node": node, "position_sha256": hashlib.sha256(entry).hexdigest(), "state_sha256": digest}

    with ThreadPoolExecutor(max_workers=3) as pool:
        for poll in range(20):
            rows = list(pool.map(fingerprint, (1, 2, 3)))
            if len({r["position_sha256"] for r in rows}) == 1:
                emit(result="observed", poll=poll, snapshots=rows, tables=len(table_listing))
                assert len({r["state_sha256"] for r in rows}) == 1, rows
                return
            time.sleep(0.3)
    raise RuntimeError("no coherent equal-position snapshot reached")


def root(f):
    """Record all three endpoint identities without changing cluster state."""
    rows = [f.request(node, "GET", "/v1/status").require(200) for node in (1, 2, 3)]
    assert len({entry["id"] for entry in rows}) == 1
    emit(result="observed", status=rows)


def leader_pauses(f, count=10, discovery_s=3.8):
    """Pause just the systemd daemon and restore it after each election."""
    machine_by_id = {
        row["id"]: f.hosts.index(row["info"]["advertise"].rsplit(":", 1)[0]) + 1
        for row in f.request(1, "GET", "/v1/machines").require(200)["items"]
    }

    def leader(node):
        try:
            response = f.request(node, "GET", "/v1/status", timeout=0.09)
            return response.body.get("leader") if response.status == 200 else None
        except (OSError, EOFError):
            return None

    with ThreadPoolExecutor(max_workers=3) as pool:
        for number in range(count):
            old = f.request(1, "GET", "/v1/status").require(200)["leader"]
            node = machine_by_id[old]
            pid = f.cli(node, "systemctl", "show", "nca", "--property=MainPID", "--value")
            assert pid.isdecimal() and int(pid) > 1, pid
            f.cli(node, "kill", "-STOP", pid)
            frozen = time.monotonic()
            discovered = None
            history = []
            try:
                while time.monotonic() - frozen < discovery_s:
                    cycle = time.monotonic()
                    visible = list(pool.map(leader, (1, 2, 3)))
                    history.append([round(cycle - frozen, 3), visible])
                    successors = [seen for seen in visible if seen is not None and seen != old]
                    if successors and discovered is None:
                        discovered = (successors[0], cycle)
                    if discovered and cycle - frozen > 2.05:
                        break
                    time.sleep(max(0, 0.1 - (time.monotonic() - cycle)))
            finally:
                f.cli(node, "kill", "-CONT", pid)
            assert discovered is not None, (number, old, history)
            successor, elected = discovered
            while time.monotonic() < elected + 4:
                cycle = time.monotonic()
                visible = list(pool.map(leader, (1, 2, 3)))
                history.append([round(cycle - frozen, 3), visible])
                if visible == [successor] * 3:
                    break
                time.sleep(max(0, 0.1 - (time.monotonic() - cycle)))
            emit(pause=number, former=old, successor=successor, votes=history,
                 convergence_ms=(time.monotonic() - elected) * 1000)
            assert visible == [successor] * 3, (number, visible, successor)
    emit(result="pauses_observed", pauses=count)


def linear_history(f):
    """Audit the histories of 200 blueprint writes across three local leader pauses."""
    app = f.name

    def writer(index):
        results = []
        for number in range(25):
            marker = f"writer-{index}-{number}"
            node = 1 + (index + number) % 3
            start = time.monotonic_ns()
            try:
                reply = f.request(node, "PUT", "/v1/blueprint",
                                  {"apps": [{"name": app, "env": {"FIXTURE_MARKER": marker}}]},
                                  timeout=6)
                response = reply.body
                result = "success" if reply.status == 200 else response.get("error", {}).get("code", "missing")
                revision = response.get("revision")
            except (OSError, EOFError, http.client.HTTPException):
                result, revision = "transport_unknown", None
            end = time.monotonic_ns()
            results.append({"marker": marker, "node": node, "start_ns": start, "end_ns": end,
                            "result": result, "revision": revision})
            time.sleep(0.25)
        return results

    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            tasks = [pool.submit(writer, index) for index in range(8)]
            time.sleep(0.3)
            leader_pauses(f, 3, discovery_s=10)
            writes = [item for task in tasks for item in task.result()]
        histories = [f.request(node, "GET", "/v1/blueprint/history?limit=1000").require(200)["items"]
                     for node in range(1, 4)]
        assert histories[0] == histories[1] == histories[2], [len(rows) for rows in histories]
        revisions = {}
        for row in histories[0]:
            content = next((resource for resource in row["blueprint"]["apps"] if resource["name"] == app), None)
            if content:
                marker = content["env"]["FIXTURE_MARKER"]
                revisions.setdefault(marker, []).append(row["revision"])
        for write in writes:
            indexes = revisions.get(write["marker"], [])
            if write["result"] == "success":
                assert indexes == [write["revision"]], (write, indexes)
            elif write["result"] == "unavailable":
                assert not indexes, (write, indexes)
            else:
                assert len(indexes) <= 1, (write, indexes)
            emit(**write, committed_revisions=indexes)
        for first in writes:
            earlier = revisions.get(first["marker"], [])
            if first["result"] != "success" or not earlier:
                continue
            for second in writes:
                later = revisions.get(second["marker"], [])
                if later and first["end_ns"] < second["start_ns"]:
                    assert earlier[0] < later[0], (first, second)
        emit(result="observed", requests=len(writes), committed=len(revisions), leaders_changed=3)
    finally:
        f.request(1, "DELETE", f"/v1/apps/{app}").require(200, 204, 404)


def backup_traffic(f):
    """Observe the elected leader during a bounded source backup and large applies."""
    app = f.name
    leader = f.request(1, "GET", "/v1/status").require(200)["leader"]
    assert leader is not None
    finished = Event()
    deadline = time.monotonic() + 120

    def monitor():
        snapshots = []
        with ThreadPoolExecutor(max_workers=3) as pool:
            while time.monotonic() < deadline and not finished.is_set():
                rows = list(pool.map(lambda node: f.request(node, "GET", "/v1/status", timeout=1.5), (1, 2, 3)))
                leaders = [reply.body.get("leader") for reply in rows]
                snapshots.append(leaders)
                time.sleep(0.25)
        return snapshots

    def backups():
        reports = []
        while time.monotonic() < deadline and not finished.is_set():
            conn = http.client.HTTPSConnection(f.hosts[1], 7400, timeout=7, context=f.tls)
            started = time.monotonic_ns()
            try:
                conn.request("GET", "/v1/backup", headers={"Authorization": f"Bearer {f.bearer}"})
                response = conn.getresponse()
                copied = 0
                while buf := response.read(64 * 1024):
                    copied += len(buf)
                reports.append({"status": response.status, "bytes": copied,
                                "start_ns": started, "end_ns": time.monotonic_ns()})
            finally:
                conn.close()
            time.sleep(0.05)
        return reports

    def writer(index):
        events = []
        for number in range(index, 500, 4):
            if time.monotonic() >= deadline:
                break
            env = {f"K{item:03}": "x" * 2048 for item in range(127)}
            env["LAST"] = f"{number:03}"
            collection = {"apps": [{"name": app, "env": env}]}
            env["LAST"] += "x" * (256 * 1024 - len(json.dumps(collection).encode()))
            assert len(json.dumps(collection).encode()) == 256 * 1024
            begun = time.monotonic_ns()
            response = f.request(1 + index % 3, "PUT", "/v1/blueprint", collection, timeout=8)
            events.append({"operation": number, "status": response.status,
                           "start_ns": begun, "end_ns": time.monotonic_ns()})
        return events

    try:
        with ThreadPoolExecutor(max_workers=6) as pool:
            timeline = pool.submit(monitor)
            copies = pool.submit(backups)
            try:
                writes = [row for rows in pool.map(writer, range(4)) for row in rows]
            finally:
                finished.set()
            copies, timeline = copies.result(), timeline.result()
        emit(result="observed", leader=leader, other_leaders=sorted(
            {name for group in timeline for name in group if name and name != leader}),
            leader_polls=len(timeline), completed_writes=len(writes),
            accepted_writes=sum(write["status"] == 200 for write in writes), backups=copies)
    finally:
        f.request(1, "DELETE", f"/v1/apps/{app}").require(200, 204, 404)


CASES = {"COO-003": leader_pauses, "COO-004": linear_history, "COO-005": pairs,
         "COO-007": replicas, "COO-010": backup_traffic, "health": root}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("row", choices=CASES)
    parser.add_argument("--prefix", required=True)
    parser.add_argument("--hosts", nargs=3, required=True)
    parser.add_argument("--ca", type=Path, required=True)
    parser.add_argument("--admin-file", type=Path, required=True)
    args = parser.parse_args()
    args.image = args.alt_image = None
    f = Fixture(args)
    started = time.monotonic()
    emit(row=args.row, prefix=f.prefix)
    try:
        CASES[args.row](f)
    finally:
        emit(total_elapsed_s=time.monotonic() - started)


if __name__ == "__main__":
    main()
