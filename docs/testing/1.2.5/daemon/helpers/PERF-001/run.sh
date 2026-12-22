#!/usr/bin/env bash
# PERF-001 on 1.2.5: see EXPECTED.md. It records; it decides nothing but the arithmetic of the bounds.
# Usage: run.sh BINARY DOWNLOADS OUT      (BINARY the release build under test, DOWNLOADS from fetch.sh)
set -uo pipefail

BIN=${1:?release binary}
DL=${2:?directory of fetch.sh}
OUT=${3:?output directory}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
S=$HERE/../shared
export FIX_PREFIX=${FIX_PREFIX:-nca-o6} FIX_SUBNET=${FIX_SUBNET:-172.31.167} PYTHONDONTWRITEBYTECODE=1
export LIVE_BASE_IMAGE=$FIX_PREFIX-ubuntu:2404 LIVE_DATA_PATH=/var/lib/rancher
mkdir -p "$OUT"
M=m1
step() { printf '\n== %s  [%s; %s]\n' "$*" "$(date -u +%H:%M:%SZ)" "$(uptime | sed 's/.*load average/load/')"; }
redact() { sed -E 's/nca_v1\.[A-Za-z0-9_.=-]+/<admin key>/g; s/ncal_[A-Za-z0-9_-]+/<link token>/g; s/ncaj_[A-Za-z0-9_=-]+/<join token>/g'; }
mx() { bash "$S/cluster.sh" mx "$M" "$@" </dev/null; }
sh_on() { mx bash -c "$1"; }
du_b() { sh_on "du -sxB1 $1 2>/dev/null | awk '{s+=\$1} END {print s+0}'"; }

step "where this runs"
uname -srm
lscpu | grep -E '^(Model name|CPU\(s\)):'
free -b | sed -n 1,2p
docker version --format 'host Docker {{.Server.Version}}'
df -BG /mnt/c | tail -1

step "binaries"
sha256sum "$BIN"
"$BIN" version
NCA_BYTES=$(stat -c %s "$BIN")
K3S_BYTES=$(stat -c %s "$DL/k3s")
NOMAD_BYTES=$(stat -c %s "$DL/nomad")
echo "k3s: $("$DL/k3s" --version | head -1)"
echo "nomad: $("$DL/nomad" version | head -1)"
echo "bytes nca=$NCA_BYTES k3s=$K3S_BYTES nomad=$NOMAD_BYTES"
file "$BIN" | tr ',' '\n' | sed 's/^ */  /'
ldd "$BIN"
tmp=$(mktemp -d)
strip -o "$tmp/nca.stripped" "$BIN" && echo "for information: stripped copy $(stat -c %s "$tmp/nca.stripped") bytes"
rm -rf "$tmp"

step "the host image"
had_ubuntu=$(docker image inspect ubuntu:24.04 >/dev/null 2>&1 && echo yes || echo no)
echo "ubuntu:24.04 on the host before: $had_ubuntu"
~/nca127/bin/quiet wait
docker build -q -t "$LIVE_BASE_IMAGE" -f "$HERE/Dockerfile.ubuntu" "$HERE" || exit 1
docker image inspect ubuntu:24.04 --format 'base {{.Id}}' 2>/dev/null

step "the machine"
~/nca127/bin/quiet wait
bash "$S/cluster.sh" machines 1 --binary "$BIN" </dev/null || exit 1
sh_on '. /etc/os-release; echo "$PRETTY_NAME"; systemctl --version | head -1; docker version --format "Docker {{.Server.Version}}"; docker info --format "driver {{.Driver}} root {{.DockerRootDir}}"'
sh_on "dpkg-query -W -f='\${Package} \${Version}\n' systemd iproute2 nftables kmod iptables docker.io containerd libc6 2>&1"
sh_on "dpkg-query -W -f='\${Package} \${Version}\n' > /root/packages.txt"
mx cat /root/packages.txt >"$OUT/host-packages.txt"
sh_on 'command -v wg || echo "wg: not on the host"'
sh_on "ldd /usr/local/bin/nca"

