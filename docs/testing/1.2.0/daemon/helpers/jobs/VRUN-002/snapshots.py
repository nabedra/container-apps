#!/usr/bin/env python3
"""Use ephemeral read-only snapshots of a live cluster to replay cron decisions."""

import argparse
from pathlib import Path
import subprocess
import tempfile
import time
from uuid import uuid4

from attempts import create
from replay import clear
from v3_fixture import Http, VOTERS, emit, local, sdk, start_fixture


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("replay_binary", type=Path)
    args = parser.parse_args()
    start_fixture()
    token = f"schedule-{uuid4().hex[:8]}"
    cron = f"{token}-cron"
    interval = f"{token}-interval"
    missing = f"{token}-ineligible"
    with sdk() as cluster, tempfile.TemporaryDirectory(prefix="vrun002-snapshots-") as directory:
        try:
            for name, spec in ((cron, "* * * * *"), (interval, "1m")):
                # The positive schedule cases use ordinary capacity. Leave this
                # job queued if a real tick arrives during the snapshot copy.
                create(cluster, name, "exit 0", schedule=spec, overlap="allow",
                       requires={missing: "absent"}, stop_timeout="1s")
            snapshot_paths = []
            for machine in VOTERS:
                assert Http(machine).ok("GET", f"jobs/{cron}")["id"] == cron
                assert Http(machine).ok("GET", f"jobs/{interval}")["id"] == interval
                container_path = f"/tmp/{token}.db"
                try:
                    local(machine, "sqlite3", "-readonly", "/var/lib/nca/state.db", f".backup {container_path}")
                    path = Path(directory) / f"{machine}.db"
                    # The machine's /tmp mount is visible to an exec process.
                    path.write_bytes(local(machine, "cat", container_path).stdout)
                    snapshot_paths.append(path)
                finally:
                    local(machine, "rm", "-f", container_path)
            first = (int(time.time() // 60) + 2) * 60_000
            emit("offline replay settings", first_instant_ms=first, source_voters=VOTERS, cron=cron,
                 interval=interval, first_seed=614801, last_seed=614850, duplicate_deliveries=2)
            subprocess.run([args.replay_binary, *snapshot_paths, cron, interval, str(first)], check=True)
        finally:
            declared = {job.id for job in cluster.jobs.list()}
            for name in (cron, interval):
                if name in declared:
                    cluster.jobs.pause(name)
                    clear(cluster, name)


if __name__ == "__main__":
    main()
