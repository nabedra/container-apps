"""Time backup and fresh restore against an audited, seeded control-plane dataset."""

import csv
import json
import os
import random
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from perf_cluster import Fleet, docker, summarize
from perf_workloads import wait_for


DB = "/var/lib/nca/state.db"
COUNTS = (
    "(SELECT count(*) FROM resource WHERE kind='app')",
    "(SELECT count(*) FROM resource WHERE kind='pod')",
    "(SELECT count(*) FROM revision)",
    "(SELECT coalesce(max(id), 0) FROM revision)",
    "(SELECT count(*) FROM secret)",
    "(SELECT count(*) FROM token)",
    "(SELECT count(*) FROM event)",
    "(SELECT coalesce(max(seq), 0) FROM event)",
)
SEED = 24
ARTIFACTS = Path(os.environ["PERF_ARTIFACTS"])


def count_sql(sqlite):
    line = sqlite("SELECT " + ", ".join(COUNTS)).strip()
    return tuple(map(int, line.split("|")))


def source_sql(fleet, machine, query):
    return fleet.exec(machine, "sqlite3", "-readonly", DB, query).stdout


def dataset(fleet):
    rng = random.Random(SEED)
    leader = fleet.driver.request("GET", "/v1/status")["leader"]
    members = fleet.members()
    owner = next(m for m, r in members.items() if r["id"] == leader)
    initial = count_sql(lambda q: source_sql(fleet, owner, q))
    assert initial[:2] == (0, 0)
    assert initial[2] <= 9
    blueprint = {"apps": [{"name": f"app-{a:03}", "pods": [{
        "name": f"pod-{p}", "image": "busybox:stable", "replicas": 0,
    } for p in range(4)]} for a in range(500)]}
    for revision in range(initial[2], 10):
        blueprint["apps"][0]["pods"][0]["env"] = {"FIXTURE_MARK": str(revision)}
        fleet.driver.request("PUT", "/v1/blueprint", blueprint)
    for index in range(200):
        fleet.driver.request("POST", "/v1/secrets", {"name": f"secret-{index}",
                                                    "value": rng.randbytes(64).hex()})
    for _ in range(50 - initial[5]):
        fleet.driver.request("POST", "/v1/tokens", {"scope": "read"})
    # Cordon/uncordon changes the machine without creating revisions or workload rows.
    # The committed cordon emits one event. Leave the machine active after seeding.
    fillers = [r["id"] for r in members.values() if r["voter"] and r["id"] != leader]
    query = "SELECT count(*) FROM event"
    events = int(source_sql(fleet, owner, query))
    while events < 20_000:
        for _ in range(min(200, 20_000 - events)):
            mid = rng.choice(fillers)
            for operation in ("cordon", "uncordon"):
                fleet.driver.request("POST", f"/v1/machines/{mid}:{operation}", {})
        current = int(source_sql(fleet, owner, query))
        assert current > events, "event population stopped advancing"
        events = current
        if events // 1000 != (events - 200) // 1000:
            print(f"PERF-024 data_build committed_events={events}", flush=True)
    counts = count_sql(lambda q: source_sql(fleet, owner, q))
    assert (*counts[:3], *counts[4:7]) == (500, 2000, 10, 200, 50, 20_000), counts
    assert fleet.driver.request("GET", "/v1/status")["leader"] == leader
    return counts, owner