step "only Docker: preloaded images removed, internet through the default bridge"
sh_on 'docker system prune -af --volumes | tail -1; docker image ls -q | wc -l'
# Docker cannot set its gateway beside the fixture's default route: that route goes first.
sh_on 'systemctl disable --quiet fix-route.service; ip route del default'
docker network connect --gw-priority 100 bridge "$FIX_PREFIX-$M" || exit 1
GW=$(docker network inspect bridge -f '{{(index .IPAM.Config 0).Gateway}}')
sh_on "ip route replace default via $GW; echo nameserver 1.1.1.1 > /etc/resolv.conf; ip route show default"
hub=$(sh_on 'curl -s -o /dev/null -w "%{http_code}" --max-time 20 https://registry-1.docker.io/v2/')
echo "Docker Hub: HTTP $hub"
[ "$hub" = 401 ] || { echo "harness: no internet on the machine, stopping"; exit 1; }

step "stubs for apt, apt-get and snap"
sh_on 'for c in apt apt-get snap; do [ -e /usr/bin/$c ] && mv /usr/bin/$c /usr/bin/$c.real
printf "#!/bin/sh\necho \"%s \$*\" >>/var/log/pkg-stub.log\nexit 97\n" $c >/usr/bin/$c; chmod 755 /usr/bin/$c; done
apt-get update; echo "apt-get exits $?"; apt list; echo "apt exits $?"; snap list; echo "snap exits $?"; cat /var/log/pkg-stub.log; : >/var/log/pkg-stub.log'

step "image store before nca setup"
sync
DOCKER0=$(du_b /var/lib/docker)
CTRD0=$(du_b /var/lib/containerd)
echo "docker=$DOCKER0 containerd=$CTRD0"

step "step A: sudo nca setup on the host with nothing added"
bash "$S/cluster.sh" residue $M </dev/null | tee "$OUT/residue-before.txt"
umask 077
raw=$(mktemp)
begin=$(date +%s.%N)
mx sudo nca setup >"$raw" 2>&1
rc_a=$?
echo "step A: exit $rc_a after $(echo "$(date +%s.%N) - $begin" | bc) s; output:"
redact <"$raw"
bash "$S/cluster.sh" residue $M </dev/null | tee "$OUT/residue-after-A.txt"

rc_b=-
if [ "$rc_a" != 0 ]; then
    step "step B: wireguard-tools put on the host, nothing else; the same command"
    sh_on 'dpkg -i /opt/debs/wireguard-tools_*.deb 2>&1 | tail -4; command -v wg'
    sync
    echo "image store now: docker=$(du_b /var/lib/docker) containerd=$(du_b /var/lib/containerd)"
    begin=$(date +%s.%N)
    mx sudo nca setup >"$raw" 2>&1
    rc_b=$?
    echo "step B: exit $rc_b after $(echo "$(date +%s.%N) - $begin" | bc) s; output:"
    redact <"$raw"
fi
rm -f "$raw"

step "nca cluster status"
mx nca cluster status 2>&1 | redact
rc_status=${PIPESTATUS[0]}
echo "nca cluster status: exit $rc_status"
echo "stub log (every call of apt, apt-get, snap since the stubs were checked):"
sh_on 'wc -l </var/log/pkg-stub.log; cat /var/log/pkg-stub.log'

step "waiting for the ingress containers"
for i in $(seq 90); do
    running=$(sh_on "docker ps --format '{{.Image}}' | grep -cE 'caddy|coredns'")
    [ "${running:-0}" -ge 2 ] && break
    sleep 2
