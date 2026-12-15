#!/usr/bin/env bash
# SEC-014: pods cannot reach host-local services, on a live cluster of 4 Docker machines.
# Usage: LIVE_PREFIX=nca-bl-sec014 LIVE_SUBNET_PREFIX=172.31.240 LIVE_CLONE=t13 NCA_BIN=... bash run.sh product|control OUT_DIR
#   Prepares and enrolls a cluster unless REUSE=1 (a cluster of this prefix is already up, as made by
#   `live prepare && live enroll`). Pushes python:3.11-alpine and nginx:stable-alpine (already on the host)
#   into the fixture registry as live/py:1 and live/curl:1.
#   product: every stage.
#   control: inside the m1 machine container only, route_localnet on the bridge nca0 and a NAT rule from nca0
#            to 127.0.0.1:2019, then the stages inventory, matrix and post of the same check; the rule and the
#            sysctl are removed again at the end. It must exit 1.
# The cluster is cleaned afterwards unless KEEP=1.
set -u
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MODE="${1:?usage: run.sh product|control OUT_DIR}"
OUT="$(realpath -m "${2:?usage: run.sh product|control OUT_DIR}")"
export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE
export NCA_BIN="${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)}" LIVE_WORK="${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}"
PY="${PY:-$HOME/.local/bin/python3.13}"
mkdir -p "$OUT"
cd "$SELF/../../../../.."
{
  echo "commit $(git rev-parse HEAD); mode $MODE; binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
  echo "docker $(docker version --format '{{.Server.Version}}'); $("$PY" --version); $(uptime)"
} | tee "$OUT/run.log"
if [ -z "${REUSE:-}" ]; then
  ~/nca123/bin/live clean >/dev/null 2>&1
  ~/nca123/bin/live prepare >"$OUT/prepare.log" 2>&1 || { tail -5 "$OUT/prepare.log"; exit 2; }
  ~/nca123/bin/live enroll >"$OUT/enroll.log" 2>&1 || { tail -5 "$OUT/enroll.log"; exit 2; }
fi
ref=$(cat "$LIVE_WORK/registry-push-ref")        # 127.0.0.1:<port>/live/busybox:stable
base="${ref%busybox:stable}"
docker tag python:3.11-alpine "${base}py:1" && docker tag nginx:stable-alpine "${base}curl:1" || exit 2
docker push "${base}py:1" >"$OUT/push.log" 2>&1 && docker push "${base}curl:1" >>"$OUT/push.log" 2>&1 || { tail -3 "$OUT/push.log"; exit 2; }
docker image inspect -f '{{.Id}} {{index .RepoTags 0}}' python:3.11-alpine nginx:stable-alpine >"$OUT/images.txt"
sha256sum "$LIVE_WORK/nca" >"$OUT/binary.sha256"
~/nca123/bin/live cli m1 --version >>"$OUT/run.log" 2>&1
docker exec "$LIVE_PREFIX-m1" docker version --format 'machine docker {{.Server.Version}}' >>"$OUT/run.log" 2>&1
uptime >"$OUT/uptime.txt"
if [ "$MODE" = control ]; then
  "$PY" "$SELF/check.py" --out "$OUT" --stages inventory,matrix,post --control 2>&1 | tee -a "$OUT/run.log"
else
  "$PY" "$SELF/check.py" --out "$OUT" ${STAGES:+--stages "$STAGES"} 2>&1 | tee -a "$OUT/run.log"   # STAGES=infra reruns one part
fi
rc=${PIPESTATUS[0]}
echo "exit $rc" | tee -a "$OUT/run.log"
uptime >>"$OUT/uptime.txt"
docker rmi "${base}py:1" "${base}curl:1" >/dev/null 2>&1
[ -n "${KEEP:-}" ] || ~/nca123/bin/live clean >/dev/null 2>&1
exit "$rc"
