#!/usr/bin/env bash
# Run a single record against fixture builds of 1.2.9 and 1.2.10 (fixture.patch, next.patch).
set -eEuo pipefail
trap 'echo "Fixture command failed at line $LINENO" >&2' ERR
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
root=$(cd "$here/../../../../../.." && pwd)
out=$(realpath -m "${3:?output directory}")
base=$(realpath "${1:?fixture build}")
next=$(realpath "${2:?next fixture build}")
driver=${4:-$here/check.py}
export LIVE_PREFIX=nca-vrlt003 LIVE_SUBNET_PREFIX=172.31.226 FLEET_SIZE=7
export LIVE_WORK=${TMPDIR:-/tmp}/$LIVE_PREFIX LIVE_CLONE=vrlt003
export LIVE_CPUS=2 LIVE_MEMORY=2g PYTHONDONTWRITEBYTECODE=1
export FIX_PREFIX=$LIVE_PREFIX FIX_SUBNET=$LIVE_SUBNET_PREFIX FIX_WORK=$LIVE_WORK
fleet="$root/docs/testing/1.2.2-backlog/helpers/shared/fleet.sh"
source="$root/docs/testing/1.2.4/daemon/helpers/shared/final/source.sh"
digest=sha256:26542596c7ac75578db4308185f1e5c58703f6550465fef873d8b8428bb45d1e
mkdir -p "$out" "$LIVE_WORK"
umask 077

cleanup() {
    bash "$source" remove >/dev/null 2>&1 || true
    bash "$fleet" clean >/dev/null 2>&1 || true
}
trap cleanup EXIT

# Trust a fresh, fixture-only release signing key. Keep it outside evidence and the checkout.
openssl genpkey -algorithm ed25519 -out "$LIVE_WORK/release.key"
openssl pkey -in "$LIVE_WORK/release.key" -pubout -out "$LIVE_WORK/release.pub.pem"
mkdir -p "$LIVE_WORK/release-next"
python3 - "$root/daemon/release-keys/release-2026-12.pub.pem" "$LIVE_WORK/release.pub.pem" \
    "$base" "$LIVE_WORK/nca-base" "$next" "$LIVE_WORK/release-next/nca-linux-amd64" <<'PY'
import pathlib, sys
old, public = (pathlib.Path(p).read_bytes() for p in sys.argv[1:3])
assert len(old) == len(public)
for source, target in zip(sys.argv[3::2], sys.argv[4::2]):
    original = pathlib.Path(source).read_bytes()
    assert original.count(old) == 1, "release verification key missing or duplicated"
    path = pathlib.Path(target)
    path.write_bytes(original.replace(old, public))
    path.chmod(0o700)
PY
export NCA_BIN="$LIVE_WORK/nca-base"
python3 -I "$root/scripts/release/sign_release.py" "$LIVE_WORK/release-next" --version 1.2.10 \
    --updates-from 1.2.9 --key "$LIVE_WORK/release.key" --trusted "$LIVE_WORK/release.pub.pem" >/dev/null
{
    printf 'commit %s\n' "$(git -C "$root" rev-parse HEAD)"
    printf 'host %s CPUs, %s MiB memory, docker %s\n' "$(nproc)" \
        "$(awk '/^MemTotal/ {print int($2/1024)}' /proc/meminfo)" "$(docker version --format '{{.Server.Version}}')"
    printf '1.2.9 signed-fixture sha256 %s\n' "$(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
    printf '1.2.10 signed-fixture sha256 %s\n' "$(sha256sum "$LIVE_WORK/release-next/nca-linux-amd64" | cut -d' ' -f1)"
} >"$out/environment.txt"

# Keep the existing machine/registry/client preparation while using the public 1.2.9
# enrolment entry points. setup and join now install and start their own daemon.
(
    source "$root/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
    MACHINES=(m1 m2 m3 m4 m5 m6 m7)
    prepare
    for machine in "${MACHINES[@]}"; do
        docker cp "$NCA_BIN" "$(ctr "$machine"):/usr/local/bin/nca"
    done
) >"$out/fleet.txt" 2>&1
registry=$(docker port "$LIVE_PREFIX-registry" 5000/tcp | head -1)
# VRLT-012 used this exact deterministic helper image successfully. It reports
# the shortage to the daemon without calling EC2; the driver joins the new worker.
python3 "$root/docs/testing/1.2.6-aws/daemon/helpers/VAWS-004/image/images.py" push "$registry" >"$out/images.txt"
actual=sha256:$(curl -fsS -H 'Accept: application/vnd.oci.image.manifest.v1+json' \
    "http://$registry/v2/nca-aws/manifests/$digest" | sha256sum | cut -d' ' -f1)
[ "$actual" = "$digest" ]
printf 'registry manifest verified %s\n' "$actual" >>"$out/environment.txt"

cp "$here/fixture.py" "$LIVE_WORK/signals/fixture.py"
docker exec -d "$LIVE_PREFIX-client" python3 /signals/fixture.py
endpoint="http://$LIVE_SUBNET_PREFIX.30:8081"
export FIX_METADATA_URL="$endpoint"
for _ in $(seq 30); do curl -fsS "$endpoint/" >/dev/null && break; sleep 1; done
curl -fsS "$endpoint/" >/dev/null
bash "$source" start
bash "$source" publish "$LIVE_WORK/release-next"
for m in $(seq 7); do
    container="$LIVE_PREFIX-m$m"
    bash "$source" trust "$container"
    docker exec -i "$container" sh -ec 'mkdir -p /etc/systemd/system/nca.service.d; cat >/etc/systemd/system/nca.service.d/fixture.conf' <<EOF
[Service]
Environment=NCA_TEST_METADATA_URL=$endpoint
Environment=NCA_TEST_EC2_ENDPOINT=$endpoint
EOF
    docker exec -i "$container" sh -ec 'mkdir -p /etc/nca; chmod 700 /etc/nca; cat >/etc/nca/config.json; chmod 600 /etc/nca/config.json' <<EOF
{"metadata_url":"$endpoint"}
EOF
done

python3 -u -B "$driver" | tee "$out/observations.jsonl"