done
echo "ingress containers running: ${running:-0} (after $((i * 2)) s at most)"
sleep 10
sh_on 'docker ps -a --format "{{.Names}} {{.Image}} {{.Status}}"; docker image ls --format "{{.Repository}}:{{.Tag}} {{.Size}}"; docker system df -v 2>/dev/null | head -20'
mx nca cluster status >/dev/null 2>&1; echo "nca cluster status again: exit $?"

step "disk NCA added"
sync
D_BIN=$(du_b /usr/local/bin/nca)
D_ETC=$(du_b /etc/nca)
D_VAR=$(du_b /var/lib/nca)
DOCKER1=$(du_b /var/lib/docker)
CTRD1=$(du_b /var/lib/containerd)
STORE=$((DOCKER1 - DOCKER0 + CTRD1 - CTRD0))
NCA_DISK=$((D_BIN + D_ETC + D_VAR + STORE))
echo "binary=$D_BIN etc=$D_ETC var_lib_nca=$D_VAR image_store_growth=$STORE (docker $DOCKER0->$DOCKER1, containerd $CTRD0->$CTRD1) total=$NCA_DISK"
echo "other files of NCA, for information (not in the record's list):"
sh_on 'du -B1 -a /var/lib/nca /etc/nca 2>/dev/null; du -cB1 /etc/systemd/system/nca* /root/.config/nca* /run/nca 2>/dev/null'
sh_on 'journalctl -u nca -o cat --no-pager' | redact >"$OUT/journal-nca.txt"
sh_on 'ss -lntup; nft list tables' >"$OUT/host-after-setup.txt"

step "nca uninstall, delete /etc/nca and /var/lib/nca, prune images"
mx nca uninstall 2>&1 | redact
sh_on 'rm -rf /etc/nca /var/lib/nca; docker image prune -af | tail -3; echo "left:"; docker ps -a --format "{{.Names}} {{.Status}}"; docker image ls --format "{{.Repository}}:{{.Tag}}"; docker network ls --format "{{.Name}}" | tr "\n" " "; echo; nft list tables; ip -o link show | awk -F": " "{print \$2}" | tr "\n" " "; echo'
echo "beyond the record, to clear the host for k3s:"
sh_on 'docker ps -aq | xargs -r docker rm -fv >/dev/null; docker image prune -af | tail -1; docker network rm nca 2>/dev/null
nft list tables | while read -r _ f n; do case $n in nca|nca_*) nft delete table $f $n; echo "deleted nft $f $n";; esac; done
ip link del nca-wg 2>/dev/null && echo "deleted nca-wg"; true'

step "k3s server"
sh_on 'ls -A /var/lib/rancher | wc -l; findmnt -no FSTYPE /var/lib/rancher'
docker cp "$DL/k3s" "$FIX_PREFIX-$M:/usr/local/bin/k3s"
sh_on 'chmod 755 /usr/local/bin/k3s; systemd-run --unit k3s-perf --collect -p Delegate=yes -p KillMode=process -p LimitNOFILE=1048576 /usr/local/bin/k3s server --kube-proxy-arg=conntrack-max-per-core=0'
k3s_measure() {
    sync
    local b v
    b=$(du_b /usr/local/bin/k3s)
    v=$(du_b /var/lib/rancher)
    echo $((b + v))
    echo "  binary=$b var_lib_rancher=$v" >&2
}
ready=no
for i in $(seq 150); do
    if sh_on '/usr/local/bin/k3s kubectl wait node --all --for=condition=Ready --timeout=2s' >/dev/null 2>&1; then ready=yes; break; fi
    sleep 2
done
echo "node Ready: $ready"
K3S_AT_READY=$(k3s_measure)
echo "k3s disk at node Ready: $K3S_AT_READY"
sh_on '/usr/local/bin/k3s kubectl get pods -A; /usr/local/bin/k3s ctr images ls -q | grep -v sha256'
settled=no
for i in $(seq 180); do
    if sh_on 'k=/usr/local/bin/k3s
        for d in coredns local-path-provisioner metrics-server traefik; do $k kubectl -n kube-system rollout status deployment/$d --timeout=2s || exit 1; done
        ! $k kubectl get pods -A --no-headers | grep -vqE " (Running|Completed) "' >/dev/null 2>&1; then settled=yes; break; fi
    sleep 2
