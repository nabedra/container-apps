#!/usr/bin/env bash
# REC-020 live run. Usage: run.sh product|mutant OUT_DIR
#   product: the binary named by NCA_BIN (default: ~/nca123/rel/CURRENT).
#   mutant:  ~/nca123/rel/mut-REC-020, built from helpers/REC-020/fresh-volume-dir-on-start.patch:
#              ~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/REC-020/fresh-volume-dir-on-start.patch ~/nca123/rel/mut-REC-020 4d75c7d5
# A fresh cluster of THREE machines (the REC-013 up.sh), each machine container with /var/lib/nca and /var/lib/docker on
# Docker named volumes (LIVE_DATA_PATH, and the fixture's own -docker volume), so that `docker restart` of the machine keeps
# both as a disk would. The image python:3.11-slim-bookworm is pushed to the fixture registry and pulled by every machine.
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE. Exit 0 when every condition holds.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-rec020} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.253} LIVE_CLONE=${LIVE_CLONE:-t2}
export LIVE_DATA_PATH=/var/lib/nca LIVE_MACHINES=3
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
MODE=${1:?usage: run.sh product|mutant OUT_DIR}
OUT=$(realpath -m "${2:?usage: run.sh product|mutant OUT_DIR}")
PY=${PY:-$HOME/.local/bin/python3.13}
if [ "$MODE" = mutant ]; then
    export NCA_BIN=$HOME/nca123/rel/mut-REC-020
else
    export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)}
fi
export OUT MODE
mkdir -p "$OUT"
cd "$SELF/../../../../.."
"$HOME/nca123/bin/live" clean >/dev/null 2>&1
bash "$SELF/../REC-013/up.sh" "$OUT/up.log" clean >/dev/null 2>&1
bash "$SELF/../REC-013/up.sh" "$OUT/up.log" || { tail -5 "$OUT/up.log"; exit 2; }
# the python image: registry (pushed from the host), then pulled by each machine's engine
port=$(docker port "$LIVE_PREFIX-registry" 5000/tcp)
ref=$port/live/python:3.11-slim-bookworm
docker tag python:3.11-slim-bookworm "$ref" && docker push "$ref" >"$OUT/push.log" 2>&1 || { echo "push failed"; exit 2; }
for m in m1 m2 m3; do
    docker exec "$LIVE_PREFIX-$m" docker pull "$LIVE_SUBNET_PREFIX.29:5000/live/python:3.11-slim-bookworm" >>"$OUT/push.log" 2>&1 || { echo "pull on $m failed"; exit 2; }
done
docker image rm "$ref" >/dev/null 2>&1
sha256sum "$NCA_BIN" >"$OUT/binary.sha256"
{ git rev-parse HEAD; uptime; docker version --format 'host docker {{.Server.Version}}'; docker exec "$LIVE_PREFIX-m1" docker version --format 'machine docker {{.Server.Version}}'
  docker exec "$LIVE_PREFIX-m1" nca --version; docker exec "$LIVE_PREFIX-m1" sha256sum /usr/local/bin/nca; } >"$OUT/env.txt" 2>&1
(cd "$SELF" && "$PY" check.py) >"$OUT/run.log" 2>&1
rc=$?
echo "exit $rc" >>"$OUT/run.log"
grep -c '"ok": true' "$OUT/run.log" | sed 's/^/checks true: /'; grep -c '"ok": false' "$OUT/run.log" | sed 's/^/checks false: /'
grep -E '"ok": false|END|Traceback|Error' "$OUT/run.log" | cut -c1-400 | tail -60
if [ -z "${KEEP:-}" ]; then
    bash "$SELF/../REC-013/up.sh" "$OUT/clean.log" clean >/dev/null 2>&1
    "$HOME/nca123/bin/live" clean >/dev/null 2>&1
fi
exit "$rc"
