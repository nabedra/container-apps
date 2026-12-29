#!/usr/bin/env bash
# Run from record.yml's product checkout. This installs and uninstalls on the runner itself.
set -euo pipefail
. /etc/os-release
[[ ${GITHUB_ACTIONS:-} == true && ${RUNNER_ENVIRONMENT:-} == github-hosted &&
   ${RECORD_ID:-} == PERF-001 && $ID == ubuntu && $VERSION_ID == 24.04 &&
   $(uname -m) == x86_64 && $PWD == "$GITHUB_WORKSPACE/product" ]] || exit 2
out=${1:?output directory}
bin=$(cat "$HOME/nca123/rel/CURRENT")
dl=$(mktemp -d "$RUNNER_TEMP/perf001.XXXXXX")
echo "https://github.com/$GITHUB_REPOSITORY/actions/runs/$GITHUB_RUN_ID"
echo "harness=$GITHUB_SHA product=$(git rev-parse HEAD)"
echo "$PRETTY_NAME ${ImageOS:-unknown} ${ImageVersion:-unknown}"
uname -srm
lscpu | grep -E '^(Model name|CPU\(s\)|Hypervisor vendor):'
free -b | sed -n 1,2p
docker version --format 'Docker Engine {{.Server.Version}}'
docker info --format 'driver {{.Driver}} root {{.DockerRootDir}}'
dpkg-query -W systemd iproute2 nftables kmod || true
rustc -V
"$bin" --version
sha256sum "$bin"
bytes=$(stat -c %s "$bin")
echo "nca_binary=$bytes"

# Reuse the pinned linux-amd64 downloads and checksum checks from 1.2.5.
# Stop before the optional Ubuntu manifest downloads.
sed '/^fetch https:\/\/cloud-images/,$d' docs/testing/1.2.5/daemon/helpers/PERF-001/fetch.sh |
    bash -s -- "$dl"
(cd "$dl"; ./k3s --version; ./nomad version; sha256sum k3s nomad)
k3s=$(stat -c %s "$dl/k3s")
nomad=$(stat -c %s "$dl/nomad")
echo "k3s_binary=$k3s nomad_binary=$nomad"
printf 'item,bytes\nnca_binary,%s\nk3s_binary,%s\nnomad_binary,%s\n' "$bytes" "$k3s" "$nomad" >"$out/bytes.csv"

sudo test ! -e /etc/nca
sudo test ! -e /var/lib/nca
sudo test ! -e /var/lib/rancher/k3s
sudo install -m 0755 "$bin" /usr/local/bin/nca
docker system prune -af --volumes | tail -1
docker builder prune -af | tail -1
[[ -z $(docker image ls -q) && -z $(docker ps -aq) ]]
hidden=()
stubs=()
restore() {
    local path
    for path in "${stubs[@]}"; do sudo rm -f -- "$path"; done
    for path in "${hidden[@]}"; do sudo mv -- "$path.perf001" "$path"; done
    hidden=()
    stubs=()
}
trap restore EXIT
# The stock Ubuntu server has no wg. Keep any runner copy out of PATH.
for cmd in wg apt apt-get snap; do
    path=$(sudo bash -c "command -v $cmd" || echo "/usr/bin/$cmd")
    if [[ -e $path ]]; then
        sudo mv -- "$path" "$path.perf001"
        hidden+=("$path")
    fi
    if [[ $cmd != wg ]]; then
        printf '#!/bin/sh\necho %s >> /var/log/pkg-stub.log\nexit 97\n' "$cmd" | sudo tee "$path" >/dev/null
        stubs+=("$path")
        sudo chmod 755 "$path"
        rc=0
        sudo "$cmd" --version || rc=$?
        echo "$cmd stub exit $rc"
        [[ $rc == 97 ]]
    fi
done
sudo bash -c '! command -v wg && : > /var/log/pkg-stub.log'
echo 'wg absent'

disk() { sudo du -sxB1 "$1" | cut -f1; }
sync
sleep 15
docker0=$(disk /var/lib/docker)
containerd0=$(disk /var/lib/containerd)
echo "before docker=$docker0 containerd=$containerd0"
# Setup prints an admin key. Record only its exit code and the public status fields.
setup=0
sudo nca setup >/dev/null 2>&1 || setup=$?
echo "sudo nca setup exit $setup"
status=0
sudo nca cluster status 2>/dev/null | awk '$1=="machine_count" || $1=="quorum_available"' || status=$?
echo "sudo nca cluster status exit $status"
calls=$(sudo wc -l /var/log/pkg-stub.log | awk '{print $1}')
echo "package calls=$calls"
[[ $setup == 0 && $status == 0 ]]
for i in {1..60}; do
    sudo systemctl is-active --quiet 'nca-ingress@*.service' && break
    sleep 1
done
sudo systemctl is-active 'nca-ingress@*.service'
sync
docker1=$(disk /var/lib/docker)
containerd1=$(disk /var/lib/containerd)
echo "after docker=$docker1 containerd=$containerd1"
store=$((docker1 - docker0 + containerd1 - containerd0))
# Count the installed ingress copy and private state as in the 1.2.6 reading.
installed=$(disk /usr/local/bin/nca)
ingress=$(disk /usr/local/libexec/nca)
state=$(disk /var/lib/private/nca-ingress)
etc=$(disk /etc/nca)
var=$(disk /var/lib/nca)
total=$((installed + ingress + state + etc + var + store))
cat <<EOF | tee -a "$out/bytes.csv"
nca_installed,$installed
nca_ingress,$ingress
nca_ingress_state,$state
nca_etc,$etc
nca_var,$var
nca_image_store_growth,$store
nca_disk_total,$total
EOF
sudo nca uninstall >/dev/null
sudo rm -rf /etc/nca /var/lib/nca
sudo systemctl stop 'nca-ingress*' || true
docker image prune -af | tail -1
[[ -z $(docker image ls -q) ]]
echo 'uninstalled, state removed, images pruned'
restore

sudo install -m 0755 "$dl/k3s" /usr/local/bin/k3s
sudo systemd-run --unit k3s-perf --collect -p Delegate=yes -p KillMode=process -p LimitNOFILE=1048576 /usr/local/bin/k3s server
ready=no
for i in {1..150}; do
    if sudo k3s kubectl wait node --all --for=condition=Ready --timeout=2s >/dev/null 2>&1; then
        ready=yes
        break
    fi
    sleep 2
done
echo "k3s node Ready=$ready"
[[ $ready == yes ]]
sync
server=$(disk /usr/local/bin/k3s)
rancher=$(disk /var/lib/rancher)
ready_disk=$((server + rancher))
cat <<EOF | tee -a "$out/bytes.csv"
k3s_installed,$server
k3s_rancher,$rancher
k3s_disk_ready,$ready_disk
EOF
sudo systemctl stop k3s-perf
result=0
bound() {
    if (( $2 <= $3 )); then echo "PASS $1 $2 <= $3"
    else echo "FAIL $1 $2 > $3"; result=1; fi
}
bound nca_bytes "$bytes" 40000000
bound twice_nca_bytes_vs_k3s "$((2*bytes))" "$k3s"
bound twice_nca_bytes_vs_nomad "$((2*bytes))" "$nomad"
bound twice_nca_disk_vs_k3s "$((2*total))" "$ready_disk"
exit "$result"
