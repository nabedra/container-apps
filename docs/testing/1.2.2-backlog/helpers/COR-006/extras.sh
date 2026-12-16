#!/usr/bin/env bash
# COR-006, after run.sh and before `live clean`: tests that need the cluster as it stands. Usage: extras.sh OUT_DIR
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor006} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.254} LIVE_CLONE=${LIVE_CLONE:-t16}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out}"); mkdir -p "$OUT"
WORK=$HOME/nca123/live-$LIVE_PREFIX
ctr() { printf '%s-%s' "$LIVE_PREFIX" "$1"; }
now() { date -u +%FT%T.%3NZ; }
bash "$HERE/fw.sh" capture start "$OUT" >/dev/null
sleep 2
{
echo "# (1) the cgroup rule after nca restart (m2) and after a fresh join (m4): a process placed in nca.service, $(now)"
for m in m2 m4; do
  echo "## $m $(now)"
  docker exec "$(ctr $m)" sh -c 'echo $$ > /sys/fs/cgroup/system.slice/nca.service/cgroup.procs && cat /proc/self/cgroup && exec curl -sS -m 2 -o /dev/null http://203.0.113.7:9999/from-nca-after; echo curl-exit=$?' 2>&1
done
echo; echo "# (2) a private ECR image with AWS credentials, dry run: $(now)"
CX_TIMEOUT=300 ~/nca123/bin/live client m2 python3 - < "$HERE/extras.py" 2>&1 | sed 's/^/  /'
echo; echo "# (3) a pod looks up an outside name (the daemon forwards pod DNS to its upstream): $(now)"
for m in m1 m2 m3; do
  c=$(docker exec "$(ctr $m)" docker ps --format '{{.ID}} {{.Image}}' | awk '$2 ~ /busybox/ {print $1; exit}')
  [ -n "$c" ] || continue
  echo "## pod container $c on $m"; docker exec "$(ctr $m)" docker exec "$c" sh -c 'cat /etc/resolv.conf; timeout 8 nslookup example.org; echo nslookup-exit=$?' 2>&1
  break
done
} >"$OUT/extras.txt" 2>&1
sleep 4
bash "$HERE/fw.sh" capture stop "$OUT"
cp "$WORK/fixtures/sink.jsonl" "$OUT/sink-all.jsonl"
cat "$OUT/extras.txt"
echo "# drop log:"; cat "$OUT/drop-log.tsv"
