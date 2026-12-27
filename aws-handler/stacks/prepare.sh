#!/bin/bash
# Called over SSM before a machine receives any cluster authority. Never install a
# downloaded binary on the strength of the download server's own checksums alone.
set -euo pipefail
umask 077
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a

exec 9>/run/nca-prepare.lock
flock -w 450 9
if [[ ! -e /var/lib/nca-prepared && $1 != prepared ]]; then
    apt=(apt-get -qy -o DPkg::Lock::Timeout=180 -o Acquire::Retries=3 --no-install-recommends)
    "${apt[@]}" update
    "${apt[@]}" install docker.io nftables iproute2 kmod python3-boto3 openssl ca-certificates curl
    if ! modprobe br_netfilter || ! modprobe wireguard; then
        "${apt[@]}" install "linux-modules-extra-$(uname -r)"
    fi
    tmp=$(mktemp -d)
    trap 'rm -rf -- "$tmp"' EXIT
    cd "$tmp"
    cat >trusted.pem <<'TRUSTED'
@RELEASE_PUBLIC_KEY@
TRUSTED
    version=1.2.10
    for asset in release.json release.json.sig nca-linux-amd64; do
        curl --fail --silent --location --proto '=https' --retry 3 --max-time 120 \
            -o "$asset" "https://github.com/nabedra/container-apps/releases/download/v$version/$asset"
    done
    base64 -d release.json.sig > signature
    openssl pkeyutl -verify -rawin -pubin -inkey trusted.pem -in release.json -sigfile signature
    python3 - "$version" <<'PY'
import hashlib, json, pathlib, sys
release = json.loads(pathlib.Path("release.json").read_bytes())
asset = release["assets"]["linux-amd64"]
binary = pathlib.Path("nca-linux-amd64")
if (release["version"] != sys.argv[1] or asset["name"] != binary.name
        or asset["size"] != binary.stat().st_size
        or asset["sha256"] != hashlib.file_digest(binary.open("rb"), "sha256").hexdigest()):
    raise SystemExit(1)
PY
    install -m 755 nca-linux-amd64 /usr/local/bin/nca
fi

modprobe br_netfilter
modprobe wireguard
systemctl enable --now docker
docker info
python3 -c 'import boto3'
nca version
if [[ -n $2 ]]; then
    curl -fsS --proto '=https' --max-time 15 --retry 2 -o /dev/null -- "$2"
fi
touch /var/lib/nca-prepared