def restore(fleet, run, archive, images, source, source_machine):
    name = f"{os.environ['LIVE_PREFIX']}-restore"
    volume = name + "-docker"
    network = f"{os.environ['LIVE_PREFIX']}-net"
    address = fleet.hosts["m1"].rsplit(".", 1)[0] + ".37"
    machine_image = f"{os.environ['LIVE_PREFIX']}-machine:1"
    mods = ["-v", "/lib/modules:/lib/modules:ro"] if Path("/lib/modules").is_dir() else []
    try:
        docker("run", "-d", "--name", name, "--hostname", "restore", "--privileged",
               "--cgroupns=private", "--cpus", "4", "--memory", "4g", "--network", network,
               "--ip", address, "--tmpfs", "/run", "--tmpfs", "/run/lock", "--tmpfs", "/tmp",
               "-v", f"{volume}:/var/lib/docker", *mods, machine_image)
        wait_for(lambda: docker("exec", name, "docker", "info", check=False).returncode == 0,
                 "fresh restore engine")
        # Entrypoint, image load, binary copy and daemon installation precede the timer.
        with images.open("rb") as cached:
            subprocess.run(["docker", "exec", "-i", name, "docker", "load"], stdin=cached,
                           stdout=subprocess.DEVNULL, check=True, timeout=120)
        docker("cp", os.environ["NCA_BIN"], f"{name}:/usr/local/bin/nca")
        docker("exec", name, "nca", "install")
        wait_for(lambda: docker("exec", name, "test", "-S", "/run/nca/nca.sock",
                               check=False).returncode == 0, "fresh nca socket")
        # /tmp is a runtime tmpfs. Stream directly into the container namespace.
        with archive.open("rb") as source_file:
            subprocess.run(["docker", "exec", "-i", name, "sh", "-ec",
                            "umask 077; cat >/tmp/restore.db"], stdin=source_file,
                           check=True, timeout=120)
        assert docker("exec", name, "test", "!", "-f", "/var/lib/nca/raft.db").returncode == 0
        started = time.monotonic()
        init = docker("exec", name, "nca", "--json", "init", "--name", "perf-restored",
                      "--advertise", address + ":7400", "--restore", "/tmp/restore.db")
        identity = json.loads(init.stdout)["machine"]
        ended = started + 30
        while True:
            wrote = docker("exec", name, "nca", "--json", "machine", "label", identity,
                           f"restored={run}", check=False)
            if wrote.returncode == 0:
                break
            assert time.monotonic() < ended, "restored cluster did not accept a write"
            time.sleep(.1)
        elapsed = time.monotonic() - started
        def restored_sql(sql):
            return docker("exec", name, "sqlite3", "-readonly", DB, sql).stdout
        restored = count_sql(restored_sql)
        assert restored[:5] == source[:5], (restored, source)
        # Restore enrolls the fresh machine and issues internal join and admin credentials.
        # Verify the original tokens and event rows separately from these added rows.
        tokens = "SELECT id,role,expires_at,uses_left FROM token ORDER BY id"
        source_tokens = set(source_sql(fleet, source_machine, tokens).splitlines())
        assert len(source_tokens) == 50 and source_tokens <= set(restored_sql(tokens).splitlines())
        history = f"SELECT seq,type,ts,data FROM event WHERE seq <= {source[-1]} ORDER BY seq"
        assert restored_sql(history) == source_sql(fleet, source_machine, history)
        return elapsed, restored
    finally:
        docker("rm", "-f", name, check=False)
        docker("volume", "rm", volume, check=False)


def main():
    ca, image_tar, *machines = sys.argv[1:]
    fleet = Fleet(ca, machines)
    try:
        wait_for(fleet.all_ready, "backup fleet Ready")
        def assigned_roles():
            roles = fleet.roles()
            return roles if list(roles.values()).count("standby") == min(2, len(machines) - 3) else None
        roles = wait_for(assigned_roles, "backup fleet role assignment")
        target = "m4" if len(machines) == 4 else next(m for m, role in roles.items() if role == "plain")
        counts, owner = dataset(fleet)
        state_bytes = int(fleet.exec(owner, "sh", "-ec",
                          "stat -c %s /var/lib/nca/state.db* | awk '{sum += $1} END{print sum}'").stdout)
        print(f"PERF-024 seed={SEED} nodes={len(machines)} target={target} role={roles[target]} "
              f"counts={counts} state_bytes={state_bytes}", flush=True)
        banks, restores = [], []
        with tempfile.TemporaryDirectory() as work, (ARTIFACTS / "perf024.csv").open("w") as file:
            writer = csv.writer(file)
            writer.writerow(("run", "role", "state_bytes", "archive_bytes", "backup_s",
                             "restore_s", "restored_tokens", "restored_events"))
            for run in range(6):
                remote = f"/tmp/perf-backup-{run}.db"
                started = time.monotonic()
                fleet.exec(target, "nca", "--json", "cluster", "backup", remote)
                backup_time = time.monotonic() - started
                archive_bytes = int(fleet.exec(target, "stat", "-c", "%s", remote).stdout)
                archive = Path(work) / "backup.db"
                with archive.open("wb") as file_bytes:
                    subprocess.run(["docker", "exec", fleet.container(target), "cat", remote],
                                   stdout=file_bytes, check=True, timeout=120)
                assert archive.stat().st_size == archive_bytes
                restore_time, after = restore(fleet, run, archive, Path(image_tar), counts, owner)
                archive.unlink()
                fleet.exec(target, "rm", "-f", remote)
                if run:
                    banks.append(backup_time)
                    restores.append(restore_time)
                    writer.writerow((run, roles[target], state_bytes, archive_bytes, backup_time,
                                     restore_time, after[5], after[6]))
                    file.flush()
                print(f"PERF-024 run={run} backup_s={backup_time:.6f} restore_s={restore_time:.6f} "
                      f"bytes={archive_bytes} restored_tokens={after[5]} restored_events={after[6]}",
                      flush=True)
        summarize("PERF-024", banks, phase="backup", diagnostic=True)
        summarize("PERF-024", restores, phase="restore", diagnostic=True)
    finally:
        fleet.driver.close()


if __name__ == "__main__":
    main()
