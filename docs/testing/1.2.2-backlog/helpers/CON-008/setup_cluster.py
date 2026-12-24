#!/usr/bin/env python3
"""CON-008: from idle machines (``fleet.sh up``) make a cluster: ``m1`` runs init, the other machines of ``--controllers`` join as
controllers and those of ``--workers`` as workers. ``NCA_PROBE=1`` is set on the controllers, so that the leader prints one
line per scheduler pass. The admin key is written to ``$LIVE_WORK/api_key`` (mode 0600) and never printed."""
import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "shared"))
import restore_lib as R  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--controllers", default="m1,m2,m3")
ap.add_argument("--workers", default="m4,m5,m6")
args = ap.parse_args()
controllers = [m for m in args.controllers.split(",") if m]
workers = [m for m in args.workers.split(",") if m]
everyone = controllers + workers

for m in controllers:
    R.mx(m, "sh", "-ec", "mkdir -p /etc/systemd/system/nca.service.d && "
         "printf '[Service]\\nEnvironment=NCA_PROBE=1\\n' > /etc/systemd/system/nca.service.d/probe.conf && "
         "systemctl daemon-reload && systemctl restart nca")
    if not R.wait_until(f"socket on {m}", lambda m=m: R.mx(m, "test", "-S", "/run/nca/nca.sock")[0] == 0, 60, log=print):
        sys.exit(f"{m}: the daemon did not restart")

key = R.init_cluster(controllers[0], os.environ["LIVE_PREFIX"], tag="src")
with open(os.path.join(R.WORK, "api_key"), "w") as f:
    os.fchmod(f.fileno(), 0o600)
    f.write(key)
for m in everyone[1:]:
    role = "controller" if m in controllers else "worker"
    rc, body, took = R.join(m, controllers[0], role=role)
    print(f"join {m} as {role}: rc={rc} took={took:.1f}s", flush=True)
    if rc:
        sys.exit(f"join of {m} failed: {str(body)[:200]}")


def ready():
    rc, st = R.nca(controllers[0], "cluster", "status")
    if rc or not isinstance(st, dict):
        return False
    ms = R.nca(controllers[0], "machines")[1]["items"]
    return (len(st["voter_ids"]) == len(controllers) and st["quorum_available"] and len(ms) == len(everyone)
            and all(m["state"] == "active" for m in ms))


if not R.wait_until(f"{len(controllers)} voters and {len(everyone)} active machines", ready, 180, every=3, log=print):
    sys.exit("the cluster did not settle")
rc, st = R.nca(controllers[0], "cluster", "status")
print("cluster ready: voters", st["voter_ids"], "leader", st["leader_id"], "machines", st["machine_count"], flush=True)
