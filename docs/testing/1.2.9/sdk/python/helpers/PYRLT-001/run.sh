#!/usr/bin/env bash
# PYRLT-001; execute once in a clean Linux repository. Output contains public fixture values only.
set -euo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
root=$(git -C "$here" rev-parse --show-toplevel)
out=$(realpath -m "${1:?output directory}")
work=$(mktemp -d)
mkdir -p "$out"
export LIVE_PREFIX=${LIVE_PREFIX:-nca129-pyrlt}
export LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.229}
export NO_PROXY="$LIVE_SUBNET_PREFIX.11,$LIVE_SUBNET_PREFIX.1,localhost,127.0.0.1"
export no_proxy="$NO_PROXY"
fixture="$root/docs/testing/1.2.7/shared/live-one.sh"
provider_pid=
cleanup() {
    if [[ -n "$provider_pid" ]]; then kill "$provider_pid" 2>/dev/null || true; fi
    bash "$fixture" down "$work/cluster" >/dev/null 2>&1 || true
    rm -rf "$work"
}
trap cleanup EXIT
mode=${2:-all}
if [[ $mode == unknown ]]; then
    python3 -m venv "$work/new-venv"
    "$work/new-venv/bin/python" -m pip --quiet install --no-deps "$root/sdk/python"
else
baseline=b06e6d84a65c0142bea8dced1c2fa93c5f411f69
if ! git -C "$root" cat-file -e "$baseline^{commit}" 2>/dev/null; then
    git -C "$root" fetch --quiet --depth=1 origin "$baseline"
fi
mkdir "$work/old"
git -C "$root" archive "$baseline" sdk/python aws-handler | tar -xf - -C "$work/old"
printf 'Baseline %s\nCandidate %s\n' "$(git -C "$root" rev-parse "$baseline")" "$(git -C "$root" rev-parse HEAD)"
for version in old new; do
    source=$root
    if [[ $version == old ]]; then source="$work/old"; fi
    python3 -m venv "$work/$version-venv"
    py="$work/$version-venv/bin/python"
    "$py" -m pip --quiet wheel --no-deps "$source/sdk/python" -w "$work/$version-wheel"
    wheel=("$work/$version-wheel/"*.whl)
    printf '%s wheel %s\n' "$version" "$(sha256sum "${wheel[0]}" | cut -d' ' -f1)"
    "$py" -m pip --quiet install --no-deps --no-index "${wheel[0]}"
    "$py" -I "$here/check.py" capture "$source/aws-handler" "$out/$version.json"
done
"$work/new-venv/bin/python" -I "$here/check.py" compare "$out/old.json" "$out/new.json"
fi
# Compile the same daemon with only the existing integration-fixture endpoints enabled.
if [[ -z ${PYRLT_FAULT_BINARY:-} ]]; then
    (cd "$root/daemon" && cargo build --release --locked --features integration-faults)
    PYRLT_FAULT_BINARY="$root/daemon/target/release/nca"
fi
printf 'Fixture daemon SHA-256 %s\n' "$(sha256sum "$PYRLT_FAULT_BINARY" | cut -d' ' -f1)"
bash "$fixture" up "$PYRLT_FAULT_BINARY" "$work/cluster" >"$work/fixture.log"
python3 "$here/provider.py" "$LIVE_SUBNET_PREFIX.1" "$out/provider.txt" &
provider_pid=$!
for _ in {1..30}; do
    if curl --silent --fail --noproxy '*' -X PUT "http://$LIVE_SUBNET_PREFIX.1:18091/latest/api/token" >/dev/null; then break; fi
    sleep 1
done
url="http://$LIVE_SUBNET_PREFIX.1:18091"
# Setup persists all config fields (including null metadata_url). Set the fixture
# in the persisted config, not just the environment default it replaces.
docker exec "$LIVE_PREFIX-m1" cat /etc/nca/config.json > "$work/config.json"
python3 - "$work/config.json" "$url" <<'PY'
import json, sys
from pathlib import Path
path = Path(sys.argv[1])
config = json.loads(path.read_text())
config["metadata_url"] = sys.argv[2]
path.write_text(json.dumps(config))
PY
docker exec -i "$LIVE_PREFIX-m1" sh -ec 'cat > /etc/nca/config.json' < "$work/config.json"
docker exec "$LIVE_PREFIX-m1" curl --silent --fail --noproxy '*' -X PUT "$url/latest/api/token" >/dev/null
printf '[Service]\nEnvironment=NCA_TEST_METADATA_URL=%s\nEnvironment=NCA_TEST_EC2_ENDPOINT=%s\n' "$url" "$url" | \
  docker exec -i "$LIVE_PREFIX-m1" sh -ec 'mkdir -p /etc/systemd/system/nca.service.d; cat > /etc/systemd/system/nca.service.d/pyrlt.conf; systemctl daemon-reload; systemctl restart nca'
for _ in {1..60}; do
    if docker exec "$LIVE_PREFIX-m1" nca --json machines >/dev/null 2>&1; then break; fi
    sleep 1
done
"$work/new-venv/bin/python" -I "$here/check.py" unknown "https://$LIVE_SUBNET_PREFIX.11:7400" "$work/cluster/api_key"
test "$(wc -l < "$out/provider.txt")" -eq 1
