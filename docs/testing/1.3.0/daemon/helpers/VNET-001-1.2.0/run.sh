#!/usr/bin/env bash
# record.yml command, run from the product checkout. VNET-001 (1.2.0).
set -euo pipefail
export PYTHONPATH=sdk/python/src PYTHONDONTWRITEBYTECODE=1
export LIVE_PREFIX=nca-vnet120 LIVE_SUBNET_PREFIX=172.31.239
export LIVE_WORK="${RUNNER_TEMP:?}/$LIVE_PREFIX"
export VNET_001_EXPECT_REUSE=1
NCA_BIN=$(cat "$HOME/nca123/rel/CURRENT")
base=docs/testing/1.2.0/daemon/helpers
driver=$base/networking/VNET-001
source "$base/shared/live.sh"
MACHINES=(m1 m2 m3)
out=${RECORD_OUT:?}
{
    git rev-parse HEAD
    "$NCA_BIN" --version
    sha256sum "$NCA_BIN" | cut -d' ' -f1
    rustc --version
    python3 --version
    uname -smr
    grep PRETTY_NAME /etc/os-release
    docker version --format 'Docker {{.Server.Version}}'
    echo "CPUs per machine $LIVE_CPUS, memory $LIVE_MEMORY"
} | tee "$out/environment.txt"

# Adapt enrollment to setup/join. Keep the original /29 blocks for address reuse.
trap clean EXIT
prepare
sha256sum "$NCA_BIN" >"$WORK/candidate.sha256"
for machine in "${MACHINES[@]}"; do
    docker cp "$NCA_BIN" "$(ctr "$machine"):/usr/local/bin/nca"
    mx "$machine" sha256sum /usr/local/bin/nca >>"$out/environment.txt"
done
MX_TIMEOUT=240 nca_on m1 setup --name "$LIVE_PREFIX" --advertise "$(ip_of m1):7400" \
    --pod-cidr 100.100.40.0/27 --machine-prefix 29 |
    python3 "$HERE/lj.py" get api_key >"$KEY_FILE"
test -s "$KEY_FILE"
MX_TIMEOUT=240 join_machine m2 m1 controller --ingress
MX_TIMEOUT=240 join_machine m3 m1 controller
three_active() {
    nca_on m1 machines | python3 -c 'import json,sys
items=json.load(sys.stdin)["items"]
sys.exit(len(items)!=3 or any(m["state"]!="active" for m in items))' &&
    nca_on m1 cluster status | python3 "$HERE/lj.py" len voter_ids | grep -qx 3
}
wait_until 180 "three active machines and three voters" three_active
echo "Three active machines and three voters" >>"$out/environment.txt"
bash "$base/networking/prepare-image.sh"
python3 "$driver/live.py" "$out" >"$out/flows.jsonl"
python3 "$driver/compare.py" "$out" | tee "$out/packet-checks.json"
gzip -n "$out/flows.jsonl"
