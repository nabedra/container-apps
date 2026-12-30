#!/usr/bin/env bash
# VNET-001 (1.2.3). Pass the contents to record.yml as command on an isolated runner.
set -euo pipefail
test "$(git rev-parse HEAD)" = b27530db2a0130605189015a0d8b33f5cb67a6ba
here=docs/testing/1.2.3/daemon/helpers/VNET-001
work=$(mktemp -d)
export VNET_WORK=$work/live VNET_OUT=$work/clean
export LIVE_PREFIX=nca-rel-vnet123 LIVE_SUBNET_PREFIX=172.31.236
export VNET_PREFIX=$LIVE_PREFIX VNET_SUBNET=$LIVE_SUBNET_PREFIX
export NCA_BIN=$(cat "$HOME/nca123/rel/CURRENT")
export registry=$VNET_SUBNET.29:5000 WORKLOAD_IMAGE=$VNET_SUBNET.29:5000/vnet/python:fixture
runner=$here/runner.sh
mkdir -p "$VNET_OUT"
{
    git rev-parse HEAD
    date -u
    uname -r
    docker version --format '{{.Server.Version}}'
    python3 --version
    "$NCA_BIN" --version
    sha256sum "$NCA_BIN" | cut -d' ' -f1
} | tee "$RECORD_OUT/environment.txt"

# Docker must own the pod interface to report tx_bytes in its stats API.
# Use its built-in containerd runtime on every machine. Serve the prepared
# Python image from a local registry so the pods need no external pulls.
stage_registry() {
    local port m config
    docker run -d --name "$LIVE_PREFIX-registry" --network "$LIVE_NET" \
        --ip "${registry%:*}" -p 127.0.0.1::5000 registry:2.8.3 >/dev/null || return 1
    port=$(docker port "$LIVE_PREFIX-registry" 5000/tcp)
    wait_until 30 registry curl -fsS "http://$port/v2/" || return 1
    docker tag "$CLIENT_IMAGE" "$port/vnet/python:fixture" || return 1
    docker push "$port/vnet/python:fixture" || return 1
    for m in "${MACHINES[@]}"; do
        config=$(mx "$m" cat /etc/docker/daemon.json | python3 -c '
import json, sys
d = json.load(sys.stdin)
d["insecure-registries"] = [sys.argv[1]]
d["default-runtime"] = "io.containerd.runc.v2"
print(json.dumps(d))' "$registry") || return 1
        printf '%s\n' "$config" | mx "$m" sh -ec 'cat > /etc/docker/daemon.json' || return 1
        mx "$m" systemctl restart docker || return 1
        wait_until 90 "Docker on $m" inner_docker_up "$m" || return 1
        mx "$m" docker pull "$WORKLOAD_IMAGE" || return 1
    done
}
export -f stage_registry
# Only adapt the fixture. The seven steps and the control are the original Python scripts.
sed -e 's/^LIVE_IMAGES=.*/LIVE_IMAGES=("$CLIENT_IMAGE")/' \
    -e '/Windows disk/d' -e 's/build_machine_image ||/LIVE_IMAGE=nca-live-machine:1; docker image inspect "$LIVE_IMAGE" >\/dev\/null ||/' \
    -e '/prepare_machines ||/a\    stage_registry || return 1' \
    -e '/mx "\$m" nca install /d' -e '/"socket on \$m"/d' \
    -e 's/nca_on m1 init /nca_on m1 setup /' \
    -e '/mkdir -p "\$WORK\/home"/,/context add failed/d' "$here/run.sh" >"$runner"
cleanup() {
    # Keep only the measurements, without machine journals or WireGuard keys.
    mkdir -p "$RECORD_OUT/clean"
    for file in transcript.txt results.json batches.ndjson pods-at-start.json docker-tx-bytes-step5.json usage-status-end.txt; do
        if test -f "$work/clean/$file"; then cp "$work/clean/$file" "$RECORD_OUT/clean/"; fi
    done
    docker rm -f "$LIVE_PREFIX-registry" >/dev/null 2>&1 || true
    bash "$runner" down
}
trap cleanup EXIT
bash "$runner" up
for m in m1 m2 m3; do
    {
        echo "$m"
        docker exec "$LIVE_PREFIX-$m" docker info --format '{{.ServerVersion}} {{.DefaultRuntime}}'
        docker exec "$LIVE_PREFIX-$m" nft --version
        docker exec "$LIVE_PREFIX-$m" sha256sum /usr/local/bin/nca
    } | tee -a "$RECORD_OUT/environment.txt"
done
# The 1.2.3 patch's trailing context moved. Apply its one-line substitution
# in a separate source tree, keeping the candidate checkout and binary intact.
mkdir "$work/control"
git archive HEAD daemon rust-toolchain.toml LICENSE README.md | tar -x -C "$work/control"
python3 - "$here/every-peer-is-a-pod.patch" "$work/control/daemon/src/net/meter.rs" <<'PY'
from pathlib import Path
import sys
patch, source = map(Path, sys.argv[1:])
old, new = [line[1:] for line in patch.read_text().splitlines() if line[0:1] in ("+", "-") and "let pod =" in line]
text = source.read_text()
assert text.count(old) == 1
source.write_text(text.replace(old, new))
PY
target=$PWD/daemon/target
(cd "$work/control/daemon" && nice -n 19 cargo build --release --locked --target-dir "$target") &
build=$!
bash "$runner" check
grep -q 'STEP 7 ' "$VNET_OUT/transcript.txt"
wait "$build"
mutant=$target/release/nca
sha256sum "$mutant" | cut -d' ' -f1 | tee -a "$RECORD_OUT/environment.txt"
for m in m2 m3 m1; do
    docker cp "$mutant" "$LIVE_PREFIX-$m:/usr/local/bin/nca.control"
    docker exec "$LIVE_PREFIX-$m" mv /usr/local/bin/nca.control /usr/local/bin/nca
    docker exec "$LIVE_PREFIX-$m" systemctl restart nca.service
done
for i in {1..90}; do
    if docker exec "$LIVE_PREFIX-m1" nca --json cluster status 2>/dev/null | \
        python3 -c 'import json,sys; assert json.load(sys.stdin)["quorum_available"]' 2>/dev/null; then break; fi
    sleep 1
done
export VNET_OUT=$RECORD_OUT/control
python3 "$here/negative_control.py"
! grep -Eq 'OUT OF BOUNDS|NOT inside|FAILED' "$work/clean/transcript.txt" || exit 1
test "$(grep -c 'OUT OF BOUNDS' "$VNET_OUT/transcript.txt")" -eq 2
