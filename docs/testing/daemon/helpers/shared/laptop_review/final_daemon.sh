#!/usr/bin/env bash
# Resume the review's paused WSL fleet after all isolated benchmarks finish.
set -euo pipefail
umask 077
root=${1:?pass the private review fixture directory}
checkout=$(cd "$(dirname "${BASH_SOURCE[0]}")/../../../../../.." && pwd)
cd "$checkout"
deadline=$(date -u -d "$(date -u +%F) 10:15:45" +%s)
phasepath=docs/testing/daemon/helpers/shared/laptop_review
name=nca-dec07-shared
out="$root/final-daemon"
mkdir -p "$out"
runtime=b07d01847a3d7997d8404a22a2cb138c7156f84190c94a73c30b593cf178b410
fleet=(--prefix "$name" --hosts 172.31.229.11 172.31.229.12 172.31.229.13 --ca "$root/shared/ca.pem" --admin-file "$root/shared/admin")
primary=$(awk '/^nginx:stable-alpine / {print $2}' "$root/registry-setup.log")
alternate=$(awk '/^nginx:mainline-alpine / {print $2}' "$root/registry-setup.log")
boot=("$name-registry" "$name-m1" "$name-m2" "$name-m3")
membership=nca-dec07-con001
member_nodes=("$membership-m1" "$membership-m2" "$membership-m3" "$membership-m4")

run() {
  local phase=$1 cap=$2 status=0
  shift 2
  local remaining=$((deadline - $(date -u +%s)))
  if (( cap > remaining )); then cap=$remaining; fi
  if (( cap <= 15 )); then return 0; fi
  (
    date -u '+start=%FT%TZ'
    printf 'cap_seconds=%s\n' "$cap"
    /usr/bin/time -p timeout --signal=INT --kill-after=8s "${cap}s" "$@" >"$out/$phase.ndjson" || status=$?
    printf 'exit=%s\n' "$status"
  ) >"$out/$phase.err" 2>&1
}

identify() {
  local host node sha got prefix=$1 count=$2
  for ((node=1; node<=count; node++)); do
    host="$prefix-m$node"
    for i in {1..42}; do
      if got=$(timeout 2s docker exec "$host" nca --json cluster status 2>/dev/null) &&
          jq -e '(.voters|length)==3 and (.leader|length)>0' <<<"$got" >/dev/null; then
        break
      fi
      sleep 0.5
    done
    sha=$(docker exec "$host" sha256sum /usr/local/bin/nca | cut -d' ' -f1)
    [[ "$sha" == "$runtime" ]]
    jq -ce --arg host "$host" --arg sha "$sha" \
      '{host:$host,sha256:$sha,status:.} | select((.status.voters|length)==3 and (.status.leader|length)>0)' <<<"$got"
  done
}

shared_boot() {
  docker start "${boot[@]}" >/dev/null
  identify "$name" 3
}

member_boot() {
  docker start "${member_nodes[@]}" >/dev/null
  identify "$membership" 4
}

export -f shared_boot member_boot identify
export name membership runtime
sh_B=$(declare -p boot)
me_B=$(declare -p member_nodes)
{
  docker unpause "${boot[@]}" >/dev/null 2>&1 || true
  timeout 30s docker stop -t 3 "${boot[@]}"
} >"$out/shared-before-membership.log" 2>&1
if (( deadline - $(date -u +%s) >= 100 )); then
  run membership-identity 62 bash -e -c "$me_B; member_boot"
  if grep -qx 'exit=0' "$out/membership-identity.err"; then
    run membership 220 python3 "$phasepath/membership_live.py" --prefix "$membership" --full-binary "$root/nca-dispatch-release"
  fi
  for node in 1 2 3 4 5 6 7; do
    member="$membership-m$node"
    if [[ $(docker inspect --format '{{.State.Running}}' "$member" 2>/dev/null || true) == true ]]; then
      timeout 8s docker stop -t 2 "$member" >>"$out/membership-stopped.log" 2>&1 || true
    fi
  done
fi
run shared-identity 65 bash -e -c "$sh_B; shared_boot"
if grep -qx 'exit=0' "$out/shared-identity.err"; then
  run recovery 140 python3 "$phasepath/recovery_live.py" "${fleet[@]}" --image "$primary"
  run CON-018-attempt-2 137 python3 "$phasepath/workload_live.py" CON-018 "${fleet[@]}" --image "$primary" --alt-image "$alternate" &
  secret18=$!
  run CON-019-attempt-2 155 python3 "$phasepath/workload_live.py" CON-019 "${fleet[@]}" --image "$primary" --alt-image "$alternate" &
  secret19=$!
  wait "$secret18"
  wait "$secret19"
  if (( deadline - $(date -u +%s) >= 140 )); then
    run drains-attempt-2 151 python3 "$phasepath/bulk_live.py" drains "${fleet[@]}" --image "$primary"
  fi
fi
timeout 30s docker stop -t 3 "${boot[@]}" >"$out/shared-stopped.log" 2>&1
printf 'stopped=%s\n' "$(date -u +%FT%TZ)" >>"$out/shared-stopped.log"
