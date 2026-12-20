#!/usr/bin/env bash
# PYCOR-024: the check on the SDK of this clone against a live cluster of 3 controllers (+1 worker) on release nca-2b0f1eaa, then the
# same check on two copies of the SDK that need more than the key (negative control), then a confirmation that the second copy works when
# its child has a HOME with the CA file.
# Usage: bash run.sh        (about 6 minutes; needs ~/nca123/bin/live and Docker; Python 3.14 at /usr/bin/python3)
#   SKIP_UP=1 reuses a running cluster of the prefix.
# Leaves nothing behind: `live clean` at the end, the SDK copies and the made-up HOME are removed.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="${OUT_DIR:-$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYCOR-024}"
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-pycor024} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.235} LIVE_CLONE=${LIVE_CLONE:-t2}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-2b0f1eaa}
unset NCA_SDK_SRC
mkdir -p "$OUT/control-ca-arg" "$OUT/control-home" "$OUT/control-home-confirm"
cd "$REPO"
if docker network inspect -f '{{range .IPAM.Config}}{{.Subnet}} {{end}}' $(docker network ls -q) 2>/dev/null | tr ' ' '\n' | grep -q "^$LIVE_SUBNET_PREFIX\."; then
    [ "${SKIP_UP:-0}" = 1 ] || { echo "subnet $LIVE_SUBNET_PREFIX is in use"; exit 2; }
fi
if [ "${SKIP_UP:-0}" != 1 ]; then
    ~/nca123/bin/live prepare >"$OUT/up.log" 2>&1 && ~/nca123/bin/live enroll >>"$OUT/up.log" 2>&1 || { tail -5 "$OUT/up.log"; echo "cluster did not come up" >&2; exit 2; }
fi
{
  echo "commit $(git rev-parse HEAD)"
  echo "binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
  echo "python $(/usr/bin/python3 --version 2>&1); $(openssl version); docker $(docker version --format '{{.Server.Version}}'); kernel $(uname -r)"
  docker exec "$LIVE_PREFIX-m1" nca --version
  echo "uptime $(uptime)"
} >"$OUT/env.txt" 2>&1
echo "== check on the SDK of this clone ==" | tee "$OUT/run.log"
/usr/bin/python3 -B "$HERE/check.py" --out "$OUT" 2>&1 | tee -a "$OUT/run.log"
echo "exit code ${PIPESTATUS[0]}" | tee -a "$OUT/run.log"
echo "uptime $(uptime)" | tee -a "$OUT/run.log"

TMP="$(mktemp -d /tmp/nca-bl-pycor024.XXXXXX)"
for mode in ca-arg home; do
    mkdir -p "$TMP/$mode"
    cp -rL sdk/python/src "$TMP/$mode/src"
    find "$TMP/$mode/src" -name __pycache__ -prune -exec rm -rf {} +
    /usr/bin/python3 -B "$HERE/mutate.py" "$mode" "$TMP/$mode/src/nabedra_container_apps" | tee "$OUT/control-$mode/run.log"
    diff -u sdk/python/src/nabedra_container_apps/cluster.py "$TMP/$mode/src/nabedra_container_apps/cluster.py" | tee -a "$OUT/control-$mode/run.log"
    diff -u sdk/python/src/nabedra_container_apps/_transport.py "$TMP/$mode/src/nabedra_container_apps/_transport.py" | tee -a "$OUT/control-$mode/run.log"
    echo "uptime $(uptime)" | tee -a "$OUT/control-$mode/run.log"
    /usr/bin/python3 -B "$HERE/check.py" --sdk "$TMP/$mode/src" --out "$OUT/control-$mode" 2>&1 | tee -a "$OUT/control-$mode/run.log"
    echo "exit code ${PIPESTATUS[0]} (must not be 0)" | tee -a "$OUT/control-$mode/run.log"
done
# the confirmation: the second copy, children with HOME=<made-up dir> that holds .config/nca/ca.pem (the cluster CA, public text)
mkdir -p "$TMP/home/.config/nca"
/usr/bin/python3 -B - "$TMP/home/.config/nca/ca.pem" <<'PY'
import base64, json, os, sys
key = open(os.path.join(os.environ["LIVE_WORK"] if "LIVE_WORK" in os.environ else os.path.expanduser("~/nca123/live-" + os.environ["LIVE_PREFIX"]), "api_key")).read().strip()
meta = key.split(".")[1]
ca = json.loads(base64.urlsafe_b64decode(meta + "=" * (-len(meta) % 4)))["ca_certificate"].strip()
open(sys.argv[1], "w").write(ca + "\n")
PY
echo "uptime $(uptime)" | tee "$OUT/control-home-confirm/run.log"
/usr/bin/python3 -B "$HERE/check.py" --sdk "$TMP/home/src" --home "$TMP/home" --out "$OUT/control-home-confirm" 2>&1 | tee -a "$OUT/control-home-confirm/run.log"
echo "exit code ${PIPESTATUS[0]} (must be 0)" | tee -a "$OUT/control-home-confirm/run.log"
rm -rf "$TMP"
git status --short sdk daemon | tee -a "$OUT/control-home/run.log"
echo "(an empty list above: the product tree is unchanged)" | tee -a "$OUT/control-home/run.log"
echo "uptime $(uptime)" | tee -a "$OUT/run.log"
if [ "${KEEP:-0}" != 1 ]; then
    ~/nca123/bin/live clean >/dev/null 2>&1
    echo "left with prefix $LIVE_PREFIX: containers $(docker ps -aq --filter "name=$LIVE_PREFIX" | wc -l), networks $(docker network ls -q --filter "name=$LIVE_PREFIX" | wc -l), volumes $(docker volume ls -q --filter "name=$LIVE_PREFIX" | wc -l), work dir $(test -e "$HOME/nca123/live-$LIVE_PREFIX" && echo present || echo absent)" | tee -a "$OUT/run.log"
fi
