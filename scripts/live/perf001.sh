#!/usr/bin/env bash
# PERF-001 on a disposable Ubuntu runner, with Docker already installed.
set -euo pipefail

: "${NCA_BIN:?supply the absolute path to the release nca binary}"
: "${RUNNER_TEMP:?run on a disposable hosted runner}"
work=$(mktemp -d "$RUNNER_TEMP/perf001.XXXXXX")
k3s_version=v1.33.6+k3s1
nomad_version=1.10.5
k3s_url="https://github.com/k3s-io/k3s/releases/download/${k3s_version/+/%2B}"
nomad_url="https://releases.hashicorp.com/nomad/$nomad_version"
archive="nomad_${nomad_version}_linux_amd64.zip"
image=caddy:2.10.2
docker_root=$(sudo docker info --format '{{.DockerRootDir}}')

on_exit() {
    sudo systemctl stop nca-perf-k3s.service >/dev/null 2>&1 || true
    sudo /usr/local/bin/nca uninstall --purge >/dev/null 2>&1 || true
}
for path in /usr/local/bin/nca /etc/nca /var/lib/nca /var/lib/rancher/k3s; do
    if sudo test -e "$path"; then
        printf 'PERF-001 requires a clean runner, found %s\n' "$path" >&2
        exit 1
    fi
done
if sudo docker image inspect "$image" >/dev/null 2>&1; then
    printf 'PERF-001 requires a fresh Caddy image store baseline\n' >&2
    exit 1
fi
trap on_exit EXIT

cd "$work"
fetch() { curl --fail --silent --show-error --location --retry 3 --max-time 120 "$1" -o "$2"; }
fetch "$k3s_url/k3s" k3s
fetch "$k3s_url/sha256sum-amd64.txt" k3s.sha256
awk '$2 == "k3s" {print}' k3s.sha256 | sha256sum --strict -c -
fetch "$nomad_url/$archive" "$archive"
fetch "$nomad_url/nomad_${nomad_version}_SHA256SUMS" nomad.sha256
awk -v name="$archive" '$2 == name {print}' nomad.sha256 | sha256sum --strict -c -
unzip -q "$archive" nomad
chmod +x k3s nomad
printf 'PERF-001 versions k3s=%s nomad=%s\n' "$(./k3s --version | head -n1)" "$(./nomad version | head -n1)"
nca_bytes=$(stat -c %s "$NCA_BIN")
k3s_bytes=$(stat -c %s k3s)
nomad_bytes=$(stat -c %s nomad)
printf 'PERF-001 binary_bytes nca=%s k3s=%s nomad=%s\n' "$nca_bytes" "$k3s_bytes" "$nomad_bytes"

stat_used() { sudo du -sB1 "$@" | awk '{sum += $1} END {print sum + 0}'; }
docker_before=$(stat_used "$docker_root")
if ! sudo timeout 90 docker pull "docker.io/library/$image"; then
    cached="mirror.gcr.io/library/$image"
    sudo timeout 90 docker pull "$cached"
    sudo docker tag "$cached" "$image"
fi
sudo docker image inspect "$image" --format 'PERF-001 caddy_image={{json .RepoDigests}} size={{.Size}}'
mkdir "$work/no-packages"
for command in apt apt-get snap; do
    printf '#!/bin/sh\nexit 97\n' >"$work/no-packages/$command"
    chmod +x "$work/no-packages/$command"
done
sudo install -m 0755 "$NCA_BIN" /usr/local/bin/nca
sudo env PATH="$work/no-packages:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin" nca install
addr=$(ip -4 route get 1.1.1.1 | awk '{for (i=1; i<NF; i++) if ($i=="src") print $(i+1)}')
test -n "$addr"
sudo env PATH="$work/no-packages:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin" \
    nca --json init --name perf001 --advertise "$addr:7400" >/dev/null
ready=false
for ((poll=0; poll<60; poll++)); do
    if sudo nca --json cluster status >/dev/null 2>&1 &&
       [[ $(sudo docker inspect -f '{{.State.Running}}' nca-caddy 2>/dev/null) == true ]]; then
        ready=true
        break
    fi
    sleep 2
done
"$ready"
nca_installed=$(stat_used /usr/local/bin/nca /etc/nca /var/lib/nca)
docker_after=$(stat_used "$docker_root")
nca_image_store=$((docker_after - docker_before))
nca_disk=$((nca_installed + nca_image_store))
printf 'PERF-001 nca_disk_bytes binary_config_state=%s image_store_delta=%s total=%s\n' \
    "$nca_installed" "$nca_image_store" "$nca_disk"
sudo nca uninstall --purge
sudo docker rm -f nca-caddy >/dev/null 2>&1 || true
sudo docker image rm "$image" >/dev/null
if [[ -n ${cached:-} ]]; then sudo docker image rm "$cached" >/dev/null; fi

sudo systemd-run --unit nca-perf-k3s --collect "$work/k3s" server
ready=false
for ((poll=0; poll<90; poll++)); do
    if sudo "$work/k3s" kubectl wait nodes --all --for=condition=Ready --timeout=2s >/dev/null 2>&1 &&
       sudo "$work/k3s" kubectl -n kube-system rollout status deployment/coredns --timeout=5s >/dev/null 2>&1 &&
       sudo "$work/k3s" kubectl -n kube-system rollout status deployment/traefik --timeout=5s >/dev/null 2>&1; then
        ready=true
        break
    fi
    sleep 2
done
"$ready"
k3s_disk=$(stat_used "$work/k3s" /var/lib/rancher/k3s)
printf 'PERF-001 disk_bytes nca=%s k3s=%s\n' "$nca_disk" "$k3s_disk"
(( nca_bytes <= 32 * 1024 * 1024 ))
(( 2 * nca_bytes <= k3s_bytes ))
(( 2 * nca_bytes <= nomad_bytes ))
(( nca_image_store > 0 && 2 * nca_disk <= k3s_disk ))
printf 'PERF-001 accepted all four footprint comparisons\n'
