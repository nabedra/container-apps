#!/usr/bin/env bash
# VROLL-003, a rolling update loses no request: three updates from v1 to v2 of an app with three pods, under load, on
# three machines of which two are the ingress. The machines are containers with systemd, so they share one clock.
# README.md says how each sentence is seen.
#
#   run.sh NCA OUT              exit 0 when all five sentences are PASS. OUT is a new directory
#   run.sh NCA OUT --control    NCA is a build with control.patch: exit 0 when it fails (1) for the reason that it has to
#
# RUNS (3) and READY_AFTER (3 s) shorten a rehearsal. A run that sets them is no check.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../../../../../.." && pwd)
binary=$(realpath "$1") out=$2 control=${3:-}
mkdir "$out"
out=$(realpath "$out")
export RUNS=${RUNS:-3} READY_AFTER=${READY_AFTER:-3}
P=nca-vroll003
work=$(mktemp -d)
export LIVE_PREFIX=$P LIVE_SUBNET_PREFIX=172.31.216 LIVE_WORK=$work LIVE_CPUS=4 LIVE_MEMORY=6g LIVE_MACHINES=3
export NCA_BIN=$binary PYTHONDONTWRITEBYTECODE=1
# shellcheck source=/dev/null
source "$root/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
MACHINES=(m1 m2 m3) LIVE_IMAGES=(busybox:stable) watchers=()

stage() { printf '%5ss %s\n' "$SECONDS" "$*"; }

finish() {
    local code=$? m
    for w in "${watchers[@]}"; do kill "$w" 2>/dev/null || true; done
    for m in "${MACHINES[@]}"; do
        mx "$m" journalctl -u nca -u 'nca-ingress*' --no-pager -o short-precise </dev/null 2>/dev/null | gzip >"$out/journal-$m.log.gz" || true
    done
    clean >/dev/null 2>&1 || true
    docker volume ls -q | { grep "^$P-" || true; } | xargs -r docker volume rm >/dev/null 2>&1 || true
    rm -rf "$work" 2>/dev/null || sudo rm -rf "$work"
    cat /proc/loadavg >>"$out/environment.txt"
    exit "$code"
}
trap finish EXIT

{
    "$binary" --version
    sha256sum "$binary" | cut -d' ' -f1
    echo "check $(git -C "$root" rev-parse HEAD 2>/dev/null) $(cat "$here"/*.py "$here/run.sh" | sha256sum | cut -c1-16)"
    echo "runs $RUNS, ready after $READY_AFTER s ${control#--}"
    echo "kernel $(uname -r), $(nproc) CPUs, Docker $(docker version --format '{{.Server.Version}}')"
    cat /proc/loadavg
} >"$out/environment.txt"

stage "three machines and a registry"
prepare >/dev/null

stage "nca setup on m1; m2, the second ingress, and m3 join"
for m in "${MACHINES[@]}"; do docker cp -q "$binary" "$(ctr "$m"):/usr/local/bin/nca"; done
MX_TIMEOUT=240 mx m1 nca setup </dev/null >"$work/setup.out" 2>&1 ||
    { sed -E 's/nca_v1\.[A-Za-z0-9_.=-]+/<key>/g' "$work/setup.out"; exit 1; }
(umask 077; grep -oE 'nca_v1\.[A-Za-z0-9_=-]+\.[A-Za-z0-9_=-]+' "$work/setup.out" | head -1 >"$KEY_FILE")
[ -s "$KEY_FILE" ] || { echo "setup printed no key"; exit 1; }
MX_TIMEOUT=240 join_machine m2 m1 controller --ingress </dev/null
MX_TIMEOUT=240 join_machine m3 m1 controller </dev/null
formed() {
    nca_on m1 machines </dev/null | python3 -c 'import json,sys; i=json.load(sys.stdin)["items"]
sys.exit(len(i) != 3 or any(m["state"] != "active" for m in i) or sum(bool(m.get("ingress")) for m in i) != 2)'
}
wait_until 180 "three active machines, two of them ingress" formed || { echo "the cluster did not form"; tail -20 "$LOG"; exit 1; }

stage "the images v1 and v2, on every machine"
registry=$(cut -d/ -f1 "$work/registry-push-ref") images=()
for v in v1 v2; do
    printf 'FROM %s\nENV IMAGE_VERSION=%s\nCOPY pod.py /pod.py\nCMD ["python3","-u","/pod.py"]\n' "$CLIENT_IMAGE" "$v" |
        docker build -q -t "$registry/live/web:$v" -f - "$here" >/dev/null
    digest=$(docker push "$registry/live/web:$v" | grep -oE 'sha256:[0-9a-f]{64}' | tail -1)
    images+=("$REGISTRY/live/web@$digest")
    for m in "${MACHINES[@]}"; do MX_TIMEOUT=600 mx "$m" docker pull -q "$REGISTRY/live/web@$digest" </dev/null >/dev/null; done
    docker image rm "$registry/live/web:$v" >/dev/null
done

# What Docker did, and what every pod wrote, from its first line on.
for m in "${MACHINES[@]}"; do
    docker exec "$(ctr "$m")" docker events --filter type=container --format '{{json .}}' >"$out/events-$m.jsonl" &
    watchers+=($!)
    docker exec "$(ctr "$m")" sh -c 'docker events --filter type=container --filter event=start --format "{{.Actor.ID}}" |
        while read -r id; do docker logs -f "$id" 2>&1 | sed -u "s/^/$id /" & done' >"$out/pods-$m.log" &
    watchers+=($!)
done
sleep 1

stage "the updates under load"
KEY_FILE=$KEY_FILE PREFIX=$P M1=$(ip_of m1) M2=$(ip_of m2) M3=$(ip_of m3) \
    python3 "$here/drive.py" "$out" "${images[@]}" || stage "the updates ended early"
sleep 3 # the watchers write what is still on its way

stage "the sentences"
python3 -I "$here/judge.py" "$out" ${control:+"$control"} | tee "$out/result.txt"
