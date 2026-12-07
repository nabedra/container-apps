"""Verify ordinary enrollment refusal after revoking a disposable join token."""

import json
from pathlib import Path
import signal
import time

from followup import CLI, HOSTS, MACHINES, PREFIX, SDK, SOURCE, RowTimeout
from followup import connect, create_token, cutoff, items, redacted, run, sha, stamp, status, vm, wait_for


NODE = PREFIX + "-ft-member-2"
ADDRESS = "172.31.227.16"
OUTPUT = Path(__file__).resolve().parents[2] / "evidence/laptop-followup/defensive-observations.jsonl"
CLUSTER_ID = "7eccdf87-86bf-4243-a780-f19c7c59b7bc"


def local_identity():
    response = vm(NODE, "curl", "--silent", "--fail", "--unix-socket", "/run/nca/nca.sock",
                  "http://localhost/v1/local/status")
    return json.loads(response.stdout).get("initialised")


def exercise():
    old_state = run("docker", "inspect", NODE, "--format", "{{.State.Status}}").stdout.decode().strip()
    assert old_state == "exited"
    permitted = [*MACHINES, NODE]
    already_running = run("docker", "ps", "--filter", f"name={PREFIX}", "--format", "{{.Names}}").stdout.decode().split()
    assert set(already_running) in (set(), set(MACHINES)), "requires the parked fleet or its three acknowledged voters"
    try:
        run("docker", "start", *(name for name in permitted if name not in already_running), timeout=30)
        def healthy():
            try:
                snapshots = [status(host) for host in HOSTS]
            except Exception:
                return False
            return (all(len(snapshot["voters"]) == 3 and snapshot["leader"] for snapshot in snapshots)
                    and {snapshot["id"] for snapshot in snapshots} == {CLUSTER_ID})

        wait_for(healthy, seconds=38, label="same healthy three-voter cluster")
        known_binary = sha(CLI.read_bytes())
        assert all(vm(machine, "sha256sum", "/usr/local/bin/nca").stdout.decode().split()[0] == known_binary
                   for machine in MACHINES)
        wait_for(lambda: not vm(NODE, "systemctl", "is-active", "--quiet", "multi-user.target",
                                check=False).returncode, seconds=26, label="uninitialized machine started")
        no_prior_identity = vm(NODE, "test", "!", "-e", "/var/lib/nca/local.db", check=False).returncode == 0
        assert no_prior_identity, "warm fixture has existing local state"
        run("docker", "cp", str(CLI), f"{NODE}:/usr/local/bin/nca", timeout=12)
        vm(NODE, "nca", "install", timeout=18)
        wait_for(lambda: not vm(NODE, "test", "-S", "/run/nca/nca.sock", check=False).returncode,
                 seconds=10, label="joiner's local socket")
        assert local_identity() is False
        install_hash = vm(NODE, "sha256sum", "/usr/local/bin/nca").stdout.decode().split()[0]
        assert install_hash == known_binary
        before = {row["id"] for row in items("/v1/machines")}
        with connect() as admin:
            token = create_token(admin, "join", expires_in="10m", max_uses=1)
            issued_once = next(row for row in admin.tokens.list() if row.id == token.id).uses_left == 1
            admin.tokens.revoke(token.id)
            assert all(row.id != token.id for row in admin.tokens.list())
            request_started = time.monotonic()
            reply = vm(NODE, "nca", "--json", "join", "--peer", f"{HOSTS[0]}:7400",
                       "--advertise", f"{ADDRESS}:7400", "--token-stdin",
                       data=(token.token + "\n").encode(), timeout=12, check=False)
            waited = time.monotonic() - request_started
            parsed = json.loads(reply.stdout or reply.stderr)
            response = parsed.get("error", {}).get("error", parsed.get("error", {}))
            code = response.get("code")
        after = {row["id"] for row in items("/v1/machines")}
        public_certificate = vm(NODE, "find", "/var/lib/nca/tls", "-type", "f",
                                "-name", "*.pem", check=False).stdout.split()
        return {
            "ordinary_unregistered_join_attempt": True, "one_use_token_issued_and_revoked": issued_once,
            "join_cli_exit": reply.returncode, "join_error_code": code, "join_request_latency_s": waited,
            "local_status_uninitialized_after": local_identity() is False, "certificates_created": len(public_certificate),
            "membership_unchanged": before == after, "machines_before": len(before), "machines_after": len(after),
            "daemon_binary_sha256": install_hash,
        }
    finally:
        run("docker", "stop", "-t", "5", *permitted, timeout=20, check=False)


def main():
    begin, started = time.monotonic(), stamp()
    signal.signal(signal.SIGALRM, cutoff)
    signal.setitimer(signal.ITIMER_REAL, 115)
    try:
        observed = exercise()
        complete = (observed["one_use_token_issued_and_revoked"] and observed["join_cli_exit"] != 0
                    and observed["join_error_code"] == "unauthenticated"
                    and observed["local_status_uninitialized_after"] and observed["certificates_created"] == 0
                    and observed["membership_unchanged"])
        outcome = "partial_pass" if complete else "partial_observed"
        detail = ("A just-revoked one-use token returned unauthenticated on one ordinary CLI join. "
                  "No certificate or machine record was added." if complete
                  else "The supported enrollment attempt returned the recorded result for the revoked token.")
    except RowTimeout:
        outcome, observed, detail = "timed_out", {"watchdog": 115}, "The fixture watchdog fired."
    except Exception as error:
        outcome, observed, detail = "blocked_before_test", {
            "fixture_problem": redacted(str(error))[:800]}, "The initialized-cluster and fresh-member preconditions were incomplete."
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
    stage = {
        "id": "SEC-003", "attempt": "Ordinary CLI enrollment rejection after token revocation",
        "phase": "ordinary-enrollment", "started_utc": started, "elapsed_s": round(time.monotonic()-begin, 4),
        "enforced_cap_s": 115, "enclosing_suite_cap_s": 140, "local_outcome": outcome,
        "retry_family": "ordinary_revoked_join_refusal", "retry_ordinal": 1,
        "source_identity": f"{SOURCE}; {SDK}", "detail": detail, "method": "ordinary stock CLI and enrolled CA",
        "product_assertion": "yes" if outcome == "partial_pass" else "no",
        "evidence": "daemon/evidence/laptop-followup/defensive-observations.jsonl",
        "outstanding": "The registered-but-unjoined retry path, lost first response, leader changes and required design check.",
        "observation": observed,
    }
    with OUTPUT.open("a", encoding="utf-8") as file:
        print(redacted(json.dumps(stage)), file=file)
    print(stage["id"], stage["local_outcome"], stage["elapsed_s"], flush=True)


if __name__ == "__main__":
    main()
