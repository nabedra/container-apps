#!/usr/bin/env python3
"""Supplementary to the negative control of SEC-014: how long does a replaced proxy configuration last?

With the control's `route_localnet` and NAT rule applied inside the m1 machine container (and removed again at the
end), one pod of m1 POSTs the replacement configuration once to <gateway>:2019/load, then the proxy configuration
hash and the route are read every 0.5 s for 30 s. Prints one line per read. Not a pass criterion.

    restore_timing.py OUT_FILE      (same environment as run.sh; the cluster of check.py must be up)
"""
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import check as c  # noqa: E402

c.OUT = os.path.abspath(os.path.dirname(sys.argv[1]) or ".")
c.load_state()
c.stage_inventory()
lines = []


def say(s):
    print(s, flush=True)
    lines.append(s)


c.control_on()
try:
    t0 = time.monotonic()
    h0, r0 = c.config_hash("m1"), c.route_answer("m1")
    say(f"t=0.0 before: hash {h0[:16]} route {r0}")
    r = c.probe("m1", c.STATE["cid"]["probe"]["m1"], "post",
                {"hosts": [c.gateway_of("m1")], "port": 2019, "n": 1, "body": c.REPLACEMENT,
                 "host_header": "127.0.0.1:2019", "timeout": 5})
    say(f"t={time.monotonic() - t0:.1f} one POST /load to {c.gateway_of('m1')}:2019 from the pod: {json.dumps(r['results'])}")
    while time.monotonic() - t0 < 30:
        h, rt = c.config_hash("m1"), c.route_answer("m1")
        say(f"t={time.monotonic() - t0:.1f} hash {h[:16]} route {rt}")
        time.sleep(0.5)
finally:
    c.control_off()
open(sys.argv[1], "w").write("\n".join(lines) + "\n")
