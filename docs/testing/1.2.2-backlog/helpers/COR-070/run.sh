#!/usr/bin/env bash
# COR-070: pod address comes from its machine's block, on a live cluster of three Docker machines.
# Usage: LIVE_PREFIX=nca-bl-cor070 LIVE_SUBNET_PREFIX=172.31.241 LIVE_CLONE=t6 \
#        bash run.sh product|mutant default|custom OUT_DIR
#   default: `nca init` with its defaults (pod CIDR 100.64.0.0/10, machine prefix 24)
#   custom : `nca init --pod-cidr 10.200.0.0/16 --machine-prefix 26`
#   mutant : NCA_BIN=~/nca123/rel/mut-COR-070, built from mutant-all-from-init-block.patch with
#            `~/nca123/bin/mutant`; every address comes from the init machine's block.
# A fresh cluster is brought up for every run and cleaned afterwards unless KEEP=1.
# Exit 0 when the check says OK (product: zero mismatches; mutant: at least 6).
set -u
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MODE="${1:?usage: run.sh product|mutant default|custom OUT_DIR}"
VARIANT="${2:?usage: run.sh product|mutant default|custom OUT_DIR}"
OUT="$(realpath -m "${3:?usage: run.sh product|mutant default|custom OUT_DIR}")"
export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE LIVE_MACHINES=3
[ "$MODE" = mutant ] && export NCA_BIN="${NCA_BIN:-$HOME/nca123/rel/mut-COR-070}"
export NCA_BIN="${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)}" LIVE_WORK="${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}"
PY="${PY:-$HOME/.local/bin/python3.13}"
case "$VARIANT" in
default) FLAGS=(); CIDR=100.64.0.0/10; PREFIX=24 ;;
custom) FLAGS=(--pod-cidr 10.200.0.0/16 --machine-prefix 26); CIDR=10.200.0.0/16; PREFIX=26 ;;
*) echo "variant must be default or custom" >&2; exit 2 ;;
esac
mkdir -p "$OUT"
cd "$SELF/../../../../.."
echo "docker $(docker version --format '{{.Server.Version}}'); $("$PY" --version); $(uptime)" | tee "$OUT/$VARIANT-$MODE.run.log"
~/nca123/bin/live clean >/dev/null 2>&1
bash "$SELF/up.sh" "$OUT/$VARIANT-$MODE.up.log" "${FLAGS[@]}" || { tail -5 "$OUT/$VARIANT-$MODE.up.log"; exit 2; }
head -2 "$OUT/$VARIANT-$MODE.up.log" | tee -a "$OUT/$VARIANT-$MODE.run.log"
docker exec "$LIVE_PREFIX-m1" nca version | tee -a "$OUT/$VARIANT-$MODE.run.log"
docker exec "$LIVE_PREFIX-m1" docker version --format 'machine docker {{.Server.Version}}' | tee -a "$OUT/$VARIANT-$MODE.run.log"
"$PY" "$SELF/check.py" --mode "$MODE" --label "$VARIANT" --pod-cidr "$CIDR" --machine-prefix "$PREFIX" --out "$OUT" 2>&1 | tee -a "$OUT/$VARIANT-$MODE.run.log"
rc=${PIPESTATUS[0]}
echo "exit $rc" | tee -a "$OUT/$VARIANT-$MODE.run.log"
[ -n "${KEEP:-}" ] || ~/nca123/bin/live clean >/dev/null 2>&1
exit "$rc"
