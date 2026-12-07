#!/usr/bin/env bash
set -euo pipefail
umask 077
prefix=${1:?exact integrated live fixture prefix}
expected=${2:?expected SHA-256}
image=${3:-busybox:stable}
[[ $image =~ ^[a-z0-9._:/-]+(@sha256:[0-9a-f]{64})?$ ]]
machines=(m1 m2 m3)
app="limitmeta-$$"
created=0
printf 'start=%s fixture=%s expected_sha256=%s\n' "$(date -u +%FT%TZ)" "$prefix" "$expected"
mx() {
    local machine=$1
    shift
    timeout 10 docker exec -i "$prefix-$machine" "$@"
}
for machine in "${machines[@]}"; do
    observed=$(mx "$machine" sha256sum /usr/local/bin/nca | awk '{print $1}')
    [[ $observed == "$expected" ]]
    printf '%s executable_sha256=%s\n' "$machine" "$observed"
done
test "$(mx m1 nca --json cluster status | jq '.voters|length')" = 3
fixtures=$(mx m1 mktemp -d /tmp/nca-limitmeta.XXXXXXXX)
cleanup() {
    if (( created )); then
        mx m1 nca --json app delete "$app" >/dev/null 2>&1 || true
    fi
    mx m1 sh -c 'rm -f -- "$1/blueprint.json" "$1/job.json"; rmdir -- "$1"' sh "$fixtures" >/dev/null 2>&1 || true
}
trap cleanup EXIT
mx m1 sh -c 'cat > "$1/blueprint.json"' sh "$fixtures" <<JSON
{"apps":[{"name":"$app","placement":{"strategy":"spread","distinct_machines":true},"pods":[{"name":"probe","image":"$image","replicas":3,"command":["sleep","90"],"resources":{"cpu":0.05,"memory":"32Mi"}}]}]}
JSON
mx m1 sh -c 'cat > "$1/job.json"' sh "$fixtures" <<JSON
{"name":"probe-job","image":"$image","command":["sleep","90"]}
JSON
mx m1 nca --json blueprint apply "$fixtures/blueprint.json" >/dev/null
created=1
mx m1 nca --json jobs create "$fixtures/job.json" --app "$app" >/dev/null
gather() {
    local machine
    for machine in "${machines[@]}"; do
        mx "$machine" docker ps --filter label=nca.alloc \
            --format "{{.ID}} {{.Label \"nca.alloc\"}} {{.Label \"nca.op\"}}" |
            awk -v machine="$machine" -v app="$app/" 'index($2,app)==1{print machine, $1, $2, $3}'
    done
}
deadline=$((SECONDS + 60))
while :; do
    running=$(gather)
    count=$(printf '%s\n' "$running" | awk 'NF{count++} END{print 0+count}')
    if [[ $count == 4 ]]; then break; fi
    if (( SECONDS >= deadline )); then
        printf 'fixture running workload count=%s expected=4\n' "$count" >&2
        exit 1
    fi
    sleep 1
done
pod_machines=$(awk '$4=="instance"{print $1}' <<<"$running" | sort -u | wc -l)
jobs=$(awk '$4=="job"{count++} END{print 0+count}' <<<"$running")
[[ $pod_machines == 3 && $jobs == 1 ]]
while read -r machine id allocation operation; do
    host_limit=$(mx "$machine" docker inspect "$id" --format '{{.HostConfig.PidsLimit}}' </dev/null)
    cgroup_limit=$(mx "$machine" docker exec "$id" cat /sys/fs/cgroup/pids.max </dev/null)
    printf '%s op=%s allocation=%s HostConfig.PidsLimit=%s pids.max=%s\n' \
        "$machine" "$operation" "$allocation" "$host_limit" "$cgroup_limit"
    [[ $host_limit == 4096 && $cgroup_limit == 4096 ]]
done <<<"$running"
if proxy_limit=$(mx m1 docker inspect nca-caddy --format '{{json .HostConfig.PidsLimit}}' 2>/dev/null); then
    printf 'm1 caddy control HostConfig.PidsLimit=%s\n' "$proxy_limit"
fi
cleanup
trap - EXIT
date -u +%FT%TZ

