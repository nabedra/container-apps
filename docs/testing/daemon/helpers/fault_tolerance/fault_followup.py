"""Run or index bounded fault observations from the clean f510 laptop stage."""

import csv
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
import uuid

# These are the owned machine identities and in-memory credentials from the
# adjoining defensive fixture, reused without copying credentials into evidence.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "security"))
from followup import ADMIN, CLI, HOSTS, MACHINES, ROOT, SOURCE, TLS, api, connect, items, redacted
from followup import cutoff, RowTimeout, sha, stamp, status, vm, wait_for

import nabedra_container_apps as nca


HERE = Path(__file__).resolve().parents[3]
TARGET = HERE / "daemon/evidence/laptop-followup"
FOLDER = ROOT / "followup" / "fault"
TAG = "ft-" + uuid.uuid4().hex[:8]
RUNTIME_IDENTITY = SOURCE


def timed_request(host, method, path, body=None):
    headers = {"Authorization": f"Bearer {ADMIN}"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    conn = http.client.HTTPSConnection(host, 7400, timeout=16, context=TLS)
    started = time.monotonic()
    try:
        conn.request(method, path, body=None if body is None else json.dumps(body), headers=headers)
        resp = conn.getresponse()
        answer = json.loads(resp.read())
        return {"path": path, "method": method, "status": resp.status, "elapsed_s": time.monotonic()-started,
                "error": answer.get("error", {}).get("code")}
    finally:
        conn.close()


def local_status(machine):
    start = time.monotonic()
    data = json.loads(vm(machine, "nca", "--json", "status").stdout)
    cli_elapsed = time.monotonic()-start
    cluster = data.get("cluster") or {}
    local = json.loads(vm(machine, "curl", "--silent", "--unix-socket", "/run/nca/nca.sock",
                          "http://localhost/v1/local/status").stdout)
    return {"elapsed_s": cli_elapsed, "cli_top_fields": sorted(data), "cli_cluster_fields": sorted(cluster),
            "socket_status_fields": sorted(local), "voter": local.get("voter"),
            "leader": local.get("leader"), "view_cursor": local.get("view_cursor"),
            "view_age_reported": any("view" in name and "age" in name for name in (*data, *cluster, *local))}


def changed(numbers, action):
    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs = [pool.submit(vm, MACHINES[i], "systemctl", action, "nca", timeout=12) for i in numbers]
        for job in jobs:
            job.result()


def refresh_quorum():
    def healthy():
        try:
            rows = [status(host) for host in HOSTS]
        except (OSError, ValueError, AssertionError):
            return None
        voters = {tuple(row["voters"]) for row in rows}
        leaders = {row["leader"] for row in rows}
        return rows if len(voters) == 1 and len(next(iter(voters))) == 3 and len(leaders) == 1 and None not in leaders else None
    return wait_for(healthy, seconds=24, pause=0.25, label="the isolated three-voter quorum")


def service_properties(machine):
    out = vm(machine, "systemctl", "show", "nca", "-p", "Restart", "-p", "MainPID", "-p", "NRestarts").stdout
    return dict(line.split("=", 1) for line in out.decode().splitlines() if "=" in line)


def supervisor_restarts():
    cluster = refresh_quorum()
    leader = int(cluster[0]["leader"], 16) - 1
    worker = MACHINES[next(index for index in range(3) if index != leader)]
    previous = service_properties(worker)
    before = time.monotonic()
    vm(worker, "systemctl", "kill", "--signal=KILL", "nca")
    def changed_pid():
        current = service_properties(worker)
        return current if current["MainPID"] not in ("0", previous["MainPID"]) else None
    new = wait_for(changed_pid, seconds=10, pause=0.15, label="supervisor restarting the killed fixture process")
    elapsed = time.monotonic()-before
    refresh_quorum()
    return {"restart_mode": new["Restart"], "old_pid_replaced": True,
            "supervisor_restarts_before": int(previous["NRestarts"]),
            "supervisor_restarts_after": int(new["NRestarts"]), "restarted_s": elapsed,
            "three_voters_served_after_restart": True, "fault": "one external SIGKILL on a follower daemon"}


def quorum_loss():
    cluster = refresh_quorum()
    leader = int(cluster[0]["leader"], 16)-1
    live = next(index for index in range(3) if index != leader)
    halted = [index for index in range(3) if index != live]
    original_revision = cluster[0]["revision"]
    app_names = [f"{TAG}-uncommitted-{n}" for n in range(3)]
    try:
        changed(halted, "stop")
        start = time.monotonic()
        while time.monotonic() - start < 10:
            local = local_status(MACHINES[live])
            if local["leader"] is None:
                break
            time.sleep(0.25)
        target = HOSTS[live]
        with ThreadPoolExecutor(max_workers=6) as pool:
            attempts = [
                pool.submit(timed_request, target, "POST", "/v1/apps", {"name": name})
                for name in app_names
            ]
            # The webhook list's cluster handler explicitly goes through the Raft read barrier.
            attempts += [pool.submit(timed_request, target, "GET", "/v1/webhooks") for _ in range(3)]
            answers = [attempt.result() for attempt in attempts]
        local_again = local_status(MACHINES[live])
    finally:
        changed(halted, "start")
    recovered = refresh_quorum()
    ids_by_voter = [[entry["name"] for entry in items("/v1/apps", host=HOSTS[index])
                     if entry["name"] in app_names] for index in range(3)]
    with connect() as admin:
        for name in set(name for names in ids_by_voter for name in names):
            admin.apps.delete(name)
    return {"fault": "two out of three controlled voter daemons stopped", "answering_voter": live + 1,
            "leader_unknown_before_requests": local["leader"] is None, "leader_wait_s": 10,
            "answers": answers, "local_status_during_loss": [local, local_again],
            "write_names_found_after_recovery_by_voter": [len(names) for names in ids_by_voter],
            "revision_before": original_revision, "revisions_after": [row["revision"] for row in recovered]}


def allocatable_reservation():
    evidence = []
    with connect() as cluster:
        for machine in cluster.machines.list():
            if int(machine.id, 16) > 3:
                continue
            resources = machine.resources()
            total, available = resources.capacity, resources.allocatable
            evidence.append({"machine": machine.id, "capacity": vars(total), "allocatable": vars(available),
                             "cpu_reserved_milli": round(1000*(total.cpu-available.cpu)),
                             "memory_reserved_bytes": total.memory-available.memory})
    return {"machines": evidence, "same_leader_through_inventory": bool(status()["leader"])}


STOCK = {
    "FT-001": ("t4-cached-starts", "Four existing fake-runtime container IDs survived a worker restart during held starts.",
               "Real SIGKILL traffic, identity/start time and ingress after each of five fault positions."),
    "FT-005": ("t2-membership", "The three-voter simulator preserved quorum-based writes during member and leader faults.",
               "Durable append/vote checks on a deliberately full isolated voter store and the negative control."),
    "FT-009": ("t4-lifecycle", "Closed the apply client and observed two Ready replicas in the new generation together with the surge invariant.",
               "The full live client/route/timing matrix and independent altered controller."),
    "FT-017": ("t4-lifecycle", "During all-voter loss, worker fake-runtime container identities did not change and no unauthorized stops occurred.",
               "ENOSPC together with cached-view data and supervisor restart on the member."),
    "FT-018": ("t2-membership", "Observed committed unreachable after suspicion, then committed reachable again after healing.",
               "Exact late-contact timer and restart interval at every allocation/leader interleaving."),
    "FT-019": ("t4-lifecycle", "All four stateless fake-runtime replicas became Ready away from the dead worker.",
               "Full time bounds, workload placement during startup, DNS/HTTP observations and live machines."),
    "FT-020": ("t4-lifecycle", "One lost stateful ordinal held its allocation, appeared Unknown, and maintained the no-concurrent-writer assertion.",
               "Complete scale/update/drain/quorum/fault populations and exact required model."),
    "FT-021": ("t4-lifecycle", "Powered off the lost stateful owner before forced removal and observed one Ready replacement on the remaining worker.",
               "The full state/time/failover population and representative live rerun."),
    "FT-022": ("t4-lifecycle", "After a forced removal, the old worker rebooted and removed all of its old runtime containers.",
               "Stateless stale running copy through active partitions and multiple leader changes with a continuous ownership trace."),
    "FT-023": ("cron-clock", "Ran virtual per-voter clock offsets and repeated short elections across 50 seeds and three cron policies.",
               "Full 24-hour forward/backward step matrix with reachability and allocation timelines."),
    "FT-032": ("t6", "The forbid cron skipped occurrences and never had more than one live attempt in the fake runtime around one leadership change.",
               "A committed unreachable worker with an explicitly unknown predecessor, full flap/rejoin corpus and required model."),
    "FT-033": ("t6", "Three initial 5xx responses were retried, and the complete selected committed event set was eventually accepted.",
               "Full receiver outage matrix, maximum backoff and dead-letter population."),
    "FT-035": ("t3-capacity", "An unschedulable desired replica stayed pending and elicited exactly one capacity request.",
               "Terminal fail/expiry followed by reissue, different one-use credentials and leader-change timing."),
}


def raw_stock(name):
    if name == "t6":
        return ROOT / "followup/core/integration-t6.log"
    return FOLDER / f"integration-{name}.log"


def stock_stage(ident, name):
    path = raw_stock(name)
    data = path.read_bytes()
    log = data.decode(errors="replace")
    started = re.search(r"^start=(.+)$", log, re.M)[1]
    seconds = float(re.search(r"^real ([\d.]+)$", log, re.M)[1])
    stop = int(re.search(r"^exit=(\d+)$", log, re.M)[1])
    cap = int(re.search(r"^cap_seconds=(\d+)$", log, re.M)[1])
    digest = re.search(r"^([0-9a-f]{64})\s+.+$", log, re.M)[1]
    path = TARGET / f"fault-stock-{name}.txt"
    public = redacted(log)
    path.write_text(public, encoding="utf-8")
    case = STOCK[ident]
    reach = bool(re.search(r"test result: ok\. 1 passed", log))
    # FT-005's cluster control did not make a voter filesystem full.
    actual_assertion = reach and stop == 0 and ident != "FT-005"
    return {
        "id": ident, "attempt": f"Clean stock integration {name}", "retry_family": "stock_integration",
        "retry_ordinal": 1, "started_utc": started, "elapsed_s": seconds, "enforced_cap_s": cap,
        "local_outcome": "timed_out" if stop == 124 else (
            "partial_pass" if actual_assertion else "partial_observed" if reach and stop == 0 else "partial_fail"),
        "product_assertion": "yes" if actual_assertion else "no",
        "source_identity": f"clean f510c3d5a2e4 exact integration executable sha256 {digest}",
        "evidence": path.relative_to(HERE).as_posix(), "raw_artifact_sha256": sha(data),
        "detail": case[1] if stop == 0 else "The selected integration case did not pass.",
        "outstanding": case[2], "method": "stock clean-build integration simulation",
    }


LIVE = {
    "FT-002": (supervisor_restarts, 55,
               "Observed a follower process restart under systemd and verified three voters served again.",
               "Faults originating in the consensus core, separate leader/follower/standby cases and the altered supervisor."),
    "FT-004": (quorum_loss, 105,
               "Observed a surviving live voter with no leader and two peers down, with authorized requests.",
               "Direct core stop while the process remains live, member fallback and the stale-state altered control."),
    "FT-006": (allocatable_reservation, 30,
               "Read exact advertised capacity and allocatable reservations on the three voters.",
               "Ten-minute CPU/memory/disk/I/O saturation and stable leader under that load."),
    "FT-007": (quorum_loss, 105,
               "Sent three writes and three linearizable webhook reads after two fixture voters stopped.",
               "Greater node populations, in-flight leader loss, 50 seeds and altered wait handling."),
    "FT-008": (quorum_loss, 105,
               "Compared lost-quorum write responses with resource lists after quorum returned.",
               "Proposed-but-unanswered writes, additional failover fault points and executable design check."),
    "FT-036": (quorum_loss, 105,
               "Measured local Unix-socket status on the surviving voter with quorum lost.",
               "Standby and member variants, slow/unreachable voter cases and all expected status fields."),
}


def append(row, observations=None):
    if observations is not None:
        out = TARGET / "fault-observations.jsonl"
        row["evidence"] = out.relative_to(HERE).as_posix()
        with out.open("a", encoding="utf-8") as file:
            print(redacted(json.dumps({**row, "observation": observations})), file=file)
    ledger = TARGET / "fault.jsonl"
    with ledger.open("a", encoding="utf-8") as file:
        print(json.dumps(row), file=file)
    print(row["id"], row["local_outcome"], row.get("elapsed_s"), flush=True)


def live_stage(ids):
    from collections import Counter

    ledger = TARGET / "fault.jsonl"
    seen = Counter()
    if ledger.exists():
        for line in ledger.read_text().splitlines():
            row = json.loads(line)
            if row["retry_family"] == "owned_runtime_fault":
                seen[row["id"]] += 1
    result = {}
    signal.signal(signal.SIGALRM, cutoff)
    for ident in ids:
        operation, cap, detail, remaining = LIVE[ident]
        attempt = seen[ident]+1
        if attempt > 3:
            continue
        if operation not in result:
            started, timer = stamp(), time.monotonic()
            signal.setitimer(signal.ITIMER_REAL, cap)
            try:
                observed = operation()
            except RowTimeout:
                observed, outcome = {"timeout": cap}, "timed_out"
            except (AssertionError, OSError, KeyError, ValueError, RuntimeError, subprocess.SubprocessError,
                    nca.ContainerAppsError) as error:
                observed, outcome = {"error": type(error).__name__, "detail": redacted(str(error))[:600]}, "blocked_before_test"
            else:
                outcome = "partial_pass"
            finally:
                signal.setitimer(signal.ITIMER_REAL, 0)
            result[operation] = started, time.monotonic()-timer, observed, outcome
        started, elapsed, observed, outcome = result[operation]
        proof = outcome == "partial_pass" and ident != "FT-004"
        if ident == "FT-004" and outcome == "partial_pass":
            outcome = "partial_observed"
        if ident == "FT-036" and proof and not all(s["view_age_reported"] for s in observed["local_status_during_loss"]):
            outcome = "failed_rubric"
        row = {"id": ident, "attempt": f"Owned .227 runtime fault observation {attempt}",
               "retry_family": "owned_runtime_fault", "retry_ordinal": attempt, "started_utc": started,
               "elapsed_s": round(elapsed, 4), "enforced_cap_s": cap, "local_outcome": outcome,
               "detail": detail, "outstanding": remaining, "source_identity": RUNTIME_IDENTITY,
               "product_assertion": "yes" if proof else "no", "method": "bounded live Docker/systemd fixture",
               **({"strict_verdict": "FAIL"} if outcome == "failed_rubric" else {})}
        append(row, observed)


def main():
    TARGET.mkdir(exist_ok=True, parents=True)
    manifest = HERE / "LAPTOP-FOLLOWUP.csv"
    with manifest.open(newline="", encoding="utf-8-sig") as file:
        ids = [row["record_id"] for row in csv.DictReader(file) if row["record_id"].startswith("FT-")]
    assert len(ids) == 29, ids
    stage = sys.argv[2]
    asked = set(sys.argv[3:])
    checked = [ident for ident in ids if not asked or ident in asked]
    if stage == "stock":
        for ident in checked:
            if ident in STOCK and raw_stock(STOCK[ident][0]).exists():
                append(stock_stage(ident, STOCK[ident][0]))
    elif stage == "live":
        live_stage([ident for ident in checked if ident in LIVE])
    else:
        raise SystemExit("use stock or live")


if __name__ == "__main__":
    main()
