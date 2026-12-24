#!/usr/bin/env bash
# VSTART-001 on a test machine (scripts/aws/check): the product against its bound, then 1.2.3 beside it.
# minutes: 45
# timed: yes
# build: v123 e7db1b6f2c53ae30b2929443d2b2bf3d31d0f67d
set -euo pipefail
run=$(dirname "$0")/final/run.sh
for image in caddy:2.11.3 caddy:2.10.2; do docker pull -q "$image"; done
sudo apparmor_parser -R /etc/apparmor.d/wg # it keeps wg of 1.2.3 from reading its key
CADDY_IMAGE=caddy:2.11.3 bash "$run" a "$NCA_BIN" "$RECORD_OUT/a"
CADDY_IMAGE=caddy:2.10.2 bash "$run" c "$NCA_BIN_v123" "$RECORD_OUT/c"
python3 - "$RECORD_OUT" <<'PY'
import json, sys
a, c = (json.load(open(f"{sys.argv[1]}/{part}/metrics.json")) for part in "ac")
for name, m in (("product", a), ("1.2.3", c)):
    print(name, m["samples"], "samples, p50", round(m["p50_s"], 3), "p95", round(m["p95_s"], 3), "max", round(m["max_s"], 3), "s")
sys.exit(not (a["samples"] == 210 and a["p95_within_bound"]))
PY
