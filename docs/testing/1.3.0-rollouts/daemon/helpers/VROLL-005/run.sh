#!/usr/bin/env bash
# VROLL-005 on three machines of one computer, m1 and m2 the ingress, all controllers. The machines are containers with
# systemd, so requests, packets and container ends have one clock. EXPECTED.md says what counts.
#
#   run.sh NCA OUT product        every case, about 30 minutes. OUT: a new directory. Exit 0: every sentence is PASS
#   run.sh CONTROL OUT control    (b), (e) and (i), one deploy each, with a build of VROLL-003/control.patch. 5 minutes.
#                                 Exit 0: it fails (1) or (3) in all three because it stopped the old containers
#
# For a try that judges nothing: CASES="a e 6" DEPLOYS=1 STABLE=30 AFTER=10.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../../../../../.." && pwd)
binary=$(realpath "${1:?the nca binary}") out=${2:?a new directory} mode=${3:?product or control}
mkdir "$out"
out=$(realpath "$out")
P=nca-vroll005
work=$(mktemp -d)
export LIVE_PREFIX=$P LIVE_SUBNET_PREFIX=172.31.205 LIVE_WORK=$work LIVE_CPUS=4 LIVE_MEMORY=6g NCA_BIN=$binary
export PYTHONDONTWRITEBYTECODE=1
# shellcheck source=/dev/null
source "$root/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
MACHINES=(m1 m2 m3)

stage() { printf '%s %5ss %s\n' "$mode" "$SECONDS" "$*"; }

finish() {
    local code=$? m
    for m in "${MACHINES[@]}"; do
        mx "$m" journalctl -u nca -u 'nca-ingress*' --no-pager -o short-precise </dev/null 2>/dev/null | gzip >"$out/journal-$m.log.gz" || true
    done
    echo "end $(date -u +%FT%TZ) load $(cat /proc/loadavg)" >>"$out/environment.txt"
    clean >/dev/null 2>&1 || true
    rm -rf "$work" 2>/dev/null || sudo rm -rf "$work"
    exit "$code"
}
trap finish EXIT

until awk '$1 < 8 { ok = 1 } END { exit !ok }' /proc/loadavg; do sleep 5; done
{
    echo "$mode $("$binary" --version) $(sha256sum "$binary" | cut -d' ' -f1)"
    echo "check $(git -C "$root" rev-parse HEAD), kernel $(uname -r), $(nproc) CPUs, Docker $(docker version --format '{{.Server.Version}}')"
    echo "start $(date -u +%FT%TZ) load $(cat /proc/loadavg)"
} >"$out/environment.txt"

stage "three machines and a registry"
prepare >/dev/null
registry=$(cut -d/ -f1 "$work/registry-push-ref")
printf 'FROM %s\nCOPY --chmod=644 pod.py /pod.py\nCMD ["python3","-u","/pod.py"]\n' "$CLIENT_IMAGE" |
    docker build -q -t "$registry/vroll/app:1" -f - "$here" >/dev/null
digest=$(docker push "$registry/vroll/app:1" | grep -oE 'sha256:[0-9a-f]{64}' | tail -1)
# The registry still names this image and has lost its last layer, so no machine can pull it.
printf 'FROM %s\nRUN head -c 1000 /dev/urandom >/gone\nCMD ["python3","-u","/pod.py"]\n' "$registry/vroll/app:1" |
    docker build -q --no-cache --provenance=false -t "$registry/vroll/gone:1" - >/dev/null
docker push -q "$registry/vroll/gone:1" >/dev/null
layer=$(curl -fsS -H 'Accept: application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json' \
    "http://$registry/v2/vroll/gone/manifests/1" | python3 -c 'import json,sys; print(json.load(sys.stdin)["layers"][-1]["digest"][7:])')
docker exec "$(ctr registry)" rm -r "/var/lib/registry/docker/registry/v2/blobs/sha256/${layer:0:2}/$layer"
# No machine has this one of 200 MB yet.
printf 'FROM %s\nRUN head -c 200000000 /dev/urandom >/big\nCMD ["python3","-u","/pod.py"]\n' "$registry/vroll/app:1" |
    docker build -q --no-cache --provenance=false -t "$registry/vroll/big:1" - >/dev/null
docker push -q "$registry/vroll/big:1" >/dev/null
docker image rm "$registry/vroll/app:1" "$registry/vroll/gone:1" "$registry/vroll/big:1" >/dev/null
export POD_IMAGE=$REGISTRY/vroll/app@$digest
for m in "${MACHINES[@]}"; do
    docker cp -q "$binary" "$(ctr "$m"):/usr/local/bin/nca"
    MX_TIMEOUT=600 mx "$m" docker pull -q "$POD_IMAGE" </dev/null >/dev/null
done

stage "nca setup on m1; m2, the second ingress, and m3 join"
(umask 077; MX_TIMEOUT=240 mx m1 nca setup </dev/null >"$work/setup.out" 2>&1) || { echo "setup failed"; exit 1; }
(umask 077; grep -oE 'nca_v1\.[A-Za-z0-9_=-]+\.[A-Za-z0-9_=-]+' "$work/setup.out" | head -1 >"$KEY_FILE")
rm -f "$work/setup.out"
[ -s "$KEY_FILE" ] || { echo "setup printed no key"; exit 1; }
MX_TIMEOUT=240 join_machine m2 m1 controller --ingress </dev/null
MX_TIMEOUT=240 join_machine m3 m1 controller </dev/null
formed() {
    nca_on m1 machines </dev/null | python3 -c 'import json,sys; i=json.load(sys.stdin)["items"]
sys.exit(len(i) != 3 or any(m["state"] != "active" for m in i) or sum(bool(m.get("ingress")) for m in i) != 2)'
}
wait_until 180 "three active machines, two of them ingress" formed || { echo "the cluster did not form"; tail -20 "$LOG"; exit 1; }

stage "the cases"
python3 -B "$here/driver.py" "$out" "$mode" || stage "the driver ended early"

stage "the sentences"
status=0
python3 -B "$here/judge.py" "$out" "$mode" >"$out/result.txt" || status=$?
cat "$out/result.txt"
if [ "$mode" = product ]; then
    python3 -B "$here/others.py" "$out" >"$out/others.txt" || { echo "the judge missed a wrong number"; status=1; }
fi
exit "$status"