done
echo "kube-system settled: $settled"
sleep 10
K3S_SETTLED=$(k3s_measure)
echo "k3s disk with kube-system up: $K3S_SETTLED"
sh_on 'k=/usr/local/bin/k3s; $k kubectl get nodes -o wide; $k kubectl get pods -A; $k ctr images ls -q | grep -v sha256
du -sB1 /var/lib/rancher/k3s/* /var/lib/rancher/k3s/agent/containerd/* 2>/dev/null
echo "other directories of k3s, for information:"; du -sB1 /etc/rancher /var/lib/kubelet /var/lib/cni 2>/dev/null
journalctl -u k3s-perf -o cat --no-pager | grep -iE "snapshotter|overlayfs" | head -5' | tee "$OUT/k3s-state.txt"
mx journalctl -u k3s-perf -o cat --no-pager | tail -200 >"$OUT/journal-k3s-tail.txt"

step "bounds"
ok() { if "$@"; then echo true; else echo false; fi; }
echo "S1 nca $NCA_BYTES <= 33554432: $(ok test "$NCA_BYTES" -le 33554432)"
echo "S3 2x$NCA_BYTES <= k3s $K3S_BYTES: $(ok test $((2 * NCA_BYTES)) -le "$K3S_BYTES")"
echo "S4 2x$NCA_BYTES <= nomad $NOMAD_BYTES: $(ok test $((2 * NCA_BYTES)) -le "$NOMAD_BYTES")"
echo "S5 2x$NCA_DISK <= k3s at Ready $K3S_AT_READY: $(ok test $((2 * NCA_DISK)) -le "$K3S_AT_READY")"
echo "S5 2x$NCA_DISK <= k3s settled $K3S_SETTLED: $(ok test $((2 * NCA_DISK)) -le "$K3S_SETTLED")"
echo "ratios: nca/k3s=$(echo "scale=3; $NCA_BYTES/$K3S_BYTES" | bc) nca/nomad=$(echo "scale=3; $NCA_BYTES/$NOMAD_BYTES" | bc) disk at Ready=$(echo "scale=3; $NCA_DISK/$K3S_AT_READY" | bc) disk settled=$(echo "scale=3; $NCA_DISK/$K3S_SETTLED" | bc)"
echo "setup: A exit $rc_a, B exit $rc_b, status exit $rc_status"
{
    echo "what,bytes"
    echo "nca_binary,$NCA_BYTES"
    echo "k3s_binary,$K3S_BYTES"
    echo "nomad_binary,$NOMAD_BYTES"
    echo "nca_disk_binary,$D_BIN"
    echo "nca_disk_etc_nca,$D_ETC"
    echo "nca_disk_var_lib_nca,$D_VAR"
    echo "nca_disk_image_store,$STORE"
    echo "nca_disk_total,$NCA_DISK"
    echo "k3s_disk_node_ready,$K3S_AT_READY"
    echo "k3s_disk_kube_system_up,$K3S_SETTLED"
} >"$OUT/bytes.csv"

step "teardown"
sh_on 'systemctl stop k3s-perf 2>/dev/null; true'
bash "$S/cluster.sh" down </dev/null
docker image rm "$LIVE_BASE_IMAGE" | tail -1
[ "$had_ubuntu" = yes ] || docker image rm ubuntu:24.04 2>&1 | tail -1
{ docker ps -a --format '{{.Names}}'; docker volume ls -q; docker network ls --format '{{.Name}}'
  docker image ls --format '{{.Repository}}:{{.Tag}}'; } | grep "$FIX_PREFIX" || echo "nothing with $FIX_PREFIX left"
uptime
