#!/usr/bin/env python3
"""REC-015 setup on the five-machine cluster made by ../REC-016/up.sh (m1 m2 m3 voters, m4 m5 members).

Labels the members `rec015=m4` and `rec015=m5` (every app of a round `requires` the label of its member, so its pods live on
that member) and installs the units of common.py on both. Run on the WSL host with LIVE_PREFIX and LIVE_SUBNET_PREFIX set.
"""
import json
import sys

import common
from common import live, lib, MEMBERS, mid


def main():
    for m in MEMBERS:
        r = common.nca("m1", "machine", "label", mid(m), f"rec015={m}")
        lib.log("LABEL", {"machine": m, "rc": r["rc"], "err": r["err"][:200]})
        if r["rc"]:
            return 1
    for m in MEMBERS:
        lib.log("UNITS", {"machine": m, **common.install_units(m)})
    cfg = [json.loads(live.mx(m, "cat", "/etc/nca/config.json")) for m in common.ALL]
    lib.log("CONFIG", {"machine_reconcile_interval": [c["machine_reconcile_interval"] for c in cfg], "reschedule_delay": [c["reschedule_delay"] for c in cfg],
                       "view_poll_timeout": [c["view_poll_timeout"] for c in cfg]})
    st = common.nca("m1", "cluster", "status")["json"]
    lib.log("CLUSTER", {"voter_ids": st.get("voter_ids"), "quorum_available": st.get("quorum_available")})
    return 0


if __name__ == "__main__":
    sys.exit(main())
