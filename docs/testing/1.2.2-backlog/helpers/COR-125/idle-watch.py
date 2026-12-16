#!/usr/bin/env python3
"""COR-125, diagnostic rerun of the idle window only, on the cluster that run-live.sh left up (four controllers m1, m2, m4,
m5, no write in flight): polls every controller's quorum_available every 250 ms for DURATION seconds (default 180) with
the same Poller as check.py, and judges the same way (no false answer, no poll without an answer).
Usage: idle-watch.py OUT_DIR [DURATION]. Needs the environment of run-live.sh (LIVE_PREFIX, LIVE_SUBNET_PREFIX, PYTHONPATH)."""
import json
import os
import sys

duration = float(sys.argv[2]) if len(sys.argv) > 2 else 180.0
del sys.argv[2:]
import check  # noqa: E402  (check.py, same directory; OUT is argv[1])

check.STATE["enrolled"] = ["m1", "m2", "m4", "m5"]
check.rec("idle-watch", uptime=check.load(), seconds=duration)
check.phase("idle diagnostic")
check.sync_watch()
check.time.sleep(duration)
summary = check.stop_watch("idle diagnostic")
with open(os.path.join(check.OUT, "idle-watch.json"), "w") as f:
    json.dump({"uptime_end": check.load(), "summary": summary, "failures": check.FAILS}, f, indent=1, default=str)
print("RESULT", len(check.FAILS), "failures", check.FAILS)
