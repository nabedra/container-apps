#!/usr/bin/env bash
# PERF-001 on the commit that ships, the GitHub runner being the machine: see EXPECTED.md beside this file.
# The first check's run.sh (../run.sh) with the changes listed there. It records; it decides nothing but the
# arithmetic of the bounds. Usage: run.sh OUT
#   gh workflow run record.yml --ref final/PERF-001 -f record=PERF-001 -f ref=final/PERF-001 \
#     -f command='bash docs/testing/1.2.5/daemon/helpers/PERF-001/final/run.sh "$RECORD_OUT"'
set -uo pipefail

mkdir -p "${1:?output directory}"
OUT=$(cd "$1" && pwd)
[ "${RUNNER_ENVIRONMENT:-}" = github-hosted ] || { echo "only for a GitHub-hosted runner: it sets up NCA on this host" >&2; exit 2; }
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../../../.." && pwd)
F=982a4fc91a42772c5fa132d4d274b8cabb553455
BIN=$(cat "$HOME/nca123/rel/CURRENT")
DL=${RUNNER_TEMP:?}/perf001-dl
exec > >(tee "$OUT/run.log") 2>&1

step() { printf '\n== %s  [%s; %s]\n' "$*" "$(date -u +%H:%M:%SZ)" "$(uptime | sed 's/.*load average/load/')"; }
redact() { sed -E 's/nca_v1\.[A-Za-z0-9_.=-]+/<admin key>/g; s/ncal_[A-Za-z0-9_-]+/<link token>/g; s/ncaj_[A-Za-z0-9_=-]+/<join token>/g; s/nca_[a-z]*_?[0-9a-f]{12}_[A-Za-z0-9]{16}[A-Za-z0-9]*/<key>/g'; }
sh_on() { sudo bash -c "$1" </dev/null; }
since() { awk -v a="$1" -v b="$(date +%s.%N)" 'BEGIN {printf "%.3f", b - a}'; }
ratio() { awk -v a="$1" -v b="$2" 'BEGIN {if (b > 0) printf "%.3f", a / b; else printf "?"}'; }
du_b() { sh_on "du -sxB1 $1 2>/dev/null | awk '{s+=\$1} END {print s+0}'"; }
residue() {
    sudo bash -s <<'MACHINE'
echo "units: $(ls /etc/systemd/system/nca* /usr/lib/systemd/system/nca* /lib/systemd/system/nca* 2>/dev/null | sort -u | tr '\n' ' ')"
for p in /etc/nca /var/lib/nca /run/nca; do [ -e "$p" ] && echo "$p: $(find "$p" | wc -l) entries" || echo "$p: absent"; done
echo "unit nca: $(systemctl is-active nca) $(systemctl is-enabled nca 2>/dev/null)"
echo "containers: $(docker ps -a --format '{{.Names}}' | sort | tr '\n' ' ')"
echo "docker networks: $(docker network ls --format '{{.Name}}' | sort | tr '\n' ' ')"
echo "nft tables: $(nft list tables | tr '\n' ';')"
echo "links: $(ip -o link show | awk -F': ' '{print $2}' | sort | tr '\n' ' ')"
MACHINE
}
stubbed=()
restore_stubs() {
    local p
    for p in "${stubbed[@]:-}"; do [ -n "$p" ] && sudo mv -f "$p.real" "$p"; done
    stubbed=()
}
trap restore_stubs EXIT

step "where this runs"
. /etc/os-release
echo "$PRETTY_NAME; image ${ImageOS:-?} ${ImageVersion:-?}; RUNNER_ENVIRONMENT=$RUNNER_ENVIRONMENT"
uname -srm
lscpu | grep -E '^(Model name|CPU\(s\)|Hypervisor vendor):'
free -b | sed -n 1,2p
df -B1 --output=size,avail / | tail -1
echo "PID 1: $(ps -p 1 -o comm=); $(systemctl --version | head -1)"
docker version --format 'Docker {{.Server.Version}}'
docker info --format 'driver {{.Driver}} root {{.DockerRootDir}} status {{.DriverStatus}}'
echo "run: ${GITHUB_SERVER_URL:-}/${GITHUB_REPOSITORY:-}/actions/runs/${GITHUB_RUN_ID:-}"

