#!/usr/bin/env bash
# VROLL-001 on one cluster: 3 machines that are containers with systemd, m1 and m2 the ingress, all
# controllers, on one test machine, so that requests, ready checks and container ends have one clock.
# driver.py deploys under load.py's load and judge.py works the sentences out. EXPECTED.md says how.
#
#   run.sh BINARY OUT VERSION       exit 0 when all seven sentences are PASS
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../../../../../.." && pwd)
binary=$(realpath "$1") out=$2 expected_version=$3
mkdir "$out"
out=$(realpath "$out")
P=nca-128r
work=$(mktemp -d)
export LIVE_PREFIX=$P LIVE_SUBNET_PREFIX=172.31.231 LIVE_WORK=$work LIVE_CPUS=4 LIVE_MEMORY=6g LIVE_MACHINES=3
export NCA_BIN=$binary PYTHONDONTWRITEBYTECODE=1
# shellcheck source=/dev/null
source "$root/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
# A cluster of 1.2.5 gets the two images its ingress runs, a later one needs neither.
LIVE_IMAGES=(busybox:stable ${INGRESS_IMAGES[@]+"${INGRESS_IMAGES[@]}"})
watchers=()

stage() { printf '%5ss %s\n' "$SECONDS" "$*"; }

finish() {
    local code=$? m
    for w in "${watchers[@]}"; do kill "$w" 2>/dev/null || true; done
    [ ! -f "$out/load.tsv" ] || gzip -f "$out/load.tsv"
    for m in m1 m2 m3; do
        mx "$m" journalctl -u nca --no-pager -n 3000 </dev/null >"$out/$m-nca.log" 2>&1 || true
        mx "$m" journalctl -u 'nca-ingress*' --no-pager -n 2000 </dev/null >"$out/$m-ingress.log" 2>&1 || true
    done
    clean >/dev/null 2>&1 || true
    sudo rm -rf "$work"
    exit "$code"
}
trap finish EXIT

stage "machines, registry, images"
"$binary" --version | tee "$out/version.txt"
sha256sum "$binary" | cut -d' ' -f1 >>"$out/version.txt"
if [ "$(head -1 "$out/version.txt")" != "nca $expected_version" ]; then
    echo "Expected nca $expected_version"
    exit 2
fi
prepare >/dev/null

stage "nca setup on m1, m2 and m3 join, m2 as ingress"
for m in m1 m2 m3; do docker cp "$binary" "$(ctr "$m"):/usr/local/bin/nca"; done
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

stage "two images of the pod, present on every machine"
registry_host=$(cut -d/ -f1 "$work/registry-push-ref")
images=()
for v in a b; do
    printf 'FROM %s\nCOPY pod.py /pod.py\nRUN echo %s >/version\nCMD ["python3","-u","/pod.py"]\n' "$CLIENT_IMAGE" "$v" |
        docker build -q -t "$registry_host/live/roll:$v" -f - "$here" >/dev/null
    digest=$(docker push "$registry_host/live/roll:$v" | grep -oE 'sha256:[0-9a-f]{64}' | tail -1)
    images+=("$REGISTRY/live/roll@$digest")
    for m in m1 m2 m3; do MX_TIMEOUT=600 mx "$m" docker pull -q "$REGISTRY/live/roll@$digest" </dev/null >/dev/null; done
    docker image rm "$registry_host/live/roll:$v" >/dev/null
done

for m in m1 m2 m3; do
    docker exec "$(ctr "$m")" docker events --filter type=container --format '{{json .}}' >"$out/events-$m.jsonl" &
    watchers+=($!)
done

stage "the deploys under load"
KEY_FILE=$KEY_FILE PREFIX=$P M1=$(ip_of m1) M2=$(ip_of m2) M3=$(ip_of m3) \
    python3 "$here/driver.py" "$out" "${images[@]}" || stage "the driver ended early"
sleep 2 # the watchers write what is still on its way

stage "the sentences"
status=0
python3 -I "$here/judge.py" "$out" | tee "$out/result.txt" || status=$?
python3 -I "$here/judge.py" "$out" --readiness-probe >"$out/result-readiness-probe.txt" || true
exit "$status"
