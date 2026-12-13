#!/usr/bin/env python3
"""Run one of this record's helpers on a fixture whose prefix and subnet are not the shared defaults.

`v3_fixture.start_fixture` asserts the default `nca-v3batch` / `172.31.237` fixture. This wrapper replaces
only that assertion (it still checks that three voters share one cluster, a quorum and four machines, and
reads the candidate hash) and then runs the named helper unchanged:

    python3 run_with_prefix.py protected.py
    python3 run_with_prefix.py scoped_replay.py --patched-sha256 ... [--replace-with PATH]

`LIVE_PREFIX`, `LIVE_SUBNET_PREFIX` and `LIVE_WORK` select the fixture as for `live.sh`.
"""

from pathlib import Path
import runpy
import sys

import v3_fixture


def start_fixture():
    first = v3_fixture.Http("m2").ok("GET", "cluster/status")
    for machine in v3_fixture.VOTERS:
        status = v3_fixture.Http(machine).ok("GET", "cluster/status")
        assert status["id"] == first["id"]
        assert status["quorum_available"] and len(status["voter_ids"]) == 3 and status["machine_count"] == 4
    sha = (v3_fixture.WORK / "candidate.sha256").read_text().split()[0]
    v3_fixture.emit("fixture", prefix=v3_fixture.FIXTURE, subnet=v3_fixture.SUBNET, sha256=sha,
                    cluster=first["id"], voters=first["voter_ids"], revision=first["revision"])


v3_fixture.start_fixture = start_fixture

if __name__ == "__main__":
    script = Path(sys.argv[1])
    if not script.is_absolute():
        script = Path(__file__).resolve().parent / script
    sys.argv = [str(script), *sys.argv[2:]]
    sys.path.insert(0, str(script.parent))
    runpy.run_path(str(script), run_name="__main__")