step "commit and binaries"
git -C "$ROOT" cat-file -e "$F^{commit}" 2>/dev/null ||
    git -C "$ROOT" fetch -q --depth=1 origin "$F"
echo "commit built: $(git -C "$ROOT" rev-parse HEAD); files that differ from $F outside docs/: [$(git -C "$ROOT" diff --name-only "$F" HEAD -- . ':!docs' | tr '\n' ' ')]"
bash "$HERE/../fetch.sh" "$DL" || { echo "harness: comparators not fetched"; exit 1; }
cp "$DL/cloudimg.manifest" "$OUT/stock-ubuntu-24.04-server-cloudimg.manifest"
cp "$DL/live-server.manifest" "$OUT/stock-ubuntu-24.04.5-live-server.manifest"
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

step "the runner as it is: programs, packages, what is left of nca"
sh_on 'for c in systemctl ip nft modprobe iptables wg docker; do echo "$c: $(command -v $c || echo not on the host)"; done'
dpkg-query -W -f='${Package} ${Version}\n' systemd iproute2 nftables kmod iptables libnftables1 wireguard-tools 2>&1
dpkg-query -W -f='${Package} ${Version}\n' >"$OUT/host-packages.txt"
echo "AppArmor profile wg loaded: $(sudo grep -c '^wg (' /sys/kernel/security/apparmor/profiles)"
echo "programs the daemon requires, from daemon/src/net/mod.rs:"
grep -n -A4 '^const PROGRAMS' "$ROOT/daemon/src/net/mod.rs"
for pkg in systemd iproute2 nftables libnftables1 kmod iptables wireguard-tools; do
    for m in cloudimg live-server; do
        echo "stock 24.04 $m manifest, $pkg: $(grep -E "^$pkg(:amd64)?[[:space:]]" "$DL/$m.manifest" | tr '\t\n' '  ' || true)"
    done
done

step "only Docker: every image, container, volume and build cache removed"
docker image ls --format '{{.Repository}}:{{.Tag}}' | tr '\n' ' '; echo
docker system prune -af --volumes | tail -1
docker builder prune -af | tail -1
echo "images $(docker image ls -q | wc -l), containers $(docker ps -aq | wc -l), volumes $(docker volume ls -q | wc -l)"
docker system df

step "wireguard-tools .deb put aside for step B (not installed)"
sudo apt-get update -qq
mkdir -p "$DL/debs"
(cd "$DL/debs" && apt-get download -qq wireguard-tools)
ls -l "$DL/debs"
sh_on 'command -v wg || echo "wg: not on the host"'
sudo install -m 0755 "$BIN" /usr/local/bin/nca

step "stubs for apt, apt-get and snap"
sh_on ': >/var/log/pkg-stub.log; chmod 666 /var/log/pkg-stub.log'
for c in apt apt-get snap; do
    while read -r p; do
        [ -n "$p" ] || continue
        p=$(cd "$(dirname "$p")" && pwd -P)/$c
        [ -e "$p.real" ] && continue
        sudo mv "$p" "$p.real" </dev/null
        printf '#!/bin/sh\necho "%s $*" >>/var/log/pkg-stub.log\nexit 97\n' "$c" | sudo tee "$p" >/dev/null
        sudo chmod 755 "$p" </dev/null
        stubbed+=("$p")
    done < <(sudo bash -c "type -ap $c")
done
echo "stubbed: ${stubbed[*]}"
sh_on 'apt-get update; echo "apt-get exits $?"; apt list; echo "apt exits $?"; snap list; echo "snap exits $?"; cat /var/log/pkg-stub.log; : >/var/log/pkg-stub.log'

step "image store before nca setup"
sync
echo "first reading: docker=$(du_b /var/lib/docker) containerd=$(du_b /var/lib/containerd)"
sleep 30
sync
DOCKER0=$(du_b /var/lib/docker)
CTRD0=$(du_b /var/lib/containerd)
echo "docker=$DOCKER0 containerd=$CTRD0"

