#!/usr/bin/env bash
# Downloads the pinned comparators and the stock Ubuntu 24.04 server package manifests. Plain downloads:
# starts nothing. Usage: fetch.sh DIR
set -euo pipefail
dir=${1:?directory outside the clone}
mkdir -p "$dir" && cd "$dir"
k3s_version=v1.33.6+k3s1
nomad_version=1.10.5
k3s_url="https://github.com/k3s-io/k3s/releases/download/${k3s_version/+/%2B}"
nomad_url="https://releases.hashicorp.com/nomad/$nomad_version"
archive="nomad_${nomad_version}_linux_amd64.zip"
fetch() { curl --fail --silent --show-error --location --retry 3 --max-time 600 "$1" -o "$2"; }

[ -f k3s ] || fetch "$k3s_url/k3s" k3s
fetch "$k3s_url/sha256sum-amd64.txt" k3s.sha256
awk '$2 == "k3s"' k3s.sha256 | sha256sum --strict -c -
[ -f "$archive" ] || fetch "$nomad_url/$archive" "$archive"
fetch "$nomad_url/nomad_${nomad_version}_SHA256SUMS" nomad.sha256
awk -v n="$archive" '$2 == n' nomad.sha256 | sha256sum --strict -c -
python3 -I -c 'import sys, zipfile; zipfile.ZipFile(sys.argv[1]).extract("nomad", ".")' "$archive"
chmod +x k3s nomad

fetch https://cloud-images.ubuntu.com/releases/noble/release/ubuntu-24.04-server-cloudimg-amd64.manifest cloudimg.manifest
fetch https://releases.ubuntu.com/noble/ubuntu-24.04.5-live-server-amd64.manifest live-server.manifest

echo "k3s:   $(./k3s --version | head -1)"
echo "nomad: $(./nomad version | head -1)"
stat -c '%s %n' k3s nomad
sha256sum k3s nomad cloudimg.manifest live-server.manifest
