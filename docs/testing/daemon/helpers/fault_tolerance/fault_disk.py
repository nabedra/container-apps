"""Use one bounded filesystem inside an owned machine for a voter ENOSPC check."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import signal
import time

from fault_followup import HOSTS, MACHINES, SOURCE, TAG, append, refresh_quorum, timed_request
from followup import RowTimeout, connect, cutoff, items, redacted, stamp, vm


@contextmanager
def temporary_state_filesystem(machine):
    source = "/var/lib/nca"
    scratch = f"/run/{TAG}-enospc"
    active = False
    prepared = False
    vm(machine, "systemctl", "stop", "nca")
    try:
        original_size = int(vm(machine, "du", "-sm", source).stdout.split()[0])
        assert original_size <= 48, "fixture state would leave too little room to stage safely"
        vm(machine, "mkdir", "--", scratch)
        vm(machine, "mount", "-t", "tmpfs", "-o", "size=64m,mode=0700",
           f"{TAG}-voter-store", scratch)
        prepared = True
        vm(machine, "cp", "-a", f"{source}/.", scratch, timeout=14)
        vm(machine, "mount", "--bind", scratch, source)
        active = True
        vm(machine, "systemctl", "start", "nca")
        yield original_size
    finally:
        vm(machine, "systemctl", "stop", "nca")
        if active:
            vm(machine, "umount", "--", source)
        if prepared:
            vm(machine, "umount", "--", scratch)
        vm(machine, "rmdir", "--", scratch, check=False)
        vm(machine, "systemctl", "start", "nca")


def fill_owned_mount(machine):
    mount = vm(machine, "findmnt", "-n", "-o", "FSTYPE,SOURCE,TARGET", "--target", "/var/lib/nca")
    assert mount.stdout.decode().split() == ["tmpfs", f"{TAG}-voter-store", "/var/lib/nca"]
    block_size = int(vm(machine, "stat", "-f", "-c", "%S", "/var/lib/nca").stdout)
    free = int(vm(machine, "stat", "-f", "-c", "%a", "/var/lib/nca").stdout)
    assert block_size*free <= 64*1024*1024, "refusing to write outside the bounded fixture filesystem"
    vm(machine, "dd", "if=/dev/zero", f"of=/var/lib/nca/{TAG}-space-filler",
       f"bs={block_size}", f"count={free}", "conv=fsync", "status=none", timeout=12, check=False)
    return int(vm(machine, "stat", "-f", "-c", "%a", "/var/lib/nca").stdout)


def phase(names, caller):
    def request(name):
        return timed_request(caller, "POST", "/v1/apps", {"name": name})

    with ThreadPoolExecutor(max_workers=16) as worker:
        return list(worker.map(request, names))


def main():
    begun, started = time.monotonic(), stamp()
    before = [f"{TAG}-before-{suffix}" for suffix in range(12)]
    during = [f"{TAG}-during-{suffix}" for suffix in range(6)]
    observation = {}
    outcome = "blocked_before_test"
    signal.signal(signal.SIGALRM, cutoff)
    signal.setitimer(signal.ITIMER_REAL, 165)
    try:
        status = refresh_quorum()
        leader = int(status[0]["leader"], 16)-1
        spare, disk_voter = [index for index in range(3) if index != leader]
        machine = MACHINES[disk_voter]
        observation["three_voter_clean_fixture_before_test"] = True
        with temporary_state_filesystem(machine) as footprint:
            status = refresh_quorum()
            leader = int(status[0]["leader"], 16)-1
            assert leader != disk_voter, "selected disk voter became leader during bounded filesystem setup"
            spare = next(index for index in range(3) if index not in (leader, disk_voter))
            free = fill_owned_mount(machine)
            observation.update({"max_filesystem_mib": 64, "initial_state_mib": footprint,
                                "free_blocks_after_bounded_write": free,
                                "disk_follower": disk_voter+1, "other_stopped_voter": spare+1})
            assert free == 0, "bounded filesystem did not reach zero available blocks"
            good = phase(before, HOSTS[leader])
            observation["three_voters_12_write_responses"] = good
            vm(MACHINES[spare], "systemctl", "stop", "nca")
            try:
                limited = phase(during, HOSTS[leader])
                observation["one_stopped_and_one_full_6_write_responses"] = limited
                observation["free_blocks_while_degraded"] = int(vm(
                    machine, "stat", "-f", "-c", "%a", "/var/lib/nca").stdout)
            finally:
                vm(MACHINES[spare], "systemctl", "start", "nca")
        refresh_quorum()
        retained = []
        for host in HOSTS:
            present = {row["name"] for row in items("/v1/apps?limit=1000", host=host)}
            retained.append({"healthy_phase_found": len(present.intersection(before)),
                             "degraded_phase_found": len(present.intersection(during))})
        observation["after_cleanup_and_recovery_by_voter"] = retained
        with connect() as admin:
            for name in set(before + during).intersection(present):
                admin.apps.delete(name)
        enough = (all(answer["status"] in (200, 201) for answer in good)
                  and all(answer["error"] in ("unavailable", "unknown_outcome") for answer in limited)
                  and all(row["healthy_phase_found"] == len(before) for row in retained))
        outcome = "partial_pass" if enough else "partial_observed"
    except RowTimeout:
        observation["expired_internal_watchdog_s"] = 165
        outcome = "timed_out"
    except Exception as error:
        observation["fixture_stopped"] = redacted(str(error))[:800]
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
    append({"id": "FT-005", "attempt": "Voter isolated 64 MiB writable state filesystem",
            "retry_family": "bounded_voter_enospc", "retry_ordinal": 1, "started_utc": started,
            "elapsed_s": round(time.monotonic()-begun, 4), "enforced_cap_s": 185,
            "local_outcome": outcome, "product_assertion": "yes" if outcome == "partial_pass" else "no",
            "source_identity": SOURCE, "detail": "Ran a bounded private state filesystem and measured healthy and degraded acknowledgements.",
            "outstanding": "Full write volume, direct persistence/commit-index instrumentation and independent altered control.",
            "method": "actual isolated nested Linux tmpfs and owned stock voters"}, observation)


if __name__ == "__main__":
    main()
