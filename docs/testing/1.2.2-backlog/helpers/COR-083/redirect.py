#!/usr/bin/env python3
"""COR-083: only the part of run.py that reports the https=True route and the plain-HTTP redirects, on a cluster
that already runs (made by enroll.sh), with the client containers c1 and c2 up. Usage: redirect.py OUT_DIR.
Written for the rerun of that part after a fault of the first run's counting (the first run counted the daemon's
health probes of the acme pod as requests); see evidence/COR-083.md."""
import json
import os
import sys

out = sys.argv[1]
import run as R  # noqa: E402  (run.py takes OUT from argv[1])

cluster = R.Cluster(f"https://{R.ip('m2')}:7400", api_key=R.live.api_key())
mach_name, _ = R.machine_names(cluster)
rc = 0
try:
    R.redirect_part(cluster, mach_name)
except BaseException as exc:  # noqa: BLE001
    R.say("ABORT", type(exc).__name__, str(exc)[:500])
    rc = 2
failed = [c for c in R.CHECKS if not c["ok"]]
json.dump(R.CHECKS, open(os.path.join(out, "checks.json"), "w"), indent=1)
json.dump(R.RAW, open(os.path.join(out, "raw.json"), "w"), indent=1, default=str)
R.say(f"checks: {len(R.CHECKS) - len(failed)} passed, {len(failed)} FAILED")
sys.exit(rc or (1 if failed else 0))
