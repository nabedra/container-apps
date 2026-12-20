#!/usr/bin/env python3
"""SEC-009: enrol the seven idle machines of ``fleet.sh up`` (FLEET_SIZE=7) as seven controllers: m1 inits, m2..m7 join.

    LIVE_PREFIX=nca-bl-sec009 LIVE_SUBNET_PREFIX=172.31.251 python3 -B enroll.py

What the daemon makes of seven controllers (``daemon/src/cluster/mod.rs`` `VoterTask`: 3 voters, up to `MAX_LEARNERS` = 2
standbys) is read from each machine's own ``nca --json status`` (`local.role`, `daemon/src/api/v2/local.rs`):
``voter`` (3), ``standby`` (2), ``member`` (2, controllers outside the serving group: they relay a whole admin request to
a voter, `daemon/src/api/relay.rs`). The record's "3 voters and 2 members" are the 3 voters and the 2 machines whose role is
``member``; the 2 standbys are what 1.2.2 adds by itself. The admin key goes to $LIVE_WORK/key-admin (0600), never printed.
Exit 0 when the roles are 3/2/2 and the cluster has 7 active machines.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "shared"))
import restore_lib as R  # noqa: E402

N = 7


def roles() -> dict:
    out = {}
    for i in range(1, N + 1):
        rc, body = R.nca(f"m{i}", "status")
        out[f"m{i}"] = (body["local"].get("role"), body["local"].get("leader")) if rc == 0 and isinstance(body, dict) else ("?", None)
    return out


def main() -> int:
    key = R.init_cluster("m1", R.P, tag="admin")
    for i in range(2, N + 1):
        m = f"m{i}"
        rc, body, took = R.join(m, "m1", role="controller")
        print(f"join {m} as controller: exit {rc}, {took:.0f} s", flush=True)
        if rc:
            print(f"join of {m} failed: {str(body)[:200]}")
            return 2
    api = R.Api(R.ip("m2"), key)
    if not R.wait_until(f"{N} active machines", lambda: R.machines_active(api, N), 400, log=print):
        return 2

    def settled():
        r = roles()
        kinds = sorted(v[0] for v in r.values())
        return kinds == ["member"] * 2 + ["standby"] * 2 + ["voter"] * 3

    ok = R.wait_until("3 voters, 2 standbys, 2 members", settled, 600, every=5, log=print)
    r = roles()
    print("roles:", json.dumps({m: v[0] for m, v in r.items()}))
    st = api.get("/v3/cluster/status")
    print("voters", len(st.get("voter_ids", [])), "machines", st.get("machine_count"), "quorum", st.get("quorum_available"),
          "leader_id", st.get("leader_id"))
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
