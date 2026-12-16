#!/usr/bin/env bash
# PYCMP-001: the scripted check on the SDK of this clone, the same check on a patched copy (negative control), then the
# live check on 3 controllers.
# Usage: LIVE_PREFIX=nca-bl-pycmp001 LIVE_SUBNET_PREFIX=172.31.237 LIVE_CLONE=t4 bash run.sh [scripted|control|live|clean]...
#        (no argument: scripted control live clean). python3 = 3.14. About 10 minutes, most of it the live cluster.
# The control is a copy of sdk/python/src in ~/nca123/rel/mut-PYCMP-001 whose handshake no longer compares the API version
# or the daemon's major version (the one `if` of Transport._ensure_handshake is made `if False and (...)`).
set -u
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-pycmp001} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.237} LIVE_CLONE=${LIVE_CLONE:-t4}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$HERE/../../../../.." && pwd)
OUT=$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYCMP-001/rerun   # the first attempt's data stays one level up
MUT=$HOME/nca123/rel/mut-PYCMP-001
BIN=$HOME/nca123/rel/nca-99c364ed
mkdir -p "$OUT/control"
cd "$REPO" || exit 2
steps=("$@"); [ ${#steps[@]} -eq 0 ] && steps=(scripted control live clean)

# sha256 over the relative names and bytes of all *.py of a package directory (sorted, name line then file bytes)
sdk_hash() { (cd "$1" && find . -name '*.py' | LC_ALL=C sort | while read -r f; do printf '%s\n' "${f#./}"; cat "$f"; done | sha256sum | cut -d' ' -f1); }

scripted() {
    {
        echo "commit $(git rev-parse HEAD)  $(python3 --version 2>&1)  $(openssl version)"
        echo "sdk tree sha256 $(sdk_hash sdk/python/src/nabedra_container_apps)"
        echo "uptime $(uptime)"
        python3 -B "$HERE/check.py" --out "$OUT"
        echo "exit code $?"
        echo "uptime $(uptime)"
    } 2>&1 | tee "$OUT/run.log"
}

control() {
    rm -rf "$MUT"; mkdir -p "$MUT"
    cp -rL sdk/python/src "$MUT/src"
    find "$MUT/src" -name __pycache__ -prune -exec rm -rf {} +
    python3 - "$MUT/src/nabedra_container_apps/_transport.py" <<'PY'
import sys
path = sys.argv[1]
text = open(path, encoding="utf-8").read()
old = "            if (\n                not isinstance(api_version, int)"
new = "            if False and (\n                not isinstance(api_version, int)"
assert text.count(old) == 1, text.count(old)
open(path, "w", encoding="utf-8").write(text.replace(old, new))
PY
    {
        echo "== negative control: SDK copy without the version check =="
        diff -u sdk/python/src/nabedra_container_apps/_transport.py "$MUT/src/nabedra_container_apps/_transport.py"
        echo "uptime $(uptime)"
        NCA_SDK_SRC="$MUT/src" python3 -B "$HERE/check.py" --out "$OUT/control"
        echo "exit code $? (must not be 0)"
        echo "uptime $(uptime)"
    } 2>&1 | tee "$OUT/control/run.log"
    echo "git diff of the product trees: $(git diff -- sdk daemon aws-handler | wc -l) lines" | tee -a "$OUT/control/run.log"
}

live() {
    export NCA_BIN=$BIN
    {
        echo "binary $BIN sha256 $(sha256sum "$BIN" | cut -d' ' -f1)"
        echo "uptime $(uptime)"
        # the stdout of prepare and enroll can carry keys: it is not stored (the fixture keeps its own log under live-$LIVE_PREFIX)
        ~/nca123/bin/live prepare >/dev/null 2>&1 && ~/nca123/bin/live enroll >/dev/null 2>&1 || { echo "fixture failed"; return 2; }
        echo "fixture up: prefix $LIVE_PREFIX, $(docker ps -q --filter name="$LIVE_PREFIX-m" | wc -l) machine containers"
        echo "uptime $(uptime)"
        for m in m1 m2 m4; do
            echo "== nca version on $m =="
            docker exec "$LIVE_PREFIX-$m" nca version
            docker exec "$LIVE_PREFIX-$m" nca --json version
        done
        echo "== nca cluster status on m1 (voters) =="
        ~/nca123/bin/live cli m1 cluster status | python3 -c 'import json,sys; d=json.load(sys.stdin); print("voters", len(d.get("voter_ids", [])), "machines", d.get("machine_count"))'
        echo "== the SDK of this clone against m1, m2 and m4 =="
        ~/nca123/bin/live client m2 python3 - "https://$LIVE_SUBNET_PREFIX.11:7400" "https://$LIVE_SUBNET_PREFIX.12:7400" "https://$LIVE_SUBNET_PREFIX.14:7400" <"$HERE/live_check.py"
        echo "exit code $?"
        echo "uptime $(uptime)"
    } 2>&1 | tee "$OUT/live.log"
}

clean() {
    ~/nca123/bin/live clean 2>&1 | tail -3
    rm -rf "$MUT" "$HOME/nca123/live-$LIVE_PREFIX"
    echo "left with prefix $LIVE_PREFIX: containers $(docker ps -aq --filter name="$LIVE_PREFIX" | wc -l), networks $(docker network ls -q --filter name="$LIVE_PREFIX" | wc -l), volumes $(docker volume ls -q --filter name="$LIVE_PREFIX" | wc -l); mutant $(ls -d "$MUT" 2>/dev/null | wc -l)"
}

for s in "${steps[@]}"; do "$s"; done
