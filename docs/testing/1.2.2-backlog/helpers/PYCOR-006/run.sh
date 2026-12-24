#!/usr/bin/env bash
# PYCOR-006: the check on the SDK of this clone against a live cluster (3 controllers + 1 worker), then the negative controls on copies
# of the SDK: DNS-label check of App.id removed (same check, same cluster), reporting in set order, reporting the last defect first
# (the repeated-run part of the check, no cluster needed).
# Usage: bash run.sh      (WSL; needs ~/nca123/bin/live, Docker, openssl; Python 3.14 at /usr/bin/python3)
#   KEEP=1 leaves the cluster up. SKIP_UP=1 reuses a running cluster of the prefix.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="${OUT_DIR:-$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYCOR-006}"
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-pycor006} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.241} LIVE_CLONE=${LIVE_CLONE:-t8}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-77423c0a}
unset NCA_SDK_SRC
PY=/usr/bin/python3
mkdir -p "$OUT/control-dns" "$OUT/control-set-order" "$OUT/control-last-first"
cd "$REPO"
if docker network inspect -f '{{range .IPAM.Config}}{{.Subnet}} {{end}}' $(docker network ls -q) 2>/dev/null | tr ' ' '\n' | grep -q "^$LIVE_SUBNET_PREFIX\."; then
    [ "${SKIP_UP:-0}" = 1 ] || { echo "subnet $LIVE_SUBNET_PREFIX is in use"; exit 2; }
fi
echo "uptime at start: $(uptime)" | tee "$OUT/env.txt"
{
  echo "commit $(git rev-parse HEAD)"
  echo "binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
  echo "python $($PY --version 2>&1); $(openssl version); docker $(docker version --format '{{.Server.Version}}'); kernel $(uname -r)"
} | tee -a "$OUT/env.txt"
if [ "${SKIP_UP:-0}" != 1 ]; then
    nice -n 19 ~/nca123/bin/live prepare >"$OUT/up.log" 2>&1 && nice -n 19 ~/nca123/bin/live enroll >>"$OUT/up.log" 2>&1 || { tail -5 "$OUT/up.log"; echo "cluster did not come up" >&2; exit 2; }
fi
docker exec "$LIVE_PREFIX-m1" nca --version | tee -a "$OUT/env.txt"
echo "uptime after the cluster is up: $(uptime)" | tee -a "$OUT/env.txt"

echo "== check on the SDK of this clone ==" | tee "$OUT/console.log"
nice -n 19 $PY -B "$HERE/check.py" --out "$OUT" 2>&1 | tee -a "$OUT/console.log"
echo "exit code ${PIPESTATUS[0]}" | tee -a "$OUT/console.log"

TMP="$(mktemp -d /tmp/nca-bl-pycor006.XXXXXX)"
for mode in dns set-order last-first; do
    mkdir -p "$TMP/$mode"
    cp -rL sdk/python/src "$TMP/$mode/src"
    find "$TMP/$mode/src" -name __pycache__ -prune -exec rm -rf {} +
    $PY -B "$HERE/mutate.py" "$mode" "$TMP/$mode/src/nabedra_container_apps" | tee "$OUT/control-$mode/console.log"
    diff -u sdk/python/src/nabedra_container_apps/specs.py "$TMP/$mode/src/nabedra_container_apps/specs.py" | tee -a "$OUT/control-$mode/console.log"
    echo "uptime $(uptime)" | tee -a "$OUT/control-$mode/console.log"
    if [ "$mode" = dns ]; then
        nice -n 19 $PY -B "$HERE/check.py" --sdk "$TMP/$mode/src" --out "$OUT/control-$mode" 2>&1 | tee -a "$OUT/control-$mode/console.log"
    else
        nice -n 19 $PY -B "$HERE/check.py" --only-five --sdk "$TMP/$mode/src" --out "$OUT/control-$mode" 2>&1 | tee -a "$OUT/control-$mode/console.log"
    fi
    echo "exit code ${PIPESTATUS[0]} (must not be 0)" | tee -a "$OUT/control-$mode/console.log"
done
rm -rf "$TMP"
echo "product tree after the controls (empty list = unchanged):" | tee -a "$OUT/console.log"
git status --short sdk daemon aws-handler | tee -a "$OUT/console.log"
git diff --stat -- sdk daemon aws-handler | tee -a "$OUT/console.log"
echo "uptime at end: $(uptime)" | tee -a "$OUT/console.log"
if [ "${KEEP:-0}" != 1 ]; then
    ~/nca123/bin/live clean >/dev/null 2>&1
    echo "left with prefix $LIVE_PREFIX: containers $(docker ps -aq --filter "name=$LIVE_PREFIX" | wc -l), networks $(docker network ls -q --filter "name=$LIVE_PREFIX" | wc -l), volumes $(docker volume ls -q --filter "name=$LIVE_PREFIX" | wc -l), work dir $(test -e "$HOME/nca123/live-$LIVE_PREFIX" && echo present || echo absent)" | tee -a "$OUT/console.log"
fi
