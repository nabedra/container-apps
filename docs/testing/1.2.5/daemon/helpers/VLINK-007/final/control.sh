#!/usr/bin/env bash
# VLINK-007, the negative control: the control build replaces the binary of the three machines, then
# the 100 requests of (1). `control.sh OUT CONTROL_BINARY`, after run.sh, the delay still on.
set -e
export FIX_PREFIX=${FIX_PREFIX:-nca-l7} FIX_SUBNET=${FIX_SUBNET:-172.31.187} PYTHONDONTWRITEBYTECODE=1
H=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
S=$H/../../shared
eval "$(bash "$S/cluster.sh" env)"
OUT=${1:?output directory}
BIN=${2:?control binary}
sha256sum "$BIN"
for m in m1 m2 m3; do
    docker cp "$BIN" "$FIX_PREFIX-$m:/usr/local/bin/nca.new"
    docker exec "$FIX_PREFIX-$m" sh -c 'chmod 755 /usr/local/bin/nca.new && mv /usr/local/bin/nca.new /usr/local/bin/nca'
done
for m in m1 m2 m3; do docker exec "$FIX_PREFIX-$m" systemctl restart nca & done
wait
sleep 5
for m in m1 m2 m3; do
    echo "$m running: $(docker exec "$FIX_PREFIX-$m" sh -c 'sha256sum /proc/$(systemctl show nca -P MainPID)/exe')"
done
python3 -u - <<'PY'
import os, sys, time
sys.path.insert(0, os.environ["FIX_HELPERS"])
from clients import Direct, Website, via
web, direct = Website(os.environ["WEB"]), Direct.from_env()
for _ in range(60):
    try:
        mark = web.mark()
        answer = via(web, "a", "GET", "/v3/info", timeout=30)
        links = direct.json("GET", "/v3/links")["items"]
        if answer["status"] == 200 and links and links[0]["state"] == "connected":
            print("control: the link answers again,", answer["latency_ms"], "ms")
            break
    except Exception as error:
        print("waiting:", type(error).__name__)
    time.sleep(2)
else:
    sys.exit("the link did not come back")
PY
python3 -u "$H/run.py" "$OUT" control
