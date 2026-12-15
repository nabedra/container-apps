#!/usr/bin/env bash
# SEC-011: pod containers get no host privileges, on a live cluster of 4 Docker machines.
# Usage: LIVE_PREFIX=nca-bl-sec011 LIVE_SUBNET_PREFIX=172.31.241 LIVE_CLONE=t6 bash run.sh product|mutant OUT_DIR
#   product: the daemon named in ~/nca123/rel/CURRENT (or NCA_BIN); all stages.
#   mutant : NCA_BIN=~/nca123/rel/mut-SEC-011, built from ignore-unknown-pod-fields.patch with
#            `~/nca123/bin/mutant`; only the stage `reject` (the one the mutation is about).
# A fresh cluster is prepared and enrolled each time, and cleaned afterwards unless KEEP=1.
set -u
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MODE="${1:?usage: run.sh product|mutant OUT_DIR}"
OUT="$(realpath -m "${2:?usage: run.sh product|mutant OUT_DIR}")"
export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE
[ "$MODE" = mutant ] && export NCA_BIN="${NCA_BIN:-$HOME/nca123/rel/mut-SEC-011}"
export NCA_BIN="${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)}" LIVE_WORK="${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}"
PY="${PY:-$HOME/.local/bin/python3.13}"
STAGES=deploy,inspect,reject
[ "$MODE" = mutant ] && STAGES=reject
mkdir -p "$OUT"
cd "$SELF/../../../../.."
{
  echo "commit $(git rev-parse HEAD); mode $MODE; binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
  echo "docker $(docker version --format '{{.Server.Version}}'); $("$PY" --version); $(uptime)"
} | tee "$OUT/run.log"
~/nca123/bin/live clean >/dev/null 2>&1
~/nca123/bin/live prepare >"$OUT/prepare.log" 2>&1 || { tail -5 "$OUT/prepare.log"; exit 2; }
~/nca123/bin/live enroll >"$OUT/enroll.log" 2>&1 || { tail -5 "$OUT/enroll.log"; exit 2; }
~/nca123/bin/live cli m1 --version >>"$OUT/run.log" 2>&1
docker exec "$LIVE_PREFIX-m1" docker version --format 'machine docker {{.Server.Version}}' >>"$OUT/run.log" 2>&1
"$PY" "$SELF/check.py" --stages "$STAGES" --out "$OUT" 2>&1 | tee -a "$OUT/run.log"
rc=${PIPESTATUS[0]}
echo "exit $rc" | tee -a "$OUT/run.log"
[ -n "${KEEP:-}" ] || ~/nca123/bin/live clean >/dev/null 2>&1
exit "$rc"
