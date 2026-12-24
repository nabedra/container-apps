"""Summarize the existing VUPD-001 analysis without private fixture details."""

import hashlib
import json
from pathlib import Path

HOME = Path.home()
REQUIRED_EVENTS = {"update.started", "update.machine_updated", "update.finished"}


def print_builds():
    print("VUPD-001 to127 | candidate", (HOME / "build/ref").read_text().strip())
    print(
        "Local WSL, Docker Debian machines, 3 controllers + 2 workers, "
        "2 vCPU/3 GiB per machine, native ingress."
    )
    print(
        "Manual trigger, signed local HTTPS, automatic rollout. Generated test key. "
        "No 1.2.5 import or scheduled discovery."
    )
    print(
        "Locked offline optimized release builds, CARGO_PROFILE_RELEASE_LTO=false "
        "CARGO_PROFILE_RELEASE_CODEGEN_UNITS=16 CARGO_INCREMENTAL=0."
    )
    print("SHA256 of binaries after installing fixture public key")
    for label, relative_path in (
        ("A 1.2.6", "updF/A"),
        ("B 1.2.7", "updF/B"),
        ("control 1.2.6", "f-u1/A-control"),
    ):
        binary = HOME / "nca127/rel" / relative_path
        print(label, hashlib.sha256(binary.read_bytes()).hexdigest())


def print_analysis(mode):
    folder = HOME / "out" / mode
    result = json.loads((folder / "analysis.json").read_text())
    print(mode)
    for outcome in ("true", "false", "not observed"):
        checks = [
            name
            for name, value in result.items()
            if isinstance(value, dict) and value.get("observed") == outcome
        ]
        if checks:
            print(outcome, ", ".join(checks))

    load = result["load"]
    print(
        "start load", (folder / "load.tsv").read_text().split()[1],
        "window load min/max", load["load1_min"], load["load1_max"],
        "compiler samples", load["samples_with_a_rustc"],
    )
    print(
        "all machines on B in seconds", result["all_on_b"]["seconds_from_call"],
        "measurement window seconds", result["run"]["window_s"],
    )
    for name in ("route", "pod"):
        requests = result["requests"][name]
        print(
            name, "measured", requests["sent_in_window"],
            "failed", requests["failed_in_window"],
            "max ms", requests["max_ms"],
            "failed full run", requests["failed_in_all"],
        )

    deploys = result["deploys"]
    print(
        "deploys measured", deploys["in_window"],
        "bad", deploys["bad_in_window"],
        "max call ms", deploys["max_deploy_ms"],
        "max ready ms", deploys["max_ready_ms"],
        "ready full run", deploys["ready_in_all"], "of", deploys["in_all"],
    )
    controller = result["one_controller"]
    print(
        "controller restart overlaps seconds", controller["overlapping_gaps"],
        "polls with two updating", controller["polls_with_two_controllers_updating"],
    )
    print(
        "starting leader", result["leader_last"]["leader_at_start"],
        "controller order", result["leader_last"]["controller_move_order"],
    )
    events = result["events"]["stream"]
    print(
        "required events", sum(event[0] in REQUIRED_EVENTS for event in events),
        "availability events", sum(event[0] == "update.available" for event in events),
        "initial web pods", len(result["setup"]["web_pods"]),
        "unchanged", result["pods_untouched"]["observed"],
    )
    containers = result["ingress_containers"]
    print(
        "non-workload containers before/after",
        *(sum(map(len, containers[when].values())) for when in ("before", "after")),
    )
    polls = result["status_during"]
    print("status polls during", polls["polls"], "failed", polls["failed"], "wrong", polls["wrong"])
    if mode == "main":
        print(
            "rejected old join exit", result["old_refused"].get("exit_status"),
            "machines after join", result["old_refused"].get("machines_listed"),
        )


if __name__ == "__main__":
    print_builds()
    print_analysis("main")
    print_analysis("control")
