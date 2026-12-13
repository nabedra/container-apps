#!/usr/bin/env python3
"""Run the original reviewed-deploy or replay probe on the isolated recheck fixture."""

import argparse
import os
from pathlib import Path
import runpy
import sys

import v3_fixture
from v3_fixture import FIXTURE, SUBNET, VOTERS, WORK, Http, emit


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("probe", choices=("review", "replay"))
    parser.add_argument("sha256")
    args = parser.parse_args()
    assert (FIXTURE, SUBNET) == ("nca-v3check", "172.31.238")
    assert os.environ.get("CHECK_FOREIGN_REVIEW") != "1", "this run uses only one fixture"

    def check_fixture():
        sha = (WORK / "candidate.sha256").read_text().split()[0]
        assert sha == args.sha256
        first = Http("m2").ok("GET", "cluster/status")
        for machine in VOTERS:
            status = Http(machine).ok("GET", "cluster/status")
            assert status["id"] == first["id"] and status["name"] == FIXTURE
            assert status["quorum_available"] and status["machine_count"] == 4
            assert sorted(map(int, status["voter_ids"])) == [1, 2, 4]
        emit("fixture", sha256=sha, cluster=first["id"], voters=first["voter_ids"], revision=first["revision"])

    path = Path(__file__).with_name("VDEP-003" if args.probe == "review" else "VDEP-004") / f"{args.probe}.py"
    v3_fixture.start_fixture = check_fixture
    # replay.py parses its own arguments. Use its standard 20 schedules.
    sys.argv = [str(path)]
    runpy.run_path(str(path), run_name="__main__")


if __name__ == "__main__":
    main()