step "step A: sudo nca setup on the runner as it is"
residue | tee "$OUT/residue-before.txt"
raw=$(umask 077; mktemp)
begin=$(date +%s.%N)
sudo nca setup >"$raw" 2>&1 </dev/null
rc_a=$?
echo "step A: exit $rc_a after $(since "$begin") s; output:"
redact <"$raw"
residue | tee "$OUT/residue-after-A.txt"

rc_b=-
if [ "$rc_a" != 0 ]; then
    step "step B: wireguard-tools put on the host, nothing else; the same command"
    sh_on "dpkg -i $DL/debs/wireguard-tools_*.deb 2>&1 | tail -4; command -v wg"
    dpkg-query -W -f='${Package} ${Version} installed-size ${Installed-Size} KiB\n' wireguard-tools
    sync
    echo "image store now: docker=$(du_b /var/lib/docker) containerd=$(du_b /var/lib/containerd)"
    begin=$(date +%s.%N)
    sudo nca setup >"$raw" 2>&1 </dev/null
    rc_b=$?
    echo "step B: exit $rc_b after $(since "$begin") s; output:"
    redact <"$raw"
fi
rm -f "$raw"

step "nca cluster status"
sudo nca cluster status 2>&1 </dev/null | redact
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
sudo nca cluster status >/dev/null 2>&1 </dev/null; echo "nca cluster status again: exit $?"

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
sudo nca uninstall 2>&1 </dev/null | redact
sh_on 'rm -rf /etc/nca /var/lib/nca; docker image prune -af | tail -3; echo "left:"; docker ps -a --format "{{.Names}} {{.Status}}"; docker image ls --format "{{.Repository}}:{{.Tag}}"; docker network ls --format "{{.Name}}" | tr "\n" " "; echo; nft list tables; ip -o link show | awk -F": " "{print \$2}" | tr "\n" " "; echo'
echo "beyond the record, to clear the host for k3s:"
sh_on 'docker ps -aq | xargs -r docker rm -fv >/dev/null; docker image prune -af | tail -1; docker network rm nca 2>/dev/null
nft list tables | while read -r _ f n; do case $n in nca|nca_*) nft delete table $f $n; echo "deleted nft $f $n";; esac; done
ip link del nca-wg 2>/dev/null && echo "deleted nca-wg"; true'

step "k3s server"
sh_on 'ls -A /var/lib/rancher 2>/dev/null | wc -l; [ -e /usr/local/bin/k3s ] && echo "k3s was already on the runner" || echo "no k3s on the runner"'
sudo install -m 0755 "$DL/k3s" /usr/local/bin/k3s
sh_on 'systemd-run --unit k3s-perf --collect -p Delegate=yes -p KillMode=process -p LimitNOFILE=1048576 /usr/local/bin/k3s server'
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
sh_on 'journalctl -u k3s-perf -o cat --no-pager' | tail -200 | redact >"$OUT/journal-k3s-tail.txt"

step "bounds"
ok() { if "$@"; then echo true; else echo false; fi; }
echo "S1 nca $NCA_BYTES <= 33554432: $(ok test "$NCA_BYTES" -le 33554432)"
echo "S3 2x$NCA_BYTES <= k3s $K3S_BYTES: $(ok test $((2 * NCA_BYTES)) -le "$K3S_BYTES")"
echo "S4 2x$NCA_BYTES <= nomad $NOMAD_BYTES: $(ok test $((2 * NCA_BYTES)) -le "$NOMAD_BYTES")"
echo "S5 2x$NCA_DISK <= k3s at Ready $K3S_AT_READY: $(ok test $((2 * NCA_DISK)) -le "$K3S_AT_READY")"
echo "S5 2x$NCA_DISK <= k3s settled $K3S_SETTLED: $(ok test $((2 * NCA_DISK)) -le "$K3S_SETTLED")"
echo "ratios: nca/k3s=$(ratio "$NCA_BYTES" "$K3S_BYTES") nca/nomad=$(ratio "$NCA_BYTES" "$NOMAD_BYTES") disk at Ready=$(ratio "$NCA_DISK" "$K3S_AT_READY") disk settled=$(ratio "$NCA_DISK" "$K3S_SETTLED")"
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
restore_stubs
sh_on 'command -v apt-get; apt-get --version | head -1'
uptime
